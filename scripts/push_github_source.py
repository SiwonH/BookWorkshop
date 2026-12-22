"""Upload clean repository source to GitHub via Git Data API (no local git.exe required)."""

from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ALLOWED_ROOT_FILES: frozenset[str] = frozenset({
    ".gitignore",
    "README.md",
    "BLUEPRINT.md",
    "requirements.txt",
    "BookWorkshop.spec",
    "launcher.py",
})

ALLOWED_DIRS: tuple[str, ...] = (
    ".github/workflows",
    "app",
    "android",
    "scripts",
    "tests",
)

FORBIDDEN_DIR_PREFIXES: tuple[str, ...] = (
    "books/",
    "test_books/",
    "reference/",
    "dist/",
    "build/",
    "releases/",
    "android/app/src/main/python/",
    "android/app/src/main/assets/",
    "android/.gradle/",
    "android/build/",
    "android/app/build/",
)

FORBIDDEN_DIR_NAMES: frozenset[str] = frozenset({
    "__pycache__",
    ".git",
    ".gradle",
    ".pytest_cache",
})

FORBIDDEN_FILE_PATTERNS: tuple[str, ...] = (
    "*.pyc",
    "*.pyo",
    "*.exe",
    "*.exe.new*",
    "*.zip",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.apk",
    "*.keystore",
    "*.jks",
    "*.log",
    "client_secret*",
    "gdrive_oauth_client.json",
    "gdrive_token.json",
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
)

FORBIDDEN_EXACT_PATHS: frozenset[str] = frozenset({
    "android/local.properties",
})


def _is_forbidden(rel_posix: str) -> str | None:
    lower = rel_posix.lower()
    if lower in FORBIDDEN_EXACT_PATHS:
        return f"exact forbidden path: {rel_posix}"
    for prefix in FORBIDDEN_DIR_PREFIXES:
        if lower.startswith(prefix):
            return f"forbidden prefix {prefix}: {rel_posix}"
    parts = rel_posix.split("/")
    for part in parts[:-1]:
        if part in FORBIDDEN_DIR_NAMES:
            return f"forbidden directory name {part}: {rel_posix}"
    fname = parts[-1].lower()
    for pat in FORBIDDEN_FILE_PATTERNS:
        if fnmatch.fnmatch(fname, pat.lower()):
            return f"forbidden file pattern {pat}: {rel_posix}"
    return None


def collect_clean_files(root_dir: Path) -> list[tuple[str, Path]]:
    """Collect allowlisted source files and assert zero secrets/manuscripts/artifacts."""
    root = Path(root_dir).resolve()
    collected: dict[str, Path] = {}

    for name in sorted(ALLOWED_ROOT_FILES):
        p = root / name
        if p.is_file():
            collected[name] = p

    for rel_dir in ALLOWED_DIRS:
        base = root / Path(rel_dir)
        if not base.is_dir():
            continue
        for walk_root, dirs, files in os.walk(base):
            walk_path = Path(walk_root)
            rel_walk = walk_path.relative_to(root).as_posix() + "/"
            dirs[:] = sorted(
                d for d in dirs
                if d not in FORBIDDEN_DIR_NAMES
                and not any((rel_walk + d + "/").lower().startswith(pref) for pref in FORBIDDEN_DIR_PREFIXES)
            )
            for fname in sorted(files):
                fpath = walk_path / fname
                rel_posix = fpath.relative_to(root).as_posix()
                if _is_forbidden(rel_posix) is not None:
                    continue
                collected[rel_posix] = fpath

    items = sorted(collected.items(), key=lambda kv: kv[0])
    # Hard safety assertion before any upload can happen
    for rel_posix, _ in items:
        reason = _is_forbidden(rel_posix)
        if reason is not None:
            raise RuntimeError(f"Safety check blocked forbidden file ({reason})")
        if "client_secret" in rel_posix.lower():
            raise RuntimeError(f"Safety check blocked secret file: {rel_posix}")
        if rel_posix.lower().startswith("books/"):
            raise RuntimeError(f"Safety check blocked manuscript directory: {rel_posix}")
    return items


def _gh_token() -> str:
    proc = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True)
    token = proc.stdout.strip()
    if not token:
        raise RuntimeError("GitHub CLI token is empty. Run 'gh auth login'.")
    return token


def _api_request(
    url: str,
    token: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "BookWorkshop-SourceUploader",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API {method} {url} failed (HTTP {exc.code}): {body[:500]}") from exc


def push_source(repo: str, branch: str, message: str, root_dir: Path) -> dict[str, Any]:
    files = collect_clean_files(root_dir)
    if not files:
        raise RuntimeError("No files collected to upload.")
    token = _gh_token()
    api_base = f"https://api.github.com/repos/{repo}"

    ref = _api_request(f"{api_base}/git/ref/heads/{branch}", token)
    parent_sha = str(ref["object"]["sha"])
    parent_commit = _api_request(f"{api_base}/git/commits/{parent_sha}", token)
    _ = parent_commit  # verified parent exists

    tree_entries: list[dict[str, str]] = []
    total_bytes = 0
    for rel_posix, fpath in files:
        raw_bytes = fpath.read_bytes()
        total_bytes += len(raw_bytes)
        blob = _api_request(
            f"{api_base}/git/blobs",
            token,
            method="POST",
            payload={
                "content": base64.b64encode(raw_bytes).decode("ascii"),
                "encoding": "base64",
            },
        )
        tree_entries.append({
            "path": rel_posix,
            "mode": "100644",
            "type": "blob",
            "sha": str(blob["sha"]),
        })

    new_tree = _api_request(
        f"{api_base}/git/trees",
        token,
        method="POST",
        payload={"tree": tree_entries},
    )
    new_commit = _api_request(
        f"{api_base}/git/commits",
        token,
        method="POST",
        payload={
            "message": message,
            "tree": str(new_tree["sha"]),
            "parents": [parent_sha],
        },
    )
    new_sha = str(new_commit["sha"])
    _api_request(
        f"{api_base}/git/refs/heads/{branch}",
        token,
        method="PATCH",
        payload={"sha": new_sha, "force": False},
    )
    return {
        "ok": True,
        "repo": repo,
        "branch": branch,
        "parent_sha": parent_sha,
        "commit_sha": new_sha,
        "file_count": len(files),
        "total_bytes": total_bytes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Push clean BookWorkshop source to GitHub.")
    parser.add_argument("--repo", default="SiwonH/BookWorkshop")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--message", default="Add BookWorkshop source and Android Chaquopy prototype")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    root_dir = Path(__file__).resolve().parent.parent
    files = collect_clean_files(root_dir)
    if args.dry_run:
        total_bytes = sum(p.stat().st_size for _, p in files)
        print(f"[DRY RUN] {len(files)} files ({total_bytes / 1024:.1f} KB) ready for {args.repo}:{args.branch}")
        for rel_posix, fpath in files:
            print(f"  {rel_posix} ({fpath.stat().st_size} B)")
        return 0

    result = push_source(args.repo, args.branch, args.message, root_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
