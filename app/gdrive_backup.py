"""WAL-safe dual Google Drive backup (db/ rotation + daily/ archive), drill, and restore using GDriveClient."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from app.book_manager import BookManager, atomic_write_json, atomic_write_text, now_iso
from app.editor_store import EditorStore
from app.gdrive_client import GDriveAuthExpiredError
from app.timestamp_proof import create_daily_proof

DB_ROTATION_KEEP = 3
PENDING_BACKUP_FILENAME = ".bookworkshop_pending_backup.json"
_INVALID_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def pending_backup_path(book_dir: Path) -> Path:
    return Path(book_dir).resolve() / PENDING_BACKUP_FILENAME


def mark_pending_backup(book_dir: Path, reason: str = "close", error: str = "") -> Path:
    path = pending_backup_path(book_dir)
    atomic_write_json(
        path,
        {
            "reason": str(reason or "close"),
            "error": str(error or ""),
            "updated_at": now_iso(),
        },
    )
    return path


def read_pending_backup(book_dir: Path) -> dict[str, Any] | None:
    path = pending_backup_path(book_dir)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {"reason": "close"}
    except Exception:
        return {"reason": "close"}


def clear_pending_backup(book_dir: Path) -> None:
    try:
        pending_backup_path(book_dir).unlink(missing_ok=True)
    except OSError:
        pass


def _safe_remote_name(name: str) -> str:
    cleaned = _INVALID_NAME_RE.sub("_", str(name or "")).strip().strip(".")
    return re.sub(r"\s+", " ", cleaned)[:100] or "BookWorkshop"


def normalize_drive_path(raw: str, default: str = "BookWorkshop_Backup") -> list[str]:
    """Convert 'BookWorkshop_Backup' or legacy 'gdrive:BookWorkshop_Backup' into clean Drive path segments."""
    text = str(raw or "").strip()
    if ":" in text and not text.lower().startswith("http"):
        _, text = text.split(":", 1)
    parts = [seg.strip() for seg in re.split(r"[/\\]+", text) if seg.strip()]
    return parts or [default]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _restore_remote_parts_into_dir(
    remote_parts: list[str],
    dest: Path,
    *,
    client: Any,
) -> dict[str, Any]:
    """Download latest db snapshot + daily archive from Drive path parts into dest and verify integrity."""
    db_items = [
        it for it in client.list_path([*remote_parts, "db"])
        if not it.get("is_dir") and str(it.get("name", "")).endswith(".db")
    ]
    daily_dirs = [
        it for it in client.list_path([*remote_parts, "daily"])
        if it.get("is_dir")
    ]
    if not db_items or not daily_dirs:
        return {"ok": False, "error": "복원할 Google Drive 백업이 없습니다.", "auth_expired": False}

    db_items.sort(key=lambda it: str(it.get("name", "")), reverse=True)
    daily_dirs.sort(key=lambda it: str(it.get("name", "")), reverse=True)
    latest_db = str(db_items[0]["name"])
    latest_daily = str(daily_dirs[0]["name"])

    dest.mkdir(parents=True, exist_ok=True)
    if not client.download_file_from_path([*remote_parts, "db"], latest_db, dest / "journal.db"):
        return {"ok": False, "error": f"DB 파일({latest_db})을 내려받지 못했습니다.", "auth_expired": False}

    dl_count = client.download_dir([*remote_parts, "daily", latest_daily], dest)
    if dl_count <= 0:
        return {"ok": False, "error": "원고 스냅샷을 내려받지 못했습니다.", "auth_expired": False}

    for sub in ("manuscripts", ".trash", "proofs", "exports"):
        (dest / sub).mkdir(parents=True, exist_ok=True)
    staged_proof = dest / "proof"
    if staged_proof.is_dir():
        target_proof_dir = dest / "proofs" / latest_daily
        target_proof_dir.mkdir(parents=True, exist_ok=True)
        for pf in staged_proof.iterdir():
            if pf.is_file():
                shutil.copy2(pf, target_proof_dir / pf.name)
        shutil.rmtree(staged_proof, ignore_errors=True)

    restored_store = EditorStore(dest)
    try:
        integrity = restored_store.verify_journal_integrity()
    finally:
        restored_store.close()

    return {
        "ok": bool(integrity["ok"]),
        "target_dir": str(dest),
        "latest_db": latest_db,
        "latest_daily": latest_daily,
        "remote_mod_time": str(db_items[0].get("mod_time") or ""),
        "integrity": integrity,
    }


def list_remote_books(
    remote_base: str = "BookWorkshop_Backup",
    *,
    client: Any = None,
) -> dict[str, Any]:
    """List backed-up books stored under remote_base without requiring a local open book."""
    if client is None:
        return {"ok": False, "available": False, "error": "Google Drive 클라이언트가 초기화되지 않았습니다.", "books": [], "auth_expired": False}
    st = client.status_info()
    if not st.get("oauth_configured"):
        return {"ok": False, "available": False, "error": "Google OAuth 클라이언트 설정이 필요합니다.", "books": [], "auth_expired": False}
    if not st.get("signed_in"):
        return {"ok": False, "available": False, "error": "먼저 Google 계정으로 로그인하세요.", "books": [], "auth_expired": False}

    base_parts = normalize_drive_path(remote_base)
    try:
        entries = client.list_path(base_parts)
        books: list[dict[str, Any]] = []
        for entry in entries:
            if not entry.get("is_dir"):
                continue
            slug = str(entry.get("name") or "").strip()
            if not slug:
                continue
            dbs = [
                it for it in client.list_path([*base_parts, slug, "db"])
                if not it.get("is_dir") and str(it.get("name", "")).endswith(".db")
            ]
            dbs.sort(key=lambda it: str(it.get("name", "")), reverse=True)
            if not dbs:
                continue
            latest_db = str(dbs[0]["name"])
            mod_time = str(dbs[0].get("mod_time") or entry.get("mod_time") or "")
            books.append({"slug": slug, "latest_db": latest_db, "mod_time": mod_time})
        books.sort(key=lambda b: b["mod_time"] or b["latest_db"], reverse=True)
        return {
            "ok": True,
            "available": True,
            "remote_base": "/".join(base_parts),
            "books": books,
            "auth_expired": False,
        }
    except GDriveAuthExpiredError as exc:
        return {"ok": False, "available": False, "error": str(exc), "books": [], "auth_expired": True}
    except Exception as exc:
        return {"ok": False, "available": False, "error": str(exc), "books": [], "auth_expired": False}


def restore_remote_book_by_slug(
    remote_base: str,
    book_slug: str,
    target_dir: Path,
    *,
    client: Any = None,
) -> dict[str, Any]:
    """Restore a named remote book slug into a fresh target_dir without requiring an open book."""
    slug = str(book_slug or "").strip().strip("/\\")
    if not slug or ".." in slug:
        raise ValueError("올바른 원격 책 이름이 아닙니다.")
    dest = Path(target_dir).resolve()
    if (dest / "book.json").exists():
        raise FileExistsError("대상 폴더에 이미 book.json이 존재합니다. 빈 새 폴더를 선택하세요.")
    if client is None or not client.status_info().get("available"):
        return {"ok": False, "error": "Google 계정으로 먼저 로그인하세요.", "auth_expired": False}

    base_parts = normalize_drive_path(remote_base)
    try:
        return _restore_remote_parts_into_dir([*base_parts, slug], dest, client=client)
    except GDriveAuthExpiredError as exc:
        return {"ok": False, "error": str(exc), "auth_expired": True}


class GDriveBackupManager:
    """Manages direct Google Drive dual backup (db/ 3-copy rotation + daily/ snapshots) and recovery."""

    def __init__(
        self,
        book_dir: Path,
        book_manager: BookManager,
        editor_store: EditorStore,
        export_manager: Any = None,
        *,
        remote_base: str = "BookWorkshop_Backup",
        library_remote: str = "서재",
        client: Any = None,
        tsa_requester: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.book_dir = Path(book_dir).resolve()
        self.book_manager = book_manager
        self.editor_store = editor_store
        self.export_manager = export_manager
        self.remote_base = "/".join(normalize_drive_path(remote_base, "BookWorkshop_Backup"))
        self.library_remote = "/".join(normalize_drive_path(library_remote, "서재"))
        self.client = client
        self._tsa_requester = tsa_requester
        self._op_lock = threading.Lock()
        self._history_path = self.book_dir / "proofs" / "backup_history.json"
        self._last_auth_expired = False

    def book_remote_parts(self) -> list[str]:
        book = self.book_manager.get_book()
        title = _safe_remote_name(book.get("title") or self.book_dir.name)
        return [*normalize_drive_path(self.remote_base, "BookWorkshop_Backup"), title]

    def book_remote_root(self) -> str:
        return "/".join(self.book_remote_parts())

    def _load_history(self) -> list[dict[str, Any]]:
        if not self._history_path.is_file():
            return []
        try:
            data = json.loads(self._history_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def _append_history(self, entry: dict[str, Any]) -> None:
        hist = self._load_history()
        hist.insert(0, entry)
        atomic_write_json(self._history_path, hist[:50])

    def check_status(self) -> dict[str, Any]:
        cinfo = self.client.status_info() if self.client is not None else {
            "oauth_configured": False,
            "signed_in": False,
            "available": False,
            "email": "",
            "public_pc_mode": False,
        }
        history = self._load_history()
        return {
            "oauth_configured": bool(cinfo.get("oauth_configured")),
            "signed_in": bool(cinfo.get("signed_in")),
            "available": bool(cinfo.get("available")) and not self._last_auth_expired,
            "email": str(cinfo.get("email") or ""),
            "public_pc_mode": bool(cinfo.get("public_pc_mode")),
            "remote_base": self.remote_base,
            "library_remote": self.library_remote,
            "remote_target": self.book_remote_root(),
            "auth_expired": self._last_auth_expired,
            "is_backing_up": self._op_lock.locked(),
            "last_backup": history[0] if history else None,
            "history": history[:15],
        }

    def _create_verified_db_snapshot(self, dest_dir: Path, stamp: str) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        snap_path = dest_dir / f"journal_{stamp}.db"
        with closing(sqlite3.connect(str(self.editor_store.db_path), timeout=15.0)) as src_conn:
            with closing(sqlite3.connect(str(snap_path), timeout=15.0)) as dst_conn:
                src_conn.backup(dst_conn)
                pragma_res = str(dst_conn.execute("PRAGMA integrity_check").fetchone()[0])
                if pragma_res.lower() != "ok":
                    raise RuntimeError(f"SQLite 백업 스냅샷 무결성 오류: {pragma_res}")
        integrity = self.editor_store.verify_journal_integrity()
        if not integrity["ok"]:
            raise RuntimeError(f"저널 해시 체인 검증 실패로 백업을 중단했습니다: {'; '.join(integrity['errors'][:3])}")
        return snap_path

    def run_backup(
        self,
        *,
        reason: str = "manual",
        tsa_enabled: bool = True,
        tsa_urls: list[str] | tuple[str, ...] | None = None,
        sync_library: bool = False,
        proof_date: str | None = None,
        progress_cb: Callable[[str, str], None] | None = None,
        should_abort: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if not self._op_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "error": "이미 백업이 진행 중입니다."}

        def _emit(stage: str, detail: str) -> None:
            if progress_cb is None:
                return
            try:
                progress_cb(stage, detail)
            except Exception:
                pass

        def _aborted() -> bool:
            try:
                return bool(should_abort and should_abort())
            except Exception:
                return False

        def _aborted_result() -> dict[str, Any]:
            return {"ok": False, "aborted": True, "error": "사용자가 백업을 건너뛰었습니다."}

        try:
            _emit("flush", "원고와 작업 기록을 디스크에 저장하는 중…")
            self.editor_store.flush_all()
            if self.client is None or not self.client.status_info().get("available"):
                return {"ok": False, "error": "Google 계정으로 먼저 로그인하세요.", "auth_expired": self._last_auth_expired}
            if _aborted():
                return _aborted_result()

            date_str = proof_date or datetime.now().strftime("%Y-%m-%d")
            stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
            remote_parts = self.book_remote_parts()

            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                _emit("snapshot", "저널 DB 무결성 검사 및 스냅샷 생성 중…")
                db_snap = self._create_verified_db_snapshot(tmp_dir / "db_stage", stamp)
                if _aborted():
                    return _aborted_result()

                _emit(
                    "proof",
                    "일별 증명서 및 시간 도장(TSA) 생성 중…" if tsa_enabled else "일별 증명서 생성 중…",
                )
                proof_rec = create_daily_proof(
                    self.book_dir,
                    self.book_manager,
                    self.editor_store,
                    tsa_enabled=tsa_enabled,
                    tsa_urls=tsa_urls,
                    requester=self._tsa_requester,
                    proof_date=date_str,
                )
                if _aborted():
                    return _aborted_result()

                daily_stage = tmp_dir / "daily_stage"
                daily_stage.mkdir(parents=True, exist_ok=True)
                for fname in ("book.json", "notes_cuts.json", "line_indents.json", "editor_prefs.json"):
                    src_f = self.book_dir / fname
                    if src_f.is_file():
                        shutil.copy2(src_f, daily_stage / fname)

                ms_src = self.book_dir / "manuscripts"
                ms_dst = daily_stage / "manuscripts"
                ms_dst.mkdir(parents=True, exist_ok=True)
                if ms_src.is_dir():
                    for md_file in ms_src.glob("*.md"):
                        shutil.copy2(md_file, ms_dst / md_file.name)

                proof_src = self.book_dir / "proofs" / date_str
                proof_dst = daily_stage / "proof"
                proof_dst.mkdir(parents=True, exist_ok=True)
                if proof_src.is_dir():
                    for pf in proof_src.iterdir():
                        if pf.is_file():
                            shutil.copy2(pf, proof_dst / pf.name)

                # Track 2: daily snapshot upload (non-destructive)
                _emit("upload_daily", "Google Drive에 일별 원고 백업 업로드 중…")
                self.client.upload_dir([*remote_parts, "daily", date_str], daily_stage)
                if _aborted():
                    return _aborted_result()

                # Track 1: verified journal DB snapshot + keep latest 3
                _emit("upload_db", "Google Drive에 저널 DB 업로드 및 정리 중…")
                db_parts = [*remote_parts, "db"]
                db_receipt = self.client.upload_file_to_path(db_parts, db_snap.name, db_snap)

                db_items = [
                    it for it in self.client.list_path(db_parts)
                    if not it.get("is_dir") and str(it.get("name", "")).startswith("journal_") and str(it.get("name", "")).endswith(".db")
                ]
                db_items.sort(key=lambda it: str(it.get("name", "")), reverse=True)
                rotated_deleted: list[str] = []
                for old_item in db_items[DB_ROTATION_KEEP:]:
                    del_id = str(old_item.get("id") or "")
                    del_name = str(old_item.get("name") or "")
                    try:
                        if del_id:
                            self.client.delete_file(del_id)
                        else:
                            self.client.delete_file_at_path(db_parts, del_name)
                        rotated_deleted.append(del_name)
                    except Exception:
                        pass

                # Optional reading library sync
                library_synced = False
                if sync_library and self.export_manager is not None:
                    if _aborted():
                        return _aborted_result()
                    _emit("upload_library", "서재 읽기용 원고 동기화 중…")
                    lib_stage = tmp_dir / "library_stage"
                    lib_stage.mkdir(parents=True, exist_ok=True)
                    book_title = _safe_remote_name(self.book_manager.get_book().get("title") or self.book_dir.name)
                    combined_md = self.export_manager.build_combined_reading_markdown()
                    lib_md = lib_stage / f"{book_title}.md"
                    atomic_write_text(lib_md, combined_md)
                    lib_parts = [*normalize_drive_path(self.library_remote, "서재"), book_title]
                    self.client.upload_file_to_path(lib_parts, lib_md.name, lib_md)
                    library_synced = True

                proof_receipts = self.client.list_path([*remote_parts, "daily", date_str, "proof"])

            self._last_auth_expired = False
            entry = {
                "timestamp": now_iso(),
                "reason": reason,
                "date": date_str,
                "remote_root": "/".join(remote_parts),
                "db_filename": db_snap.name,
                "db_rotated_deleted": rotated_deleted,
                "tsa_status": proof_rec.get("tsa_status"),
                "manifest_sha256": proof_rec.get("manifest_sha256"),
                "total_journal_rows": proof_rec.get("total_journal_rows"),
                "library_synced": library_synced,
                "server_receipt": {
                    "db_mod_time": db_receipt.get("mod_time") if db_receipt else "",
                    "db_size": db_receipt.get("size") if db_receipt else 0,
                    "proof_files": [
                        {"name": it.get("name"), "mod_time": it.get("mod_time"), "size": it.get("size")}
                        for it in proof_receipts
                    ],
                },
            }
            self._append_history(entry)
            clear_pending_backup(self.book_dir)
            _emit("done", "Google Drive 백업이 완료되었습니다.")
            return {"ok": True, "backup": entry}
        except GDriveAuthExpiredError as exc:
            self._last_auth_expired = True
            return {"ok": False, "error": str(exc), "auth_expired": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "auth_expired": self._last_auth_expired}
        finally:
            self._op_lock.release()

    def run_recovery_drill(self) -> dict[str, Any]:
        """Download latest remote db + daily snapshot into an isolated temp sandbox and verify integrity."""
        if self.client is None or not self.client.status_info().get("available"):
            return {"ok": False, "error": "Google 계정으로 먼저 로그인하세요.", "auth_expired": self._last_auth_expired}

        try:
            with tempfile.TemporaryDirectory() as tmp:
                sandbox = Path(tmp) / "drill_book"
                res = _restore_remote_parts_into_dir(self.book_remote_parts(), sandbox, client=self.client)
                if not res.get("ok"):
                    return res

                verified_scenes = 0
                mismatched_scenes: list[str] = []
                manifest_path = sandbox / "proofs" / str(res["latest_daily"]) / "proof_manifest.json"
                if manifest_path.is_file():
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    for sc in manifest.get("scenes", []):
                        sid = str(sc.get("scene_id") or "")
                        md_path = sandbox / "manuscripts" / f"{sid}.md"
                        if not md_path.is_file() or _sha256_file(md_path) != str(sc.get("sha256") or ""):
                            mismatched_scenes.append(sid)
                        else:
                            verified_scenes += 1

                self._last_auth_expired = False
                integrity = res["integrity"]
                ok = bool(integrity["ok"]) and not mismatched_scenes
                return {
                    "ok": ok,
                    "latest_db": res["latest_db"],
                    "latest_daily": res["latest_daily"],
                    "integrity": integrity,
                    "verified_scenes": verified_scenes,
                    "mismatched_scenes": mismatched_scenes,
                    "errors": integrity.get("errors", []),
                }
        except GDriveAuthExpiredError as exc:
            self._last_auth_expired = True
            return {"ok": False, "error": str(exc), "auth_expired": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "auth_expired": self._last_auth_expired}

    def restore_from_remote(self, target_dir: Path) -> dict[str, Any]:
        """Restore the latest remote backup into a fresh target_dir without overwriting any existing book."""
        dest = Path(target_dir).resolve()
        if (dest / "book.json").exists():
            raise FileExistsError("대상 폴더에 이미 book.json이 존재합니다. 빈 새 폴더를 선택하세요.")
        if self.client is None or not self.client.status_info().get("available"):
            return {"ok": False, "error": "Google 계정으로 먼저 로그인하세요.", "auth_expired": self._last_auth_expired}

        try:
            res = _restore_remote_parts_into_dir(self.book_remote_parts(), dest, client=self.client)
            if res.get("ok"):
                self._last_auth_expired = False
            return res
        except GDriveAuthExpiredError as exc:
            self._last_auth_expired = True
            return {"ok": False, "error": str(exc), "auth_expired": True}

    def check_remote_newer(self) -> dict[str, Any]:
        """Check whether Google Drive holds a newer verified backup snapshot than the local book."""
        if self.client is None or not self.client.status_info().get("available"):
            return {"ok": True, "available": False, "has_newer": False, "remote_latest_db": ""}

        try:
            remote_parts = self.book_remote_parts()
            db_items = [
                it for it in self.client.list_path([*remote_parts, "db"])
                if not it.get("is_dir") and str(it.get("name", "")).startswith("journal_") and str(it.get("name", "")).endswith(".db")
            ]
            if not db_items:
                return {"ok": True, "available": True, "has_newer": False, "remote_latest_db": ""}

            db_items.sort(key=lambda it: str(it.get("name", "")), reverse=True)
            remote_latest = str(db_items[0]["name"])
            remote_mod = str(db_items[0].get("mod_time") or "")
            history = self._load_history()
            local_last_db = str(history[0].get("db_filename") or "") if history else ""

            has_newer = (not local_last_db) or (remote_latest > local_last_db)
            if local_last_db == remote_latest:
                has_newer = False

            return {
                "ok": True,
                "available": True,
                "has_newer": has_newer,
                "remote_latest_db": remote_latest,
                "remote_mod_time": remote_mod,
                "local_last_db": local_last_db,
            }
        except GDriveAuthExpiredError:
            self._last_auth_expired = True
            return {"ok": True, "available": False, "has_newer": False, "auth_expired": True}
        except Exception:
            return {"ok": True, "available": False, "has_newer": False}

    def sync_pull_into_current(self) -> dict[str, Any]:
        """Safely pull remote latest into active book_dir after staging verification & safety backup."""
        if not self._op_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "error": "이미 백업 또는 동기화가 진행 중입니다."}
        try:
            self.editor_store.flush_all()
            if self.client is None or not self.client.status_info().get("available"):
                return {"ok": False, "error": "Google 계정으로 먼저 로그인하세요.", "auth_expired": self._last_auth_expired}

            remote_parts = self.book_remote_parts()
            with tempfile.TemporaryDirectory() as tmp:
                staged = Path(tmp) / "staged_sync"
                res = _restore_remote_parts_into_dir(remote_parts, staged, client=self.client)
                if not res.get("ok"):
                    return res

                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                safety_dir = self.book_dir / f".pre_sync_backup_{stamp}"
                safety_dir.mkdir(parents=True, exist_ok=True)
                for fname in ("book.json", "journal.db", "notes_cuts.json", "line_indents.json", "editor_prefs.json"):
                    src_f = self.book_dir / fname
                    if src_f.is_file():
                        shutil.copy2(src_f, safety_dir / fname)
                if (self.book_dir / "manuscripts").is_dir():
                    shutil.copytree(self.book_dir / "manuscripts", safety_dir / "manuscripts", dirs_exist_ok=True)

                self.editor_store.close()
                for suffix in ("-wal", "-shm"):
                    Path(f"{self.editor_store.db_path}{suffix}").unlink(missing_ok=True)

                for fname in ("book.json", "journal.db", "notes_cuts.json", "line_indents.json", "editor_prefs.json"):
                    src_f = staged / fname
                    if src_f.is_file():
                        shutil.copy2(src_f, self.book_dir / fname)

                ms_stage = staged / "manuscripts"
                if ms_stage.is_dir():
                    ms_dest = self.book_dir / "manuscripts"
                    ms_dest.mkdir(parents=True, exist_ok=True)
                    for md_file in ms_stage.glob("*.md"):
                        shutil.copy2(md_file, ms_dest / md_file.name)

                proofs_stage = staged / "proofs"
                if proofs_stage.is_dir():
                    shutil.copytree(proofs_stage, self.book_dir / "proofs", dirs_exist_ok=True)

            self._last_auth_expired = False
            self._append_history({
                "timestamp": now_iso(),
                "reason": "sync_pull",
                "date": res.get("latest_daily") or datetime.now().strftime("%Y-%m-%d"),
                "remote_root": "/".join(remote_parts),
                "db_filename": res.get("latest_db") or "",
                "tsa_status": "synced",
                "total_journal_rows": res.get("integrity", {}).get("total_journal_rows", 0),
                "server_receipt": {"db_mod_time": res.get("remote_mod_time") or ""},
            })
            return {
                "ok": True,
                "latest_db": res.get("latest_db"),
                "latest_daily": res.get("latest_daily"),
                "safety_backup_dir": str(safety_dir),
                "integrity": res.get("integrity"),
            }
        except GDriveAuthExpiredError as exc:
            self._last_auth_expired = True
            return {"ok": False, "error": str(exc), "auth_expired": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "auth_expired": self._last_auth_expired}
        finally:
            self._op_lock.release()


class BackupScheduler:
    """Lightweight daemon scheduler handling idle-debounce and periodic backups."""

    def __init__(
        self,
        get_manager: Callable[[], GDriveBackupManager | None],
        get_editor_store: Callable[[], EditorStore | None],
        get_settings: Callable[[], dict[str, Any]],
    ) -> None:
        self._get_manager = get_manager
        self._get_editor_store = get_editor_store
        self._get_settings = get_settings
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._last_journal_id = 0
        self._last_run_ts = 0.0
        self._pending_due: float | None = None
        self._pending_reason: str = "idle"

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(target=self._loop, name="bookworkshop-backup-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def notify_change(self, delay_seconds: float | None = None) -> None:
        """Schedule or reset idle-debounce backup after content or tree changes."""
        if delay_seconds is None:
            try:
                cfg = self._get_settings()
                delay = max(2.0, float(cfg.get("backup_debounce_sec") or 15))
            except Exception:
                delay = 15.0
        else:
            delay = max(0.05, float(delay_seconds))
        due = time.monotonic() + delay
        with self._state_lock:
            self._pending_due = due
            if self._pending_reason != "retry":
                self._pending_reason = "idle"
        self._wake_event.set()

    def request_immediate_retry(self, delay_seconds: float = 3.0) -> None:
        """Schedule an automatic retry when an earlier background close backup was pending."""
        due = time.monotonic() + max(0.05, float(delay_seconds))
        with self._state_lock:
            self._pending_due = due if self._pending_due is None else min(self._pending_due, due)
            self._pending_reason = "retry"
        self._wake_event.set()

    def _current_max_journal_id(self) -> int:
        store = self._get_editor_store()
        if store is None or not store.db_path.is_file():
            return 0
        try:
            with closing(sqlite3.connect(str(store.db_path), timeout=5.0)) as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM journal WHERE event_type != 'open'"
                ).fetchone()
                return int(row[0]) if row else 0
        except Exception:
            return 0

    def mark_backed_up(self) -> None:
        self._last_journal_id = self._current_max_journal_id()
        self._last_run_ts = datetime.now().timestamp()
        with self._state_lock:
            self._pending_due = None
            self._pending_reason = "idle"

    def has_pending_changes(self) -> bool:
        return self._current_max_journal_id() > self._last_journal_id

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                settings = self._get_settings()
                interval_min = int(settings.get("auto_backup_interval_min") or 0)
                now_mono = time.monotonic()
                with self._state_lock:
                    pending_due = self._pending_due

                wait_sec = 30.0
                if pending_due is not None:
                    wait_sec = max(0.0, min(wait_sec, pending_due - now_mono))
                elif interval_min > 0:
                    elapsed = max(0.0, datetime.now().timestamp() - self._last_run_ts)
                    remain = max(1.0, interval_min * 60.0 - elapsed)
                    wait_sec = min(wait_sec, remain)

                self._wake_event.wait(wait_sec)
                self._wake_event.clear()
                if self._stop_event.is_set():
                    break

                now_mono = time.monotonic()
                reason: str | None = None
                with self._state_lock:
                    if self._pending_due is not None and now_mono >= self._pending_due:
                        reason = self._pending_reason
                        self._pending_due = None
                        self._pending_reason = "idle"

                if reason is None and interval_min > 0:
                    now_ts = datetime.now().timestamp()
                    if now_ts - self._last_run_ts >= interval_min * 60.0:
                        reason = "scheduled"

                if reason is None:
                    continue

                mgr = self._get_manager()
                if mgr is None:
                    continue
                has_marker = read_pending_backup(mgr.book_dir) is not None
                if not self.has_pending_changes() and not has_marker:
                    continue
                if not mgr.check_status().get("available"):
                    continue

                res = mgr.run_backup(
                    reason=reason,
                    tsa_enabled=bool(settings.get("tsa_enabled", True)),
                    tsa_urls=settings.get("tsa_urls"),
                    sync_library=bool(settings.get("sync_library_enabled", False)),
                )
                if res.get("ok"):
                    self.mark_backed_up()
            except Exception:
                continue
