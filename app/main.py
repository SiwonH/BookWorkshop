"""PyWebView desktop entry point and WorkshopAPI js_api bridge."""

from __future__ import annotations

import functools
import gzip
import hashlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# Ensure package root is importable when invoked as a script or frozen EXE
_THIS_DIR = Path(__file__).resolve().parent
_APP_ROOT = Path(getattr(sys, "_MEIPASS", _THIS_DIR.parent))
if str(_APP_ROOT) not in sys.path:
    sys.path.insert(0, str(_APP_ROOT))
if str(_THIS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR.parent))

try:
    import webview  # type: ignore[import-not-found]
except ImportError:
    webview = None

from app import APP_VERSION
from app.book_manager import (
    AppStateStore,
    BookManager,
    SingleInstanceLock,
    allocate_book_dir,
    atomic_write_json,
    default_books_dir,
    default_global_dir,
    export_book_zip as export_book_zip_file,
    import_book_zip as import_book_zip_file,
    now_iso,
    sanitize_folder_name,
)
from app.editor_store import EditorStore
from app.export_store import ExportManager
from app.gdrive_backup import (
    BackupScheduler,
    GDriveBackupManager,
    list_remote_books as list_remote_books_op,
    mark_pending_backup,
    normalize_drive_path,
    read_pending_backup,
    restore_remote_book_by_slug as restore_remote_book_op,
)
from app.gdrive_client import GDriveAuthStore, GDriveClient, parse_client_secret_json
from app.korean_tools import count_text_metrics, find_matches, replace_text_korean
from app.qr_svg import render_qr_svg
from app.remote_client import RemoteCacheStore, RemoteServerClient
from app.replay_store import ReplayStore
from app.timestamp_proof import create_daily_proof, list_daily_proofs
from app.updater import (
    check_github_update,
    clean_subprocess_env,
    default_bundles_dir,
    download_and_install_bundle,
    download_and_stage_apk,
    download_and_stage_update,
    get_latest_release_installers,
    launch_windows_relaunch,
    launch_windows_self_replace,
    normalize_github_repo,
)


def _web_root() -> Path:
    bundle_web = _THIS_DIR / "web"
    if bundle_web.is_dir():
        return bundle_web
    if getattr(sys, "frozen", False):
        meipass = Path(getattr(sys, "_MEIPASS", _THIS_DIR.parent))
        for candidate in (
            meipass / "bundled_app" / "app" / "web",
            meipass / "app" / "web",
            meipass / "web",
        ):
            if candidate.is_dir():
                return candidate
    return bundle_web


def _show_error_dialog(title: str, message: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, str(message), str(title), 0x10)
    except Exception:
        print(f"[{title}] {message}", file=sys.stderr)


