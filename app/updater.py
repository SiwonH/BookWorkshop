"""Pure-HTTPS GitHub Releases updater with Windows self-replace."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from app import APP_VERSION
from app.book_manager import atomic_write_json, default_global_dir, now_iso

BUNDLE_ASSET_NAME = "app_bundle.zip"
EXE_ASSET_NAME = "BookWorkshop.exe"
APK_ASSET_NAME = "BookWorkshop-android-debug.apk"

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VER_NUM_RE = re.compile(r"\d+")
_ANDROID_MIN_CODE_RE = re.compile(r"android_min_code\s*[:=]\s*(\d+)", re.IGNORECASE)


def parse_required_android_code(release_notes: str) -> int:
    """Parse 'android_min_code: N' marker from release notes; returns 0 if absent."""
    match = _ANDROID_MIN_CODE_RE.search(str(release_notes or ""))
    return int(match.group(1)) if match else 0


def default_bundles_dir(global_dir: Path | None = None) -> Path:
    """Return directory storing lightweight downloaded app_bundle versions."""
    base = Path(global_dir).resolve() if global_dir is not None else default_global_dir()
    return (base / "bundles").resolve()


def normalize_github_repo(raw: str) -> str:
    """Normalize 'owner/repo' or 'https://github.com/owner/repo' to 'owner/repo'."""
    text = str(raw or "").strip()
    if not text:
        return ""
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if text.lower().startswith(prefix):
            text = text[len(prefix) :]
            break
    text = text.strip("/")
    if text.endswith(".git"):
        text = text[:-4]
    parts = [p for p in text.split("/") if p]
    if len(parts) >= 2:
        text = f"{parts[0]}/{parts[1]}"
    if not _REPO_RE.match(text):
        raise ValueError("GitHub 저장소 형식은 '아이디/저장소명' 형태여야 합니다 (예: myid/BookWorkshop).")
    return text


def parse_version_tuple(tag: str) -> tuple[int, ...]:
    """Extract numeric version segments from strings like 'v1.2.3'."""
    nums = [int(m) for m in _VER_NUM_RE.findall(str(tag or ""))]
    return tuple(nums) if nums else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when latest semantic version is strictly greater than current."""
    a = list(parse_version_tuple(latest))
    b = list(parse_version_tuple(current))
    width = max(len(a), len(b))
    a.extend([0] * (width - len(a)))
    b.extend([0] * (width - len(b)))
    return tuple(a) > tuple(b)


def _default_json_any_fetcher(url: str, timeout: float = 8.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"BookWorkshop/{APP_VERSION}",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)


def _default_json_fetcher(url: str, timeout: float = 8.0) -> dict[str, Any]:
    data = _default_json_any_fetcher(url, timeout=timeout)
    if not isinstance(data, dict):
        raise ValueError("GitHub 응답 형식이 올바르지 않습니다.")
    return data


def _default_binary_downloader(url: str, dest: Path, timeout: float = 60.0) -> int:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": f"BookWorkshop/{APP_VERSION}",
        },
        method="GET",
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)
            total += len(chunk)
    return total


