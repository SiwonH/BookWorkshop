"""Single-instance lock, global app state, and per-book tree manager."""

from __future__ import annotations

import copy
import ctypes
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import uuid
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ALLOWED_SCENE_STATUSES: tuple[str, ...] = ("draft", "revise", "proof", "done")
DEFAULT_SCENE_STATUS = "draft"
DEFAULT_TSA_URLS: tuple[str, ...] = (
    "http://timestamp.digicert.com",
    "https://freetsa.org/tsr",
)
DEFAULT_GITHUB_REPO = "SiwonH/BookWorkshop"
_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_INVALID_FOLDER_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def now_iso() -> str:
    """Return local timezone ISO-8601 timestamp with millisecond precision."""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.tmp_{os.getpid()}_{threading.get_ident()}")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically serialize JSON payload with UTF-8 encoding."""
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, content)


def default_global_dir() -> Path:
    """Return global app state directory (%LOCALAPPDATA%\\BookWorkshop by default)."""
    override = os.environ.get("BOOKWORKSHOP_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app) if local_app else Path.home()
    return (base / "BookWorkshop").resolve()


def default_books_dir() -> Path:
    """Return default books folder (<exe_or_repo_root>/books unless overridden)."""
    override = os.environ.get("BOOKWORKSHOP_BOOKS_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return (Path(sys.executable).resolve().parent / "books").resolve()
    return (Path(__file__).resolve().parent.parent / "books").resolve()


def sanitize_folder_name(title: str, fallback: str = "새_단행본") -> str:
    """Convert an arbitrary book title into a clean Windows-safe folder name."""
    cleaned = _INVALID_FOLDER_CHARS_RE.sub("_", str(title or "")).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)[:80].strip()
    return cleaned or fallback


def allocate_book_dir(base_dir: Path, title: str, *, fallback: str = "새_단행본") -> Path:
    """Choose a fresh non-colliding directory under base_dir for a book title."""
    root = Path(base_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    slug = sanitize_folder_name(title, fallback=fallback)
    candidate = root / slug
    idx = 2
    while candidate.exists():
        candidate = root / f"{slug}_{idx}"
        idx += 1
    return candidate


def export_book_zip(book_dir: Path, editor_store: Any, output_zip: Path) -> dict[str, Any]:
    """Export an entire book directory cleanly (WAL-safe journal.db) into a portable .zip."""
    src_dir = Path(book_dir).resolve()
    dest_zip = Path(output_zip).resolve()
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    if editor_store is not None:
        editor_store.flush_all()

    file_count = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        tmp_db = tmp_dir / "journal.db"
        db_src = src_dir / "journal.db"
        if db_src.is_file():
            with closing(sqlite3.connect(str(db_src), timeout=15.0)) as sconn:
                with closing(sqlite3.connect(str(tmp_db), timeout=15.0)) as dconn:
                    sconn.backup(dconn)

        tmp_zip = dest_zip.with_name(f"{dest_zip.name}.tmp_{os.getpid()}")
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for fname in ("book.json", "notes_cuts.json", "line_indents.json", "editor_prefs.json"):
                    fpath = src_dir / fname
                    if fpath.is_file():
                        zf.write(fpath, arcname=fname)
                        file_count += 1
                if tmp_db.is_file():
                    zf.write(tmp_db, arcname="journal.db")
                    file_count += 1
                for folder_name in ("manuscripts", "proofs", ".trash"):
                    sub = src_dir / folder_name
                    if not sub.is_dir():
                        continue
                    for item in sorted(sub.rglob("*")):
                        if item.is_file():
                            rel = item.relative_to(src_dir).as_posix()
                            zf.write(item, arcname=rel)
                            file_count += 1
            os.replace(tmp_zip, dest_zip)
        finally:
            tmp_zip.unlink(missing_ok=True)

    return {"ok": True, "zip_path": str(dest_zip), "size": dest_zip.stat().st_size, "file_count": file_count}


def import_book_zip(zip_path: Path, target_dir: Path) -> dict[str, Any]:
    """Safely extract a portable book .zip into a fresh target_dir and verify integrity."""
    src_zip = Path(zip_path).resolve()
    if not src_zip.is_file():
        raise FileNotFoundError(f"ZIP 파일을 찾을 수 없습니다: {src_zip}")
    dest = Path(target_dir).resolve()
    if (dest / "book.json").exists():
        raise FileExistsError("대상 폴더에 이미 책 공방이 존재합니다. 비어 있는 새 폴더를 선택하세요.")

    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src_zip, "r") as zf:
        members = zf.infolist()
        names = {m.filename.replace("\\", "/") for m in members if not m.is_dir()}
        if "book.json" not in names:
            raise ValueError("올바른 Leonor 책 묶음(.zip)이 아닙니다: book.json 누락")
        for info in members:
            rel = info.filename.replace("\\", "/")
            if not rel or rel.startswith("/") or ":" in rel.split("/")[0]:
                raise ValueError(f"안전하지 않은 ZIP 경로가 포함되어 있습니다: {info.filename}")
            resolved = (dest / rel).resolve()
            resolved.relative_to(dest)
            if info.is_dir():
                resolved.mkdir(parents=True, exist_ok=True)
            else:
                resolved.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_stream, resolved.open("wb") as dst_stream:
                    while True:
                        chunk = src_stream.read(65536)
                        if not chunk:
                            break
                        dst_stream.write(chunk)

    for sub in ("manuscripts", ".trash", "proofs", "exports"):
        (dest / sub).mkdir(parents=True, exist_ok=True)

    from app.editor_store import EditorStore

    store = EditorStore(dest)
    try:
        integrity = store.verify_journal_integrity()
    finally:
        store.close()
    if not integrity["ok"]:
        raise RuntimeError(f"가져온 책의 해시 체인 검증 실패: {'; '.join(integrity.get('errors', [])[:3])}")

    return {"ok": True, "target_dir": str(dest), "integrity": integrity}


class SingleInstanceLock:
    """Enforces 1-window single-instance execution using Windows Named Mutex + PID file."""

    _ERROR_ALREADY_EXISTS = 183

    def __init__(
        self,
        lock_name: str = "Local\\BookWorkshopLiteSingleInstance",
        lock_file: Path | None = None,
    ) -> None:
        self.lock_name = lock_name
        self.lock_file = lock_file or (default_global_dir() / "app.lock")
        self._mutex_handle: Any = None
        self._posix_fd: int | None = None
        self._acquired = False

    def acquire(self) -> bool:
        if self._acquired:
            return True
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            kernel32.SetLastError(0)
            handle = kernel32.CreateMutexW(None, False, str(self.lock_name))
            last_error = kernel32.GetLastError()
            if not handle:
                return False
            if last_error == self._ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return False
            self._mutex_handle = handle
            self.lock_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                atomic_write_json(
                    self.lock_file,
                    {"pid": os.getpid(), "started_at": now_iso(), "lock_name": self.lock_name},
                )
            except OSError:
                pass
            self._acquired = True
            return True

        import fcntl

        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        payload = (
            json.dumps(
                {"pid": os.getpid(), "started_at": now_iso(), "lock_name": self.lock_name},
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
        except OSError:
            pass
        self._posix_fd = fd
        self._acquired = True
        return True

    def release(self) -> None:
        if not self._acquired:
            return
        if sys.platform == "win32" and self._mutex_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._mutex_handle)
            except Exception:
                pass
            self._mutex_handle = None
        try:
            self.lock_file.unlink(missing_ok=True)
        except OSError:
            pass
        if self._posix_fd is not None:
            fd = self._posix_fd
            self._posix_fd = None
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        self._acquired = False

    @staticmethod
    def focus_existing_window(title_substring: str = "Leonor") -> bool:
        """Bring an already-running Leonor window to the foreground on Windows."""
        if sys.platform != "win32":
            return False
        try:
            user32 = ctypes.windll.user32
            matched_hwnd = None

            @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def _enum_cb(hwnd: int, _lparam: int) -> bool:
                nonlocal matched_hwnd
                if not user32.IsWindowVisible(hwnd):
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if title_substring.lower() in buf.value.lower():
                    matched_hwnd = hwnd
                    return False
                return True

            user32.EnumWindows(_enum_cb, 0)
            if matched_hwnd:
                SW_RESTORE = 9
                user32.ShowWindow(matched_hwnd, SW_RESTORE)
                user32.SetForegroundWindow(matched_hwnd)
                return True
        except Exception:
            return False
        return False


class AppStateStore:
    """Manages global user settings and last-opened book path in %LOCALAPPDATA%\\BookWorkshop."""

    def __init__(self, global_dir: Path | None = None) -> None:
        self.global_dir = (global_dir or default_global_dir()).resolve()
        self.state_path = self.global_dir / "app_state.json"
        self._lock = threading.RLock()

    @staticmethod
    def default_state() -> dict[str, Any]:
        return {
            "schema_version": 1,
            "last_book_path": "",
            "last_scene_by_book": {},
            "recent_books": [],
            "theme": "light",
            "palette": "pink",
            "backup_remote": "Leonor_Backup",
            "library_remote": "서재",
            "sync_library_enabled": False,
            "auto_backup_on_close": True,
            "auto_backup_interval_min": 15,
            "backup_debounce_sec": 15,
            "tsa_enabled": True,
            "tsa_urls": list(DEFAULT_TSA_URLS),
            "github_repo": DEFAULT_GITHUB_REPO,
            "auto_check_updates": True,
            "client_mode": "local",
            "server_url": "",
            "suppress_server_available_banner": False,
            "global_editor_prefs": {
                "font_family": '"Noto Serif KR","Nanum Myeongjo","Batang",serif',
                "font_size": 19.0,
                "line_height": 2.0,
                "indent_mode": "fullwidth",
                "indent_on_enter": True,
                "export_first_line_indent": True,
            },
            "global_text_transforms": [],
        }

    def load(self) -> dict[str, Any]:
        with self._lock:
            state = self.default_state()
            if self.state_path.is_file():
                try:
                    raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        for key, val in raw.items():
                            if key in state:
                                state[key] = val
                except (OSError, json.JSONDecodeError):
                    pass
            if not isinstance(state.get("recent_books"), list):
                state["recent_books"] = []
            if not isinstance(state.get("last_scene_by_book"), dict):
                state["last_scene_by_book"] = {}
            if not isinstance(state.get("tsa_urls"), list) or not state["tsa_urls"]:
                state["tsa_urls"] = list(DEFAULT_TSA_URLS)
            if state.get("client_mode") not in ("local", "server"):
                state["client_mode"] = "local"
            state["server_url"] = str(state.get("server_url") or "").strip()
            state["suppress_server_available_banner"] = bool(state.get("suppress_server_available_banner", False))
            raw_backup = str(state.get("backup_remote") or "").strip()
            migrated_backup = False
            if raw_backup in ("", "BookWorkshop_Backup", "gdrive:BookWorkshop_Backup"):
                state["backup_remote"] = "Leonor_Backup"
                migrated_backup = raw_backup in ("BookWorkshop_Backup", "gdrive:BookWorkshop_Backup")
            if migrated_backup and self.state_path.is_file():
                try:
                    atomic_write_json(self.state_path, state)
                except OSError:
                    pass
            return state

    def save(self, state: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.global_dir.mkdir(parents=True, exist_ok=True)
            merged = self.default_state()
            merged.update(state)
            atomic_write_json(self.state_path, merged)
            return copy.deepcopy(merged)

    def update(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            state = self.load()
            for key, value in kwargs.items():
                if key in state and value is not None:
                    state[key] = value
            return self.save(state)

    def set_last_book(self, book_dir: Path, title: str = "") -> dict[str, Any]:
        with self._lock:
            resolved = str(Path(book_dir).resolve())
            state = self.load()
            state["last_book_path"] = resolved
            recent = [item for item in state.get("recent_books", []) if isinstance(item, dict) and item.get("path") != resolved]
            recent.insert(0, {"path": resolved, "title": title or Path(resolved).name, "opened_at": now_iso()})
            state["recent_books"] = recent[:10]
            return self.save(state)

    def get_last_scene(self, book_dir: Path | None) -> str:
        if not book_dir:
            return ""
        resolved = str(Path(book_dir).resolve())
        state = self.load()
        return str((state.get("last_scene_by_book") or {}).get(resolved) or "")

    def set_last_scene(self, book_dir: Path | None, scene_id: str) -> None:
        if not book_dir or not scene_id:
            return
        with self._lock:
            resolved = str(Path(book_dir).resolve())
            state = self.load()
            mapping = dict(state.get("last_scene_by_book") or {})
            if str(mapping.get(resolved) or "") == str(scene_id):
                return
            mapping[resolved] = str(scene_id)
            if len(mapping) > 30:
                oldest_key = next(iter(mapping))
                mapping.pop(oldest_key, None)
            state["last_scene_by_book"] = mapping
            self.save(state)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class BookManager:
    """Manages one book directory (book.json hierarchy and scene metadata) safely."""

    def __init__(self, book_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.book_dir: Path | None = None
        self._book: dict[str, Any] | None = None
        if book_dir is not None:
            self.load_book(book_dir)

    @property
    def book_json_path(self) -> Path:
        if self.book_dir is None:
            raise RuntimeError("열린 책 공방이 없습니다.")
        return self.book_dir / "book.json"

    def _ensure_loaded(self) -> dict[str, Any]:
        if self.book_dir is None or self._book is None:
            raise RuntimeError("먼저 책 공방을 열거나 새로 만드세요.")
        return self._book

    def _save_book(self) -> dict[str, Any]:
        book = self._ensure_loaded()
        book["updated_at"] = now_iso()
        atomic_write_json(self.book_json_path, book)
        return copy.deepcopy(book)

    def create_book(self, book_dir: Path, title: str, author: str = "") -> dict[str, Any]:
        with self._lock:
            target_dir = Path(book_dir).resolve()
            if (target_dir / "book.json").exists():
                raise FileExistsError("선택한 폴더에 이미 book.json이 존재합니다.")
            clean_title = str(title or "").strip()
            if not clean_title:
                raise ValueError("책 제목을 입력하세요.")

            target_dir.mkdir(parents=True, exist_ok=True)
            for sub in ("manuscripts", ".trash", "proofs", "exports"):
                (target_dir / sub).mkdir(parents=True, exist_ok=True)

            ts = now_iso()
            part_id = _new_id("pt")
            chapter_id = _new_id("ch")
            scene_id = _new_id("sc")

            atomic_write_text(target_dir / "manuscripts" / f"{scene_id}.md", "")

            book_data: dict[str, Any] = {
                "schema_version": 1,
                "id": str(uuid.uuid4()),
                "title": clean_title,
                "author": str(author or "").strip(),
                "subtitle": "",
                "created_at": ts,
                "updated_at": ts,
                "front_matter": {"cover_image": "", "dedication": "", "preface": ""},
                "back_matter": {"afterword": "", "colophon": ""},
                "parts": [
                    {
                        "id": part_id,
                        "title": "1부",
                        "collapsed": False,
                        "chapters": [
                            {
                                "id": chapter_id,
                                "title": "제1장",
                                "collapsed": False,
                                "scenes": [
                                    {
                                        "id": scene_id,
                                        "title": "씬 1",
                                        "status": DEFAULT_SCENE_STATUS,
                                        "created_at": ts,
                                        "updated_at": ts,
                                    }
                                ],
                            }
                        ],
                    }
                ],
                "hold_scenes": [],
            }
            atomic_write_json(target_dir / "book.json", book_data)
            atomic_write_json(target_dir / "notes_cuts.json", {"schema_version": 1, "free_memos": [], "drawer": []})
            atomic_write_json(target_dir / "line_indents.json", {"schema_version": 1, "scenes": {}})
            atomic_write_json(target_dir / "editor_prefs.json", {"schema_version": 1, "prefs": None, "text_transforms": None})

            self.book_dir = target_dir
            self._book = book_data
            return copy.deepcopy(book_data)

    def load_book(self, book_dir: Path) -> dict[str, Any]:
        with self._lock:
            target_dir = Path(book_dir).resolve()
            json_path = target_dir / "book.json"
            if not json_path.is_file():
                raise FileNotFoundError(f"책 공방 파일(book.json)을 찾을 수 없습니다: {target_dir}")
            try:
                raw = json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"book.json을 읽을 수 없습니다: {exc}") from exc
            if not isinstance(raw, dict) or not isinstance(raw.get("parts"), list):
                raise ValueError("올바른 book.json 형식이 아닙니다.")

            raw.setdefault("hold_scenes", [])
            raw.setdefault("front_matter", {"cover_image": "", "dedication": "", "preface": ""})
            raw.setdefault("back_matter", {"afterword": "", "colophon": ""})
            for sub in ("manuscripts", ".trash", "proofs", "exports"):
                (target_dir / sub).mkdir(parents=True, exist_ok=True)

            self.book_dir = target_dir
            self._book = raw
            return copy.deepcopy(raw)

    def get_book(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._ensure_loaded())

    def update_book_meta(
        self,
        *,
        title: str | None = None,
        author: str | None = None,
        subtitle: str | None = None,
        front_matter: dict[str, Any] | None = None,
        back_matter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            book = self._ensure_loaded()
            if title is not None:
                cleaned = str(title).strip()
                if not cleaned:
                    raise ValueError("책 제목은 비워둘 수 없습니다.")
                book["title"] = cleaned
            if author is not None:
                book["author"] = str(author).strip()
            if subtitle is not None:
                book["subtitle"] = str(subtitle).strip()
            if isinstance(front_matter, dict):
                fm = book.setdefault("front_matter", {})
                for key in ("cover_image", "dedication", "preface"):
                    if key in front_matter:
                        fm[key] = str(front_matter[key] or "")
            if isinstance(back_matter, dict):
                bm = book.setdefault("back_matter", {})
                for key in ("afterword", "colophon"):
                    if key in back_matter:
                        bm[key] = str(back_matter[key] or "")
            return self._save_book()

    def _find_part(self, part_id: str) -> dict[str, Any]:
        book = self._ensure_loaded()
        for part in book["parts"]:
            if part["id"] == part_id:
                return part
        raise FileNotFoundError(f"부(Part)를 찾을 수 없습니다: {part_id}")

    def _find_chapter(self, chapter_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        book = self._ensure_loaded()
        for part in book["parts"]:
            for chapter in part["chapters"]:
                if chapter["id"] == chapter_id:
                    return part, chapter
        raise FileNotFoundError(f"장(Chapter)을 찾을 수 없습니다: {chapter_id}")

    def find_scene(self, scene_id: str) -> dict[str, Any] | None:
        with self._lock:
            book = self._ensure_loaded()
            for part in book["parts"]:
                for chapter in part["chapters"]:
                    for scene in chapter["scenes"]:
                        if scene["id"] == scene_id:
                            return {
                                "location": "active",
                                "part_id": part["id"],
                                "part_title": part["title"],
                                "chapter_id": chapter["id"],
                                "chapter_title": chapter["title"],
                                "scene": copy.deepcopy(scene),
                            }
            for scene in book.get("hold_scenes", []):
                if scene["id"] == scene_id:
                    return {
                        "location": "hold",
                        "part_id": None,
                        "part_title": "",
                        "chapter_id": scene.get("original_chapter_id"),
                        "chapter_title": "",
                        "scene": copy.deepcopy(scene),
                    }
            return None

    def all_active_scenes(self) -> list[dict[str, Any]]:
        with self._lock:
            book = self._ensure_loaded()
            result: list[dict[str, Any]] = []
            for part in book["parts"]:
                for chapter in part["chapters"]:
                    for scene in chapter["scenes"]:
                        result.append({
                            "part_id": part["id"],
                            "part_title": part["title"],
                            "chapter_id": chapter["id"],
                            "chapter_title": chapter["title"],
                            "scene_id": scene["id"],
                            "title": scene["title"],
                            "status": scene.get("status", DEFAULT_SCENE_STATUS),
                        })
            return result

    def create_part(self, title: str) -> dict[str, Any]:
        with self._lock:
            book = self._ensure_loaded()
            clean = str(title or "").strip() or f"{len(book['parts']) + 1}부"
            part = {"id": _new_id("pt"), "title": clean, "collapsed": False, "chapters": []}
            book["parts"].append(part)
            self._save_book()
            return copy.deepcopy(part)

    def rename_part(self, part_id: str, title: str) -> dict[str, Any]:
        with self._lock:
            clean = str(title or "").strip()
            if not clean:
                raise ValueError("부 이름을 입력하세요.")
            part = self._find_part(part_id)
            part["title"] = clean
            self._save_book()
            return copy.deepcopy(part)

    def delete_part(self, part_id: str) -> dict[str, Any]:
        with self._lock:
            book = self._ensure_loaded()
            part = self._find_part(part_id)
            if part["chapters"]:
                raise ValueError("하위 장이 남아 있는 부는 삭제할 수 없습니다. 먼저 장을 비우세요.")
            if len(book["parts"]) <= 1:
                raise ValueError("책에는 최소 1개의 부가 남아 있어야 합니다.")
            book["parts"] = [p for p in book["parts"] if p["id"] != part_id]
            return self._save_book()

    def create_chapter(self, part_id: str, title: str) -> dict[str, Any]:
        with self._lock:
            part = self._find_part(part_id)
            clean = str(title or "").strip() or f"제{len(part['chapters']) + 1}장"
            chapter = {"id": _new_id("ch"), "title": clean, "collapsed": False, "scenes": []}
            part["chapters"].append(chapter)
            self._save_book()
            return copy.deepcopy(chapter)

    def rename_chapter(self, chapter_id: str, title: str) -> dict[str, Any]:
        with self._lock:
            clean = str(title or "").strip()
            if not clean:
                raise ValueError("장 이름을 입력하세요.")
            _, chapter = self._find_chapter(chapter_id)
            chapter["title"] = clean
            self._save_book()
            return copy.deepcopy(chapter)

    def delete_chapter(self, chapter_id: str) -> dict[str, Any]:
        with self._lock:
            part, chapter = self._find_chapter(chapter_id)
            if chapter["scenes"]:
                raise ValueError("하위 씬이 남아 있는 장은 삭제할 수 없습니다. 먼저 씬을 이동하거나 휴지통으로 보내세요.")
            part["chapters"] = [c for c in part["chapters"] if c["id"] != chapter_id]
            return self._save_book()

    def create_scene(self, chapter_id: str, title: str = "", initial_content: str = "") -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            _, chapter = self._find_chapter(chapter_id)
            clean = str(title or "").strip() or f"씬 {len(chapter['scenes']) + 1}"
            scene_id = _new_id("sc")
            while (self.book_dir / "manuscripts" / f"{scene_id}.md").exists():
                scene_id = _new_id("sc")
            atomic_write_text(self.book_dir / "manuscripts" / f"{scene_id}.md", initial_content)
            ts = now_iso()
            scene = {
                "id": scene_id,
                "title": clean,
                "status": DEFAULT_SCENE_STATUS,
                "created_at": ts,
                "updated_at": ts,
            }
            chapter["scenes"].append(scene)
            self._save_book()
            return copy.deepcopy(scene)

    def rename_scene(self, scene_id: str, title: str) -> dict[str, Any]:
        with self._lock:
            clean = str(title or "").strip()
            if not clean:
                raise ValueError("씬 이름을 입력하세요.")
            book = self._ensure_loaded()
            for part in book["parts"]:
                for chapter in part["chapters"]:
                    for scene in chapter["scenes"]:
                        if scene["id"] == scene_id:
                            scene["title"] = clean
                            scene["updated_at"] = now_iso()
                            self._save_book()
                            return copy.deepcopy(scene)
            for scene in book.get("hold_scenes", []):
                if scene["id"] == scene_id:
                    scene["title"] = clean
                    scene["updated_at"] = now_iso()
                    self._save_book()
                    return copy.deepcopy(scene)
            raise FileNotFoundError(f"씬을 찾을 수 없습니다: {scene_id}")

    def update_scene_status(self, scene_id: str, status: str) -> dict[str, Any]:
        with self._lock:
            clean_status = str(status or "").strip()
            if clean_status not in ALLOWED_SCENE_STATUSES:
                raise ValueError(f"유효하지 않은 씬 상태입니다: {clean_status}")
            book = self._ensure_loaded()
            for part in book["parts"]:
                for chapter in part["chapters"]:
                    for scene in chapter["scenes"]:
                        if scene["id"] == scene_id:
                            scene["status"] = clean_status
                            scene["updated_at"] = now_iso()
                            self._save_book()
                            return copy.deepcopy(scene)
            for scene in book.get("hold_scenes", []):
                if scene["id"] == scene_id:
                    scene["status"] = clean_status
                    scene["updated_at"] = now_iso()
                    self._save_book()
                    return copy.deepcopy(scene)
            raise FileNotFoundError(f"씬을 찾을 수 없습니다: {scene_id}")

    def move_scene_to_hold(self, scene_id: str) -> dict[str, Any]:
        with self._lock:
            book = self._ensure_loaded()
            for part in book["parts"]:
                for chapter in part["chapters"]:
                    for idx, scene in enumerate(chapter["scenes"]):
                        if scene["id"] == scene_id:
                            removed = chapter["scenes"].pop(idx)
                            removed["original_chapter_id"] = chapter["id"]
                            removed["moved_at"] = now_iso()
                            book.setdefault("hold_scenes", []).append(removed)
                            self._save_book()
                            return copy.deepcopy(removed)
            raise FileNotFoundError(f"활성 목차에서 씬을 찾을 수 없습니다: {scene_id}")

    def restore_scene_from_hold(self, scene_id: str, target_chapter_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            book = self._ensure_loaded()
            holds = book.get("hold_scenes", [])
            found_idx = next((i for i, item in enumerate(holds) if item["id"] == scene_id), -1)
            if found_idx == -1:
                raise FileNotFoundError(f"보류함에서 씬을 찾을 수 없습니다: {scene_id}")
            scene = holds.pop(found_idx)
            dest_id = target_chapter_id or scene.get("original_chapter_id")
            dest_chapter = None
            if dest_id:
                try:
                    _, dest_chapter = self._find_chapter(dest_id)
                except FileNotFoundError:
                    dest_chapter = None
            if dest_chapter is None:
                for part in book["parts"]:
                    if part["chapters"]:
                        dest_chapter = part["chapters"][0]
                        break
            if dest_chapter is None:
                if not book["parts"]:
                    raise RuntimeError("씬을 복구할 부/장이 없습니다.")
                dest_chapter = {"id": _new_id("ch"), "title": "제1장", "collapsed": False, "scenes": []}
                book["parts"][0]["chapters"].append(dest_chapter)
            scene.pop("original_chapter_id", None)
            scene.pop("moved_at", None)
            scene["updated_at"] = now_iso()
            dest_chapter["scenes"].append(scene)
            self._save_book()
            return {"chapter_id": dest_chapter["id"], "scene": copy.deepcopy(scene)}

    def remove_scene_from_tree(self, scene_id: str) -> dict[str, Any] | None:
        """Remove scene metadata from active tree or hold_scenes (used when moving to trash)."""
        with self._lock:
            book = self._ensure_loaded()
            for part in book["parts"]:
                for chapter in part["chapters"]:
                    for idx, scene in enumerate(chapter["scenes"]):
                        if scene["id"] == scene_id:
                            removed = chapter["scenes"].pop(idx)
                            self._save_book()
                            return {"location": "active", "chapter_id": chapter["id"], "scene": copy.deepcopy(removed)}
            holds = book.get("hold_scenes", [])
            for idx, scene in enumerate(holds):
                if scene["id"] == scene_id:
                    removed = holds.pop(idx)
                    self._save_book()
                    return {
                        "location": "hold",
                        "chapter_id": removed.get("original_chapter_id"),
                        "scene": copy.deepcopy(removed),
                    }
            return None

    def reinsert_scene_into_tree(self, scene_meta: dict[str, Any], chapter_id: str | None = None) -> dict[str, Any]:
        """Reinsert scene metadata into target chapter (or first available chapter) after trash restore."""
        with self._lock:
            book = self._ensure_loaded()
            scene_id = str(scene_meta.get("id") or "")
            if not _ID_SAFE_RE.match(scene_id):
                raise ValueError("유효하지 않은 씬 ID입니다.")
            if self.find_scene(scene_id) is not None:
                raise FileExistsError(f"목차에 동일한 씬 ID가 이미 존재합니다: {scene_id}")

            dest_chapter = None
            if chapter_id:
                try:
                    _, dest_chapter = self._find_chapter(chapter_id)
                except FileNotFoundError:
                    dest_chapter = None
            if dest_chapter is None:
                for part in book["parts"]:
                    if part["chapters"]:
                        dest_chapter = part["chapters"][0]
                        break
            if dest_chapter is None:
                if not book["parts"]:
                    book["parts"].append({"id": _new_id("pt"), "title": "1부", "collapsed": False, "chapters": []})
                dest_chapter = {"id": _new_id("ch"), "title": "제1장", "collapsed": False, "scenes": []}
                book["parts"][0]["chapters"].append(dest_chapter)

            clean_scene = {
                "id": scene_id,
                "title": str(scene_meta.get("title") or "복원된 씬"),
                "status": scene_meta.get("status") if scene_meta.get("status") in ALLOWED_SCENE_STATUSES else DEFAULT_SCENE_STATUS,
                "created_at": str(scene_meta.get("created_at") or now_iso()),
                "updated_at": now_iso(),
            }
            dest_chapter["scenes"].append(clean_scene)
            self._save_book()
            return {"chapter_id": dest_chapter["id"], "scene": copy.deepcopy(clean_scene)}

    def reorder_tree(self, parts_order: list[dict[str, Any]]) -> dict[str, Any]:
        """Reorder parts, chapters, and scenes strictly preserving the exact ID sets."""
        with self._lock:
            book = self._ensure_loaded()
            if not isinstance(parts_order, list):
                raise ValueError("정렬 데이터 형식이 올바르지 않습니다.")

            existing_parts = {p["id"]: p for p in book["parts"]}
            existing_chapters: dict[str, dict[str, Any]] = {}
            existing_scenes: dict[str, dict[str, Any]] = {}
            for p in book["parts"]:
                for ch in p["chapters"]:
                    existing_chapters[ch["id"]] = ch
                    for sc in ch["scenes"]:
                        existing_scenes[sc["id"]] = sc

            req_part_ids: list[str] = []
            req_chapter_ids: list[str] = []
            req_scene_ids: list[str] = []
            new_parts: list[dict[str, Any]] = []

            for p_item in parts_order:
                if not isinstance(p_item, dict):
                    raise ValueError("부 정렬 항목이 올바르지 않습니다.")
                pid = str(p_item.get("id") or "")
                if pid not in existing_parts:
                    raise ValueError(f"알 수 없는 부 ID입니다: {pid}")
                req_part_ids.append(pid)
                orig_part = existing_parts[pid]
                new_chapters: list[dict[str, Any]] = []
                for c_item in p_item.get("chapters", []):
                    if not isinstance(c_item, dict):
                        raise ValueError("장 정렬 항목이 올바르지 않습니다.")
                    cid = str(c_item.get("id") or "")
                    if cid not in existing_chapters:
                        raise ValueError(f"알 수 없는 장 ID입니다: {cid}")
                    req_chapter_ids.append(cid)
                    orig_ch = existing_chapters[cid]
                    new_scenes: list[dict[str, Any]] = []
                    for s_item in c_item.get("scenes", []):
                        sid = str(s_item.get("id") if isinstance(s_item, dict) else s_item or "")
                        if sid not in existing_scenes:
                            raise ValueError(f"알 수 없는 씬 ID입니다: {sid}")
                        req_scene_ids.append(sid)
                        new_scenes.append(existing_scenes[sid])
                    new_chapters.append({
                        "id": orig_ch["id"],
                        "title": orig_ch["title"],
                        "collapsed": bool(c_item.get("collapsed", orig_ch.get("collapsed", False))),
                        "scenes": new_scenes,
                    })
                new_parts.append({
                    "id": orig_part["id"],
                    "title": orig_part["title"],
                    "collapsed": bool(p_item.get("collapsed", orig_part.get("collapsed", False))),
                    "chapters": new_chapters,
                })

            if len(req_part_ids) != len(set(req_part_ids)) or set(req_part_ids) != set(existing_parts):
                raise ValueError("부 목록이 현재 책과 일치하지 않습니다.")
            if len(req_chapter_ids) != len(set(req_chapter_ids)) or set(req_chapter_ids) != set(existing_chapters):
                raise ValueError("장 목록이 현재 책과 일치하지 않습니다.")
            if len(req_scene_ids) != len(set(req_scene_ids)) or set(req_scene_ids) != set(existing_scenes):
                raise ValueError("활성 씬 목록이 현재 책과 일치하지 않습니다.")

            book["parts"] = new_parts
            return self._save_book()
