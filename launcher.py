"""PyInstaller launcher for BookWorkshop supporting lightweight app_bundle.zip updates."""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_VER_NUM_RE = re.compile(r"\d+")
_APP_VER_ASSIGN_RE = re.compile(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']')


def _default_bundles_dir() -> Path:
    override = os.environ.get("BOOKWORKSHOP_DATA_DIR", "").strip()
    if override:
        base = Path(override).expanduser().resolve()
    else:
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else Path.home()
    return (base / "BookWorkshop" / "bundles").resolve()


def read_app_version(app_root: Path) -> str:
    """Read APP_VERSION string from <app_root>/app/__init__.py without importing app."""
    init_file = Path(app_root) / "app" / "__init__.py"
    if not init_file.is_file():
        return "0.0.0"
    try:
        text = init_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "0.0.0"
    match = _APP_VER_ASSIGN_RE.search(text)
    return match.group(1).strip() if match else "0.0.0"


def _parse_ver(version: str) -> tuple[int, ...]:
    nums = [int(m) for m in _VER_NUM_RE.findall(str(version or ""))]
    return tuple(nums) if nums else (0,)


def _ver_gte(candidate: str, baseline: str) -> bool:
    a = list(_parse_ver(candidate))
    b = list(_parse_ver(baseline))
    width = max(len(a), len(b))
    a.extend([0] * (width - len(a)))
    b.extend([0] * (width - len(b)))
    return tuple(a) >= tuple(b)


def _is_valid_app_dir(candidate_root: Path) -> bool:
    app_dir = Path(candidate_root) / "app"
    return (
        (app_dir / "__init__.py").is_file()
        and (app_dir / "main.py").is_file()
        and (app_dir / "web" / "index.html").is_file()
    )


def resolve_app_candidates(bundled_root: Path, bundles_dir: Path | None) -> list[tuple[str, Path]]:
    """Return ordered [('active'|'previous'|'bundled', root_path), ...] skipping stale/invalid dirs."""
    b_root = Path(bundled_root).resolve()
    bundled_ver = read_app_version(b_root)
    candidates: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    if bundles_dir is not None:
        bdir = Path(bundles_dir).resolve()
        active_file = bdir / "active.json"
        if active_file.is_file():
            try:
                active = json.loads(active_file.read_text(encoding="utf-8"))
                if isinstance(active, dict):
                    for kind, key in (("active", "dir"), ("previous", "previous_dir")):
                        sub = str(active.get(key) or "").strip()
                        if not sub:
                            continue
                        cand = (bdir / sub).resolve()
                        try:
                            cand.relative_to(bdir)
                        except ValueError:
                            continue
                        if cand in seen or not _is_valid_app_dir(cand):
                            continue
                        if _ver_gte(read_app_version(cand), bundled_ver):
                            candidates.append((kind, cand))
                            seen.add(cand)
            except Exception:
                pass

    if b_root not in seen:
        candidates.append(("bundled", b_root))
    return candidates


def _purge_app_modules() -> None:
    for mod_name in list(sys.modules):
        if mod_name == "app" or mod_name.startswith("app."):
            sys.modules.pop(mod_name, None)
    importlib.invalidate_caches()


def _disable_broken_active_bundle(
    bundles_dir: Path,
    failed_kind: str,
    failed_path: Path,
    *,
    bundled_ver: str = "0.0.0",
) -> None:
    active_file = bundles_dir / "active.json"
    if not active_file.is_file():
        return
    try:
        data: dict[str, Any] = json.loads(active_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        if failed_kind == "active" and str(data.get("dir") or "") == failed_path.name:
            prev_name = str(data.get("previous_dir") or "").strip()
            prev_path = bundles_dir / prev_name
            if (
                prev_name
                and prev_name != failed_path.name
                and _is_valid_app_dir(prev_path)
                and _ver_gte(read_app_version(prev_path), bundled_ver)
            ):
                data["dir"] = prev_name
                data["version"] = read_app_version(prev_path)
                data["previous_dir"] = ""
            else:
                data["dir"] = ""
                data["version"] = ""
            active_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        elif failed_kind == "previous" and str(data.get("previous_dir") or "") == failed_path.name:
            data["previous_dir"] = ""
            active_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def load_and_run(
    argv: list[str],
    *,
    bundled_root: Path | None = None,
    bundles_dir: Path | None = None,
) -> int:
    """Load the best available app bundle (with fallback) and invoke app.main.cli_main(argv)."""
    frozen = bool(getattr(sys, "frozen", False))
    if bundled_root is None:
        if frozen:
            resolved_bundled = (Path(sys._MEIPASS) / "bundled_app").resolve()
        else:
            resolved_bundled = Path(__file__).resolve().parent
    else:
        resolved_bundled = Path(bundled_root).resolve()

    if bundles_dir is not None:
        resolved_bundles: Path | None = Path(bundles_dir).resolve()
    elif (frozen and "--self-test" not in argv) or os.environ.get("BOOKWORKSHOP_USE_BUNDLES") == "1":
        resolved_bundles = _default_bundles_dir()
    else:
        resolved_bundles = None

    if frozen or os.environ.get("BOOKWORKSHOP_USE_BUNDLES") == "1" or bundles_dir is not None:
        os.environ["BOOKWORKSHOP_LAUNCHER_MODE"] = "1"

    bundled_ver = read_app_version(resolved_bundled)
    candidates = resolve_app_candidates(resolved_bundled, resolved_bundles)
    candidate_strs = {str(p) for _, p in candidates}
    last_exc: Exception | None = None

    for kind, root_path in candidates:
        sys.path[:] = [p for p in sys.path if p not in candidate_strs]
        sys.path.insert(0, str(root_path))
        _purge_app_modules()
        try:
            main_mod = importlib.import_module("app.main")
        except Exception as exc:
            last_exc = exc
            if kind != "bundled" and resolved_bundles is not None:
                _disable_broken_active_bundle(resolved_bundles, kind, root_path, bundled_ver=bundled_ver)
            continue

        return int(main_mod.cli_main(argv))

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("BookWorkshop 앱 모듈을 찾을 수 없습니다.")


if __name__ == "__main__":
    raise SystemExit(load_and_run(sys.argv[1:]))
