"""Core storage engine: SQLite WAL hash-chained journal, checkpoints, snapshots, trash, and atomic .md writes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.book_manager import atomic_write_json, atomic_write_text, now_iso
from app.korean_tools import count_text_metrics

GENESIS_CHAIN_HASH = "0" * 64
CHECKPOINT_INTERVAL = 200
MAX_DOCUMENT_CHARS = 5_000_000
MAX_LAYOUT_LINES = 200_000
MAX_TEXT_TRANSFORM_RULES = 100
ALLOWED_INDENT_MODES = frozenset({"none", "fullwidth", "tab", "spaces2", "spaces4"})
ALLOWED_SNAPSHOT_TRIGGERS = frozenset({"milestone", "before_restore", "before_replace", "before_trash"})
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
SCENE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")

DEFAULT_EDITOR_PREFS: dict[str, Any] = {
    "font_family": '"Noto Serif KR","Nanum Myeongjo","Batang",serif',
    "font_size": 19.0,
    "line_height": 2.0,
    "indent_mode": "fullwidth",
    "indent_on_enter": True,
    "export_first_line_indent": True,
}


def text_hash(content: str) -> str:
    """Return SHA-256 hex digest of UTF-8 text."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def compute_chain_hash(
    prev_chain_hash: str,
    scene_id: str,
    revision: int,
    event_type: str,
    start_offset: int,
    delete_count: int,
    deleted_text: str,
    insert_text: str,
    content_hash: str,
    created_at: str,
) -> str:
    """Compute tamper-evident SHA-256 chain hash linking this journal row to the previous one."""
    payload = json.dumps(
        [
            prev_chain_hash,
            scene_id,
            int(revision),
            event_type,
            int(start_offset),
            int(delete_count),
            deleted_text,
            insert_text,
            content_hash,
            created_at,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class EditorStore:
    """Per-book storage manager for scenes, hash-chained journal, checkpoints, snapshots, and prefs."""

    def __init__(self, book_dir: Path, snapshot_delay: float = 0.6) -> None:
        self.book_dir = Path(book_dir).resolve()
        self.db_path = self.book_dir / "journal.db"
        self.manuscripts_dir = self.book_dir / "manuscripts"
        self.trash_dir = self.book_dir / ".trash"
        self.notes_cuts_path = self.book_dir / "notes_cuts.json"
        self.line_indents_path = self.book_dir / "line_indents.json"
        self.editor_prefs_path = self.book_dir / "editor_prefs.json"
        self.snapshot_delay = float(snapshot_delay)

        self._db_write_lock = threading.RLock()
        self._locks_guard = threading.Lock()
        self._scene_locks: dict[str, threading.RLock] = {}
        self._timers_guard = threading.Lock()
        self._timers: dict[str, threading.Timer] = {}
        self.on_disk_flush: Any = None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def close(self) -> None:
        """Flush pending changes and cancel background timers cleanly."""
        self.flush_all()

    def _lock_for(self, scene_id: str) -> threading.RLock:
        with self._locks_guard:
            return self._scene_locks.setdefault(scene_id, threading.RLock())

    def initialize(self) -> None:
        self.book_dir.mkdir(parents=True, exist_ok=True)
        self.manuscripts_dir.mkdir(parents=True, exist_ok=True)
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        with self._db_write_lock, self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    scene_id TEXT PRIMARY KEY,
                    content TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    disk_revision INTEGER NOT NULL,
                    disk_hash TEXT NOT NULL,
                    disk_updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS journal (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scene_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    start_offset INTEGER NOT NULL DEFAULT 0,
                    delete_count INTEGER NOT NULL DEFAULT 0,
                    deleted_text TEXT NOT NULL DEFAULT '',
                    insert_text TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL,
                    prev_chain_hash TEXT NOT NULL,
                    chain_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_journal_scene
                    ON journal(scene_id, id);
                CREATE INDEX IF NOT EXISTS idx_journal_created
                    ON journal(created_at);

                CREATE TABLE IF NOT EXISTS checkpoints (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scene_id TEXT NOT NULL,
                    journal_id INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_checkpoints_scene
                    ON checkpoints(scene_id, journal_id);

                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scene_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    trigger TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_scene
                    ON snapshots(scene_id, id DESC);

                CREATE TABLE IF NOT EXISTS trash (
                    id TEXT PRIMARY KEY,
                    scene_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    chapter_id TEXT,
                    status TEXT NOT NULL DEFAULT 'draft',
                    trash_path TEXT NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    document_revision INTEGER NOT NULL,
                    deleted_at TEXT NOT NULL,
                    restored_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_trash_active
                    ON trash(restored_at, deleted_at DESC);
                """
            )

    def scene_file_path(self, scene_id: str) -> Path:
        clean = str(scene_id or "").strip()
        if not SCENE_ID_RE.match(clean):
            raise ValueError(f"유효하지 않은 씬 ID입니다: {scene_id}")
        candidate = (self.manuscripts_dir / f"{clean}.md").resolve()
        candidate.relative_to(self.manuscripts_dir.resolve())
        return candidate

    def _row(self, scene_id: str) -> sqlite3.Row | None:
        with self._session() as conn:
            return conn.execute("SELECT * FROM documents WHERE scene_id=?", (scene_id,)).fetchone()

    @staticmethod
    def _public_row(row: sqlite3.Row | None, *, recovered: bool = False) -> dict[str, Any]:
        if row is None:
            raise RuntimeError("씬 상태를 읽지 못했습니다.")
        content = str(row["content"])
        return {
            "scene_id": str(row["scene_id"]),
            "content": content,
            "revision": int(row["revision"]),
            "content_hash": str(row["content_hash"]),
            "updated_at": str(row["updated_at"]),
            "disk_revision": int(row["disk_revision"]),
            "disk_hash": str(row["disk_hash"]),
            "disk_updated_at": row["disk_updated_at"],
            "dirty": int(row["revision"]) > int(row["disk_revision"]),
            "recovered_from_journal": recovered,
            "metrics": count_text_metrics(content),
        }

    def _insert_journal_locked(
        self,
        conn: sqlite3.Connection,
        *,
        scene_id: str,
        revision: int,
        event_type: str,
        start_offset: int,
        delete_count: int,
        deleted_text: str,
        insert_text: str,
        content_hash: str,
        created_at: str,
    ) -> int:
        prev_row = conn.execute("SELECT chain_hash FROM journal ORDER BY id DESC LIMIT 1").fetchone()
        prev_chain = str(prev_row["chain_hash"]) if prev_row is not None else GENESIS_CHAIN_HASH
        chain_hash = compute_chain_hash(
            prev_chain,
            scene_id,
            revision,
            event_type,
            start_offset,
            delete_count,
            deleted_text,
            insert_text,
            content_hash,
            created_at,
        )
        cur = conn.execute(
            """
            INSERT INTO journal(
                scene_id, revision, event_type, start_offset, delete_count,
                deleted_text, insert_text, content_hash, prev_chain_hash, chain_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scene_id,
                int(revision),
                event_type,
                int(start_offset),
                int(delete_count),
                deleted_text,
                insert_text,
                content_hash,
                prev_chain,
                chain_hash,
                created_at,
            ),
        )
        return int(cur.lastrowid)

    def _insert_checkpoint_locked(
        self,
        conn: sqlite3.Connection,
        *,
        scene_id: str,
        journal_id: int,
        revision: int,
        content: str,
        content_hash: str,
        created_at: str,
    ) -> None:
        exists = conn.execute(
            "SELECT 1 FROM checkpoints WHERE scene_id=? AND journal_id=?",
            (scene_id, int(journal_id)),
        ).fetchone()
        if exists is None:
            conn.execute(
                """
                INSERT INTO checkpoints(scene_id, journal_id, revision, content, content_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (scene_id, int(journal_id), int(revision), content, content_hash, created_at),
            )

    def ensure_scene(self, scene_id: str) -> dict[str, Any]:
        file_path = self.scene_file_path(scene_id)
        if not file_path.is_file():
            raise FileNotFoundError(f"원고 파일을 찾을 수 없습니다: {file_path.name}")

        lock = self._lock_for(scene_id)
        with lock:
            disk_content = file_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            disk_hash = text_hash(disk_content)
            row = self._row(scene_id)

            if row is None:
                ts = now_iso()
                with self._db_write_lock, self._session() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    existing_again = conn.execute("SELECT * FROM documents WHERE scene_id=?", (scene_id,)).fetchone()
                    if existing_again is None:
                        conn.execute(
                            """
                            INSERT INTO documents(
                                scene_id, content, revision, content_hash, updated_at,
                                disk_revision, disk_hash, disk_updated_at
                            ) VALUES (?, ?, 0, ?, ?, 0, ?, ?)
                            """,
                            (scene_id, disk_content, disk_hash, ts, disk_hash, ts),
                        )
                        jid = self._insert_journal_locked(
                            conn,
                            scene_id=scene_id,
                            revision=0,
                            event_type="open",
                            start_offset=0,
                            delete_count=0,
                            deleted_text="",
                            insert_text="",
                            content_hash=disk_hash,
                            created_at=ts,
                        )
                        self._insert_checkpoint_locked(
                            conn,
                            scene_id=scene_id,
                            journal_id=jid,
                            revision=0,
                            content=disk_content,
                            content_hash=disk_hash,
                            created_at=ts,
                        )
                    conn.commit()
                return self._public_row(self._row(scene_id), recovered=False)

            if int(row["revision"]) > int(row["disk_revision"]):
                self.schedule_flush(scene_id)
                return self._public_row(row, recovered=True)

            if disk_hash != str(row["disk_hash"]):
                ts = now_iso()
                old_content = str(row["content"])
                new_revision = int(row["revision"]) + 1
                with self._db_write_lock, self._session() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        UPDATE documents
                        SET content=?, revision=?, content_hash=?, updated_at=?,
                            disk_revision=?, disk_hash=?, disk_updated_at=?
                        WHERE scene_id=?
                        """,
                        (disk_content, new_revision, disk_hash, ts, new_revision, disk_hash, ts, scene_id),
                    )
                    jid = self._insert_journal_locked(
                        conn,
                        scene_id=scene_id,
                        revision=new_revision,
                        event_type="external_reload",
                        start_offset=0,
                        delete_count=len(old_content),
                        deleted_text=old_content,
                        insert_text=disk_content,
                        content_hash=disk_hash,
                        created_at=ts,
                    )
                    self._insert_checkpoint_locked(
                        conn,
                        scene_id=scene_id,
                        journal_id=jid,
                        revision=new_revision,
                        content=disk_content,
                        content_hash=disk_hash,
                        created_at=ts,
                    )
                    conn.commit()
                return self._public_row(self._row(scene_id), recovered=False)

            return self._public_row(row, recovered=False)

    def apply_operation(
        self,
        *,
        scene_id: str,
        base_revision: int,
        start_offset: int,
        delete_count: int,
        insert_text: str,
        event_type: str = "input",
    ) -> dict[str, Any]:
        if event_type not in {"input", "restore", "replace_all"}:
            raise ValueError(f"허용되지 않는 연산 유형입니다: {event_type}")
        self.ensure_scene(scene_id)
        lock = self._lock_for(scene_id)
        with lock:
            row = self._row(scene_id)
            if row is None:
                raise FileNotFoundError("씬 상태를 찾을 수 없습니다.")
            current_revision = int(row["revision"])
            if int(base_revision) != current_revision:
                return {"conflict": True, "state": self._public_row(row)}

            content = str(row["content"])
            start = int(start_offset)
            del_c = int(delete_count)
            ins = str(insert_text or "").replace("\r\n", "\n").replace("\r", "\n")

            if start < 0 or del_c < 0 or start > len(content):
                raise ValueError("잘못된 편집 시작 위치입니다.")
            if start + del_c > len(content):
                raise ValueError("삭제 범위가 원고 길이를 벗어났습니다.")

            deleted_text = content[start : start + del_c]
            new_content = content[:start] + ins + content[start + del_c :]
            if len(new_content) > MAX_DOCUMENT_CHARS:
                raise ValueError("원고가 허용된 최대 글자 수를 초과했습니다.")
            if new_content == content:
                return {"conflict": False, "noop": True, "state": self._public_row(row)}

            new_revision = current_revision + 1
            digest = text_hash(new_content)
            ts = now_iso()

            with self._db_write_lock, self._session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE documents
                    SET content=?, revision=?, content_hash=?, updated_at=?
                    WHERE scene_id=?
                    """,
                    (new_content, new_revision, digest, ts, scene_id),
                )
                jid = self._insert_journal_locked(
                    conn,
                    scene_id=scene_id,
                    revision=new_revision,
                    event_type=event_type,
                    start_offset=start,
                    delete_count=del_c,
                    deleted_text=deleted_text,
                    insert_text=ins,
                    content_hash=digest,
                    created_at=ts,
                )
                op_count = int(conn.execute("SELECT COUNT(*) FROM journal WHERE scene_id=?", (scene_id,)).fetchone()[0])
                if event_type in {"restore", "replace_all"} or (op_count % CHECKPOINT_INTERVAL == 0):
                    self._insert_checkpoint_locked(
                        conn,
                        scene_id=scene_id,
                        journal_id=jid,
                        revision=new_revision,
                        content=new_content,
                        content_hash=digest,
                        created_at=ts,
                    )
                conn.commit()

            self.schedule_flush(scene_id)
            return {"conflict": False, "noop": False, "state": self._public_row(self._row(scene_id))}

    def schedule_flush(self, scene_id: str) -> None:
        with self._timers_guard:
            prev = self._timers.get(scene_id)
            if prev is not None:
                prev.cancel()
            timer = threading.Timer(self.snapshot_delay, self._timer_flush, args=(scene_id,))
            timer.daemon = True
            self._timers[scene_id] = timer
            timer.start()

    def _timer_flush(self, scene_id: str) -> None:
        try:
            self.flush_scene(scene_id)
        except Exception:
            pass
        finally:
            with self._timers_guard:
                if self._timers.get(scene_id) is threading.current_thread():
                    self._timers.pop(scene_id, None)

    def _cancel_timer(self, scene_id: str) -> None:
        with self._timers_guard:
            timer = self._timers.pop(scene_id, None)
        if timer is not None:
            timer.cancel()

    def flush_scene(self, scene_id: str) -> dict[str, Any]:
        file_path = self.scene_file_path(scene_id)
        lock = self._lock_for(scene_id)
        with lock:
            row = self._row(scene_id)
            if row is None:
                raise FileNotFoundError("씬 상태를 찾을 수 없습니다.")
            if int(row["revision"]) <= int(row["disk_revision"]) and file_path.is_file():
                return self._public_row(row)

            content = str(row["content"])
            atomic_write_text(file_path, content)
            digest = text_hash(content)
            ts = now_iso()
            with self._db_write_lock, self._session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE documents
                    SET disk_revision=?, disk_hash=?, disk_updated_at=?
                    WHERE scene_id=?
                    """,
                    (int(row["revision"]), digest, ts, scene_id),
                )
                conn.commit()
            updated = self._public_row(self._row(scene_id))
        if self.on_disk_flush is not None:
            try:
                self.on_disk_flush(scene_id)
            except Exception:
                pass
        return updated

    def flush_all(self) -> int:
        with self._timers_guard:
            timers = list(self._timers.values())
            self._timers.clear()
        for t in timers:
            t.cancel()

        with self._session() as conn:
            dirty_rows = conn.execute("SELECT scene_id FROM documents WHERE revision > disk_revision").fetchall()
        flushed = 0
        for r in dirty_rows:
            sid = str(r["scene_id"])
            try:
                self.flush_scene(sid)
                flushed += 1
            except Exception:
                continue
        return flushed

    def create_snapshot(self, scene_id: str, trigger: str, label: str = "") -> dict[str, Any]:
        if trigger not in ALLOWED_SNAPSHOT_TRIGGERS:
            raise ValueError(f"허용되지 않는 스냅샷 유형입니다: {trigger}")
        self.ensure_scene(scene_id)
        lock = self._lock_for(scene_id)
        with lock:
            row = self._row(scene_id)
            if row is None:
                raise FileNotFoundError("씬 상태를 찾을 수 없습니다.")
            content = str(row["content"])
            digest = text_hash(content)
            ts = now_iso()
            clean_label = str(label or "").strip()[:120]
            with self._db_write_lock, self._session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    INSERT INTO snapshots(scene_id, revision, trigger, label, content, content_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (scene_id, int(row["revision"]), trigger, clean_label, content, digest, ts),
                )
                snap_id = int(cur.lastrowid)
                conn.commit()
            return self.get_snapshot(snap_id, include_content=False)

    @staticmethod
    def _public_snapshot(row: sqlite3.Row, include_content: bool = False) -> dict[str, Any]:
        content = str(row["content"])
        payload: dict[str, Any] = {
            "id": int(row["id"]),
            "scene_id": str(row["scene_id"]),
            "revision": int(row["revision"]),
            "trigger": str(row["trigger"]),
            "label": str(row["label"] or ""),
            "content_hash": str(row["content_hash"]),
            "created_at": str(row["created_at"]),
            "metrics": count_text_metrics(content),
        }
        if include_content:
            payload["content"] = content
        return payload

    def list_snapshots(self, scene_id: str, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM snapshots WHERE scene_id=? ORDER BY id DESC LIMIT ?",
                (scene_id, limit),
            ).fetchall()
        return [self._public_snapshot(r, include_content=False) for r in rows]

    def get_snapshot(self, snapshot_id: int, include_content: bool = True) -> dict[str, Any]:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM snapshots WHERE id=?", (int(snapshot_id),)).fetchone()
        if row is None:
            raise FileNotFoundError("스냅샷을 찾을 수 없습니다.")
        return self._public_snapshot(row, include_content=include_content)

    def restore_content(self, scene_id: str, target_content: str, trigger_label: str = "") -> dict[str, Any]:
        """Non-destructive restore: saves before_restore snapshot and appends restore op to journal."""
        self.ensure_scene(scene_id)
        normalized = str(target_content or "").replace("\r\n", "\n").replace("\r", "\n")
        lock = self._lock_for(scene_id)
        with lock:
            row = self._row(scene_id)
            if row is None:
                raise FileNotFoundError("씬 상태를 찾을 수 없습니다.")
            current_content = str(row["content"])
            if normalized == current_content:
                return self._public_row(row)
            self.create_snapshot(scene_id, "before_restore", label=trigger_label)
            res = self.apply_operation(
                scene_id=scene_id,
                base_revision=int(row["revision"]),
                start_offset=0,
                delete_count=len(current_content),
                insert_text=normalized,
                event_type="restore",
            )
            if res.get("conflict"):
                raise RuntimeError("복원 중 리비전 충돌이 발생했습니다.")
            return self.flush_scene(scene_id)

    def replace_scene_content(self, scene_id: str, new_content: str, label: str = "") -> dict[str, Any]:
        """Save before_replace snapshot, record replace_all journal op, and flush immediately."""
        self.ensure_scene(scene_id)
        normalized = str(new_content or "").replace("\r\n", "\n").replace("\r", "\n")
        lock = self._lock_for(scene_id)
        with lock:
            row = self._row(scene_id)
            if row is None:
                raise FileNotFoundError("씬 상태를 찾을 수 없습니다.")
            current_content = str(row["content"])
            if normalized == current_content:
                return self._public_row(row)
            self.create_snapshot(scene_id, "before_replace", label=label)
            res = self.apply_operation(
                scene_id=scene_id,
                base_revision=int(row["revision"]),
                start_offset=0,
                delete_count=len(current_content),
                insert_text=normalized,
                event_type="replace_all",
            )
            if res.get("conflict"):
                raise RuntimeError("일괄 치환 중 리비전 충돌이 발생했습니다.")
            return self.flush_scene(scene_id)

    @staticmethod
    def _public_trash(row: sqlite3.Row) -> dict[str, Any]:
        content = str(row["content"])
        return {
            "id": str(row["id"]),
            "scene_id": str(row["scene_id"]),
            "title": str(row["title"]),
            "chapter_id": row["chapter_id"],
            "status": str(row["status"] or "draft"),
            "trash_path": str(row["trash_path"]),
            "content_hash": str(row["content_hash"]),
            "document_revision": int(row["document_revision"]),
            "deleted_at": str(row["deleted_at"]),
            "restored_at": row["restored_at"],
            "metrics": count_text_metrics(content),
        }

    def list_trash(self) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM trash WHERE restored_at IS NULL ORDER BY deleted_at DESC").fetchall()
        return [self._public_trash(r) for r in rows]

    def trash_scene(
        self,
        scene_id: str,
        *,
        title: str,
        chapter_id: str | None = None,
        status: str = "draft",
    ) -> dict[str, Any]:
        self.ensure_scene(scene_id)
        self._cancel_timer(scene_id)
        self.flush_scene(scene_id)
        self.create_snapshot(scene_id, "before_trash", label=title)

        file_path = self.scene_file_path(scene_id)
        if not file_path.is_file():
            raise FileNotFoundError("삭제할 원고 파일을 찾을 수 없습니다.")

        lock = self._lock_for(scene_id)
        with lock:
            row = self._row(scene_id)
            if row is None:
                raise FileNotFoundError("씬 상태를 찾을 수 없습니다.")
            trash_id = f"{datetime.now().strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(6)}"
            rel_trash = Path(trash_id) / f"{scene_id}.md"
            target = (self.trash_dir / rel_trash).resolve()
            target.relative_to(self.trash_dir.resolve())
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(file_path, target)

            ts = now_iso()
            try:
                with self._db_write_lock, self._session() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        INSERT INTO trash(
                            id, scene_id, title, chapter_id, status, trash_path,
                            content, content_hash, document_revision, deleted_at, restored_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                        """,
                        (
                            trash_id,
                            scene_id,
                            str(title or "제목 없음"),
                            chapter_id,
                            str(status or "draft"),
                            rel_trash.as_posix(),
                            str(row["content"]),
                            str(row["content_hash"]),
                            int(row["revision"]),
                            ts,
                        ),
                    )
                    self._insert_journal_locked(
                        conn,
                        scene_id=scene_id,
                        revision=int(row["revision"]),
                        event_type="trash",
                        start_offset=0,
                        delete_count=0,
                        deleted_text="",
                        insert_text="",
                        content_hash=str(row["content_hash"]),
                        created_at=ts,
                    )
                    conn.execute("DELETE FROM documents WHERE scene_id=?", (scene_id,))
                    conn.commit()
            except Exception:
                os.replace(target, file_path)
                raise

        with self._session() as conn:
            trash_row = conn.execute("SELECT * FROM trash WHERE id=?", (trash_id,)).fetchone()
        return self._public_trash(trash_row)

    def restore_trash(self, trash_id: str) -> dict[str, Any]:
        with self._session() as conn:
            trash_row = conn.execute("SELECT * FROM trash WHERE id=? AND restored_at IS NULL", (trash_id,)).fetchone()
        if trash_row is None:
            raise FileNotFoundError("복구할 휴지통 항목을 찾을 수 없습니다.")

        scene_id = str(trash_row["scene_id"])
        dest = self.scene_file_path(scene_id)
        if dest.exists():
            raise FileExistsError("같은 씬 파일이 이미 존재하여 덮어쓰지 않았습니다.")

        content = str(trash_row["content"])
        digest = text_hash(content)
        new_revision = int(trash_row["document_revision"]) + 1
        ts = now_iso()
        source = (self.trash_dir / str(trash_row["trash_path"])).resolve()

        lock = self._lock_for(scene_id)
        with lock:
            atomic_write_text(dest, content)
            try:
                with self._db_write_lock, self._session() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        INSERT INTO documents(
                            scene_id, content, revision, content_hash, updated_at,
                            disk_revision, disk_hash, disk_updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (scene_id, content, new_revision, digest, ts, new_revision, digest, ts),
                    )
                    jid = self._insert_journal_locked(
                        conn,
                        scene_id=scene_id,
                        revision=new_revision,
                        event_type="trash_restore",
                        start_offset=0,
                        delete_count=0,
                        deleted_text="",
                        insert_text="",
                        content_hash=digest,
                        created_at=ts,
                    )
                    self._insert_checkpoint_locked(
                        conn,
                        scene_id=scene_id,
                        journal_id=jid,
                        revision=new_revision,
                        content=content,
                        content_hash=digest,
                        created_at=ts,
                    )
                    conn.execute("UPDATE trash SET restored_at=? WHERE id=?", (ts, trash_id))
                    conn.commit()
            except Exception:
                dest.unlink(missing_ok=True)
                raise

        try:
            source.unlink(missing_ok=True)
            if source.parent != self.trash_dir and source.parent.exists() and not any(source.parent.iterdir()):
                source.parent.rmdir()
        except OSError:
            pass

        return {
            "trash": {**self._public_trash(trash_row), "restored_at": ts},
            "document": self._public_row(self._row(scene_id)),
        }

    def verify_journal_integrity(self) -> dict[str, Any]:
        """Verify SQLite integrity, full hash-chain continuity, and per-scene forward replay."""
        errors: list[str] = []
        with self._session() as conn:
            sqlite_check = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
            if sqlite_check.lower() != "ok":
                errors.append(f"SQLite 무결성 검사 실패: {sqlite_check}")

            journal_rows = conn.execute("SELECT * FROM journal ORDER BY id ASC").fetchall()
            checkpoints_by_jid = {
                int(r["journal_id"]): r
                for r in conn.execute("SELECT * FROM checkpoints").fetchall()
            }
            docs_by_sid = {
                str(r["scene_id"]): r
                for r in conn.execute("SELECT * FROM documents").fetchall()
            }

        expected_prev = GENESIS_CHAIN_HASH
        chain_valid = True
        replay_valid = True
        scene_buffers: dict[str, str] = {}
        active_scenes: set[str] = set()
        latest_chain_hash = GENESIS_CHAIN_HASH

        for row in journal_rows:
            jid = int(row["id"])
            sid = str(row["scene_id"])
            etype = str(row["event_type"])
            rev = int(row["revision"])
            off = int(row["start_offset"] or 0)
            del_c = int(row["delete_count"] or 0)
            del_txt = str(row["deleted_text"] or "")
            ins_txt = str(row["insert_text"] or "")
            chash = str(row["content_hash"])
            created_at = str(row["created_at"])

            if str(row["prev_chain_hash"]) != expected_prev:
                chain_valid = False
                errors.append(f"저널 #{jid}: prev_chain_hash 불일치 (해시 체인 끊김)")

            recomputed = compute_chain_hash(
                str(row["prev_chain_hash"]),
                sid,
                rev,
                etype,
                off,
                del_c,
                del_txt,
                ins_txt,
                chash,
                created_at,
            )
            if recomputed != str(row["chain_hash"]):
                chain_valid = False
                errors.append(f"저널 #{jid}: chain_hash 위변조 감지")

            expected_prev = str(row["chain_hash"])
            latest_chain_hash = expected_prev

            if etype == "open":
                if chash == text_hash(""):
                    buf = ""
                else:
                    cp = checkpoints_by_jid.get(jid)
                    if cp is None or text_hash(str(cp["content"])) != chash:
                        replay_valid = False
                        errors.append(f"저널 #{jid}({sid}): open 초기 체크포인트 해시 불일치")
                        buf = str(cp["content"]) if cp is not None else ""
                    else:
                        buf = str(cp["content"])
                scene_buffers[sid] = buf
                active_scenes.add(sid)
            elif etype in {"input", "restore", "replace_all", "external_reload"}:
                buf = scene_buffers.get(sid, "")
                actual_del = buf[off : off + del_c]
                if actual_del != del_txt:
                    replay_valid = False
                    errors.append(f"저널 #{jid}({sid}): deleted_text 불일치")
                buf = buf[:off] + ins_txt + buf[off + del_c :]
                if text_hash(buf) != chash:
                    replay_valid = False
                    errors.append(f"저널 #{jid}({sid}): 재생 후 content_hash 불일치")
                scene_buffers[sid] = buf
            elif etype == "trash":
                buf = scene_buffers.get(sid, "")
                if text_hash(buf) != chash:
                    replay_valid = False
                    errors.append(f"저널 #{jid}({sid}): trash 시점 해시 불일치")
                active_scenes.discard(sid)
            elif etype == "trash_restore":
                buf = scene_buffers.get(sid, "")
                if text_hash(buf) != chash:
                    replay_valid = False
                    errors.append(f"저널 #{jid}({sid}): trash_restore 시점 해시 불일치")
                active_scenes.add(sid)
            else:
                replay_valid = False
                errors.append(f"저널 #{jid}: 알 수 없는 event_type '{etype}'")

        for sid, doc in docs_by_sid.items():
            if sid not in active_scenes:
                replay_valid = False
                errors.append(f"문서 {sid}: open 저널 없이 documents 테이블에 존재")
                continue
            if text_hash(str(doc["content"])) != str(doc["content_hash"]):
                replay_valid = False
                errors.append(f"문서 {sid}: documents.content와 content_hash 불일치")
            if scene_buffers.get(sid) != str(doc["content"]):
                replay_valid = False
                errors.append(f"문서 {sid}: 저널 재생 결과와 현재 문서 본문 불일치")

        for sid in active_scenes:
            if sid not in docs_by_sid:
                replay_valid = False
                errors.append(f"문서 {sid}: 활성 저널이 있으나 documents 테이블에 없음")

        return {
            "ok": sqlite_check.lower() == "ok" and chain_valid and replay_valid and not errors,
            "sqlite_integrity": sqlite_check,
            "total_journal_rows": len(journal_rows),
            "chain_valid": chain_valid,
            "replay_valid": replay_valid,
            "latest_chain_hash": latest_chain_hash,
            "errors": errors,
        }

    # ------------------------------------------------------------------
    # Auxiliary book JSON stores (notes_cuts, line_indents, editor_prefs)
    # ------------------------------------------------------------------

    def get_notes_cuts(self) -> dict[str, Any]:
        default_payload: dict[str, Any] = {"schema_version": 1, "free_memos": [], "drawer": []}
        if not self.notes_cuts_path.is_file():
            return default_payload
        try:
            raw = json.loads(self.notes_cuts_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return default_payload
            return {
                "schema_version": 1,
                "free_memos": raw.get("free_memos") if isinstance(raw.get("free_memos"), list) else [],
                "drawer": raw.get("drawer") if isinstance(raw.get("drawer"), list) else [],
            }
        except (OSError, json.JSONDecodeError):
            return default_payload

    def save_free_memos(self, memos: list[dict[str, Any]]) -> dict[str, Any]:
        if not isinstance(memos, list):
            raise ValueError("자유 메모는 배열이어야 합니다.")
        cleaned: list[dict[str, Any]] = []
        for item in memos[:500]:
            if not isinstance(item, dict):
                continue
            cleaned.append({
                "id": str(item.get("id") or f"memo_{secrets.token_hex(4)}"),
                "body": str(item.get("body") or "")[:20_000],
                "created_at": str(item.get("created_at") or now_iso()),
                "updated_at": str(item.get("updated_at") or now_iso()),
            })
        data = self.get_notes_cuts()
        data["free_memos"] = cleaned
        atomic_write_json(self.notes_cuts_path, data)
        return data

    def save_drawer_items(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        if not isinstance(items, list):
            raise ValueError("문단 서랍 목록은 배열이어야 합니다.")
        cleaned: list[dict[str, Any]] = []
        for item in items[:500]:
            if not isinstance(item, dict):
                continue
            cleaned.append({
                "id": str(item.get("id") or f"cut_{secrets.token_hex(4)}"),
                "source_scene_id": str(item.get("source_scene_id") or ""),
                "source_label": str(item.get("source_label") or "")[:120],
                "text": str(item.get("text") or "")[:50_000],
                "created_at": str(item.get("created_at") or now_iso()),
            })
        data = self.get_notes_cuts()
        data["drawer"] = cleaned
        atomic_write_json(self.notes_cuts_path, data)
        return data

    @staticmethod
    def _validate_line_indents(indents: Any) -> list[int]:
        if not isinstance(indents, list):
            raise ValueError("줄 들여쓰기 정보는 배열이어야 합니다.")
        if len(indents) > MAX_LAYOUT_LINES:
            raise ValueError(f"줄 들여쓰기 정보는 최대 {MAX_LAYOUT_LINES}줄까지 저장할 수 있습니다.")
        result: list[int] = []
        for value in indents:
            if isinstance(value, bool):
                raise ValueError("들여쓰기 단계는 0~8의 정수여야 합니다.")
            try:
                level = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError("들여쓰기 단계는 0~8의 정수여야 합니다.") from exc
            if level != value or not 0 <= level <= 8:
                raise ValueError("들여쓰기 단계는 0~8의 정수여야 합니다.")
            result.append(level)
        while result and result[-1] == 0:
            result.pop()
        return result

    def _read_all_line_indents(self) -> dict[str, list[int]]:
        if not self.line_indents_path.is_file():
            return {}
        try:
            raw = json.loads(self.line_indents_path.read_text(encoding="utf-8"))
            scenes = raw.get("scenes") if isinstance(raw, dict) else {}
            return scenes if isinstance(scenes, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def get_line_indents(self, scene_id: str) -> list[int]:
        self.scene_file_path(scene_id)
        scenes = self._read_all_line_indents()
        val = scenes.get(scene_id)
        if val is None:
            return []
        return self._validate_line_indents(val)

    def set_line_indents(self, scene_id: str, indents: Any) -> list[int]:
        self.scene_file_path(scene_id)
        validated = self._validate_line_indents(indents)
        with self._db_write_lock:
            scenes = self._read_all_line_indents()
            if validated:
                if scenes.get(scene_id) == validated:
                    return validated
                scenes[scene_id] = validated
            else:
                if scene_id not in scenes:
                    return validated
                scenes.pop(scene_id, None)
            atomic_write_json(self.line_indents_path, {"schema_version": 1, "scenes": scenes})
        return validated

    @staticmethod
    def validate_editor_prefs(prefs: Any) -> dict[str, Any]:
        if not isinstance(prefs, dict):
            raise ValueError("편집 설정 형식이 올바르지 않습니다.")
        family = str(prefs.get("font_family") or "").strip()
        if not family or len(family) > 200 or CONTROL_CHAR_RE.search(family):
            raise ValueError("글꼴 이름은 1~200자의 일반 문자로 입력하세요.")
        try:
            font_size = float(prefs.get("font_size"))
            line_height = float(prefs.get("line_height"))
        except (TypeError, ValueError) as exc:
            raise ValueError("글자 크기와 줄 간격은 숫자여야 합니다.") from exc
        if not 12.0 <= font_size <= 32.0:
            raise ValueError("글자 크기는 12~32px 범위로 지정하세요.")
        if not 1.2 <= line_height <= 2.8:
            raise ValueError("줄 간격은 1.2~2.8 범위로 지정하세요.")
        indent_mode = str(prefs.get("indent_mode") or "").strip()
        if indent_mode not in ALLOWED_INDENT_MODES:
            raise ValueError("지원하지 않는 들여쓰기 방식입니다.")
        indent_on_enter = prefs.get("indent_on_enter")
        export_indent = prefs.get("export_first_line_indent")
        if not isinstance(indent_on_enter, bool) or not isinstance(export_indent, bool):
            raise ValueError("체크 설정은 참/거짓 값이어야 합니다.")
        return {
            "font_family": family,
            "font_size": round(font_size, 2),
            "line_height": round(line_height, 2),
            "indent_mode": indent_mode,
            "indent_on_enter": indent_on_enter,
            "export_first_line_indent": export_indent,
        }

    @staticmethod
    def validate_text_transforms(rules: Any) -> list[dict[str, Any]]:
        if not isinstance(rules, list):
            raise ValueError("문자 변환 규칙은 배열이어야 합니다.")
        if len(rules) > MAX_TEXT_TRANSFORM_RULES:
            raise ValueError(f"문자 변환 규칙은 최대 {MAX_TEXT_TRANSFORM_RULES}개까지 저장할 수 있습니다.")
        validated: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, item in enumerate(rules, 1):
            if not isinstance(item, dict):
                raise ValueError(f"{index}번째 문자 변환 규칙 형식이 올바르지 않습니다.")
            source = str(item.get("source") or "")
            target = str(item.get("target") or "")
            enabled = item.get("enabled", True)
            kind = str(item.get("kind") or "replace").strip().lower()
            if not source or len(source) > 40 or any(c.isspace() for c in source) or CONTROL_CHAR_RE.search(source):
                raise ValueError(f"{index}번째 변환 전 문자는 공백 없이 1~40자로 입력하세요.")
            if not target or len(target) > 80 or CONTROL_CHAR_RE.search(target):
                raise ValueError(f"{index}번째 변환 후 문자는 줄바꿈 없이 1~80자로 입력하세요.")
            if not isinstance(enabled, bool):
                raise ValueError(f"{index}번째 규칙 사용 여부는 참/거짓 값이어야 합니다.")
            if kind not in {"replace", "stateful"}:
                raise ValueError(f"{index}번째 문자 변환 종류가 올바르지 않습니다.")
            if source in seen:
                raise ValueError(f"변환 전 문자 '{source}'가 중복되었습니다.")
            seen.add(source)
            rule: dict[str, Any] = {"source": source, "target": target, "enabled": enabled}
            if kind == "stateful":
                suffix = str(item.get("suffix") or "")
                raw_end_keys = item.get("end_keys")
                if raw_end_keys is None:
                    raw_end_keys = [str(item.get("end_key") or "Enter")]
                if not suffix or len(suffix) > 40 or CONTROL_CHAR_RE.search(suffix):
                    raise ValueError(f"{index}번째 상태형 매크로 닫기 문자는 줄바꿈 없이 1~40자로 입력하세요.")
                if not isinstance(raw_end_keys, list):
                    raise ValueError(f"{index}번째 상태형 매크로 종료 키 목록이 올바르지 않습니다.")
                end_keys = list(dict.fromkeys(str(v) for v in raw_end_keys))
                if not end_keys or any(v not in {"Enter", "Space"} for v in end_keys):
                    raise ValueError(f"{index}번째 상태형 매크로 종료 키는 Enter·Space 중 하나 이상이어야 합니다.")
                rule.update({"kind": "stateful", "suffix": suffix, "end_keys": end_keys})
            else:
                keep_boundary = bool(item.get("keep_boundary", False))
                raw_trigger_keys = item.get("trigger_keys") or item.get("end_keys") or ["Space", "Enter"]
                if isinstance(raw_trigger_keys, list):
                    trigger_keys = list(dict.fromkeys(str(v) for v in raw_trigger_keys if v in {"Space", "Enter", "Auto"}))
                    if not trigger_keys:
                        trigger_keys = ["Auto", "Space", "Enter"]
                else:
                    trigger_keys = ["Space", "Enter"]
                rule.update({"kind": "replace", "keep_boundary": keep_boundary, "trigger_keys": trigger_keys})
            validated.append(rule)
        return validated

    def _read_prefs_file(self) -> dict[str, Any]:
        if not self.editor_prefs_path.is_file():
            return {"schema_version": 1, "prefs": None, "text_transforms": None}
        try:
            raw = json.loads(self.editor_prefs_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {"schema_version": 1, "prefs": None, "text_transforms": None}
        except (OSError, json.JSONDecodeError):
            return {"schema_version": 1, "prefs": None, "text_transforms": None}

    def get_editor_prefs(self, global_defaults: dict[str, Any] | None = None) -> dict[str, Any]:
        raw = self._read_prefs_file()
        base_global = self.validate_editor_prefs(global_defaults) if global_defaults else dict(DEFAULT_EDITOR_PREFS)
        book_override = raw.get("prefs")
        validated_override = self.validate_editor_prefs(book_override) if book_override is not None else None
        effective = validated_override or base_global
        return {
            "defaults": dict(DEFAULT_EDITOR_PREFS),
            "global": base_global,
            "book_override": validated_override,
            "effective": dict(effective),
            "source": "book" if validated_override is not None else "global",
        }

    def set_editor_prefs(self, prefs: dict[str, Any] | None) -> dict[str, Any] | None:
        validated = self.validate_editor_prefs(prefs) if prefs is not None else None
        data = self._read_prefs_file()
        data["schema_version"] = 1
        data["prefs"] = validated
        atomic_write_json(self.editor_prefs_path, data)
        return validated

    def get_text_transforms(self, global_defaults: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        raw = self._read_prefs_file()
        base_global = self.validate_text_transforms(global_defaults) if global_defaults else []
        book_override = raw.get("text_transforms")
        validated_override = self.validate_text_transforms(book_override) if book_override is not None else None
        effective = validated_override if validated_override is not None else base_global
        return {
            "global": base_global,
            "book_override": validated_override,
            "effective": list(effective),
            "source": "book" if validated_override is not None else "global",
            "max_rules": MAX_TEXT_TRANSFORM_RULES,
        }

    def set_text_transforms(self, rules: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        validated = self.validate_text_transforms(rules) if rules is not None else None
        data = self._read_prefs_file()
        data["schema_version"] = 1
        data["text_transforms"] = validated
        atomic_write_json(self.editor_prefs_path, data)
        return validated