def check_github_update(
    repo: str,
    current_version: str = APP_VERSION,
    *,
    asset_name: str = EXE_ASSET_NAME,
    bundle_asset_name: str = BUNDLE_ASSET_NAME,
    apk_asset_name: str = APK_ASSET_NAME,
    platform: str = "desktop",
    android_version_code: int = 0,
    prefer_bundle: bool = True,
    timeout: float = 8.0,
    fetcher: Callable[[str, float], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check GitHub Releases /latest over pure HTTPS and choose bundle, EXE, or Android APK update."""
    try:
        norm_repo = normalize_github_repo(repo)
    except ValueError as exc:
        return {
            "ok": False,
            "configured": bool(str(repo or "").strip()),
            "has_update": False,
            "current_version": current_version,
            "error": str(exc),
        }

    if not norm_repo:
        return {
            "ok": True,
            "configured": False,
            "has_update": False,
            "current_version": current_version,
            "repo": "",
        }

    api_url = f"https://api.github.com/repos/{norm_repo}/releases/latest"
    fn = fetcher or _default_json_fetcher
    try:
        rel = fn(api_url, timeout)
    except urllib.error.HTTPError as exc:
        msg = "릴리스가 아직 없습니다." if exc.code == 404 else f"GitHub API 오류 (HTTP {exc.code})"
        return {
            "ok": False,
            "configured": True,
            "has_update": False,
            "repo": norm_repo,
            "current_version": current_version,
            "error": msg,
        }
    except Exception as exc:
        return {
            "ok": False,
            "configured": True,
            "has_update": False,
            "repo": norm_repo,
            "current_version": current_version,
            "error": f"업데이트 확인 실패: {exc}",
        }

    tag = str(rel.get("tag_name") or rel.get("name") or "").strip()
    release_body = str(rel.get("body") or "")[:1500]
    assets = rel.get("assets") if isinstance(rel.get("assets"), list) else []

    bundle_chosen: dict[str, Any] | None = None
    for a in assets:
        if isinstance(a, dict) and str(a.get("name") or "") == bundle_asset_name:
            bundle_chosen = a
            break

    exe_chosen: dict[str, Any] | None = None
    for a in assets:
        if isinstance(a, dict) and str(a.get("name") or "") == asset_name:
            exe_chosen = a
            break
    if exe_chosen is None:
        for a in assets:
            if isinstance(a, dict) and str(a.get("name") or "").lower().endswith(".exe"):
                exe_chosen = a
                break

    apk_chosen: dict[str, Any] | None = None
    for a in assets:
        if isinstance(a, dict) and str(a.get("name") or "") == apk_asset_name:
            apk_chosen = a
            break
    if apk_chosen is None:
        for a in assets:
            if isinstance(a, dict) and str(a.get("name") or "").lower().endswith(".apk"):
                apk_chosen = a
                break

    required_android_code = parse_required_android_code(release_body)
    cur_android_code = int(android_version_code or 0)
    newer = bool(tag) and is_newer_version(tag, current_version)

    if str(platform or "desktop").lower() == "android":
        needs_native_apk = bool(
            required_android_code > 0 and cur_android_code > 0 and required_android_code > cur_android_code
        )
        if needs_native_apk:
            if apk_chosen is not None:
                chosen = apk_chosen
                update_type = "apk"
                has_update = True
            else:
                chosen = None
                update_type = ""
                has_update = False
        elif prefer_bundle and bundle_chosen is not None:
            chosen = bundle_chosen
            update_type = "bundle"
            has_update = newer
        elif apk_chosen is not None:
            chosen = apk_chosen
            update_type = "apk"
            has_update = newer
        else:
            chosen = None
            update_type = ""
            has_update = False
    else:
        if prefer_bundle and bundle_chosen is not None:
            chosen = bundle_chosen
            update_type = "bundle"
        elif exe_chosen is not None:
            chosen = exe_chosen
            update_type = "exe"
        elif bundle_chosen is not None:
            chosen = bundle_chosen
            update_type = "bundle"
        else:
            chosen = None
            update_type = "exe"
        has_update = newer and chosen is not None

    return {
        "ok": True,
        "configured": True,
        "repo": norm_repo,
        "has_update": has_update,
        "version_is_newer": newer,
        "current_version": current_version,
        "latest_version": tag.lstrip("vV"),
        "tag_name": tag,
        "release_url": str(rel.get("html_url") or ""),
        "release_notes": release_body,
        "update_type": update_type if chosen is not None else "",
        "asset_name": str(chosen.get("name") or "") if chosen else "",
        "asset_size": int(chosen.get("size") or 0) if chosen else 0,
        "download_url": str(chosen.get("browser_download_url") or "") if chosen else "",
        "bundle_asset_name": str(bundle_chosen.get("name") or "") if bundle_chosen else "",
        "bundle_asset_size": int(bundle_chosen.get("size") or 0) if bundle_chosen else 0,
        "bundle_download_url": str(bundle_chosen.get("browser_download_url") or "") if bundle_chosen else "",
        "exe_asset_name": str(exe_chosen.get("name") or "") if exe_chosen else "",
        "exe_asset_size": int(exe_chosen.get("size") or 0) if exe_chosen else 0,
        "exe_download_url": str(exe_chosen.get("browser_download_url") or "") if exe_chosen else "",
        "apk_asset_name": str(apk_chosen.get("name") or "") if apk_chosen else "",
        "apk_asset_size": int(apk_chosen.get("size") or 0) if apk_chosen else 0,
        "apk_download_url": str(apk_chosen.get("browser_download_url") or "") if apk_chosen else "",
        "required_android_code": required_android_code,
        "android_version_code": cur_android_code,
        "published_at": str(rel.get("published_at") or ""),
    }


def _pack_release_asset(rel: dict[str, Any], asset: dict[str, Any]) -> dict[str, Any]:
    tag = str(rel.get("tag_name") or rel.get("name") or "").strip()
    return {
        "tag": tag,
        "version": tag.lstrip("vV"),
        "asset_name": str(asset.get("name") or ""),
        "asset_size": int(asset.get("size") or 0),
        "download_url": str(asset.get("browser_download_url") or ""),
        "release_url": str(rel.get("html_url") or ""),
        "published_at": str(rel.get("published_at") or ""),
    }


def get_latest_release_installers(
    repo: str,
    *,
    exe_asset_name: str = EXE_ASSET_NAME,
    apk_asset_name: str = APK_ASSET_NAME,
    bundle_asset_name: str = BUNDLE_ASSET_NAME,
    timeout: float = 8.0,
    fetcher: Callable[[str, float], Any] | None = None,
) -> dict[str, Any]:
    """Scan recent GitHub Releases newest-to-oldest to find latest EXE, APK, and bundle links."""
    try:
        norm_repo = normalize_github_repo(repo)
    except ValueError as exc:
        return {
            "ok": False,
            "configured": bool(str(repo or "").strip()),
            "error": str(exc),
            "exe": None,
            "apk": None,
            "bundle": None,
        }

    if not norm_repo:
        return {
            "ok": True,
            "configured": False,
            "repo": "",
            "releases_url": "",
            "exe": None,
            "apk": None,
            "bundle": None,
        }

    api_url = f"https://api.github.com/repos/{norm_repo}/releases?per_page=15"
    fn = fetcher or _default_json_any_fetcher
    try:
        releases = fn(api_url, timeout)
    except urllib.error.HTTPError as exc:
        msg = "릴리스가 아직 없습니다." if exc.code == 404 else f"GitHub API 오류 (HTTP {exc.code})"
        return {
            "ok": False,
            "configured": True,
            "repo": norm_repo,
            "releases_url": f"https://github.com/{norm_repo}/releases",
            "error": msg,
            "exe": None,
            "apk": None,
            "bundle": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "configured": True,
            "repo": norm_repo,
            "releases_url": f"https://github.com/{norm_repo}/releases",
            "error": f"설치 파일 목록 조회 실패: {exc}",
            "exe": None,
            "apk": None,
            "bundle": None,
        }

    if not isinstance(releases, list):
        return {
            "ok": False,
            "configured": True,
            "repo": norm_repo,
            "releases_url": f"https://github.com/{norm_repo}/releases",
            "error": "GitHub 릴리스 목록 형식이 올바르지 않습니다.",
            "exe": None,
            "apk": None,
            "bundle": None,
        }

    found_exe: dict[str, Any] | None = None
    found_apk: dict[str, Any] | None = None
    found_bundle: dict[str, Any] | None = None

    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            continue
        assets = rel.get("assets") if isinstance(rel.get("assets"), list) else []
        if found_bundle is None:
            for a in assets:
                if isinstance(a, dict) and str(a.get("name") or "") == bundle_asset_name:
                    found_bundle = _pack_release_asset(rel, a)
                    break
        if found_exe is None:
            exact = next((a for a in assets if isinstance(a, dict) and str(a.get("name") or "") == exe_asset_name), None)
            if exact is None:
                exact = next((a for a in assets if isinstance(a, dict) and str(a.get("name") or "").lower().endswith(".exe")), None)
            if exact is not None:
                found_exe = _pack_release_asset(rel, exact)
        if found_apk is None:
            exact = next((a for a in assets if isinstance(a, dict) and str(a.get("name") or "") == apk_asset_name), None)
            if exact is None:
                exact = next((a for a in assets if isinstance(a, dict) and str(a.get("name") or "").lower().endswith(".apk")), None)
            if exact is not None:
                found_apk = _pack_release_asset(rel, exact)
        if found_exe is not None and found_apk is not None and found_bundle is not None:
            break

    return {
        "ok": True,
        "configured": True,
        "repo": norm_repo,
        "releases_url": f"https://github.com/{norm_repo}/releases",
        "exe": found_exe,
        "apk": found_apk,
        "bundle": found_bundle,
    }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_app_bundle_zip(source_app_dir: Path, out_zip: Path, *, version: str) -> dict[str, Any]:
    """Package lightweight app/ Python + web assets into app_bundle.zip with SHA-256 manifest."""
    src_app = Path(source_app_dir).resolve()
    for req in ("__init__.py", "main.py", "web/index.html"):
        if not (src_app / req).is_file():
            raise FileNotFoundError(f"필수 앱 파일이 없습니다: {src_app / req}")

    clean_version = str(version or "").strip().lstrip("vV") or APP_VERSION
    dest_zip = Path(out_zip).resolve()
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dest_zip.with_name(f"{dest_zip.name}.tmp_{os.getpid()}")

    manifest_files: dict[str, str] = {}
    file_count = 0
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for root, dirs, files in os.walk(src_app):
                dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
                root_path = Path(root)
                for fname in sorted(files):
                    lower = fname.lower()
                    if lower.endswith((".pyc", ".pyo")) or fname == ".DS_Store":
                        continue
                    if lower == "client_secret.json":
                        raise ValueError("client_secret.json은 번들 패키지에 포함할 수 없습니다.")
                    fpath = root_path / fname
                    rel_posix = fpath.relative_to(src_app).as_posix()
                    arcname = f"app/{rel_posix}"
                    data = fpath.read_bytes()
                    manifest_files[arcname] = _sha256_bytes(data)
                    zf.writestr(arcname, data)
                    file_count += 1

            manifest = {
                "version": clean_version,
                "created_at": now_iso(),
                "files": manifest_files,
            }
            zf.writestr("bundle_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_zip, dest_zip)
        return {
            "ok": True,
            "zip_path": str(dest_zip),
            "version": clean_version,
            "file_count": file_count,
            "size": dest_zip.stat().st_size,
        }
    finally:
        tmp_zip.unlink(missing_ok=True)


def _safe_bundle_relpath(raw_name: str) -> PurePosixPath | None:
    if not raw_name or raw_name.endswith("/"):
        return None
    normalized = str(raw_name).replace("\\", "/")
    if normalized.startswith("/") or "\x00" in normalized:
        raise ValueError(f"안전하지 않은 번들 경로입니다: {raw_name}")
    p = PurePosixPath(normalized)
    if p.is_absolute() or any(part in ("..", "") for part in p.parts):
        raise ValueError(f"상위 디렉터리 접근이 포함된 번들 경로입니다: {raw_name}")
    if ":" in p.parts[0]:
        raise ValueError(f"드라이브 문자가 포함된 번들 경로입니다: {raw_name}")
    if p.name.lower() == "client_secret.json":
        raise ValueError("번들에 client_secret.json이 포함될 수 없습니다.")
    return p


def _prune_old_bundles(bundles_dir: Path, keep_names: set[str], max_keep: int = 3) -> None:
    candidates = [
        d for d in bundles_dir.iterdir()
        if d.is_dir() and d.name.startswith("v") and d.name not in keep_names
    ]
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    extra_slots = max(0, max_keep - len(keep_names))
    for stale in candidates[extra_slots:]:
        shutil.rmtree(stale, ignore_errors=True)


def download_and_install_bundle(
    download_url: str,
    version: str,
    bundles_dir: Path,
    *,
    timeout: float = 45.0,
    downloader: Callable[[str, Path, float], int] | None = None,
) -> dict[str, Any]:
    """Download, verify (ZipSlip, SHA-256 manifest, py compile), stage and activate app_bundle.zip."""
    clean_url = str(download_url or "").strip()
    if not clean_url.lower().startswith("https://"):
        raise ValueError("안전한 HTTPS 다운로드 URL이 필요합니다.")

    clean_version = str(version or "").strip().lstrip("vV")
    if not clean_version or not re.match(r"^[A-Za-z0-9._-]+$", clean_version):
        raise ValueError(f"유효하지 않은 번들 버전 형식입니다: {version}")

    broot = Path(bundles_dir).resolve()
    broot.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    tmp_zip = broot / f".bundle_{clean_version}_{stamp}.zip.part"
    staging_dir = broot / f".staging_{clean_version}_{stamp}"
    target_dir = broot / f"v{clean_version}"

    fn = downloader or _default_binary_downloader
    try:
        fn(clean_url, tmp_zip, timeout)
        if not tmp_zip.is_file() or tmp_zip.stat().st_size < 128:
            raise RuntimeError("다운로드된 번들 파일 크기가 비정상적으로 작습니다.")
        if not zipfile.is_zipfile(tmp_zip):
            raise RuntimeError("올바른 ZIP 번들 파일이 아닙니다.")

        staging_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            infos = zf.infolist()
            for info in infos:
                rel = _safe_bundle_relpath(info.filename)
                if rel is None:
                    continue
                dest = (staging_dir / Path(*rel.parts)).resolve()
                if not str(dest).startswith(str(staging_dir.resolve())):
                    raise ValueError(f"번들 경로 검증 실패: {info.filename}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(zf.read(info))

        for req in ("app/__init__.py", "app/main.py", "app/web/index.html"):
            if not (staging_dir / req).is_file():
                raise RuntimeError(f"번들에 필수 파일이 누락되었습니다: {req}")

        manifest_path = staging_dir / "bundle_manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            files_map = manifest.get("files") if isinstance(manifest, dict) else None
            if isinstance(files_map, dict):
                for arcname, expected_hash in files_map.items():
                    rel = _safe_bundle_relpath(arcname)
                    if rel is None:
                        continue
                    f_path = staging_dir / Path(*rel.parts)
                    if not f_path.is_file():
                        raise RuntimeError(f"매니페스트 파일이 누락되었습니다: {arcname}")
                    actual_hash = _sha256_bytes(f_path.read_bytes())
                    if str(expected_hash).lower() != actual_hash.lower():
                        raise RuntimeError(f"번들 무결성(SHA-256) 불일치: {arcname}")

        for py_file in sorted((staging_dir / "app").rglob("*.py")):
            compile(py_file.read_text(encoding="utf-8"), str(py_file), "exec")

        if target_dir.exists():
            shutil.rmtree(target_dir)
        os.replace(staging_dir, target_dir)

        active_path = broot / "active.json"
        prev_dir = ""
        if active_path.is_file():
            try:
                old_active = json.loads(active_path.read_text(encoding="utf-8"))
                old_dir_name = str(old_active.get("dir") or "")
                old_prev_name = str(old_active.get("previous_dir") or "")
                if old_dir_name and old_dir_name != target_dir.name and (broot / old_dir_name).is_dir():
                    prev_dir = old_dir_name
                elif old_prev_name and old_prev_name != target_dir.name and (broot / old_prev_name).is_dir():
                    prev_dir = old_prev_name
            except Exception:
                prev_dir = ""

        atomic_write_json(
            active_path,
            {
                "version": clean_version,
                "dir": target_dir.name,
                "previous_dir": prev_dir,
                "installed_at": now_iso(),
            },
        )
        keep_names = {target_dir.name}
        if prev_dir:
            keep_names.add(prev_dir)
        _prune_old_bundles(broot, keep_names=keep_names, max_keep=3)

        return {
            "ok": True,
            "update_type": "bundle",
            "version": clean_version,
            "bundle_dir": str(target_dir),
            "needs_restart": True,
        }
    finally:
        tmp_zip.unlink(missing_ok=True)
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)


def download_and_stage_update(
    download_url: str,
    target_exe: Path,
    *,
    timeout: float = 90.0,
    downloader: Callable[[str, Path, float], int] | None = None,
) -> dict[str, Any]:
    """Download an updated EXE into <target>.new and verify PE header before swap."""
    clean_url = str(download_url or "").strip()
    if not clean_url.lower().startswith("https://"):
        raise ValueError("안전한 HTTPS 다운로드 URL이 필요합니다.")
    exe_path = Path(target_exe).resolve()
    staged = exe_path.with_name(f"{exe_path.name}.new")
    staged_tmp = exe_path.with_name(f"{exe_path.name}.new.part")
    fn = downloader or _default_binary_downloader
    try:
        fn(clean_url, staged_tmp, timeout)
        if not staged_tmp.is_file() or staged_tmp.stat().st_size < 1024:
            raise RuntimeError("다운로드된 실행 파일 크기가 비정상적으로 작습니다.")
        with staged_tmp.open("rb") as f:
            magic = f.read(2)
        if magic != b"MZ":
            raise RuntimeError("올바른 Windows 실행 파일(EXE)이 아닙니다.")
        staged_tmp.replace(staged)
        return {
            "ok": True,
            "staged_path": str(staged),
            "size": staged.stat().st_size,
            "needs_restart": True,
        }
    finally:
        staged_tmp.unlink(missing_ok=True)


def download_and_stage_apk(
    download_url: str,
    target_apk: Path,
    *,
    timeout: float = 180.0,
    min_size: int = 1024 * 1024,
    downloader: Callable[[str, Path, float], int] | None = None,
) -> dict[str, Any]:
    """Download an Android APK into target_apk via .part file and validate ZIP/AndroidManifest.xml."""
    clean_url = str(download_url or "").strip()
    if not clean_url.lower().startswith("https://"):
        raise ValueError("안전한 HTTPS 다운로드 URL이 필요합니다.")
    dest = Path(target_apk).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest.with_name(f"{dest.name}.part")
    fn = downloader or _default_binary_downloader
    try:
        fn(clean_url, part_path, timeout)
        if not part_path.is_file() or part_path.stat().st_size < int(min_size):
            raise RuntimeError("다운로드된 APK 파일 크기가 비정상적으로 작습니다.")
        if not zipfile.is_zipfile(part_path):
            raise RuntimeError("올바른 APK(ZIP) 파일이 아닙니다.")
        with zipfile.ZipFile(part_path, "r") as zf:
            if "AndroidManifest.xml" not in zf.namelist():
                raise RuntimeError("APK 내부에 AndroidManifest.xml이 없습니다.")
        os.replace(part_path, dest)
        return {
            "ok": True,
            "update_type": "apk",
            "apk_path": str(dest),
            "size": dest.stat().st_size,
            "needs_install": True,
        }
    finally:
        part_path.unlink(missing_ok=True)


def _ps_single_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _ps_format_process_arg(arg: str) -> str:
    s = str(arg)
    if any(ch.isspace() or ch == '"' for ch in s):
        s = '"' + s.replace('"', '\\"') + '"'
    return _ps_single_quote(s)


def clean_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of env with PyInstaller onefile bootloader variables removed."""
    source = os.environ if base_env is None else base_env
    remove_exact = {"PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY"}
    cleaned: dict[str, str] = {}
    for key, val in source.items():
        upper = key.upper()
        if upper.startswith("_PYI_") or upper.startswith("_MEIPASS") or upper in remove_exact:
            continue
        cleaned[key] = val

    meipass = str(getattr(sys, "_MEIPASS", "") or "").strip()
    if meipass:
        norm_mei = os.path.normcase(os.path.normpath(meipass))
        for path_key in list(cleaned.keys()):
            if path_key.upper() != "PATH":
                continue
            parts = [
                part for part in cleaned[path_key].split(os.pathsep)
                if part and os.path.normcase(os.path.normpath(part)) != norm_mei
            ]
            cleaned[path_key] = os.pathsep.join(parts)
    cleaned["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return cleaned


def _spawn_detached_ps1(script_path: Path) -> None:
    kwargs: dict[str, Any] = {"close_fds": True, "env": clean_subprocess_env()}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script_path),
        ],
        **kwargs,
    )


