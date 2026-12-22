"""Non-destructive timeline reconstruction, diffing, and standalone HTML + RFC 3161 proof exporter."""

from __future__ import annotations

import base64
import difflib
import html
import json
import re
import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from app.book_manager import BookManager, atomic_write_text, now_iso
from app.editor_store import CHECKPOINT_INTERVAL, EditorStore, text_hash
from app.korean_tools import count_text_metrics

_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def u16_len(s: str) -> int:
    """Return UTF-16 code-unit length for exact JS string slicing in standalone HTML replay."""
    return len(s.encode("utf-16-le")) // 2


def safe_report_name(value: str, fallback: str = "BookWorkshop") -> str:
    cleaned = _INVALID_FILENAME_RE.sub("_", str(value or "")).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)[:80]
    return cleaned or fallback


def build_line_diff(before_text: str, after_text: str) -> dict[str, Any]:
    """Build line-by-line diff comparing a past snapshot (before) to current content (after)."""
    before_lines = str(before_text or "").splitlines()
    if before_text == after_text:
        return {
            "identical": True,
            "added_lines": 0,
            "removed_lines": 0,
            "lines": [{"kind": "equal", "text": ln} for ln in before_lines],
        }
    after_lines = str(after_text or "").splitlines()
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines)
    lines: list[dict[str, str]] = []
    added = 0
    removed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for ln in before_lines[i1:i2]:
                lines.append({"kind": "equal", "text": ln})
        elif tag in {"replace", "delete"}:
            for ln in before_lines[i1:i2]:
                lines.append({"kind": "delete", "text": ln})
                removed += 1
            if tag == "replace":
                for ln in after_lines[j1:j2]:
                    lines.append({"kind": "insert", "text": ln})
                    added += 1
        elif tag == "insert":
            for ln in after_lines[j1:j2]:
                lines.append({"kind": "insert", "text": ln})
                added += 1
    return {
        "identical": before_text == after_text,
        "added_lines": added,
        "removed_lines": removed,
        "lines": lines,
    }