class WorkshopAPI:
    """Thread-safe backend bridge exposed to PyWebView via window.pywebview.api."""

    def __init__(
        self,
        global_dir: Path | None = None,
        *,
        books_dir: Path | None = None,
        app_mode: str = "normal",
        snapshot_delay: float = 0.6,
        browser_opener: Any = None,
        android_version_code: int = 0,
        android_restart_cb: Any = None,
        android_install_apk_cb: Any = None,
        force_local: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self.app_state = AppStateStore(global_dir)
        self.books_dir = (books_dir or default_books_dir()).resolve()
        self.app_mode = str(app_mode or "normal")
        self.android_version_code = int(android_version_code or 0)
        self._android_restart_cb = android_restart_cb
        self._android_install_apk_cb = android_install_apk_cb
        self.gdrive_auth = GDriveAuthStore(self.app_state.global_dir, ephemeral=(self.app_mode == "guest"))
        self.gdrive_client = GDriveClient(
            self.gdrive_auth,
            browser_opener=browser_opener,
            return_deep_link=("bookworkshop://oauth-return" if self.app_mode == "android" else ""),
        )
        if self.app_mode == "test" and not self.app_state.state_path.is_file():
            self.app_state.update(
                backup_remote="BookWorkshop_Backup_Test",
                library_remote="서재_테스트",
                auto_check_updates=False,
            )
        self.snapshot_delay = float(snapshot_delay)
        self.book_manager = BookManager()
        self.editor_store: EditorStore | None = None
        self.replay_store: ReplayStore | None = None
        self.export_manager: ExportManager | None = None
        self.backup_manager: GDriveBackupManager | None = None
        self.backup_scheduler: BackupScheduler | None = None
        self._window: Any = None
        self._closing_in_progress: bool = False
        self._allow_close: bool = False
        self._skip_close_backup: bool = False
        self._shutdown_done: bool = False
        self._edit_lock_guard = threading.RLock()
        self._edit_lock_stale_sec: float = 45.0
        self._edit_lock: dict[str, Any] = {
            "holder_id": "",
            "holder_label": "",
            "epoch": 0,
            "acquired_at": "",
            "heartbeat_at": 0.0,
            "heartbeat_iso": "",
            "handover_requester_id": "",
            "handover_requester_label": "",
            "handover_requested_at": 0.0,
        }
        self._remote_client: RemoteServerClient | None = None
        self._remote_cache = RemoteCacheStore(self.app_state.global_dir)
        self._last_remote_lock_client_id: str = ""
        self._remote_server_version: str = ""
        if self.app_mode in ("normal", "android") and not force_local:
            state = self.app_state.load()
            remote_url = str(state.get("server_url") or "").strip().rstrip("/")
            if state.get("client_mode") == "server" and remote_url.startswith(("http://", "https://")):
                try:
                    self._remote_client = RemoteServerClient(remote_url, self.app_state.global_dir)
                except ValueError:
                    self._remote_client = None
                    self._try_load_last_book()
            else:
                self._try_load_last_book()
        elif self.app_mode != "guest":
            self._try_load_last_book()

    def is_remote_active(self) -> bool:
        return self._remote_client is not None

    def _close_local_book(self) -> None:
        if self.backup_scheduler is not None:
            try:
                self.backup_scheduler.stop()
            except Exception:
                pass
        if self.editor_store is not None:
            try:
                self.editor_store.flush_all()
            except Exception:
                pass
            try:
                self.editor_store.close()
            except Exception:
                pass
        self.book_manager = BookManager()
        self.editor_store = None
        self.replay_store = None
        self.export_manager = None
        self.backup_manager = None
        self.backup_scheduler = None

    def _local_state_payload(self, state: dict[str, Any]) -> dict[str, Any]:
        return {
            "theme": state.get("theme", "light"),
            "palette": state.get("palette", "pink"),
            "recent_books": state.get("recent_books", []),
            "tsa_enabled": bool(state.get("tsa_enabled", True)),
            "auto_backup_on_close": bool(state.get("auto_backup_on_close", True)),
            "auto_backup_interval_min": int(state.get("auto_backup_interval_min", 15)),
            "github_repo": str(state.get("github_repo") or ""),
            "auto_check_updates": bool(state.get("auto_check_updates", True)),
            "client_mode": str(state.get("client_mode") or "local"),
            "server_url": str(state.get("server_url") or ""),
            "suppress_server_available_banner": bool(state.get("suppress_server_available_banner", False)),
        }

    def _overlay_remote_bootstrap(self, remote: dict[str, Any]) -> dict[str, Any]:
        state = self.app_state.load()
        srv_ver = str(remote.get("app_version") or self._remote_server_version or "")
        self._remote_server_version = srv_ver
        srv_url = self._remote_client.server_url if self._remote_client is not None else str(state.get("server_url") or "")
        remote["server_version"] = srv_ver
        remote["app_version"] = APP_VERSION
        remote["app_mode"] = self.app_mode
        remote["android_version_code"] = self.android_version_code
        remote["remote_mode"] = True
        remote["server_url"] = srv_url
        merged_state = dict(remote.get("app_state") or {})
        merged_state["theme"] = state.get("theme", merged_state.get("theme", "light"))
        merged_state["palette"] = state.get("palette", merged_state.get("palette", "pink"))
        merged_state["github_repo"] = str(state.get("github_repo") or merged_state.get("github_repo") or "")
        merged_state["auto_check_updates"] = bool(state.get("auto_check_updates", True))
        merged_state["client_mode"] = "server"
        merged_state["server_url"] = srv_url
        merged_state["suppress_server_available_banner"] = bool(state.get("suppress_server_available_banner", False))
        remote["app_state"] = merged_state
        book_title = str((remote.get("book") or {}).get("title") or "")
        self._update_window_title(book_title)
        return remote

    def _forward_remote(self, method_name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        rc = self._remote_client
        if rc is None:
            return self._err("원격 서버가 연결되어 있지 않습니다.")
        send_args = list(args)
        if kwargs:
            # Resolve keyword arguments against WorkshopAPI method signature when called from Python tests.
            orig = getattr(type(self), method_name, None)
            if orig is not None:
                bound = inspect.signature(orig).bind(self, *args, **kwargs)
                bound.apply_defaults()
                send_args = list(bound.arguments.values())[1:]
        timeout = 60.0 if method_name in {
            "run_gdrive_backup",
            "pull_remote_into_current",
            "restore_remote_book",
            "export_book",
            "export_book_proof_bundle",
            "run_recovery_drill",
            "restore_backup_to_folder",
        } else 30.0
        res = rc.call(method_name, send_args, timeout=timeout)
        if isinstance(res, dict) and res.get("ok"):
            if method_name in ("request_edit_lock", "heartbeat_edit_lock") and send_args:
                if res.get("held_by_me") or res.get("still_holder"):
                    self._last_remote_lock_client_id = str(send_args[0])
            elif method_name == "release_edit_lock":
                self._last_remote_lock_client_id = ""
            if method_name in ("create_book", "open_book", "pull_remote_into_current", "restore_remote_book") and "has_book" in res:
                self._overlay_remote_bootstrap(res)
            elif method_name == "update_book_meta" and isinstance(res.get("book"), dict):
                self._update_window_title(str(res["book"].get("title") or ""))
        return res

    def current_window_title(self, book_title: str | None = None) -> str:
        prefix = (
            "[공용 PC 임시 모드] Leonor"
            if self.app_mode == "guest"
            else ("[TEST] Leonor" if self.app_mode == "test" else ("Leonor (서버)" if self.is_remote_active() else "Leonor"))
        )
        if book_title is None:
            resolved = ""
            if self.book_manager.book_dir is not None:
                try:
                    resolved = str(self.book_manager.get_book().get("title") or "")
                except Exception:
                    resolved = ""
        else:
            resolved = str(book_title)
        clean_title = resolved.strip()
        return f"{prefix} — {clean_title}" if clean_title else prefix

    def attach_window(self, window: Any) -> None:
        self._window = window

    def _update_window_title(self, book_title: str = "") -> None:
        if self._window is None or not hasattr(self._window, "set_title"):
            return
        events = getattr(self._window, "events", None)
        shown_ev = getattr(events, "shown", None)
        if shown_ev is not None and hasattr(shown_ev, "is_set") and not shown_ev.is_set():
            return
        title = self.current_window_title(book_title)
        try:
            self._window.set_title(title)
        except Exception:
            pass

    @staticmethod
    def _ok(**payload: Any) -> dict[str, Any]:
        return {"ok": True, **payload}

    @staticmethod
    def _err(exc: Exception | str) -> dict[str, Any]:
        return {"ok": False, "error": str(exc)}

    def _require_book(self) -> tuple[BookManager, EditorStore]:
        if self.book_manager.book_dir is None or self.editor_store is None:
            raise RuntimeError("열려 있는 책 공방이 없습니다. 먼저 새 책을 만들거나 기존 책 폴더를 여세요.")
        return self.book_manager, self.editor_store

    def _activate_book_dir(self, book_dir: Path, *, create: bool = False, title: str = "", author: str = "") -> dict[str, Any]:
        if self.editor_store is not None:
            try:
                self.editor_store.flush_all()
            except Exception:
                pass
        if create:
            book = self.book_manager.create_book(book_dir, title=title, author=author)
        else:
            book = self.book_manager.load_book(book_dir)
        store = EditorStore(self.book_manager.book_dir, snapshot_delay=self.snapshot_delay)
        store.initialize()
        self.editor_store = store
        self.replay_store = ReplayStore(self.book_manager.book_dir, self.book_manager, store)
        self.export_manager = ExportManager(self.book_manager.book_dir, self.book_manager, store)
        state = self.app_state.load()
        self.backup_manager = GDriveBackupManager(
            self.book_manager.book_dir,
            self.book_manager,
            store,
            self.export_manager,
            remote_base=str(state.get("backup_remote") or "BookWorkshop_Backup"),
            library_remote=str(state.get("library_remote") or "서재"),
            client=self.gdrive_client,
        )
        if self.backup_scheduler is None:
            self.backup_scheduler = BackupScheduler(
                lambda: self.backup_manager,
                lambda: self.editor_store,
                lambda: self.app_state.load(),
            )
            self.backup_scheduler.start()
        self.backup_scheduler.mark_backed_up()
        if self.app_mode != "guest" and read_pending_backup(self.book_manager.book_dir) is not None:
            self.backup_scheduler.request_immediate_retry(delay_seconds=3.0)
        book_title = str(book.get("title") or "")
        self.app_state.set_last_book(self.book_manager.book_dir, title=book_title)
        self._update_window_title(book_title)
        return book

    def _notify_backup_change(self) -> None:
        if self.app_mode != "guest" and self.backup_scheduler is not None:
            self.backup_scheduler.notify_change()

    def _try_load_last_book(self) -> None:
        state = self.app_state.load()
        last_path = str(state.get("last_book_path") or "").strip()
        if not last_path:
            return
        candidate = Path(last_path)
        if not (candidate / "book.json").is_file():
            return
        try:
            self._activate_book_dir(candidate, create=False)
        except Exception:
            self.book_manager = BookManager()
            self.editor_store = None
            self.replay_store = None
            self.export_manager = None
            self.backup_manager = None

    def _build_tree_payload(self) -> dict[str, Any]:
        bm, store = self._require_book()
        book = bm.get_book()
        total_with_spaces = 0
        total_without_spaces = 0
        for part in book["parts"]:
            part_chars = 0
            for chapter in part["chapters"]:
                ch_chars = 0
                for scene in chapter["scenes"]:
                    doc = store.ensure_scene(scene["id"])
                    metrics = doc["metrics"]
                    scene["metrics"] = metrics
                    scene["revision"] = doc["revision"]
                    scene["dirty"] = doc["dirty"]
                    ch_chars += metrics["with_spaces"]
                    total_with_spaces += metrics["with_spaces"]
                    total_without_spaces += metrics["without_spaces"]
                chapter["with_spaces"] = ch_chars
                part_chars += ch_chars
            part["with_spaces"] = part_chars
        for scene in book.get("hold_scenes", []):
            try:
                doc = store.ensure_scene(scene["id"])
                scene["metrics"] = doc["metrics"]
                scene["revision"] = doc["revision"]
                scene["dirty"] = doc["dirty"]
            except FileNotFoundError:
                scene["metrics"] = count_text_metrics("")
        book["totals"] = {
            "with_spaces": total_with_spaces,
            "without_spaces": total_without_spaces,
        }
        return book

    # ------------------------------------------------------------------
    # Bootstrap & book switching
    # ------------------------------------------------------------------

    def _build_local_bootstrap_locked(self, state: dict[str, Any]) -> dict[str, Any]:
        has_book = self.book_manager.book_dir is not None and self.editor_store is not None
        payload: dict[str, Any] = {
            "app_version": APP_VERSION,
            "app_mode": self.app_mode,
            "android_version_code": self.android_version_code,
            "remote_mode": False,
            "server_url": str(state.get("server_url") or ""),
            "server_version": "",
            "default_books_dir": str(self.books_dir),
            "has_book": has_book,
            "book_dir": str(self.book_manager.book_dir) if has_book else "",
            "last_scene_id": self.app_state.get_last_scene(self.book_manager.book_dir) if (has_book and self.app_mode != "guest") else "",
            "gdrive_status": self.gdrive_client.status_info(),
            "app_state": self._local_state_payload(state),
            "has_pending_local_backup": bool(
                has_book and (
                    (self.backup_scheduler is not None and self.backup_scheduler.has_pending_changes())
                    or (self.book_manager.book_dir is not None and read_pending_backup(self.book_manager.book_dir) is not None)
                )
            ),
            "auto_pull_gdrive": False,
        }
        if self.app_mode == "server":
            with self._edit_lock_guard:
                payload["edit_lock"] = self._snapshot_edit_lock_locked("")
        if has_book:
            _, store = self._require_book()
            payload["book"] = self._build_tree_payload()
            payload["editor_prefs"] = store.get_editor_prefs(state.get("global_editor_prefs"))
            payload["text_transforms"] = store.get_text_transforms(state.get("global_text_transforms"))
            payload["notes_cuts"] = store.get_notes_cuts()
        last_bg_path = self.app_state.global_dir / "last_bg_backup.json"
        if last_bg_path.is_file():
            try:
                rec = json.loads(last_bg_path.read_text(encoding="utf-8"))
                if isinstance(rec, dict) and not rec.get("ok"):
                    err_msg = str(rec.get("error") or "").strip()
                    payload["bg_backup_notice"] = (
                        f"이전 종료 시 클라우드 백업이 완료되지 않아 자동으로 다시 시도합니다: {err_msg}"
                        if err_msg
                        else "이전 종료 시 클라우드 백업이 완료되지 않아 자동으로 다시 시도합니다."
                    )
            except Exception:
                pass
            try:
                last_bg_path.unlink(missing_ok=True)
            except OSError:
                pass
        return self._ok(**payload)

    def get_startup_hint(self) -> dict[str, Any]:
        with self._lock:
            state = self.app_state.load()
            rc = self._remote_client
            return self._ok(
                remote_mode=rc is not None,
                client_mode=str(state.get("client_mode") or "local"),
                server_url=rc.server_url if rc is not None else str(state.get("server_url") or ""),
                theme=str(state.get("theme") or "light"),
                palette=str(state.get("palette") or "pink"),
            )

    def get_bootstrap(self) -> dict[str, Any]:
        with self._lock:
            state = self.app_state.load()
            rc = self._remote_client
            if rc is None:
                return self._build_local_bootstrap_locked(state)
            base_local = {
                "remote_mode": True,
                "server_url": rc.server_url,
                "server_version": self._remote_server_version,
                "app_version": APP_VERSION,
                "app_mode": self.app_mode,
                "android_version_code": self.android_version_code,
                "app_state": self._local_state_payload(state),
            }

        probe = rc.probe_health(timeout=1.2)
        if not probe.get("ok"):
            return {
                "ok": False,
                "network_error": True,
                "has_offline_cache": bool(self._remote_cache.get("snapshots", "bootstrap")),
                "error": str(probe.get("error") or "서버에 연결할 수 없습니다."),
                **base_local,
            }
        detected_ver = str(probe.get("version") or "")
        base_local["server_version"] = detected_ver

        remote = rc.call("get_bootstrap", [], timeout=8.0)
        if remote.get("auth_required"):
            with self._lock:
                if self._remote_client is rc:
                    self._remote_server_version = detected_ver
            return {
                "ok": False,
                "auth_required": True,
                "error": str(remote.get("error") or "서버 비밀번호가 필요합니다."),
                **base_local,
            }
        if not remote.get("ok"):
            return {
                "ok": False,
                "network_error": bool(remote.get("network_error")),
                "has_offline_cache": bool(self._remote_cache.get("snapshots", "bootstrap")),
                "error": str(remote.get("error") or "서버 초기화 실패"),
                **base_local,
            }
        with self._lock:
            if self._remote_client is not rc:
                if self._remote_client is None:
                    return self._build_local_bootstrap_locked(self.app_state.load())
                return {"ok": False, "cancelled": True, "error": "서버 연결 대상이 변경되었습니다."}
            self._remote_server_version = detected_ver
            return self._overlay_remote_bootstrap(remote)

    def create_book(self, folder_path: str = "", title: str = "", author: str = "") -> dict[str, Any]:
        with self._lock:
            try:
                clean_title = str(title or "").strip()
                clean_path = str(folder_path or "").strip()
                if clean_path:
                    target_dir = Path(clean_path)
                else:
                    target_dir = allocate_book_dir(self.books_dir, clean_title or "새_단행본")
                self._activate_book_dir(target_dir, create=True, title=clean_title or target_dir.name, author=author)
                return self.get_bootstrap()
            except Exception as exc:
                return self._err(exc)

    def open_book(self, folder_path: str) -> dict[str, Any]:
        with self._lock:
            try:
                clean_path = str(folder_path or "").strip()
                if not clean_path:
                    raise ValueError("열 책 공방 폴더 경로를 선택하세요.")
                self._activate_book_dir(Path(clean_path), create=False)
                return self.get_bootstrap()
            except Exception as exc:
                return self._err(exc)

    def pick_book_folder(self) -> dict[str, Any]:
        if webview is None or self._window is None:
            return self._err("현재 환경에서는 데스크톱 폴더 선택 창을 사용할 수 없습니다.")
        try:
            folder_dialog = (
                webview.FileDialog.FOLDER
                if hasattr(webview, "FileDialog")
                else getattr(webview, "FOLDER_DIALOG", None)
            )
            result = self._window.create_file_dialog(folder_dialog)
            selected = result[0] if result else ""
            return self._ok(path=str(selected or ""))
        except Exception as exc:
            return self._err(exc)

    def update_book_meta(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                if not isinstance(payload, dict):
                    raise ValueError("잘못된 메타데이터 형식입니다.")
                book = bm.update_book_meta(
                    title=payload.get("title"),
                    author=payload.get("author"),
                    subtitle=payload.get("subtitle"),
                    front_matter=payload.get("front_matter"),
                    back_matter=payload.get("back_matter"),
                )
                book_title = str(book.get("title") or "")
                self.app_state.set_last_book(bm.book_dir, title=book_title)
                self._update_window_title(book_title)
                return self._ok(book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def set_ui_prefs(self, theme: str | None = None, palette: str | None = None, tsa_enabled: bool | None = None) -> dict[str, Any]:
        with self._lock:
            try:
                updates: dict[str, Any] = {}
                if theme in {"light", "dark"}:
                    updates["theme"] = theme
                if palette:
                    updates["palette"] = str(palette).strip()
                if isinstance(tsa_enabled, bool):
                    updates["tsa_enabled"] = tsa_enabled
                state = self.app_state.update(**updates)
                if self._remote_client is not None:
                    try:
                        self._remote_client.call("set_ui_prefs", [theme, palette, tsa_enabled], timeout=5.0)
                    except Exception:
                        pass
                return self._ok(
                    theme=state["theme"],
                    palette=state["palette"],
                    tsa_enabled=state["tsa_enabled"],
                )
            except Exception as exc:
                return self._err(exc)

    # ------------------------------------------------------------------
    # Tree CRUD
    # ------------------------------------------------------------------

    def get_tree(self) -> dict[str, Any]:
        with self._lock:
            try:
                return self._ok(book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def create_part(self, title: str = "") -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                part = bm.create_part(title)
                return self._ok(part=part, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def rename_part(self, part_id: str, title: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                part = bm.rename_part(part_id, title)
                return self._ok(part=part, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def delete_part(self, part_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                bm.delete_part(part_id)
                return self._ok(book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def create_chapter(self, part_id: str, title: str = "") -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                chapter = bm.create_chapter(part_id, title)
                return self._ok(chapter=chapter, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def rename_chapter(self, chapter_id: str, title: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                chapter = bm.rename_chapter(chapter_id, title)
                return self._ok(chapter=chapter, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def delete_chapter(self, chapter_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                bm.delete_chapter(chapter_id)
                return self._ok(book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def create_scene(self, chapter_id: str, title: str = "") -> dict[str, Any]:
        with self._lock:
            try:
                bm, store = self._require_book()
                scene = bm.create_scene(chapter_id, title=title)
                doc = store.ensure_scene(scene["id"])
                self._notify_backup_change()
                return self._ok(scene=scene, document=doc, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def rename_scene(self, scene_id: str, title: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                scene = bm.rename_scene(scene_id, title)
                self._notify_backup_change()
                return self._ok(scene=scene, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def update_scene_status(self, scene_id: str, status: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                scene = bm.update_scene_status(scene_id, status)
                return self._ok(scene=scene, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def reorder_tree(self, parts_order: list[dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                bm.reorder_tree(parts_order)
                self._notify_backup_change()
                return self._ok(book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def move_scene_to_hold(self, scene_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                moved = bm.move_scene_to_hold(scene_id)
                return self._ok(scene=moved, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def restore_scene_from_hold(self, scene_id: str, target_chapter_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            try:
                bm, _ = self._require_book()
                res = bm.restore_scene_from_hold(scene_id, target_chapter_id=target_chapter_id)
                return self._ok(**res, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    # ------------------------------------------------------------------
    # Editor, snapshots & trash
    # ------------------------------------------------------------------

    def open_scene(self, scene_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, store = self._require_book()
                meta = bm.find_scene(scene_id)
                if meta is None:
                    raise FileNotFoundError(f"목차에서 씬을 찾을 수 없습니다: {scene_id}")
                doc = store.ensure_scene(scene_id)
                indents = store.get_line_indents(scene_id)
                if self.app_mode != "guest":
                    self.app_state.set_last_scene(bm.book_dir, scene_id)
                return self._ok(document=doc, indents=indents, meta=meta)
            except Exception as exc:
                return self._err(exc)

    def open_chapter_scenes(self, chapter_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, store = self._require_book()
                book = bm.get_book()
                for part in book["parts"]:
                    for chapter in part["chapters"]:
                        if chapter["id"] == chapter_id:
                            scenes_out: list[dict[str, Any]] = []
                            for sc in chapter["scenes"]:
                                doc = store.ensure_scene(sc["id"])
                                scenes_out.append({
                                    "scene": sc,
                                    "document": doc,
                                    "indents": store.get_line_indents(sc["id"]),
                                })
                            return self._ok(
                                part_id=part["id"],
                                part_title=part["title"],
                                chapter_id=chapter["id"],
                                chapter_title=chapter["title"],
                                scenes=scenes_out,
                            )
                raise FileNotFoundError(f"장을 찾을 수 없습니다: {chapter_id}")
            except Exception as exc:
                return self._err(exc)

    @staticmethod
    def _normalize_server_url(raw_url: str) -> str:
        clean = str(raw_url or "").strip()
        if not clean:
            raise ValueError("서버 주소를 입력하세요. (예: https://book.example.com)")
        parsed = urllib.parse.urlparse(clean)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("http:// 또는 https://로 시작하는 올바른 서버 주소를 입력하세요.")
        return clean.rstrip("/")

    def _snapshot_edit_lock_locked(self, client_id: str = "") -> dict[str, Any]:
        cid = str(client_id or "").strip()
        lk = self._edit_lock
        now = time.monotonic()
        req_id = str(lk.get("handover_requester_id") or "")
        req_at = float(lk.get("handover_requested_at") or 0.0)
        if req_id and (now - req_at) > 30.0:
            lk["handover_requester_id"] = ""
            lk["handover_requester_label"] = ""
            lk["handover_requested_at"] = 0.0
            req_id = ""
        holder_id = str(lk.get("holder_id") or "")
        hb_at = float(lk.get("heartbeat_at") or 0.0)
        last_seen_sec = round(max(0.0, now - hb_at), 1) if (holder_id and hb_at > 0.0) else 0.0
        holder_stale = bool(holder_id and hb_at > 0.0 and (now - hb_at) >= self._edit_lock_stale_sec)
        req_label = str(lk.get("handover_requester_label") or "")
        return {
            "enabled": self.app_mode == "server",
            "has_holder": bool(holder_id),
            "held_by_me": bool(holder_id and cid and holder_id == cid),
            "locked_by_other": bool(holder_id and holder_id != cid),
            "holder_id": holder_id,
            "holder_label": str(lk.get("holder_label") or ""),
            "epoch": int(lk.get("epoch") or 0),
            "acquired_at": str(lk.get("acquired_at") or ""),
            "holder_heartbeat_iso": str(lk.get("heartbeat_iso") or ""),
            "holder_last_seen_sec": last_seen_sec,
            "holder_stale": holder_stale,
            "handover_requested_by_other": bool(req_id and req_id != cid),
            "handover_requester_id": req_id,
            "handover_requester_label": req_label,
        }

    def get_edit_lock_status(self, client_id: str = "") -> dict[str, Any]:
        with self._edit_lock_guard:
            return self._ok(**self._snapshot_edit_lock_locked(client_id))

    def request_edit_lock(self, client_id: str, client_label: str = "", force: bool = False) -> dict[str, Any]:
        if self.app_mode != "server":
            return self._ok(
                status="granted",
                enabled=False,
                epoch=0,
                held_by_me=True,
                locked_by_other=False,
            )
        cid = str(client_id or "").strip()
        if not cid:
            return self._err("유효한 기기 식별자(client_id)가 필요합니다.")
        label = str(client_label or "다른 기기").strip()[:60] or "다른 기기"
        with self._edit_lock_guard:
            lk = self._edit_lock
            now = time.monotonic()
            prev_holder = str(lk.get("holder_id") or "")
            if not prev_holder or prev_holder == cid or bool(force):
                if prev_holder != cid:
                    lk["epoch"] = int(lk.get("epoch") or 0) + 1
                    lk["acquired_at"] = now_iso()
                lk["holder_id"] = cid
                lk["holder_label"] = label
                lk["heartbeat_at"] = now
                lk["heartbeat_iso"] = now_iso()
                lk["handover_requester_id"] = ""
                lk["handover_requester_label"] = ""
                lk["handover_requested_at"] = 0.0
                return self._ok(
                    status="granted",
                    forced=bool(force and prev_holder and prev_holder != cid),
                    **self._snapshot_edit_lock_locked(cid),
                )
            lk["handover_requester_id"] = cid
            lk["handover_requester_label"] = label
            lk["handover_requested_at"] = now
            return self._ok(
                status="waiting",
                **self._snapshot_edit_lock_locked(cid),
            )

    def heartbeat_edit_lock(self, client_id: str, expected_epoch: int = 0) -> dict[str, Any]:
        if self.app_mode != "server":
            return self._ok(
                enabled=False,
                still_holder=True,
                handover_requested=False,
                revoked=False,
                epoch=0,
            )
        cid = str(client_id or "").strip()
        exp = int(expected_epoch or 0)
        with self._edit_lock_guard:
            lk = self._edit_lock
            snap_before = self._snapshot_edit_lock_locked(cid)
            holder_id = str(lk.get("holder_id") or "")
            epoch = int(lk.get("epoch") or 0)
            if cid and holder_id == cid and (exp in (0, epoch)):
                lk["heartbeat_at"] = time.monotonic()
                lk["heartbeat_iso"] = now_iso()
                snap = self._snapshot_edit_lock_locked(cid)
                return self._ok(
                    still_holder=True,
                    revoked=False,
                    handover_requested=bool(snap["handover_requested_by_other"]),
                    **snap,
                )
            return self._ok(
                still_holder=False,
                revoked=True,
                handover_requested=False,
                **snap_before,
            )

    def release_edit_lock(self, client_id: str) -> dict[str, Any]:
        cid = str(client_id or "").strip()
        with self._lock:
            if self.editor_store is not None:
                try:
                    self.editor_store.flush_all()
                except Exception:
                    pass
        with self._edit_lock_guard:
            lk = self._edit_lock
            now = time.monotonic()
            holder_id = str(lk.get("holder_id") or "")
            req_id = str(lk.get("handover_requester_id") or "")
            req_label = str(lk.get("handover_requester_label") or "") or "다른 기기"
            req_at = float(lk.get("handover_requested_at") or 0.0)
            if cid and holder_id == cid:
                if req_id and req_id != cid and (now - req_at) <= 30.0:
                    lk["epoch"] = int(lk.get("epoch") or 0) + 1
                    lk["holder_id"] = req_id
                    lk["holder_label"] = req_label
                    lk["acquired_at"] = now_iso()
                    lk["heartbeat_at"] = now
                    lk["heartbeat_iso"] = now_iso()
                else:
                    lk["holder_id"] = ""
                    lk["holder_label"] = ""
                    lk["acquired_at"] = ""
                    lk["heartbeat_at"] = 0.0
                    lk["heartbeat_iso"] = ""
                lk["handover_requester_id"] = ""
                lk["handover_requester_label"] = ""
                lk["handover_requested_at"] = 0.0
            elif cid and req_id == cid:
                lk["handover_requester_id"] = ""
                lk["handover_requester_label"] = ""
                lk["handover_requested_at"] = 0.0
            return self._ok(released=True, **self._snapshot_edit_lock_locked(cid))

    def export_offline_cache_bundle(self, known_revisions: dict[str, int] | None = None) -> dict[str, Any]:
        with self._lock:
            try:
                bm, store = self._require_book()
                book = bm.get_book()
                known = known_revisions if isinstance(known_revisions, dict) else {}
                all_scene_ids: list[str] = []
                scenes_out: list[dict[str, Any]] = []
                seen: set[str] = set()
                candidate_ids = [item["scene_id"] for item in bm.all_active_scenes()] + [
                    str(sc.get("id") or "") for sc in book.get("hold_scenes", [])
                ]
                for sid in candidate_ids:
                    if not sid or sid in seen:
                        continue
                    seen.add(sid)
                    try:
                        doc = store.ensure_scene(sid)
                    except FileNotFoundError:
                        continue
                    all_scene_ids.append(sid)
                    prev_rev = known.get(sid)
                    if prev_rev is not None and int(prev_rev) == int(doc["revision"]):
                        continue
                    scenes_out.append({
                        "scene_id": sid,
                        "document": {
                            "scene_id": sid,
                            "content": doc["content"],
                            "revision": doc["revision"],
                            "disk_revision": doc["disk_revision"],
                            "dirty": doc["dirty"],
                            "content_hash": doc["content_hash"],
                        },
                        "indents": store.get_line_indents(sid),
                        "meta": bm.find_scene(sid),
                    })
                return self._ok(
                    total_scenes=len(all_scene_ids),
                    updated_count=len(scenes_out),
                    all_scene_ids=all_scene_ids,
                    scenes=scenes_out,
                )
            except Exception as exc:
                return self._err(exc)

    def test_server_connection(self, server_url: str, timeout: float = 6.0) -> dict[str, Any]:
        try:
            try:
                timeout_sec = max(0.5, min(15.0, float(timeout)))
            except (TypeError, ValueError):
                timeout_sec = 6.0
            norm_url = self._normalize_server_url(server_url)
            req = urllib.request.Request(
                f"{norm_url}/api/health",
                headers={"Accept-Encoding": "gzip", "Accept": "application/json"},
                method="GET",
            )
            t0 = time.monotonic()
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read()
                encoding = str(resp.headers.get("Content-Encoding") or "").lower()
            latency_ms = int(round((time.monotonic() - t0) * 1000))
            if "gzip" in encoding:
                raw = gzip.decompress(raw)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict) or not parsed.get("ok") or parsed.get("mode") != "server":
                return self._err("BookWorkshop 서버 응답(/api/health)이 올바르지 않습니다.")
            return self._ok(
                normalized_url=norm_url,
                version=str(parsed.get("version") or ""),
                auth_required=bool(parsed.get("auth_required")),
                latency_ms=latency_ms,
            )
        except Exception as exc:
            return self._err(f"서버 연결 실패: {exc}")

    def set_server_connection(self, mode: str, server_url: str = "") -> dict[str, Any]:
        old_rc: RemoteServerClient | None = None
        old_lock_cid = ""
        with self._lock:
            try:
                clean_mode = str(mode or "local").strip().lower()
                if clean_mode not in ("local", "server"):
                    raise ValueError("연결 모드는 local 또는 server여야 합니다.")
                if clean_mode == "local":
                    norm_url = str(server_url or "").strip().rstrip("/")
                    if norm_url:
                        self.app_state.update(server_url=norm_url)
                    res = self.switch_to_local_mode(False)
                    res["client_mode"] = "local"
                    res["server_url"] = str(self.app_state.load().get("server_url") or "")
                    return res
                norm_url = self._normalize_server_url(server_url)
                self._close_local_book()
                old_rc = self._remote_client
                old_lock_cid = self._last_remote_lock_client_id
                self._last_remote_lock_client_id = ""
                self._remote_server_version = ""
                self.app_state.update(
                    client_mode="server",
                    server_url=norm_url,
                    suppress_server_available_banner=False,
                )
                self._remote_client = RemoteServerClient(norm_url, self.app_state.global_dir)
                self._update_window_title("")
                result = self._ok(client_mode="server", server_url=norm_url, live_switched=True)
            except Exception as exc:
                return self._err(exc)
        if old_rc is not None:
            if old_lock_cid:
                try:
                    old_rc.release_lock(old_lock_cid, timeout=1.0)
                except Exception:
                    pass
            threading.Thread(target=old_rc.close, daemon=True).start()
        return result

    def switch_to_local_mode(self, pull_gdrive: bool = False) -> dict[str, Any]:
        old_rc: RemoteServerClient | None = None
        old_lock_cid = ""
        with self._lock:
            try:
                old_rc = self._remote_client
                old_lock_cid = self._last_remote_lock_client_id
                self._remote_client = None
                self._last_remote_lock_client_id = ""
                self._remote_server_version = ""
                self.app_state.update(client_mode="local")
                if self.app_mode != "guest":
                    self._try_load_last_book()
                boot = self._build_local_bootstrap_locked(self.app_state.load())
            except Exception as exc:
                return self._err(exc)
        if old_rc is not None:
            if old_lock_cid:
                try:
                    old_rc.release_lock(old_lock_cid, timeout=1.0)
                except Exception:
                    pass
            threading.Thread(target=old_rc.close, daemon=True).start()
        boot["auto_pull_gdrive"] = bool(pull_gdrive)
        boot["live_switched"] = True
        return boot

    def set_server_banner_suppressed(self, suppressed: bool = True) -> dict[str, Any]:
        with self._lock:
            try:
                state = self.app_state.update(suppress_server_available_banner=bool(suppressed))
                return self._ok(
                    suppress_server_available_banner=bool(state.get("suppress_server_available_banner", False))
                )
            except Exception as exc:
                return self._err(exc)

    def server_auth_login(self, password: str) -> dict[str, Any]:
        with self._lock:
            if self._remote_client is None:
                return self._err("원격 서버가 연결되어 있지 않습니다.")
            return self._remote_client.login(password)

    def server_auth_logout(self) -> dict[str, Any]:
        with self._lock:
            if self._remote_client is not None:
                self._remote_client.logout()
            return self._ok()

    def remote_cache_put(self, store: str, key: str, value: Any) -> dict[str, Any]:
        try:
            saved = self._remote_cache.put(store, key, value)
            return self._ok(saved=bool(saved))
        except Exception as exc:
            return self._err(exc)

    def remote_cache_get(self, store: str, key: str) -> dict[str, Any]:
        try:
            return self._ok(value=self._remote_cache.get(store, key))
        except Exception as exc:
            return self._err(exc)

    def remote_cache_delete(self, store: str, key: str) -> dict[str, Any]:
        try:
            return self._ok(deleted=bool(self._remote_cache.delete(store, key)))
        except Exception as exc:
            return self._err(exc)

    def remote_cache_list(self, store: str) -> dict[str, Any]:
        try:
            return self._ok(items=self._remote_cache.list_all(store))
        except Exception as exc:
            return self._err(exc)

    def relaunch_app(self) -> dict[str, Any]:
        with self._lock:
            try:
                if self.app_mode == "android":
                    if self.editor_store is not None:
                        try:
                            self.editor_store.flush_all()
                        except Exception:
                            pass
                    if self._android_restart_cb is not None:
                        self._android_restart_cb()
                        return self._ok(restarting=True)
                    return self._ok(dev_mode=True, message="설정이 저장되었습니다. 앱을 다시 실행하면 적용됩니다.")
                if not getattr(sys, "frozen", False):
                    return self._ok(dev_mode=True, message="설정이 저장되었습니다. 앱을 다시 실행하면 적용됩니다.")
                self._allow_close = True
                self.shutdown(run_close_backup=True)
                launch_windows_relaunch(Path(sys.executable).resolve(), os.getpid())
                if self._window is not None:
                    threading.Timer(0.15, self._window.destroy).start()
                return self._ok(restarting=True)
            except Exception as exc:
                return self._err(exc)

    def apply_operation(
        self,
        scene_id: str,
        base_revision: int,
        start_offset: int,
        delete_count: int,
        insert_text: str,
        client_id: str = "",
        lock_epoch: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                cid = str(client_id or "").strip()
                if self.app_mode == "server" and cid:
                    other_holder_label = ""
                    with self._edit_lock_guard:
                        lk = self._edit_lock
                        holder_id = str(lk.get("holder_id") or "")
                        if holder_id == cid:
                            lk["heartbeat_at"] = time.monotonic()
                            lk["heartbeat_iso"] = now_iso()
                        elif holder_id:
                            other_holder_label = str(lk.get("holder_label") or "다른 기기")
                    if other_holder_label:
                        doc = store.ensure_scene(scene_id)
                        if int(base_revision) == int(doc["revision"]):
                            return {
                                "ok": False,
                                "lock_lost": True,
                                "holder_label": other_holder_label,
                                "error": f"{other_holder_label}에서 집필 중입니다. 편집권을 가져온 뒤 동기화하세요.",
                            }
                res = store.apply_operation(
                    scene_id=scene_id,
                    base_revision=int(base_revision),
                    start_offset=int(start_offset),
                    delete_count=int(delete_count),
                    insert_text=str(insert_text or ""),
                )
                self._notify_backup_change()
                return self._ok(**res)
            except Exception as exc:
                return self._err(exc)

    def flush_scene(self, scene_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                doc = store.flush_scene(scene_id)
                return self._ok(document=doc)
            except Exception as exc:
                return self._err(exc)

    def flush_all(self) -> dict[str, Any]:
        with self._lock:
            try:
                if self.editor_store is None:
                    return self._ok(flushed=0)
                flushed = self.editor_store.flush_all()
                return self._ok(flushed=flushed)
            except Exception as exc:
                return self._err(exc)

    def create_milestone(self, scene_id: str, label: str = "") -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                snap = store.create_snapshot(scene_id, "milestone", label=label)
                self._notify_backup_change()
                return self._ok(snapshot=snap)
            except Exception as exc:
                return self._err(exc)

    def list_snapshots(self, scene_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                return self._ok(snapshots=store.list_snapshots(scene_id))
            except Exception as exc:
                return self._err(exc)

    def restore_content(self, scene_id: str, target_content: str, label: str = "") -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                doc = store.restore_content(scene_id, target_content, trigger_label=label)
                self._notify_backup_change()
                return self._ok(document=doc, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def trash_scene(self, scene_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, store = self._require_book()
                meta = bm.find_scene(scene_id)
                if meta is None:
                    raise FileNotFoundError(f"씬을 찾을 수 없습니다: {scene_id}")
                scene_obj = meta["scene"]
                trash_item = store.trash_scene(
                    scene_id,
                    title=str(scene_obj.get("title") or ""),
                    chapter_id=meta.get("chapter_id"),
                    status=str(scene_obj.get("status") or "draft"),
                )
                bm.remove_scene_from_tree(scene_id)
                self._notify_backup_change()
                return self._ok(trash=trash_item, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def restore_trash(self, trash_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, store = self._require_book()
                restored = store.restore_trash(trash_id)
                trash_info = restored["trash"]
                reinserted = bm.reinsert_scene_into_tree(
                    {
                        "id": trash_info["scene_id"],
                        "title": trash_info["title"],
                        "status": trash_info.get("status", "draft"),
                    },
                    chapter_id=trash_info.get("chapter_id"),
                )
                self._notify_backup_change()
                return self._ok(**restored, tree_placement=reinserted, book=self._build_tree_payload())
            except Exception as exc:
                return self._err(exc)

    def list_trash(self) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                return self._ok(items=store.list_trash())
            except Exception as exc:
                return self._err(exc)

    # ------------------------------------------------------------------
    # Search & smart Korean josa replace
    # ------------------------------------------------------------------

    def search_book(
        self,
        query: str,
        enable_josa: bool = False,
        case_sensitive: bool = False,
        word_match: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            try:
                bm, store = self._require_book()
                results: list[dict[str, Any]] = []
                total_matches = 0
                for item in bm.all_active_scenes():
                    doc = store.ensure_scene(item["scene_id"])
                    matches = find_matches(
                        doc["content"],
                        query,
                        enable_josa=bool(enable_josa),
                        case_sensitive=bool(case_sensitive),
                        word_match=bool(word_match),
                    )
                    if matches:
                        total_matches += len(matches)
                        results.append({
                            "scene_id": item["scene_id"],
                            "part_title": item["part_title"],
                            "chapter_title": item["chapter_title"],
                            "scene_title": item["title"],
                            "matches": matches,
                        })
                return self._ok(total_matches=total_matches, scenes=results)
            except Exception as exc:
                return self._err(exc)

    def replace_in_scene(
        self,
        scene_id: str,
        query: str,
        replacement: str,
        enable_josa: bool = True,
        case_sensitive: bool = False,
        word_match: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                doc = store.ensure_scene(scene_id)
                res = replace_text_korean(
                    doc["content"],
                    query,
                    replacement,
                    enable_josa=bool(enable_josa),
                    case_sensitive=bool(case_sensitive),
                    word_match=bool(word_match),
                )
                if res["count"] > 0:
                    updated_doc = store.replace_scene_content(
                        scene_id,
                        res["text"],
                        label=f"치환: {query} -> {replacement}",
                    )
                    self._notify_backup_change()
                else:
                    updated_doc = doc
                return self._ok(
                    count=res["count"],
                    adjusted_count=res["adjusted_count"],
                    warnings=res["warnings"],
                    document=updated_doc,
                )
            except Exception as exc:
                return self._err(exc)

    def replace_in_book(
        self,
        query: str,
        replacement: str,
        enable_josa: bool = True,
        case_sensitive: bool = False,
        word_match: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            try:
                bm, store = self._require_book()
                total_count = 0
                total_adjusted = 0
                modified_scenes: list[str] = []
                all_warnings: list[dict[str, Any]] = []
                for item in bm.all_active_scenes():
                    sid = item["scene_id"]
                    doc = store.ensure_scene(sid)
                    res = replace_text_korean(
                        doc["content"],
                        query,
                        replacement,
                        enable_josa=bool(enable_josa),
                        case_sensitive=bool(case_sensitive),
                        word_match=bool(word_match),
                    )
                    if res["count"] > 0:
                        store.replace_scene_content(sid, res["text"], label=f"전체 치환: {query} -> {replacement}")
                        modified_scenes.append(sid)
                        total_count += res["count"]
                        total_adjusted += res["adjusted_count"]
                    for w in res["warnings"]:
                        all_warnings.append({"scene_id": sid, "scene_title": item["title"], **w})
                if total_count > 0:
                    self._notify_backup_change()
                return self._ok(
                    total_count=total_count,
                    total_adjusted=total_adjusted,
                    modified_scenes=modified_scenes,
                    warnings=all_warnings,
                    book=self._build_tree_payload(),
                )
            except Exception as exc:
                return self._err(exc)

    # ------------------------------------------------------------------
    # Auxiliary stores, integrity & RFC 3161 proofs
    # ------------------------------------------------------------------

    def get_notes_cuts(self) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                return self._ok(**store.get_notes_cuts())
            except Exception as exc:
                return self._err(exc)

    def save_free_memos(self, memos: list[dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                return self._ok(**store.save_free_memos(memos))
            except Exception as exc:
                return self._err(exc)

    def save_drawer_items(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                return self._ok(**store.save_drawer_items(items))
            except Exception as exc:
                return self._err(exc)

    def get_line_indents(self, scene_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                return self._ok(scene_id=scene_id, indents=store.get_line_indents(scene_id))
            except Exception as exc:
                return self._err(exc)

    def set_line_indents(self, scene_id: str, indents: list[int]) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                return self._ok(scene_id=scene_id, indents=store.set_line_indents(scene_id, indents))
            except Exception as exc:
                return self._err(exc)

    def get_editor_prefs(self) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                state = self.app_state.load()
                return self._ok(**store.get_editor_prefs(state.get("global_editor_prefs")))
            except Exception as exc:
                return self._err(exc)

    def set_editor_prefs(self, scope: str, prefs: dict[str, Any] | None) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                if scope == "global":
                    validated = store.validate_editor_prefs(prefs)
                    self.app_state.update(global_editor_prefs=validated)
                elif scope == "book":
                    store.set_editor_prefs(prefs)
                else:
                    raise ValueError("설정 범위는 global 또는 book이어야 합니다.")
                state = self.app_state.load()
                return self._ok(**store.get_editor_prefs(state.get("global_editor_prefs")))
            except Exception as exc:
                return self._err(exc)

    def get_text_transforms(self) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                state = self.app_state.load()
                return self._ok(**store.get_text_transforms(state.get("global_text_transforms")))
            except Exception as exc:
                return self._err(exc)

    def set_text_transforms(self, scope: str, rules: list[dict[str, Any]] | None) -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                if scope == "global":
                    validated = store.validate_text_transforms(rules)
                    self.app_state.update(global_text_transforms=validated)
                elif scope == "book":
                    store.set_text_transforms(rules)
                else:
                    raise ValueError("규칙 범위는 global 또는 book이어야 합니다.")
                state = self.app_state.load()
                return self._ok(**store.get_text_transforms(state.get("global_text_transforms")))
            except Exception as exc:
                return self._err(exc)

    def verify_integrity(self) -> dict[str, Any]:
        try:
            with self._lock:
                _, store = self._require_book()
            res = store.verify_journal_integrity()
            return {"ok": res["ok"], "integrity": res}
        except Exception as exc:
            return self._err(exc)

    def create_daily_proof(self) -> dict[str, Any]:
        try:
            with self._lock:
                bm, store = self._require_book()
                state = self.app_state.load()
            rec = create_daily_proof(
                bm.book_dir,
                bm,
                store,
                tsa_enabled=bool(state.get("tsa_enabled", True)),
                tsa_urls=state.get("tsa_urls"),
            )
            return self._ok(proof=rec)
        except Exception as exc:
            return self._err(exc)

    def list_proofs(self) -> dict[str, Any]:
        try:
            with self._lock:
                bm, _ = self._require_book()
            return self._ok(proofs=list_daily_proofs(bm.book_dir))
        except Exception as exc:
            return self._err(exc)

    def _require_replay(self) -> ReplayStore:
        self._require_book()
        if self.replay_store is None:
            raise RuntimeError("타임랩스 저장소가 초기화되지 않았습니다.")
        return self.replay_store

    def get_scene_timeline(self, scene_id: str, light: bool = True) -> dict[str, Any]:
        try:
            with self._lock:
                _, store = self._require_book()
                replay = self._require_replay()
            store.flush_scene(scene_id)
            return self._ok(
                **replay.get_scene_timeline(
                    scene_id,
                    include_steps=not bool(light),
                    verify_hashes=not bool(light),
                )
            )
        except Exception as exc:
            return self._err(exc)

    def reconstruct_scene_at(self, scene_id: str, target_step: int, include_diff: bool = True) -> dict[str, Any]:
        try:
            with self._lock:
                replay = self._require_replay()
            return self._ok(**replay.reconstruct_scene_at(scene_id, int(target_step), include_diff=bool(include_diff)))
        except Exception as exc:
            return self._err(exc)

    def export_scene_proof_html(self, scene_id: str) -> dict[str, Any]:
        try:
            with self._lock:
                replay = self._require_replay()
            return self._ok(**replay.export_scene_proof_html(scene_id))
        except Exception as exc:
            return self._err(exc)

    def export_book_proof_bundle(self, include_zip: bool = True) -> dict[str, Any]:
        try:
            with self._lock:
                bm, store = self._require_book()
                replay = self._require_replay()
                state = self.app_state.load()
            store.flush_all()
            latest_proof: dict[str, Any] | None = None
            try:
                latest_proof = create_daily_proof(
                    bm.book_dir,
                    bm,
                    store,
                    tsa_enabled=bool(state.get("tsa_enabled", True)),
                    tsa_urls=state.get("tsa_urls"),
                )
            except Exception:
                latest_proof = None
            res = replay.export_book_proof_bundle(include_zip=bool(include_zip))
            if latest_proof is not None:
                res["latest_proof"] = latest_proof
            return self._ok(**res)
        except Exception as exc:
            return self._err(exc)

    def get_scene_revision(self, scene_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                bm, store = self._require_book()
                doc = store.ensure_scene(scene_id)
                return self._ok(
                    scene_id=scene_id,
                    revision=int(doc["revision"]),
                    disk_revision=int(doc["disk_revision"]),
                    dirty=bool(doc["dirty"]),
                    book_dir=str(bm.book_dir),
                )
            except Exception as exc:
                return self._err(exc)

    def force_overwrite_scene(self, scene_id: str, new_content: str, label: str = "충돌 전 자동 백업") -> dict[str, Any]:
        with self._lock:
            try:
                _, store = self._require_book()
                doc = store.ensure_scene(scene_id)
                store.create_snapshot(scene_id, "milestone", label=str(label or "충돌 전 자동 백업"))
                cur_text = str(doc["content"])
                op_res = store.apply_operation(
                    scene_id=scene_id,
                    base_revision=int(doc["revision"]),
                    start_offset=0,
                    delete_count=len(cur_text),
                    insert_text=str(new_content or ""),
                    event_type="restore",
                )
                if op_res.get("conflict"):
                    return self._ok(**op_res)
                flushed = store.flush_scene(scene_id)
                self._notify_backup_change()
                return self._ok(
                    document=flushed,
                    state={
                        "revision": flushed["revision"],
                        "disk_revision": flushed["disk_revision"],
                        "dirty": flushed["dirty"],
                        "metrics": flushed["metrics"],
                    },
                )
            except Exception as exc:
                return self._err(exc)

    def open_path_in_explorer(self, file_path: str) -> dict[str, Any]:
        with self._lock:
            try:
                if self._remote_client is not None:
                    remote_res = self._remote_client.call("open_path_in_explorer", [file_path], timeout=30.0)
                    if not remote_res.get("ok"):
                        return remote_res
                    dl_url = str(remote_res.get("download_url") or "").strip()
                    if not dl_url:
                        return remote_res
                    fname = str(remote_res.get("filename") or Path(str(file_path or "download")).name)
                    if self.app_mode == "android":
                        dl_dir = self.books_dir / "_downloads"
                    else:
                        home_dl = Path.home() / "Downloads" / "BookWorkshop"
                        dl_dir = home_dl if home_dl.parent.exists() else (self.books_dir / "_downloads")
                    local_path = self._remote_client.download_file(dl_url, dl_dir, fname, timeout=60.0)
                    if self.app_mode != "android" and sys.platform == "win32":
                        subprocess.Popen(f'explorer /select,"{local_path}"')
                    return self._ok(path=str(local_path), filename=local_path.name, downloaded=True)

                bm, _ = self._require_book()
                target = Path(str(file_path or "")).resolve()
                rel = target.relative_to(bm.book_dir.resolve())
                if not target.exists():
                    raise FileNotFoundError("대상 파일 또는 폴더를 찾을 수 없습니다.")
                if self.app_mode == "server":
                    if target.is_file():
                        return self._ok(
                            path=str(target),
                            filename=target.name,
                            download_url=f"/api/download?rel={urllib.parse.quote(rel.as_posix())}",
                        )
                    return self._ok(
                        path=str(target),
                        unsupported=True,
                        message="서버 모드에서는 개별 파일 버튼을 눌러 내려받으세요.",
                    )
                if self.app_mode != "android" and sys.platform == "win32":
                    if target.is_file():
                        subprocess.Popen(f'explorer /select,"{target}"')
                    else:
                        subprocess.Popen(f'explorer "{target}"')
                    return self._ok(path=str(target))
                return self._ok(
                    path=str(target),
                    unsupported=True,
                    message="현재 환경에서는 파일 탐색기 열기를 지원하지 않습니다.",
                )
            except Exception as exc:
                return self._err(exc)

    def _require_export(self) -> ExportManager:
        self._require_book()
        if self.export_manager is None:
            raise RuntimeError("출판 내보내기 엔진이 초기화되지 않았습니다.")
        return self.export_manager

    def _require_backup(self) -> GDriveBackupManager:
        self._require_book()
        if self.backup_manager is None:
            raise RuntimeError("백업 관리자가 초기화되지 않았습니다.")
        return self.backup_manager

    def pick_cover_image(self) -> dict[str, Any]:
        if webview is None or self._window is None:
            return self._err("현재 환경에서는 데스크톱 파일 선택 창을 사용할 수 없습니다.")
        try:
            bm, _ = self._require_book()
            open_dialog = (
                webview.FileDialog.OPEN
                if hasattr(webview, "FileDialog")
                else getattr(webview, "OPEN_DIALOG", None)
            )
            result = self._window.create_file_dialog(
                open_dialog,
                allow_multiple=False,
                file_types=("Image Files (*.png;*.jpg;*.jpeg;*.webp)",),
            )
            if not result:
                return self._ok(path="")
            src = Path(str(result[0])).resolve()
            if not src.is_file():
                return self._err("선택한 이미지 파일을 찾을 수 없습니다.")
            dest_name = f"cover{src.suffix.lower()}"
            dest = bm.book_dir / dest_name
            shutil.copy2(src, dest)
            return self._ok(path=dest_name)
        except Exception as exc:
            return self._err(exc)

    def export_book(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            with self._lock:
                exp = self._require_export()
            manifest = exp.export_book(options)
            return self._ok(export=manifest)
        except Exception as exc:
            return self._err(exc)

    def list_exports(self) -> dict[str, Any]:
        try:
            with self._lock:
                exp = self._require_export()
            return self._ok(exports=exp.list_exports())
        except Exception as exc:
            return self._err(exc)

    def get_backup_status(self) -> dict[str, Any]:
        with self._lock:
            try:
                state = self.app_state.load()
                if self.backup_manager is not None:
                    status = self.backup_manager.check_status()
                    status["has_pending_changes"] = bool(
                        self.backup_scheduler.has_pending_changes()
                    ) if self.backup_scheduler is not None else False
                else:
                    cinfo = self.gdrive_client.status_info()
                    rbase = "/".join(normalize_drive_path(str(state.get("backup_remote") or "BookWorkshop_Backup"), "BookWorkshop_Backup"))
                    lbase = "/".join(normalize_drive_path(str(state.get("library_remote") or "서재"), "서재"))
                    status = {
                        **cinfo,
                        "remote_base": rbase,
                        "library_remote": lbase,
                        "remote_target": rbase,
                        "auth_expired": False,
                        "is_backing_up": False,
                        "has_pending_changes": bool(
                            self.backup_scheduler.has_pending_changes()
                        ) if self.backup_scheduler is not None else False,
                        "last_backup": None,
                        "history": [],
                    }
                return self._ok(
                    status=status,
                    settings={
                        "backup_remote": status["remote_base"],
                        "library_remote": status["library_remote"],
                        "sync_library_enabled": bool(state.get("sync_library_enabled", False)),
                        "auto_backup_on_close": bool(state.get("auto_backup_on_close", True)),
                        "auto_backup_interval_min": int(state.get("auto_backup_interval_min", 15)),
                        "tsa_enabled": bool(state.get("tsa_enabled", True)),
                    },
                )
            except Exception as exc:
                return self._err(exc)

    def set_backup_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            try:
                if not isinstance(payload, dict):
                    raise ValueError("설정 형식이 올바르지 않습니다.")
                updates: dict[str, Any] = {}
                if "backup_remote" in payload and str(payload["backup_remote"]).strip():
                    updates["backup_remote"] = "/".join(normalize_drive_path(str(payload["backup_remote"]), "BookWorkshop_Backup"))
                if "library_remote" in payload and str(payload["library_remote"]).strip():
                    updates["library_remote"] = "/".join(normalize_drive_path(str(payload["library_remote"]), "서재"))
                if "sync_library_enabled" in payload:
                    updates["sync_library_enabled"] = bool(payload["sync_library_enabled"])
                if "auto_backup_on_close" in payload:
                    updates["auto_backup_on_close"] = bool(payload["auto_backup_on_close"])
                if "auto_backup_interval_min" in payload:
                    updates["auto_backup_interval_min"] = max(0, min(240, int(payload["auto_backup_interval_min"])))
                if "tsa_enabled" in payload:
                    updates["tsa_enabled"] = bool(payload["tsa_enabled"])
                state = self.app_state.update(**updates)
                if self.backup_manager is not None:
                    self.backup_manager.remote_base = "/".join(normalize_drive_path(str(state["backup_remote"]), "BookWorkshop_Backup"))
                    self.backup_manager.library_remote = "/".join(normalize_drive_path(str(state["library_remote"]), "서재"))
                return self.get_backup_status()
            except Exception as exc:
                return self._err(exc)

    def save_gdrive_oauth_client(self, client_id: str, client_secret: str = "") -> dict[str, Any]:
        with self._lock:
            try:
                self.gdrive_auth.save_client(client_id, client_secret)
                return self.get_backup_status()
            except Exception as exc:
                return self._err(exc)

    def import_gdrive_client_json(self, file_path: str = "") -> dict[str, Any]:
        try:
            clean = str(file_path or "").strip()
            if not clean:
                win = self._window
                if webview is None or win is None:
                    raise ValueError("client_secret.json 파일 경로를 지정하세요.")
                open_dialog = webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else getattr(webview, "OPEN_DIALOG", None)
                picked = win.create_file_dialog(
                    open_dialog,
                    allow_multiple=False,
                    file_types=("JSON Files (*.json)",),
                )
                if not picked:
                    return self._ok(cancelled=True)
                clean = str(picked[0])
            with self._lock:
                raw_json = Path(clean).read_text(encoding="utf-8")
                if self._remote_client is not None:
                    cid, csec = parse_client_secret_json(json.loads(raw_json))
                    return self._remote_client.call("save_gdrive_oauth_client", [cid, csec], timeout=15.0)
                self.gdrive_auth.import_client_json(Path(clean))
                return self.get_backup_status()
        except Exception as exc:
            return self._err(exc)

    def start_server_gdrive_login(self) -> dict[str, Any]:
        try:
            res = self.gdrive_client.start_manual_login()
            return self._ok(**res)
        except Exception as exc:
            if hasattr(self.gdrive_client, "_last_login_error"):
                self.gdrive_client._last_login_error = str(exc)
            return self._err(exc)

    def complete_server_gdrive_login(self, callback_input: str) -> dict[str, Any]:
        try:
            res = self.gdrive_client.complete_manual_login(callback_input)
            with self._lock:
                if self.backup_manager is not None:
                    self.backup_manager._last_auth_expired = False
                st = self.get_backup_status()
                st["login"] = res
                return st
        except Exception as exc:
            if hasattr(self.gdrive_client, "_last_login_error"):
                self.gdrive_client._last_login_error = str(exc)
            return self._err(exc)

    def login_gdrive(self, public_pc_mode: bool = False) -> dict[str, Any]:
        if self.app_mode == "server":
            started = self.start_server_gdrive_login()
            if not started.get("ok"):
                return started
            return self._ok(manual_flow=True, **started)
        try:
            res = self.gdrive_client.interactive_login(public_pc_mode=bool(public_pc_mode or self.app_mode == "guest"))
            with self._lock:
                if not res.get("pending_foreground") and self.backup_manager is not None:
                    self.backup_manager._last_auth_expired = False
                st = self.get_backup_status()
                st["login"] = res
                st["pending_foreground"] = bool(res.get("pending_foreground"))
                return st
        except Exception as exc:
            if hasattr(self.gdrive_client, "_last_login_error"):
                self.gdrive_client._last_login_error = str(exc)
            return self._err(exc)

    def complete_pending_gdrive_login(self) -> dict[str, Any]:
        try:
            res = self.gdrive_client.complete_pending_login()
            with self._lock:
                if res.get("completed") and self.backup_manager is not None:
                    self.backup_manager._last_auth_expired = False
                st = self.get_backup_status()
                st["login"] = res
                st["completed"] = bool(res.get("completed"))
                st["pending_foreground"] = bool(res.get("pending"))
                if not res.get("ok") and res.get("error"):
                    st["ok"] = False
                    st["error"] = str(res["error"])
                return st
        except Exception as exc:
            return self._err(exc)

    def logout_gdrive(self) -> dict[str, Any]:
        try:
            self.gdrive_client.sign_out()
            with self._lock:
                if self.backup_manager is not None:
                    self.backup_manager._last_auth_expired = False
                return self.get_backup_status()
        except Exception as exc:
            return self._err(exc)

    def run_gdrive_backup(self, reason: str = "manual") -> dict[str, Any]:
        try:
            with self._lock:
                mgr = self._require_backup()
                state = self.app_state.load()
                sched = self.backup_scheduler
            res = mgr.run_backup(
                reason=reason,
                tsa_enabled=bool(state.get("tsa_enabled", True)),
                tsa_urls=state.get("tsa_urls"),
                sync_library=bool(state.get("sync_library_enabled", False)),
            )
            if res.get("ok") and sched is not None:
                sched.mark_backed_up()
            return res
        except Exception as exc:
            return self._err(exc)

    def run_recovery_drill(self) -> dict[str, Any]:
        try:
            with self._lock:
                mgr = self._require_backup()
            return mgr.run_recovery_drill()
        except Exception as exc:
            return self._err(exc)

    def restore_backup_to_folder(self, target_folder: str) -> dict[str, Any]:
        try:
            clean = str(target_folder or "").strip()
            if not clean:
                raise ValueError("복원할 빈 폴더 경로를 선택하세요.")
            with self._lock:
                mgr = self._require_backup()
            return mgr.restore_from_remote(Path(clean))
        except Exception as exc:
            return self._err(exc)

    def reconnect_gdrive(self) -> dict[str, Any]:
        return self.login_gdrive(public_pc_mode=self.gdrive_auth.is_public_pc_mode())

    def list_remote_books(self) -> dict[str, Any]:
        try:
            with self._lock:
                remote_base = str(self.app_state.load().get("backup_remote") or "BookWorkshop_Backup")
            return list_remote_books_op(remote_base, client=self.gdrive_client)
        except Exception as exc:
            return self._err(exc)

    def restore_remote_book(self, book_slug: str, target_folder: str = "") -> dict[str, Any]:
        try:
            with self._lock:
                remote_base = str(self.app_state.load().get("backup_remote") or "BookWorkshop_Backup")
                clean_target = str(target_folder or "").strip()
                dest = Path(clean_target) if clean_target else allocate_book_dir(self.books_dir, book_slug)
            res = restore_remote_book_op(remote_base, book_slug, dest, client=self.gdrive_client)
            if not res.get("ok"):
                return res
            with self._lock:
                self._activate_book_dir(dest, create=False)
                boot = self.get_bootstrap()
                boot["restored_from"] = res
                return boot
        except Exception as exc:
            return self._err(exc)

    def check_remote_sync(self) -> dict[str, Any]:
        try:
            with self._lock:
                if self.app_mode == "guest" or self.backup_manager is None:
                    return self._ok(available=False, has_newer=False)
                mgr = self.backup_manager
            return mgr.check_remote_newer()
        except Exception as exc:
            return self._err(exc)

    def pull_remote_into_current(self) -> dict[str, Any]:
        try:
            with self._lock:
                bm, _ = self._require_book()
                book_dir = bm.book_dir
                mgr = self._require_backup()
            res = mgr.sync_pull_into_current()
            if not res.get("ok"):
                return res
            with self._lock:
                self._activate_book_dir(book_dir, create=False)
                boot = self.get_bootstrap()
                boot["synced"] = res
                return boot
        except Exception as exc:
            return self._err(exc)

    def export_book_zip(self, output_path: str = "") -> dict[str, Any]:
        try:
            with self._lock:
                bm, store = self._require_book()
                book = bm.get_book()
                slug = sanitize_folder_name(book.get("title") or bm.book_dir.name)
                win = self._window
            dest_str = str(output_path or "").strip()
            if not dest_str and webview is not None and win is not None:
                save_dialog = webview.FileDialog.SAVE if hasattr(webview, "FileDialog") else getattr(webview, "SAVE_DIALOG", None)
                picked = win.create_file_dialog(
                    save_dialog,
                    directory=str(bm.book_dir / "exports"),
                    save_filename=f"{slug}_portable.zip",
                    file_types=("BookWorkshop ZIP (*.zip)",),
                )
                if not picked:
                    return self._ok(cancelled=True)
                dest_str = str(picked[0] if isinstance(picked, (list, tuple)) else picked)
            dest = Path(dest_str) if dest_str else (bm.book_dir / "exports" / f"{slug}_portable.zip")
            return export_book_zip_file(bm.book_dir, store, dest)
        except Exception as exc:
            return self._err(exc)

    def import_book_zip(self, zip_path: str = "", target_folder: str = "") -> dict[str, Any]:
        try:
            src_str = str(zip_path or "").strip()
            if not src_str:
                win = self._window
                if webview is None or win is None:
                    raise ValueError("가져올 ZIP 파일 경로를 지정하세요.")
                open_dialog = webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else getattr(webview, "OPEN_DIALOG", None)
                picked = win.create_file_dialog(
                    open_dialog,
                    allow_multiple=False,
                    file_types=("BookWorkshop ZIP (*.zip)",),
                )
                if not picked:
                    return self._ok(cancelled=True)
                src_str = str(picked[0])
            src_zip = Path(src_str)
            clean_target = str(target_folder or "").strip()
            base_slug = src_zip.stem.replace("_portable", "") or "가져온_책"
            with self._lock:
                dest = Path(clean_target) if clean_target else allocate_book_dir(self.books_dir, base_slug)
            res = import_book_zip_file(src_zip, dest)
            if not res.get("ok"):
                return res
            with self._lock:
                self._activate_book_dir(dest, create=False)
                boot = self.get_bootstrap()
                boot["imported_from"] = str(src_zip)
                return boot
        except Exception as exc:
            return self._err(exc)

    @staticmethod
    def _supports_bundle_updates() -> bool:
        if os.environ.get("BOOKWORKSHOP_LAUNCHER_MODE") == "1":
            return True
        if not getattr(sys, "frozen", False):
            return True
        meipass = getattr(sys, "_MEIPASS", "")
        return bool(meipass and (Path(meipass) / "bundled_app").is_dir())

    def check_app_update(self) -> dict[str, Any]:
        try:
            with self._lock:
                state = self.app_state.load()
                repo = str(state.get("github_repo") or "")
                is_android = self.app_mode == "android"
                prefer = True if is_android else self._supports_bundle_updates()
            return check_github_update(
                repo,
                APP_VERSION,
                platform="android" if is_android else "desktop",
                android_version_code=self.android_version_code if is_android else 0,
                prefer_bundle=prefer,
            )
        except Exception as exc:
            return self._err(exc)

    def get_installer_downloads(self) -> dict[str, Any]:
        try:
            with self._lock:
                state = self.app_state.load()
                repo = str(state.get("github_repo") or "")
            res = get_latest_release_installers(repo)
            if res.get("ok"):
                for key in ("exe", "apk"):
                    item = res.get(key)
                    if isinstance(item, dict) and item.get("download_url"):
                        try:
                            item["qr_svg"] = render_qr_svg(str(item["download_url"]))
                        except Exception:
                            item["qr_svg"] = ""
            return res
        except Exception as exc:
            return self._err(exc)

    def open_external_url(self, url: str) -> dict[str, Any]:
        clean_url = str(url or "").strip()
        if not clean_url.lower().startswith("https://"):
            return self._err("안전한 HTTPS 주소만 열 수 있습니다.")
        try:
            opened = bool(self.gdrive_client._browser_opener(clean_url))
            return self._ok(opened=opened, url=clean_url)
        except Exception as exc:
            return self._err(f"브라우저를 열지 못했습니다: {exc}")

    def set_update_settings(self, github_repo: str = "", auto_check_updates: bool = True) -> dict[str, Any]:
        with self._lock:
            try:
                clean_repo = normalize_github_repo(github_repo)
                state = self.app_state.update(
                    github_repo=clean_repo,
                    auto_check_updates=bool(auto_check_updates),
                )
                return self._ok(
                    github_repo=state["github_repo"],
                    auto_check_updates=bool(state["auto_check_updates"]),
                )
            except Exception as exc:
                return self._err(exc)

    def install_app_update(self) -> dict[str, Any]:
        try:
            info = self.check_app_update()
            if not info.get("ok"):
                return info
            if not info.get("has_update") or not info.get("download_url"):
                return self._err("설치할 수 있는 새 버전이 없습니다.")

            if self.app_mode == "android":
                if info.get("update_type") == "bundle" and info.get("bundle_download_url"):
                    installed = download_and_install_bundle(
                        info["bundle_download_url"],
                        str(info.get("latest_version") or ""),
                        default_bundles_dir(self.app_state.global_dir),
                    )
                    with self._lock:
                        self.shutdown(run_close_backup=False)
                    if self._android_restart_cb is not None:
                        self._android_restart_cb()
                        return self._ok(restarting=True, **installed)
                    return self._ok(
                        dev_mode=True,
                        message=f"번들을 설치했습니다 (재시작 콜백 없음): {installed['bundle_dir']}",
                        **installed,
                    )
                if info.get("update_type") == "apk" and info.get("apk_download_url"):
                    apk_dest = self.app_state.global_dir.parent / "updates" / "BookWorkshop-update.apk"
                    staged = download_and_stage_apk(info["apk_download_url"], apk_dest)
                    if self.editor_store is not None:
                        try:
                            self.editor_store.flush_all()
                        except Exception:
                            pass
                    if self._android_install_apk_cb is None:
                        return self._ok(dev_mode=True, **staged)
                    status = str(self._android_install_apk_cb(staged["apk_path"]) or "")
                    if status == "needs_permission":
                        return self._ok(
                            needs_install_permission=True,
                            message="안드로이드 설정에서 '이 출처 허용'을 켠 뒤 다시 「지금 업데이트」를 눌러 주세요.",
                            **staged,
                        )
                    if status == "launched":
                        return self._ok(
                            apk_installer_launched=True,
                            message="안드로이드 설치 화면이 열렸습니다. '업데이트'를 눌러 완료하세요.",
                            **staged,
                        )
                    return self._err(f"APK 설치 화면을 열지 못했습니다: {status or '알 수 없는 오류'}")
                return self._err("적용할 수 있는 안드로이드 업데이트 파일을 찾지 못했습니다.")

            if info.get("update_type") == "bundle" and info.get("bundle_download_url"):
                installed = download_and_install_bundle(
                    info["bundle_download_url"],
                    str(info.get("latest_version") or ""),
                    default_bundles_dir(self.app_state.global_dir),
                )
                if not getattr(sys, "frozen", False):
                    return self._ok(
                        dev_mode=True,
                        message=f"개발 모드에서는 자동 재실행을 건너뛰고 번들만 설치했습니다: {installed['bundle_dir']}",
                        **installed,
                    )
                with self._lock:
                    self._allow_close = True
                    self.shutdown(run_close_backup=True)
                    launch_windows_relaunch(Path(sys.executable).resolve(), os.getpid())
                    if self._window is not None:
                        threading.Timer(0.15, self._window.destroy).start()
                    return self._ok(restarting=True, **installed)

            target_exe = (
                Path(sys.executable).resolve()
                if getattr(sys, "frozen", False)
                else (Path(__file__).resolve().parent.parent / "Leonor.exe")
            )
            staged = download_and_stage_update(info["download_url"], target_exe)
            if not getattr(sys, "frozen", False):
                return self._ok(
                    dev_mode=True,
                    message=f"개발 모드에서는 자동 교체를 건너뛰고 파일만 내려받았습니다: {staged['staged_path']}",
                    update_type="exe",
                    **staged,
                )
            with self._lock:
                self._allow_close = True
                self.shutdown(run_close_backup=True)
                launch_windows_self_replace(Path(staged["staged_path"]), target_exe, os.getpid())
                if self._window is not None:
                    threading.Timer(0.15, self._window.destroy).start()
                return self._ok(restarting=True, update_type="exe", **staged)
        except Exception as exc:
            return self._err(exc)

    def _push_shutdown_progress(self, payload: dict[str, Any]) -> None:
        if self._allow_close or self._skip_close_backup:
            return
        win = self._window
        if win is None or not hasattr(win, "run_js"):
            return
        try:
            encoded = json.dumps(payload, ensure_ascii=False)
            win.run_js(
                f"window.BW && window.BW.onShutdownProgress && window.BW.onShutdownProgress({encoded});"
            )
        except Exception:
            pass

    def _needs_close_backup(self, *, run_close_backup: bool) -> bool:
        if not run_close_backup or self.app_mode == "guest":
            return False
        if self.backup_manager is None or self.backup_scheduler is None:
            return False
        try:
            state = self.app_state.load()
            public_pc = self.gdrive_auth.is_public_pc_mode()
            if not (bool(state.get("auto_backup_on_close", True)) or public_pc):
                return False
            if not self.backup_scheduler.has_pending_changes():
                return False
            return bool(self.backup_manager.check_status().get("available"))
        except Exception:
            return False

    def _finalize_local_shutdown(self, *, public_pc: bool | None = None) -> int:
        if self.backup_scheduler is not None:
            try:
                self.backup_scheduler.stop()
            except Exception:
                pass
        flushed = 0
        if self.editor_store is not None:
            try:
                flushed = self.editor_store.flush_all()
            except Exception:
                pass
        is_public = self.gdrive_auth.is_public_pc_mode() if public_pc is None else public_pc
        if is_public or self.app_mode == "guest":
            try:
                self.gdrive_client.sign_out()
            except Exception:
                pass
            try:
                self.app_state.update(last_book_path="", recent_books=[])
            except Exception:
                pass
        if self.editor_store is not None:
            try:
                self.editor_store.close()
            except Exception:
                pass
        self._shutdown_done = True
        return flushed

    def _spawn_background_backup(self, book_dir: Path, global_dir: Path) -> bool:
        try:
            cmd = (
                [sys.executable, "--bg-backup", "--book", str(book_dir), "--global", str(global_dir)]
                if getattr(sys, "frozen", False)
                else [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--bg-backup",
                    "--book",
                    str(book_dir),
                    "--global",
                    str(global_dir),
                ]
            )
            kwargs: dict[str, Any] = {"close_fds": True, "env": clean_subprocess_env()}
            if sys.platform == "win32":
                kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                    | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                )
            subprocess.Popen(cmd, **kwargs)
            return True
        except Exception:
            return False

    def handle_window_closing(self, *, run_close_backup: bool = True) -> bool:
        """Coordinate fast detached close backup in normal mode or modal progress in public PC mode."""
        if self._allow_close:
            return True
        if self._closing_in_progress:
            return False

        if self._remote_client is not None:
            self.shutdown(run_close_backup=False)
            self._allow_close = True
            return True

        if not self._needs_close_backup(run_close_backup=run_close_backup):
            self.shutdown(run_close_backup=False)
            self._allow_close = True
            return True

        if not self.gdrive_auth.is_public_pc_mode():
            book_dir = self.book_manager.book_dir
            global_dir = self.app_state.global_dir
            self._finalize_local_shutdown()
            if book_dir is not None:
                mark_pending_backup(book_dir, reason="close")
                self._spawn_background_backup(book_dir, global_dir)
            self._allow_close = True
            return True

        self._closing_in_progress = True
        self._skip_close_backup = False

        stage_map: dict[str, tuple[str, int, bool]] = {
            "flush": ("flush", 15, False),
            "snapshot": ("snapshot", 35, True),
            "proof": ("proof", 55, True),
            "upload_daily": ("upload", 72, True),
            "upload_db": ("upload", 88, True),
            "upload_library": ("upload", 94, True),
            "done": ("done", 100, False),
        }

        def _graceful_close_worker() -> None:
            backup_ok = True
            backup_aborted = False
            try:
                # Let WinForms on_closing return before run_js touches UI thread
                time.sleep(0.03)
                self._push_shutdown_progress(
                    {
                        "step": "flush",
                        "percent": 15,
                        "detail": "원고와 작업 기록을 디스크에 저장하는 중…",
                        "can_skip": False,
                    }
                )
                if self.backup_scheduler is not None:
                    try:
                        self.backup_scheduler.stop()
                    except Exception:
                        pass
                if self.editor_store is not None:
                    try:
                        self.editor_store.flush_all()
                    except Exception:
                        pass

                state = self.app_state.load()
                mgr = self.backup_manager
                if not self._skip_close_backup and mgr is not None:
                    self._push_shutdown_progress(
                        {
                            "step": "snapshot",
                            "percent": 30,
                            "detail": "Google Drive 백업을 준비하는 중…",
                            "can_skip": True,
                        }
                    )

                    def _on_stage(stage: str, detail: str) -> None:
                        if self._skip_close_backup:
                            return
                        ui_step, pct, can_skip = stage_map.get(stage, ("upload", 80, True))
                        self._push_shutdown_progress(
                            {
                                "step": ui_step,
                                "percent": pct,
                                "detail": detail,
                                "can_skip": can_skip,
                            }
                        )

                    res = mgr.run_backup(
                        reason="close",
                        tsa_enabled=bool(state.get("tsa_enabled", True)),
                        tsa_urls=state.get("tsa_urls"),
                        sync_library=bool(state.get("sync_library_enabled", False)),
                        progress_cb=_on_stage,
                        should_abort=lambda: self._skip_close_backup,
                    )
                    backup_ok = bool(res.get("ok"))
                    backup_aborted = bool(res.get("aborted"))
                    if backup_ok and self.backup_scheduler is not None:
                        self.backup_scheduler.mark_backed_up()

                if self._skip_close_backup or backup_aborted:
                    return

                self._finalize_local_shutdown()
                if backup_ok:
                    self._push_shutdown_progress(
                        {
                            "step": "done",
                            "percent": 100,
                            "detail": "안전 저장 및 Google Drive 백업 완료! 창을 닫습니다…",
                            "can_skip": False,
                        }
                    )
                    time.sleep(0.25)
                else:
                    self._push_shutdown_progress(
                        {
                            "step": "error",
                            "percent": 100,
                            "detail": "로컬 저장은 완료되었으나 클라우드 백업에 실패했습니다. 창을 닫습니다…",
                            "can_skip": False,
                        }
                    )
                    time.sleep(0.7)

                self._allow_close = True
                if self._window is not None:
                    self._window.destroy()
            except Exception:
                try:
                    self._finalize_local_shutdown()
                except Exception:
                    pass
                self._allow_close = True
                if self._window is not None:
                    try:
                        self._window.destroy()
                    except Exception:
                        pass

        worker = threading.Thread(
            target=_graceful_close_worker,
            name="bookworkshop-graceful-close",
            daemon=True,
        )
        worker.start()
        return False

    def skip_close_backup(self) -> dict[str, Any]:
        """Skip in-flight close backup after local flush and exit immediately."""
        self._skip_close_backup = True
        self._finalize_local_shutdown()
        self._allow_close = True
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:
                pass
        return self._ok(skipped=True)

    def shutdown(self, run_close_backup: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._shutdown_done:
                return self._ok(flushed=0)
            if self._remote_client is not None:
                if self._last_remote_lock_client_id:
                    try:
                        self._remote_client.release_lock(self._last_remote_lock_client_id, timeout=1.5)
                    except Exception:
                        pass
                try:
                    self._remote_client.close()
                except Exception:
                    pass
                self._remote_client = None
                self._last_remote_lock_client_id = ""
                self._shutdown_done = True
                return self._ok(flushed=0)
            if self.backup_scheduler is not None:
                try:
                    self.backup_scheduler.stop()
                except Exception:
                    pass
            flushed = 0
            if self.editor_store is not None:
                try:
                    flushed = self.editor_store.flush_all()
                except Exception:
                    pass
            public_pc = self.gdrive_auth.is_public_pc_mode()
            if run_close_backup and self.app_mode != "guest" and self.backup_manager is not None:
                try:
                    state = self.app_state.load()
                    if (state.get("auto_backup_on_close") or public_pc) and self.backup_scheduler and self.backup_scheduler.has_pending_changes():
                        if self.backup_manager.check_status().get("available"):
                            self.backup_manager.run_backup(
                                reason="close",
                                tsa_enabled=bool(state.get("tsa_enabled", True)),
                                tsa_urls=state.get("tsa_urls"),
                                sync_library=bool(state.get("sync_library_enabled", False)),
                            )
                except Exception:
                    pass
            self._finalize_local_shutdown(public_pc=public_pc)
            return self._ok(flushed=flushed)


class JsApiProxy:
    """Expose only WorkshopAPI's JS-callable public methods to PyWebView.

    In remote server mode, forwards DB/book/journal/lock/backup RPCs transparently
    to the API-only server while keeping device-local methods local.
    """

    _EXCLUDED_METHODS = frozenset({
        "attach_window",
        "current_window_title",
        "shutdown",
        "handle_window_closing",
        "is_remote_active",
    })
    _LOCAL_ONLY_METHODS = frozenset({
        "get_startup_hint",
        "get_bootstrap",
        "test_server_connection",
        "set_server_connection",
        "switch_to_local_mode",
        "set_server_banner_suppressed",
        "server_auth_login",
        "server_auth_logout",
        "relaunch_app",
        "check_app_update",
        "install_app_update",
        "set_update_settings",
        "get_installer_downloads",
        "open_external_url",
        "remote_cache_put",
        "remote_cache_get",
        "remote_cache_delete",
        "remote_cache_list",
        "set_ui_prefs",
        "pick_book_folder",
        "pick_cover_image",
        "open_path_in_explorer",
        "import_gdrive_client_json",
        "import_book_zip",
        "export_book_zip",
        "skip_close_backup",
    })

    def __init__(self, api: WorkshopAPI) -> None:
        self._api = api
        for name, func in inspect.getmembers(type(api), predicate=inspect.isfunction):
            if name.startswith("_") or name in self._EXCLUDED_METHODS:
                continue
            if name in self._LOCAL_ONLY_METHODS:
                setattr(self, name, getattr(api, name))
            else:
                setattr(self, name, self._make_routed_method(api, name, func))

    @staticmethod
    def _make_routed_method(api: WorkshopAPI, name: str, orig_func: Any) -> Any:
        @functools.wraps(orig_func)
        def _routed(instance: WorkshopAPI, *args: Any, **kwargs: Any) -> Any:
            if instance.is_remote_active():
                return instance._forward_remote(name, args, kwargs)
            return orig_func(instance, *args, **kwargs)

        return types.MethodType(_routed, api)


def run_app(
    debug: bool = False,
    *,
    test_mode: bool = False,
    guest_mode: bool = False,
    force_local: bool = False,
) -> int:
    """Launch BookWorkshop Lite with single-instance lock and local PyWebView2 UI."""
    if webview is None:
        print("pywebview가 설치되어 있지 않아 데스크톱 GUI를 실행할 수 없습니다.", file=sys.stderr)
        return 1
    app_mode = "guest" if guest_mode else ("test" if test_mode else "normal")
    guest_root: Path | None = None
    if guest_mode:
        guest_root = Path(tempfile.mkdtemp(prefix="BookWorkshop_Guest_")).resolve()
        global_dir = guest_root / "global"
        books_dir = guest_root / "books"
        lock_name = f"Local\\BookWorkshopLiteGuest_{guest_root.name}"
        window_title = "[공용 PC 임시 모드] Leonor"
    elif test_mode:
        global_dir = default_global_dir().with_name("BookWorkshop_Test")
        books_dir = global_dir / "books"
        lock_name = "Local\\BookWorkshopLiteTestInstance"
        window_title = "[TEST] Leonor"
        debug = True
    else:
        global_dir = default_global_dir()
        books_dir = default_books_dir()
        lock_name = "Local\\BookWorkshopLiteSingleInstance"
        window_title = "Leonor"

    lock = SingleInstanceLock(lock_name=lock_name, lock_file=global_dir / "app.lock")
    if not lock.acquire():
        SingleInstanceLock.focus_existing_window(window_title)
        return 0

    api: WorkshopAPI | None = None
    try:
        index_html = _web_root() / "index.html"
        if not index_html.is_file():
            _show_error_dialog("Leonor 시작 오류", f"UI 파일을 찾을 수 없습니다:\n{index_html}")
            return 1

        api = WorkshopAPI(
            global_dir=global_dir,
            books_dir=books_dir,
            app_mode=app_mode,
            force_local=force_local,
        )
        window = webview.create_window(
            title=api.current_window_title(),
            url=index_html.as_uri(),
            js_api=JsApiProxy(api),
            width=1400,
            height=900,
            min_size=(820, 600),
            text_select=True,
            zoomable=True,
        )
        api.attach_window(window)

        def _on_closing() -> bool:
            if api is not None:
                return api.handle_window_closing(run_close_backup=not guest_mode)
            return True

        window.events.closing += _on_closing

        storage_dir = global_dir / "webview"
        storage_dir.mkdir(parents=True, exist_ok=True)
        icon_ico = _web_root() / "icon.ico"
        start_kwargs: dict[str, Any] = {
            "private_mode": guest_mode,
            "storage_path": str(storage_dir),
            "debug": debug,
        }
        if icon_ico.is_file():
            start_kwargs["icon"] = str(icon_ico)
        webview.start(**start_kwargs)
        return 0
    except Exception as exc:
        _show_error_dialog("Leonor 실행 오류", f"예기치 않은 오류가 발생했습니다:\n{exc}")
        return 1
    finally:
        if api is not None and not api._shutdown_done:
            api.shutdown(run_close_backup=False)
        lock.release()
        if guest_root is not None:
            shutil.rmtree(guest_root, ignore_errors=True)


def run_self_test(result_path: str | None = None) -> int:
    """Verify bundled UI assets, core storage, josa replace, DOCX/EPUB/TXT/MD export, and proof ZIP."""
    report: dict[str, Any] = {
        "ok": False,
        "app_version": APP_VERSION,
        "app_root": str(_THIS_DIR.parent),
        "frozen": bool(getattr(sys, "frozen", False)),
        "web_files_checked": 0,
        "exported_formats": [],
        "integrity_ok": False,
    }
    try:
        web_dir = _web_root()
        required_web = [
            "index.html",
            "styles/themes.css",
            "styles/layout.css",
            "js/bridge.js",
            "js/macros.js",
            "js/tree.js",
            "js/editor.js",
            "js/inspector.js",
            "js/replay.js",
            "js/publish.js",
            "js/backup.js",
            "js/app.js",
        ]
        for rel in required_web:
            target = web_dir / rel
            if not target.is_file():
                raise FileNotFoundError(f"Missing web asset: {target}")
        report["web_files_checked"] = len(required_web)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api = WorkshopAPI(global_dir=tmp_dir / "global", snapshot_delay=0.05)
            try:
                created = api.create_book(str(tmp_dir / "book"), "자가진단 테스트", "작가")
                if not created.get("ok"):
                    raise RuntimeError(created.get("error") or "create_book failed")
                sid = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
                opened = api.open_scene(sid)
                if not opened.get("ok"):
                    raise RuntimeError(opened.get("error") or "open_scene failed")
                op = api.apply_operation(sid, 0, 0, 0, "지아는 서울로 갔다. 지아가 웃었다.")
                if not op.get("ok"):
                    raise RuntimeError(op.get("error") or "apply_operation failed")
                rep = api.replace_in_book("지아", "하준", True, False, False)
                if not rep.get("ok") or rep.get("total_count") != 2:
                    raise RuntimeError("replace_in_book failed")
                snap = api.create_milestone(sid, "자가진단")
                if not snap.get("ok"):
                    raise RuntimeError(snap.get("error") or "create_milestone failed")
                integ = api.verify_integrity()
                if not integ.get("ok"):
                    raise RuntimeError(f"verify_integrity failed: {integ}")
                report["integrity_ok"] = True

                exp = api.export_book({"formats": ["docx", "epub", "txt", "md"]})
                if not exp.get("ok"):
                    raise RuntimeError(exp.get("error") or "export_book failed")
                report["exported_formats"] = [f["format"] for f in exp["export"]["files"]]

                bundle = api.export_book_proof_bundle(True)
                if not bundle.get("ok") or not Path(bundle["zip_path"]).is_file():
                    raise RuntimeError(bundle.get("error") or "export_book_proof_bundle failed")
                report["proof_zip_ok"] = True
            finally:
                api.shutdown()
        report["ok"] = True
    except Exception as exc:
        report["ok"] = False
        report["error"] = str(exc)

    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if result_path:
        out = Path(result_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload, encoding="utf-8")
    print(payload)
    return 0 if report["ok"] else 1


def run_background_backup(
    book_dir: str | Path,
    global_dir: str | Path,
    *,
    client: Any = None,
    tsa_requester: Any = None,
) -> int:
    """Headless detached worker that uploads pending close backup without blocking app exit."""
    book_path = Path(book_dir).resolve()
    global_path = Path(global_dir).resolve()
    if not (book_path / "book.json").is_file():
        return 1

    book_digest = hashlib.sha1(str(book_path).lower().encode("utf-8")).hexdigest()[:16]
    lock = SingleInstanceLock(
        lock_name=f"Local\\BookWorkshopBgBackup_{book_digest}",
        lock_file=book_path / ".bg_backup.lock",
    )
    if not lock.acquire():
        return 0

    store: EditorStore | None = None
    try:
        state_store = AppStateStore(global_path)
        state = state_store.load()
        bm = BookManager()
        bm.load_book(book_path)
        store = EditorStore(book_path)
        store.initialize()
        exp_mgr = ExportManager(book_path, bm, store)
        if client is None:
            auth = GDriveAuthStore(global_path, ephemeral=False)
            client = GDriveClient(auth)
        mgr = GDriveBackupManager(
            book_path,
            bm,
            store,
            exp_mgr,
            remote_base=str(state.get("backup_remote") or "BookWorkshop_Backup"),
            library_remote=str(state.get("library_remote") or "서재"),
            client=client,
            tsa_requester=tsa_requester,
        )
        res = mgr.run_backup(
            reason="close",
            tsa_enabled=bool(state.get("tsa_enabled", True)),
            tsa_urls=state.get("tsa_urls"),
            sync_library=bool(state.get("sync_library_enabled", False)),
        )
        atomic_write_json(
            global_path / "last_bg_backup.json",
            {
                "ok": bool(res.get("ok")),
                "error": str(res.get("error") or ""),
                "timestamp": now_iso(),
            },
        )
        if not res.get("ok"):
            mark_pending_backup(book_path, reason="close", error=str(res.get("error") or ""))
            return 1
        return 0
    except Exception as exc:
        try:
            mark_pending_backup(book_path, reason="close", error=str(exc))
            atomic_write_json(
                global_path / "last_bg_backup.json",
                {"ok": False, "error": str(exc), "timestamp": now_iso()},
            )
        except Exception:
            pass
        return 1
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        lock.release()


def cli_main(argv: list[str] | None = None) -> int:
    """Dispatch CLI flags (--server, --bg-backup, --self-test, --debug, --test-mode, --guest)."""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--server" in args:
        from app.web_server import run_server

        return run_server(args)
    if "--bg-backup" in args:
        book_arg = ""
        global_arg = ""
        if "--book" in args:
            bi = args.index("--book")
            if bi + 1 < len(args):
                book_arg = args[bi + 1]
        if "--global" in args:
            gi = args.index("--global")
            if gi + 1 < len(args):
                global_arg = args[gi + 1]
        return run_background_backup(
            book_dir=book_arg,
            global_dir=global_arg or default_global_dir(),
        )
    if "--self-test" in args:
        idx = args.index("--self-test")
        out_arg = args[idx + 1] if idx + 1 < len(args) and not args[idx + 1].startswith("-") else None
        return run_self_test(out_arg)
    return run_app(
        debug="--debug" in args,
        test_mode="--test-mode" in args,
        guest_mode="--guest" in args,
        force_local="--local" in args,
    )


if __name__ == "__main__":
    raise SystemExit(cli_main())