def launch_windows_relaunch(target_exe: Path, pid: int, extra_args: list[str] | None = None) -> Path:
    """Spawn a detached PowerShell helper that waits for PID exit via kernel WaitForExit and relaunches target_exe."""
    target = Path(target_exe).resolve()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    script_path = Path(tempfile.gettempdir()) / f"bookworkshop_relaunch_{pid}_{stamp}.ps1"
    args = [str(a) for a in (extra_args or []) if str(a)]
    lines = [
        f"$target = {_ps_single_quote(str(target))}",
        "$workDir = Split-Path -Parent $target",
        "try {",
        f"  $p = Get-Process -Id {int(pid)} -ErrorAction Stop",
        "  $null = $p.WaitForExit(15000)",
        "} catch {}",
        "Start-Sleep -Milliseconds 600",
        "Get-ChildItem Env: | Where-Object { $_.Name -like '_PYI_*' -or $_.Name -like '_MEIPASS*' } | Remove-Item -ErrorAction SilentlyContinue",
        "$env:PYINSTALLER_RESET_ENVIRONMENT = '1'",
    ]
    if args:
        arg_expr = ", ".join(_ps_format_process_arg(a) for a in args)
        lines.append(f"$argList = @({arg_expr})")
        lines.append("Start-Process -FilePath $target -ArgumentList $argList -WorkingDirectory $workDir")
    else:
        lines.append("Start-Process -FilePath $target -WorkingDirectory $workDir")
    lines.append("Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue")
    script_path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8-sig")
    _spawn_detached_ps1(script_path)
    return script_path