class ReplayStore:
    """Reconstructs writing history via checkpoints and exports standalone AI-free proof reports."""

    def __init__(self, book_dir: Path, book_manager: BookManager, editor_store: EditorStore) -> None:
        self.book_dir = Path(book_dir).resolve()
        self.book_manager = book_manager
        self.editor_store = editor_store

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.editor_store.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _fetch_scene_rows(self, scene_id: str) -> tuple[list[sqlite3.Row], dict[int, str], list[sqlite3.Row]]:
        conn = self._connect()
        try:
            journal_rows = conn.execute(
                "SELECT * FROM journal WHERE scene_id=? ORDER BY id ASC",
                (scene_id,),
            ).fetchall()
            cp_rows = conn.execute(
                "SELECT journal_id, content FROM checkpoints WHERE scene_id=? ORDER BY journal_id ASC",
                (scene_id,),
            ).fetchall()
            snap_rows = conn.execute(
                "SELECT * FROM snapshots WHERE scene_id=? ORDER BY id DESC",
                (scene_id,),
            ).fetchall()
        finally:
            conn.close()
        checkpoints_by_jid = {int(r["journal_id"]): str(r["content"]) for r in cp_rows}
        return journal_rows, checkpoints_by_jid, snap_rows

    @staticmethod
    def _apply_row(content: str, row: sqlite3.Row, checkpoints_by_jid: dict[int, str]) -> str:
        etype = str(row["event_type"])
        jid = int(row["id"])
        if etype == "open":
            if jid in checkpoints_by_jid:
                return checkpoints_by_jid[jid]
            return ""
        if etype in {"input", "restore", "replace_all", "external_reload"}:
            off = int(row["start_offset"] or 0)
            del_c = int(row["delete_count"] or 0)
            ins = str(row["insert_text"] or "")
            return content[:off] + ins + content[off + del_c :]
        return content

    @staticmethod
    def _empty_timeline(scene_id: str) -> dict[str, Any]:
        return {
            "scene_id": scene_id,
            "stats": {
                "total_ops": 0,
                "matched_hashes": 0,
                "mismatched_hashes": 0,
                "first_at": "",
                "last_at": "",
                "final_metrics": count_text_metrics(""),
                "sessions_count": 0,
                "total_active_min": 0.0,
                "ime_or_single_ops": 0,
                "delete_ops": 0,
                "total_inserted_chars": 0,
                "total_deleted_chars": 0,
                "large_inserts_count": 0,
                "event_counts": {},
            },
            "sessions": [],
            "large_inserts": [],
            "milestones": [],
            "steps": [],
        }

    def get_scene_timeline(
        self,
        scene_id: str,
        *,
        include_steps: bool = True,
        verify_hashes: bool = True,
    ) -> dict[str, Any]:
        """Compute sessions, large inserts, milestones, and optional step summaries for one scene."""
        self.editor_store.scene_file_path(scene_id)
        if not include_steps and not verify_hashes:
            return self._get_scene_timeline_light(scene_id)

        rows, checkpoints_by_jid, snap_rows = self._fetch_scene_rows(scene_id)
        if not rows:
            return self._empty_timeline(scene_id)

        content = ""
        matched = 0
        mismatched = 0
        sessions: list[dict[str, Any]] = []
        cur_session: dict[str, Any] | None = None
        prev_dt: datetime | None = None

        large_inserts: list[dict[str, Any]] = []
        ime_or_single_ops = 0
        delete_ops = 0
        total_inserted_chars = 0
        total_deleted_chars = 0
        event_counts: dict[str, int] = {}
        steps: list[list[Any]] = []
        rev_to_step: dict[int, int] = {}

        def _finalize_session(sess: dict[str, Any], end_chars: int) -> None:
            sess["chars_end"] = end_chars
            sess["net_chars"] = end_chars - int(sess["chars_start"])
            sess["active_min"] = round(float(sess["active_sec"]) / 60.0, 1)

        for step_idx, row in enumerate(rows):
            etype = str(row["event_type"])
            event_counts[etype] = event_counts.get(etype, 0) + 1
            created_at = str(row["created_at"])
            dt = datetime.fromisoformat(created_at)

            if prev_dt is None:
                cur_session = {
                    "index": 1,
                    "start_step": step_idx,
                    "end_step": step_idx,
                    "start_at": created_at,
                    "end_at": created_at,
                    "op_count": 0,
                    "active_sec": 0.0,
                    "chars_start": len(content),
                    "chars_end": len(content),
                    "large_inserts": 0,
                }
            else:
                gap = (dt - prev_dt).total_seconds()
                if gap > 900:
                    assert cur_session is not None
                    _finalize_session(cur_session, len(content))
                    sessions.append(cur_session)
                    cur_session = {
                        "index": len(sessions) + 1,
                        "start_step": step_idx,
                        "end_step": step_idx,
                        "start_at": created_at,
                        "end_at": created_at,
                        "op_count": 0,
                        "active_sec": 0.0,
                        "chars_start": len(content),
                        "chars_end": len(content),
                        "large_inserts": 0,
                    }
                elif cur_session is not None:
                    cur_session["active_sec"] += min(max(gap, 0.0), 120.0)

            assert cur_session is not None
            cur_session["end_step"] = step_idx
            cur_session["end_at"] = created_at
            cur_session["op_count"] += 1
            prev_dt = dt

            content = self._apply_row(content, row, checkpoints_by_jid)
            if verify_hashes:
                if text_hash(content) == str(row["content_hash"]):
                    matched += 1
                else:
                    mismatched += 1

            ins = str(row["insert_text"] or "")
            del_c = int(row["delete_count"] or 0)
            off = int(row["start_offset"] or 0)

            if etype == "input":
                if len(ins) <= 2 and len(ins) > 0:
                    ime_or_single_ops += 1
                if del_c > 0:
                    delete_ops += 1
                total_inserted_chars += len(ins)
                total_deleted_chars += del_c
                if len(ins) > 50:
                    cur_session["large_inserts"] += 1
                    large_inserts.append({
                        "step": step_idx,
                        "journal_id": int(row["id"]),
                        "revision": int(row["revision"]),
                        "created_at": created_at,
                        "offset": off,
                        "del_count": del_c,
                        "len": len(ins),
                        "preview": ins[:80].replace("\n", " "),
                    })

            rev = int(row["revision"])
            rev_to_step[rev] = step_idx
            if include_steps:
                steps.append([
                    int(row["id"]),
                    rev,
                    created_at,
                    etype,
                    len(content),
                    len(ins),
                    del_c,
                ])

        if cur_session is not None:
            _finalize_session(cur_session, len(content))
            sessions.append(cur_session)

        milestones: list[dict[str, Any]] = []
        for snap in snap_rows:
            s_rev = int(snap["revision"])
            matched_step = rev_to_step.get(s_rev)
            if matched_step is None:
                matched_step = max((rev_to_step[r] for r in rev_to_step if r <= s_rev), default=0)
            milestones.append({
                "id": int(snap["id"]),
                "trigger": str(snap["trigger"]),
                "label": str(snap["label"] or ""),
                "revision": s_rev,
                "step": matched_step,
                "created_at": str(snap["created_at"]),
                "metrics": count_text_metrics(str(snap["content"])),
            })

        total_active_min = round(sum(float(s["active_sec"]) for s in sessions) / 60.0, 1)
        stats = {
            "total_ops": len(rows),
            "matched_hashes": matched,
            "mismatched_hashes": mismatched,
            "first_at": str(rows[0]["created_at"]),
            "last_at": str(rows[-1]["created_at"]),
            "final_metrics": count_text_metrics(content),
            "sessions_count": len(sessions),
            "total_active_min": total_active_min,
            "ime_or_single_ops": ime_or_single_ops,
            "delete_ops": delete_ops,
            "total_inserted_chars": total_inserted_chars,
            "total_deleted_chars": total_deleted_chars,
            "large_inserts_count": len(large_inserts),
            "event_counts": event_counts,
        }
        return {
            "scene_id": scene_id,
            "stats": stats,
            "sessions": sessions,
            "large_inserts": large_inserts,
            "milestones": milestones,
            "steps": steps,
        }

    def _get_scene_timeline_light(self, scene_id: str) -> dict[str, Any]:
        """Fast UI timeline loader avoiding full string replay, per-row SHA-256, and unused steps."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id, revision, event_type, start_offset, delete_count,
                       LENGTH(insert_text) AS ins_len,
                       CASE WHEN event_type='input' AND LENGTH(insert_text) > 50
                            THEN SUBSTR(insert_text, 1, 80) ELSE '' END AS ins_preview,
                       created_at
                FROM journal WHERE scene_id=? ORDER BY id ASC
                """,
                (scene_id,),
            ).fetchall()
            if not rows:
                return self._empty_timeline(scene_id)
            cp_lens = {
                int(r["journal_id"]): int(r["clen"])
                for r in conn.execute(
                    "SELECT journal_id, LENGTH(content) AS clen FROM checkpoints WHERE scene_id=?",
                    (scene_id,),
                ).fetchall()
            }
            snap_rows = conn.execute(
                "SELECT id, trigger, label, revision, content, created_at FROM snapshots WHERE scene_id=? ORDER BY id DESC",
                (scene_id,),
            ).fetchall()
            doc_row = conn.execute("SELECT content FROM documents WHERE scene_id=?", (scene_id,)).fetchone()
        finally:
            conn.close()

        cur_len = 0
        sessions: list[dict[str, Any]] = []
        cur_session: dict[str, Any] | None = None
        prev_dt: datetime | None = None

        large_inserts: list[dict[str, Any]] = []
        ime_or_single_ops = 0
        delete_ops = 0
        total_inserted_chars = 0
        total_deleted_chars = 0
        event_counts: dict[str, int] = {}
        rev_to_step: dict[int, int] = {}

        def _finalize_session(sess: dict[str, Any], end_chars: int) -> None:
            sess["chars_end"] = end_chars
            sess["net_chars"] = end_chars - int(sess["chars_start"])
            sess["active_min"] = round(float(sess["active_sec"]) / 60.0, 1)

        for step_idx, row in enumerate(rows):
            etype = str(row["event_type"])
            event_counts[etype] = event_counts.get(etype, 0) + 1
            created_at = str(row["created_at"])
            dt = datetime.fromisoformat(created_at)

            if prev_dt is None:
                cur_session = {
                    "index": 1,
                    "start_step": step_idx,
                    "end_step": step_idx,
                    "start_at": created_at,
                    "end_at": created_at,
                    "op_count": 0,
                    "active_sec": 0.0,
                    "chars_start": cur_len,
                    "chars_end": cur_len,
                    "large_inserts": 0,
                }
            else:
                gap = (dt - prev_dt).total_seconds()
                if gap > 900:
                    assert cur_session is not None
                    _finalize_session(cur_session, cur_len)
                    sessions.append(cur_session)
                    cur_session = {
                        "index": len(sessions) + 1,
                        "start_step": step_idx,
                        "end_step": step_idx,
                        "start_at": created_at,
                        "end_at": created_at,
                        "op_count": 0,
                        "active_sec": 0.0,
                        "chars_start": cur_len,
                        "chars_end": cur_len,
                        "large_inserts": 0,
                    }
                elif cur_session is not None:
                    cur_session["active_sec"] += min(max(gap, 0.0), 120.0)

            assert cur_session is not None
            cur_session["end_step"] = step_idx
            cur_session["end_at"] = created_at
            cur_session["op_count"] += 1
            prev_dt = dt

            jid = int(row["id"])
            ins_len = int(row["ins_len"] or 0)
            del_c = int(row["delete_count"] or 0)
            off = int(row["start_offset"] or 0)

            if etype == "open":
                cur_len = cp_lens.get(jid, 0)
            elif etype in {"input", "restore", "replace_all", "external_reload"}:
                actual_del = min(max(0, cur_len - off), del_c) if off <= cur_len else 0
                cur_len = max(0, cur_len - actual_del + ins_len)

            if etype == "input":
                if 0 < ins_len <= 2:
                    ime_or_single_ops += 1
                if del_c > 0:
                    delete_ops += 1
                total_inserted_chars += ins_len
                total_deleted_chars += del_c
                if ins_len > 50:
                    cur_session["large_inserts"] += 1
                    large_inserts.append({
                        "step": step_idx,
                        "journal_id": jid,
                        "revision": int(row["revision"]),
                        "created_at": created_at,
                        "offset": off,
                        "del_count": del_c,
                        "len": ins_len,
                        "preview": str(row["ins_preview"] or "").replace("\n", " "),
                    })

            rev_to_step[int(row["revision"])] = step_idx

        if cur_session is not None:
            _finalize_session(cur_session, cur_len)
            sessions.append(cur_session)

        milestones: list[dict[str, Any]] = []
        for snap in snap_rows:
            s_rev = int(snap["revision"])
            matched_step = rev_to_step.get(s_rev)
            if matched_step is None:
                matched_step = max((rev_to_step[r] for r in rev_to_step if r <= s_rev), default=0)
            milestones.append({
                "id": int(snap["id"]),
                "trigger": str(snap["trigger"]),
                "label": str(snap["label"] or ""),
                "revision": s_rev,
                "step": matched_step,
                "created_at": str(snap["created_at"]),
                "metrics": count_text_metrics(str(snap["content"])),
            })

        total_active_min = round(sum(float(s["active_sec"]) for s in sessions) / 60.0, 1)
        final_content = str(doc_row["content"]) if doc_row is not None else ""
        stats = {
            "total_ops": len(rows),
            "matched_hashes": 0,
            "mismatched_hashes": 0,
            "first_at": str(rows[0]["created_at"]),
            "last_at": str(rows[-1]["created_at"]),
            "final_metrics": count_text_metrics(final_content),
            "sessions_count": len(sessions),
            "total_active_min": total_active_min,
            "ime_or_single_ops": ime_or_single_ops,
            "delete_ops": delete_ops,
            "total_inserted_chars": total_inserted_chars,
            "total_deleted_chars": total_deleted_chars,
            "large_inserts_count": len(large_inserts),
            "event_counts": event_counts,
        }
        return {
            "scene_id": scene_id,
            "stats": stats,
            "sessions": sessions,
            "large_inserts": large_inserts,
            "milestones": milestones,
            "steps": [],
        }

    def reconstruct_scene_at(self, scene_id: str, target_step: int, *, include_diff: bool = True) -> dict[str, Any]:
        """Reconstruct exact scene content at target_step reading only rows after nearest checkpoint."""
        self.editor_store.scene_file_path(scene_id)
        conn = self._connect()
        try:
            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM journal WHERE scene_id=?",
                (scene_id,),
            ).fetchone()
            total_steps = int(count_row["cnt"]) if count_row is not None else 0
            if total_steps <= 0:
                raise FileNotFoundError(f"저널 기록이 없습니다: {scene_id}")

            clamped = max(0, min(int(target_step), total_steps - 1))
            target_row = conn.execute(
                """
                SELECT id, revision, event_type, start_offset, delete_count, insert_text, content_hash, created_at
                FROM journal WHERE scene_id=? ORDER BY id ASC LIMIT 1 OFFSET ?
                """,
                (scene_id, clamped),
            ).fetchone()
            if target_row is None:
                raise FileNotFoundError(f"저널 시점을 찾을 수 없습니다: {scene_id} step={clamped}")

            target_jid = int(target_row["id"])
            cp_row = conn.execute(
                """
                SELECT journal_id, content FROM checkpoints
                WHERE scene_id=? AND journal_id <= ?
                ORDER BY journal_id DESC LIMIT 1
                """,
                (scene_id, target_jid),
            ).fetchone()

            if cp_row is not None:
                cp_jid = int(cp_row["journal_id"])
                content = str(cp_row["content"])
                if cp_jid < target_jid:
                    delta_rows = conn.execute(
                        """
                        SELECT id, event_type, start_offset, delete_count, insert_text
                        FROM journal WHERE scene_id=? AND id > ? AND id <= ?
                        ORDER BY id ASC
                        """,
                        (scene_id, cp_jid, target_jid),
                    ).fetchall()
                else:
                    delta_rows = []
            else:
                content = ""
                delta_rows = conn.execute(
                    """
                    SELECT id, event_type, start_offset, delete_count, insert_text
                    FROM journal WHERE scene_id=? AND id <= ?
                    ORDER BY id ASC
                    """,
                    (scene_id, target_jid),
                ).fetchall()

            doc_row = conn.execute("SELECT content FROM documents WHERE scene_id=?", (scene_id,)).fetchone()
        finally:
            conn.close()

        for r in delta_rows:
            etype = str(r["event_type"])
            if etype == "open":
                content = ""
            elif etype in {"input", "restore", "replace_all", "external_reload"}:
                off = int(r["start_offset"] or 0)
                del_c = int(r["delete_count"] or 0)
                ins = str(r["insert_text"] or "")
                content = content[:off] + ins + content[off + del_c :]

        digest = text_hash(content)
        hash_matched = digest == str(target_row["content_hash"])
        current_content = str(doc_row["content"]) if doc_row is not None else content
        diff = build_line_diff(content, current_content) if include_diff else None

        return {
            "scene_id": scene_id,
            "step": clamped,
            "total_steps": total_steps,
            "journal_id": target_jid,
            "revision": int(target_row["revision"]),
            "event_type": str(target_row["event_type"]),
            "created_at": str(target_row["created_at"]),
            "content": content,
            "content_hash": digest,
            "hash_matched": hash_matched,
            "metrics": count_text_metrics(content),
            "diff": diff,
        }

    def _build_scene_replay_payload(self, scene_id: str, scene_title: str) -> dict[str, Any] | None:
        rows, checkpoints_by_jid, _ = self._fetch_scene_rows(scene_id)
        if not rows:
            return None

        timeline = self.get_scene_timeline(scene_id)
        content = ""
        checkpoints: dict[str, str] = {}
        ops: list[list[Any]] = []

        for step_idx, r in enumerate(rows):
            etype = str(r["event_type"])
            jid = int(r["id"])
            dt = datetime.fromisoformat(str(r["created_at"]))
            ts_ms = int(dt.timestamp() * 1000)

            if etype == "open":
                content = checkpoints_by_jid.get(jid, "")
                u16_off = 0
                u16_del = 0
                ins_out = ""
            elif etype in {"input", "restore", "replace_all", "external_reload"}:
                off = int(r["start_offset"] or 0)
                del_c = int(r["delete_count"] or 0)
                ins_out = str(r["insert_text"] or "")
                u16_off = u16_len(content[:off])
                u16_del = u16_len(content[off : off + del_c])
                content = content[:off] + ins_out + content[off + del_c :]
            else:
                u16_off = 0
                u16_del = 0
                ins_out = ""

            if step_idx == 0 or (step_idx % CHECKPOINT_INTERVAL == 0) or etype in {"open", "restore", "replace_all", "external_reload"}:
                checkpoints[str(step_idx)] = content

            ops.append([
                jid,
                int(r["revision"]),
                ts_ms,
                str(r["created_at"]),
                etype,
                u16_off,
                u16_del,
                ins_out,
                str(r["content_hash"])[:12],
                len(content),
            ])

        return {
            "scene_id": scene_id,
            "title": scene_title,
            "meta": timeline["stats"],
            "sessions": timeline["sessions"],
            "large_inserts": timeline["large_inserts"],
            "checkpoints": checkpoints,
            "ops": ops,
        }

    def _collect_embedded_daily_proofs(self) -> list[dict[str, Any]]:
        proofs_root = self.book_dir / "proofs"
        if not proofs_root.is_dir():
            return []
        collected: list[dict[str, Any]] = []
        for entry in sorted(proofs_root.iterdir(), reverse=True):
            if not entry.is_dir() or entry.name == "reports":
                continue
            record_file = entry / "proof_record.json"
            manifest_file = entry / "proof_manifest.json"
            tsq_file = entry / "proof_manifest.tsq"
            tsr_file = entry / "proof_manifest.tsr"
            record: dict[str, Any] = {}
            if record_file.is_file():
                try:
                    record = json.loads(record_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    record = {}
            collected.append({
                "date": str(record.get("date") or entry.name),
                "created_at": str(record.get("created_at") or ""),
                "manifest_sha256": str(record.get("manifest_sha256") or ""),
                "tsa_status": str(record.get("tsa_status") or ("stamped" if tsr_file.is_file() else "offline_pending")),
                "tsa_url": str(record.get("tsa_url") or ""),
                "stamped_at": str(record.get("stamped_at") or ""),
                "total_journal_rows": int(record.get("total_journal_rows") or 0),
                "latest_chain_hash": str(record.get("latest_chain_hash") or ""),
                "manifest_b64": base64.b64encode(manifest_file.read_bytes()).decode("ascii") if manifest_file.is_file() else "",
                "tsq_b64": base64.b64encode(tsq_file.read_bytes()).decode("ascii") if tsq_file.is_file() else "",
                "tsr_b64": base64.b64encode(tsr_file.read_bytes()).decode("ascii") if tsr_file.is_file() else "",
            })
        return collected

    @staticmethod
    def _render_standalone_html(
        *,
        report_title: str,
        book_meta: dict[str, Any],
        integrity: dict[str, Any],
        scenes_payloads: list[dict[str, Any]],
        daily_proofs: list[dict[str, Any]],
    ) -> str:
        payload = {
            "report_title": report_title,
            "book_title": str(book_meta.get("title") or ""),
            "author": str(book_meta.get("author") or ""),
            "exported_at": now_iso(),
            "integrity": integrity,
            "scenes": scenes_payloads,
            "daily_proofs": daily_proofs,
        }
        json_payload = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

        template = r"""<!doctype html>
<html lang="ko" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE_ESC__ — AI 미사용 집필 증명 &amp; 타임랩스</title>
<style>
  :root {
    --bg: #f4f5f8; --panel: #ffffff; --panel2: #f8f9fc; --border: #dfe3ec;
    --text: #1c212d; --muted: #60697d; --accent: #2563eb; --accent-soft: rgba(37,99,235,0.12);
    --green: #059669; --green-soft: rgba(5,150,105,0.12); --amber: #d97706;
    --red: #dc2626; --paper: #fcfcfd;
  }
  [data-theme="dark"] {
    --bg: #0f1117; --panel: #171a23; --panel2: #1f2430; --border: #2c3344;
    --text: #e6e9f2; --muted: #939bb0; --accent: #6aa6ff; --accent-soft: rgba(106,166,255,0.16);
    --green: #3ddc97; --green-soft: rgba(61,220,151,0.14); --amber: #f7b955;
    --red: #ff6b7a; --paper: #141720;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text); font-family: "Pretendard","Noto Sans KR","Malgun Gothic",sans-serif; line-height: 1.55; }
  .wrap { max-width: 1320px; margin: 0 auto; padding: 18px 20px 36px; display: flex; flex-direction: column; gap: 14px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; }
  .head-row { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
  h1 { margin: 0; font-size: 20px; }
  h2 { margin: 0 0 10px; font-size: 15px; }
  .badge { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px; font-size: 12.5px; font-weight: 700; }
  .badge.ok { background: var(--green-soft); color: var(--green); }
  .badge.bad { background: rgba(220,38,38,0.14); color: var(--red); }
  .btn, select { border: 1px solid var(--border); background: var(--panel2); color: var(--text); border-radius: 8px; padding: 6px 11px; font-size: 13px; cursor: pointer; }
  .btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 700; }
  .metrics-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-top: 12px; }
  .metric-box { background: var(--panel2); border: 1px solid var(--border); border-radius: 9px; padding: 10px 12px; }
  .metric-box small { display: block; color: var(--muted); font-size: 12px; }
  .metric-box strong { font-size: 17px; }
  .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  input[type="range"] { flex: 1; min-width: 180px; }
  .player-grid { display: grid; grid-template-columns: minmax(0, 1fr) 310px; gap: 14px; align-items: start; }
  @media (max-width: 960px) { .player-grid { grid-template-columns: 1fr; } }
  .paper { background: var(--paper); border: 1px solid var(--border); border-radius: 12px; padding: 28px 34px; min-height: 440px; max-height: 620px; overflow-y: auto; white-space: pre-wrap; font-family: "Noto Serif KR","Batang",serif; font-size: 17px; line-height: 1.95; }
  .caret { display: inline-block; width: 2px; height: 1.15em; background: var(--accent); vertical-align: text-bottom; }
  .side-list { max-height: 270px; overflow-y: auto; display: flex; flex-direction: column; gap: 6px; }
  .side-item { text-align: left; border: 1px solid var(--border); background: var(--panel2); color: var(--text); border-radius: 8px; padding: 7px 10px; font-size: 12.5px; cursor: pointer; }
  .side-item:hover { border-color: var(--accent); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-size: 12px; }
  code { background: var(--panel2); padding: 2px 5px; border-radius: 4px; font-size: 12px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="head-row">
      <div>
        <h1 id="reportTitle"></h1>
        <div id="reportSub" style="font-size:13px; color:var(--muted); margin-top:4px;"></div>
      </div>
      <div class="controls">
        <span id="integrityBadge" class="badge"></span>
        <select id="sceneSelect"></select>
        <button class="btn" id="themeBtn" type="button">🌙 테마 전환</button>
      </div>
    </div>
    <div class="metrics-grid" id="metricsGrid"></div>
  </div>

  <div class="card">
    <div class="controls">
      <button class="btn primary" id="playBtn" type="button">▶ 재생</button>
      <button class="btn" id="stepStartBtn" type="button">⏮</button>
      <button class="btn" id="stepBackBtn" type="button">◀</button>
      <input id="scrubber" type="range" min="0" max="0" value="0">
      <button class="btn" id="stepFwdBtn" type="button">▶</button>
      <button class="btn" id="stepEndBtn" type="button">⏭</button>
      <select id="modeSelect">
        <option value="timelapse">타임랩스 재생</option>
        <option value="realtime">압축 실시간</option>
      </select>
      <select id="speedSelect">
        <option value="5">5x</option>
        <option value="15">15x</option>
        <option value="40" selected>40x</option>
        <option value="100">100x</option>
      </select>
    </div>
    <div id="stepStatus" style="font-size:12.5px; color:var(--muted); margin-top:8px;"></div>
  </div>

  <div class="player-grid">
    <div class="paper" id="paperBox"></div>
    <div style="display:flex; flex-direction:column; gap:12px;">
      <div class="card">
        <h2>집필 세션 (15분 기준)</h2>
        <div class="side-list" id="sessionList"></div>
      </div>
      <div class="card">
        <h2>50자 초과 일괄 삽입</h2>
        <div class="side-list" id="largeList"></div>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>RFC 3161 외부 시간 도장 (.tsr) &amp; 해시 체인 기록</h2>
    <div id="chainSummary" style="font-size:12.5px; color:var(--muted); margin-bottom:10px;"></div>
    <table>
      <thead>
        <tr>
          <th>날짜</th>
          <th>저널 연산수</th>
          <th>상태 / TSA 서버</th>
          <th>매니페스트 SHA-256</th>
          <th>원본 증명 파일 내려받기</th>
        </tr>
      </thead>
      <tbody id="proofTbody"></tbody>
    </table>
  </div>
</div>

<script id="proofPayload" type="application/json">__JSON_PAYLOAD__</script>
<script>
"use strict";
(function () {
  const DATA = JSON.parse(document.getElementById("proofPayload").textContent);
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s || "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;" }[ch]));
  let activeScene = DATA.scenes[0] || null;
  let currentStep = 0;
  let playing = false;
  let rafId = null;
  let lastFrameTs = 0;
  let opBudget = 0;

  function renderHeader() {
    $("reportTitle").textContent = DATA.report_title || DATA.book_title || "AI 미사용 증명 리포트";
    $("reportSub").textContent = `책: ${DATA.book_title || "-"} · 지은이: ${DATA.author || "-"} · 생성: ${DATA.exported_at}`;
    const ig = DATA.integrity || {};
    const badge = $("integrityBadge");
    badge.className = "badge " + (ig.ok ? "ok" : "bad");
    badge.textContent = ig.ok
      ? `✓ 해시 체인 검증 통과 (${Number(ig.total_journal_rows || 0).toLocaleString("ko-KR")}건)`
      : "✗ 무결성 경고 감지";
    $("chainSummary").innerHTML = `최신 해시 체인: <code>${esc(ig.latest_chain_hash || "-")}</code> · SQLite=${esc(ig.sqlite_integrity || "-")} · 체인=${ig.chain_valid ? "정상" : "이상"} · 재연=${ig.replay_valid ? "정상" : "이상"}`;

    const sel = $("sceneSelect");
    sel.innerHTML = DATA.scenes.map((s, idx) => `<option value="${idx}">${esc(s.title)} (${s.ops.length} ops)</option>`).join("");
    sel.style.display = DATA.scenes.length > 1 ? "" : "none";
  }

  function renderProofsTable() {
    const tbody = $("proofTbody");
    const proofs = DATA.daily_proofs || [];
    if (!proofs.length) {
      tbody.innerHTML = '<tr><td colspan="5" style="color:var(--muted);">저장된 일별 시간 도장이 없습니다.</td></tr>';
      return;
    }
    tbody.innerHTML = "";
    for (const p of proofs) {
      const tr = document.createElement("tr");
      const statusTxt = p.tsa_status === "stamped" ? `✓ 발급됨 (${p.tsa_url || "TSA"})` : (p.tsa_status || "보류");
      tr.innerHTML = `
        <td><strong>${esc(p.date)}</strong></td>
        <td>${Number(p.total_journal_rows || 0).toLocaleString("ko-KR")}</td>
        <td>${esc(statusTxt)}</td>
        <td><code>${esc((p.manifest_sha256 || "").slice(0, 18))}…</code></td>
        <td class="dl-cell"></td>
      `;
      const dlCell = tr.querySelector(".dl-cell");
      const files = [
        ["manifest.json", p.manifest_b64, "application/json"],
        [".tsq", p.tsq_b64, "application/timestamp-query"],
        [".tsr", p.tsr_b64, "application/timestamp-reply"],
      ];
      for (const [label, b64, mime] of files) {
        if (!b64) continue;
        const btn = document.createElement("button");
        btn.className = "btn";
        btn.style.marginRight = "4px";
        btn.textContent = label;
        btn.addEventListener("click", () => {
          const bin = atob(b64);
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
          const blob = new Blob([bytes], { type: mime });
          const url = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = url;
          a.download = `${p.date}_proof${label.startsWith(".") ? label : "_" + label}`;
          a.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        });
        dlCell.appendChild(btn);
      }
      tbody.appendChild(tr);
    }
  }

  function reconstructAt(step) {
    if (!activeScene || !activeScene.ops.length) return { text: "", caret: 0 };
    const cps = activeScene.checkpoints || {};
    let bestCp = 0;
    for (const k of Object.keys(cps)) {
      const n = Number(k);
      if (n <= step && n >= bestCp) bestCp = n;
    }
    let text = cps[String(bestCp)] || "";
    let caret = text.length;
    const ops = activeScene.ops;
    const startIdx = bestCp === 0 && ops[0][4] === "open" ? 1 : bestCp + 1;
    for (let i = startIdx; i <= step; i++) {
      const op = ops[i];
      if (op[4] === "input" || op[4] === "restore" || op[4] === "replace_all" || op[4] === "external_reload") {
        const off = op[5], del = op[6], ins = op[7];
        text = text.slice(0, off) + ins + text.slice(off + del);
        caret = off + ins.length;
      }
    }
    return { text, caret };
  }

  function renderStep(step) {
    if (!activeScene || !activeScene.ops.length) {
      $("paperBox").textContent = "(기록된 연산 없음)";
      return;
    }
    currentStep = Math.max(0, Math.min(step, activeScene.ops.length - 1));
    $("scrubber").value = String(currentStep);
    const { text, caret } = reconstructAt(currentStep);
    const box = $("paperBox");
    box.textContent = "";
    box.appendChild(document.createTextNode(text.slice(0, caret)));
    const cur = document.createElement("span");
    cur.className = "caret";
    box.appendChild(cur);
    box.appendChild(document.createTextNode(text.slice(caret)));

    const op = activeScene.ops[currentStep];
    $("stepStatus").textContent = `단계 ${currentStep + 1} / ${activeScene.ops.length} · r${op[1]} · ${op[4]} · ${op[3]} · ${text.length.toLocaleString("ko-KR")}자`;
  }

  function loadScene(idx) {
    pause();
    activeScene = DATA.scenes[idx] || null;
    if (!activeScene) return;
    const st = activeScene.meta || {};
    const fm = st.final_metrics || {};
    const totalOps = st.total_ops || 0;
    const imePct = totalOps ? ((st.ime_or_single_ops / totalOps) * 100).toFixed(1) : "0.0";
    $("metricsGrid").innerHTML = [
      ["공백 포함", `${Number(fm.with_spaces || 0).toLocaleString("ko-KR")}자`],
      ["공백 제외", `${Number(fm.without_spaces || 0).toLocaleString("ko-KR")}자`],
      ["총 저널 연산", `${Number(totalOps).toLocaleString("ko-KR")}회`],
      ["집필 세션", `${st.sessions_count || 0}회 (${st.total_active_min || 0}분)`],
      ["1~2자 입력", `${Number(st.ime_or_single_ops || 0).toLocaleString("ko-KR")}회 (${imePct}%)`],
      ["삭제 · 수정", `${Number(st.delete_ops || 0).toLocaleString("ko-KR")}회`],
      ["50자 초과 삽입", `${st.large_inserts_count || 0}건`],
    ].map(([k, v]) => `<div class="metric-box"><small>${k}</small><strong>${v}</strong></div>`).join("");

    $("scrubber").max = String(Math.max(0, activeScene.ops.length - 1));

    const sBox = $("sessionList");
    sBox.innerHTML = "";
    for (const s of activeScene.sessions || []) {
      const btn = document.createElement("button");
      btn.className = "side-item";
      btn.textContent = `#${s.index} ${s.start_at.slice(5, 16).replace("T", " ")} (${s.active_min}분, ${s.net_chars >= 0 ? "+" : ""}${s.net_chars}자)`;
      btn.addEventListener("click", () => { pause(); renderStep(s.start_step); });
      sBox.appendChild(btn);
    }

    const lBox = $("largeList");
    lBox.innerHTML = "";
    if (!(activeScene.large_inserts || []).length) {
      lBox.innerHTML = '<div style="font-size:12.5px; color:var(--muted);">50자 초과 일괄 삽입 없음</div>';
    } else {
      for (const li of activeScene.large_inserts) {
        const btn = document.createElement("button");
        btn.className = "side-item";
        btn.textContent = `+${li.len}자 (r${li.revision}) ${li.preview}`;
        btn.addEventListener("click", () => { pause(); renderStep(li.step); });
        lBox.appendChild(btn);
      }
    }
    renderStep(Math.max(0, activeScene.ops.length - 1));
  }

  function pause() {
    playing = false;
    $("playBtn").textContent = "▶ 재생";
    if (rafId) { cancelAnimationFrame(rafId); rafId = null; }
  }

  function play() {
    if (!activeScene || !activeScene.ops.length) return;
    if (currentStep >= activeScene.ops.length - 1) renderStep(0);
    playing = true;
    $("playBtn").textContent = "⏸ 일시정지";
    lastFrameTs = performance.now();
    opBudget = 0;
    rafId = requestAnimationFrame(tick);
  }

  function tick(now) {
    if (!playing || !activeScene) return;
    const dtSec = Math.min(0.1, (now - lastFrameTs) / 1000);
    lastFrameTs = now;
    const mode = $("modeSelect").value;
    const speed = Number($("speedSelect").value);
    if (mode === "timelapse") {
      opBudget += dtSec * speed;
      const steps = Math.floor(opBudget);
      if (steps >= 1) {
        opBudget -= steps;
        const next = Math.min(activeScene.ops.length - 1, currentStep + steps);
        renderStep(next);
        if (next >= activeScene.ops.length - 1) { pause(); return; }
      }
    } else {
      opBudget += dtSec * 1000 * (speed / 5);
      let next = currentStep;
      while (next < activeScene.ops.length - 1) {
        const gap = Math.min(1500, Math.max(10, activeScene.ops[next + 1][2] - activeScene.ops[next][2]));
        if (opBudget >= gap) { opBudget -= gap; next++; } else break;
      }
      if (next !== currentStep) {
        renderStep(next);
        if (next >= activeScene.ops.length - 1) { pause(); return; }
      }
    }
    rafId = requestAnimationFrame(tick);
  }

  $("sceneSelect").addEventListener("change", (e) => loadScene(Number(e.target.value)));
  $("playBtn").addEventListener("click", () => (playing ? pause() : play()));
  $("stepStartBtn").addEventListener("click", () => { pause(); renderStep(0); });
  $("stepEndBtn").addEventListener("click", () => { pause(); renderStep(activeScene ? activeScene.ops.length - 1 : 0); });
  $("stepBackBtn").addEventListener("click", () => { pause(); renderStep(currentStep - 1); });
  $("stepFwdBtn").addEventListener("click", () => { pause(); renderStep(currentStep + 1); });
  $("scrubber").addEventListener("input", (e) => { pause(); renderStep(Number(e.target.value)); });
  $("themeBtn").addEventListener("click", () => {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
  });

  renderHeader();
  renderProofsTable();
  loadScene(0);
})();
</script>
</body>
</html>
"""
        return template.replace("__TITLE_ESC__", html.escape(report_title)).replace("__JSON_PAYLOAD__", json_payload)

    def export_scene_proof_html(self, scene_id: str, output_dir: Path | None = None) -> dict[str, Any]:
        """Export a standalone HTML timelapse + hash-chain + TSR proof report for a single scene."""
        self.editor_store.flush_all()
        integrity = self.editor_store.verify_journal_integrity()
        book = self.book_manager.get_book()
        meta = self.book_manager.find_scene(scene_id)
        scene_title = meta["scene"]["title"] if meta else scene_id
        payload = self._build_scene_replay_payload(scene_id, scene_title)
        if payload is None:
            raise FileNotFoundError(f"내보낼 타자 기록이 없습니다: {scene_id}")

        daily_proofs = self._collect_embedded_daily_proofs()
        report_title = f"{book.get('title', '')} — {scene_title}"
        html_doc = self._render_standalone_html(
            report_title=report_title,
            book_meta=book,
            integrity=integrity,
            scenes_payloads=[payload],
            daily_proofs=daily_proofs,
        )

        out_root = (Path(output_dir).resolve() if output_dir else (self.book_dir / "proofs" / "reports"))
        out_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{safe_report_name(book.get('title', 'Book'))}_{safe_report_name(scene_title)}_타임랩스_{stamp}.html"
        out_path = out_root / filename
        atomic_write_text(out_path, html_doc)

        return {
            "html_path": str(out_path),
            "filename": filename,
            "size_bytes": out_path.stat().st_size,
            "total_ops": len(payload["ops"]),
            "integrity_ok": integrity["ok"],
            "stamped_days": sum(1 for p in daily_proofs if p.get("tsr_b64")),
        }

    def export_book_proof_bundle(self, output_dir: Path | None = None, *, include_zip: bool = True) -> dict[str, Any]:
        """Export whole-book standalone HTML timelapse + optional ZIP with raw .tsr/.tsq proof files."""
        self.editor_store.flush_all()
        integrity = self.editor_store.verify_journal_integrity()
        book = self.book_manager.get_book()
        active_scenes = self.book_manager.all_active_scenes()

        scenes_payloads: list[dict[str, Any]] = []
        total_ops = 0
        for item in active_scenes:
            label = f"{item['chapter_title']} · {item['title']}"
            pl = self._build_scene_replay_payload(item["scene_id"], label)
            if pl is not None:
                scenes_payloads.append(pl)
                total_ops += len(pl["ops"])

        if not scenes_payloads:
            raise RuntimeError("내보낼 타자 기록이 아직 없습니다.")

        daily_proofs = self._collect_embedded_daily_proofs()
        book_title = str(book.get("title") or "BookWorkshop")
        html_doc = self._render_standalone_html(
            report_title=f"{book_title} — 전체 원고 AI 미사용 증명서",
            book_meta=book,
            integrity=integrity,
            scenes_payloads=scenes_payloads,
            daily_proofs=daily_proofs,
        )

        out_root = (Path(output_dir).resolve() if output_dir else (self.book_dir / "proofs" / "reports"))
        out_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_book = safe_report_name(book_title)

        html_path_str = ""
        zip_path_str = ""
        if include_zip:
            zip_name = f"{safe_book}_AI미사용_증명묶음_{stamp}.zip"
            zip_path = out_root / zip_name
            guide_text = (
                f"[{book_title}] AI 미사용 집필 과정 및 RFC 3161 시간 증명 안내\n"
                f"생성 시각: {now_iso()}\n"
                f"해시 체인 무결성: {'정상 통과' if integrity['ok'] else '경고'}\n"
                f"최신 체인 해시: {integrity['latest_chain_hash']}\n\n"
                "=================================================================\n"
                "1. 편집자 · 담당자용 확인 방법 (별도 프로그램 설치 불필요)\n"
                "=================================================================\n"
                "- 이 압축 파일을 푼 뒤 '타임랩스_증명서.html'을 크롬/엣지 브라우저로 열면\n"
                "  모든 씬의 타자 과정(타임랩스), 수정·삭제 통계, 일별 시간 도장 내역을\n"
                "  눈으로 바로 재생해 확인하실 수 있습니다.\n\n"
                "=================================================================\n"
                "2. 기술팀 · 법무팀용 2단계 암호 검증 방법\n"
                "=================================================================\n"
                "[1단계] 원고 파일과 지문(SHA-256) 일치 확인\n"
                "  - 포함된 manuscripts/<씬ID>.md의 SHA-256 해시가\n"
                "    proofs/<YYYY-MM-DD>/proof_manifest.json 내부 \"sha256\" 값과\n"
                "    일치하는지 확인합니다. (PowerShell 예시)\n"
                "    Get-FileHash manuscripts\\<씬ID>.md -Algorithm SHA256\n\n"
                "[2단계] 외부 공인 시점확인(.tsr) 서명 및 발급 시각 검증\n"
                "  - OpenSSL이 설치된 환경에서 도장 내용 및 서명을 독립 검증합니다.\n"
                "    openssl ts -reply -in proofs/<YYYY-MM-DD>/proof_manifest.tsr -text\n"
                "    openssl ts -verify -data proofs/<YYYY-MM-DD>/proof_manifest.json -in proofs/<YYYY-MM-DD>/proof_manifest.tsr -CAfile <DigiCert루트CA.pem>\n"
                "  - DigiCert 공식 루트 인증서: https://www.digicert.com/kb/digicert-root-certificates.htm\n"
            )
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("타임랩스_증명서.html", html_doc.encode("utf-8"))
                zf.writestr("검증방법_안내.txt", guide_text.encode("utf-8"))

                book_json = self.book_dir / "book.json"
                if book_json.is_file():
                    zf.write(book_json, arcname="book.json")

                manuscripts_root = self.book_dir / "manuscripts"
                if manuscripts_root.is_dir():
                    for md_file in sorted(manuscripts_root.glob("*.md")):
                        if md_file.is_file():
                            zf.write(md_file, arcname=f"manuscripts/{md_file.name}")

                proofs_root = self.book_dir / "proofs"
                if proofs_root.is_dir():
                    for entry in sorted(proofs_root.iterdir()):
                        if not entry.is_dir() or entry.name == "reports":
                            continue
                        for f in sorted(entry.rglob("*")):
                            if f.is_file():
                                rel = f.relative_to(self.book_dir).as_posix()
                                zf.write(f, arcname=rel)
            zip_path_str = str(zip_path)
        else:
            html_name = f"{safe_book}_AI미사용_증명서_{stamp}.html"
            html_path = out_root / html_name
            atomic_write_text(html_path, html_doc)
            html_path_str = str(html_path)

        return {
            "html_path": html_path_str,
            "zip_path": zip_path_str,
            "size_bytes": Path(zip_path_str or html_path_str).stat().st_size,
            "total_scenes": len(scenes_payloads),
            "total_ops": total_ops,
            "integrity_ok": integrity["ok"],
            "stamped_days": sum(1 for p in daily_proofs if p.get("tsr_b64")),
        }