def launch_windows_self_replace(staged_exe: Path, target_exe: Path, pid: int) -> Path:
    """Spawn a detached PowerShell helper that swaps target_exe after PID exit and relaunches."""
    staged = Path(staged_exe).resolve()
    target = Path(target_exe).resolve()
    releases_dir = target.parent / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_exe = releases_dir / f"BookWorkshop_prev_{stamp}.exe"

    script_path = Path(tempfile.gettempdir()) / f"bookworkshop_update_{pid}_{stamp}.ps1"
    ps_body = "\r\n".join(
        [
            f"$target = {_ps_single_quote(str(target))}",
            f"$staged = {_ps_single_quote(str(staged))}",
            f"$backup = {_ps_single_quote(str(backup_exe))}",
            "$workDir = Split-Path -Parent $target",
            "try {",
            f"  $p = Get-Process -Id {int(pid)} -ErrorAction Stop",
            "  $null = $p.WaitForExit(15000)",
            "} catch {}",
            "Start-Sleep -Milliseconds 600",
            "if (Test-Path -LiteralPath $target) {",
            "  try { Copy-Item -LiteralPath $target -Destination $backup -Force -ErrorAction Stop } catch {}",
            "}",
            "for ($i = 0; $i -lt 15; $i++) {",
            "  try {",
            "    Move-Item -LiteralPath $staged -Destination $target -Force -ErrorAction Stop",
            "    break",
            "  } catch {",
            "    Start-Sleep -Milliseconds 500",
            "  }",
            "}",
            "Get-ChildItem Env: | Where-Object { $_.Name -like '_PYI_*' -or $_.Name -like '_MEIPASS*' } | Remove-Item -ErrorAction SilentlyContinue",
            "$env:PYINSTALLER_RESET_ENVIRONMENT = '1'",
            "Start-Process -FilePath $target -WorkingDirectory $workDir",
            "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue",
        ]
    )
    script_path.write_text(ps_body + "\r\n", encoding="utf-8-sig")
    _spawn_detached_ps1(script_path)
    return script_path
