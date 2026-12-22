"""Phase 1 unit and integration tests for BookWorkshop Lite core layer."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.book_manager import BookManager, SingleInstanceLock
from app.editor_store import CHECKPOINT_INTERVAL, EditorStore, text_hash
from app.korean_tools import (
    adjust_korean_josa,
    count_text_metrics,
    find_matches,
    has_korean_batchim,
    is_rieul_batchim,
    replace_text_korean,
)
from app.main import WorkshopAPI
from app.timestamp_proof import (
    _der_int,
    _der_tlv,
    build_tsq,
    create_daily_proof,
    list_daily_proofs,
    parse_tsr_status,
)


def _fake_tsr_bytes(status_code: int = 0, include_token: bool = True) -> bytes:
    """Construct a minimal syntactically valid DER TimeStampResp for unit tests."""
    pki_status_info = _der_tlv(0x30, _der_int(status_code))
    if include_token:
        fake_content_info = _der_tlv(0x30, b"\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02")
        return _der_tlv(0x30, pki_status_info + fake_content_info)
    return _der_tlv(0x30, pki_status_info)


class TestKoreanTools(unittest.TestCase):
    def test_batchim_and_rieul(self) -> None:
        self.assertTrue(has_korean_batchim("수진"))
        self.assertFalse(has_korean_batchim("지아"))
        self.assertTrue(has_korean_batchim("서울"))
        self.assertTrue(is_rieul_batchim("서울"))
        self.assertFalse(is_rieul_batchim("부산"))

    def test_adjust_josa(self) -> None:
        self.assertEqual(adjust_korean_josa("민수", "은"), "는")
        self.assertEqual(adjust_korean_josa("지현", "는"), "은")
        self.assertEqual(adjust_korean_josa("민수", "이"), "가")
        self.assertEqual(adjust_korean_josa("지현", "가"), "이")
        self.assertEqual(adjust_korean_josa("민수", "을"), "를")
        self.assertEqual(adjust_korean_josa("지현", "를"), "을")
        self.assertEqual(adjust_korean_josa("민수", "이에요"), "예요")
        self.assertEqual(adjust_korean_josa("지현", "예요"), "이에요")
        # Rieul exception for 으로/로
        self.assertEqual(adjust_korean_josa("서울", "으로"), "로")
        self.assertEqual(adjust_korean_josa("부산", "로"), "으로")
        self.assertEqual(adjust_korean_josa("하늘", "으로"), "로")
        self.assertEqual(adjust_korean_josa("바다", "으로"), "로")

    def test_find_and_replace_korean(self) -> None:
        sample = "철수는 서울로 갔다. 철수가 철수에게 말했다. 철수별곡도 있다."
        matches = find_matches(sample, "철수", enable_josa=True)
        self.assertEqual(len(matches), 3)
        self.assertEqual([m["josa"] for m in matches], ["는", "가", "에게"])

        res = replace_text_korean(sample, "철수", "민정", enable_josa=True)
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["adjusted_count"], 2)  # 는->은, 가->이; 에게 invariant
        self.assertIn("민정은 서울로 갔다. 민정이 민정에게 말했다.", res["text"])
        self.assertEqual(len(res["warnings"]), 1)  # 철수별곡 residual warning

    def test_count_text_metrics_excludes_manuscript_paper(self) -> None:
        m = count_text_metrics("가나다 라마바\r\n\r\n사아자")
        self.assertEqual(m["with_spaces"], 12)  # "가나다 라마바\n\n사아자" -> 7 + 2 + 3
        self.assertEqual(m["without_spaces"], 9)
        self.assertEqual(m["lines"], 3)
        self.assertEqual(m["paragraphs"], 2)
        self.assertNotIn("manuscript_pages", m)
        self.assertNotIn("200", " ".join(m.keys()))


class TestBookManagerAndLock(unittest.TestCase):
    def test_single_instance_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "app.lock"
            lock_name = f"Local\\BookWorkshopTestLock_{time.time_ns()}"
            lock1 = SingleInstanceLock(lock_name=lock_name, lock_file=lock_path)
            lock2 = SingleInstanceLock(lock_name=lock_name, lock_file=lock_path)
            self.assertTrue(lock1.acquire())
            self.assertTrue(lock_path.is_file())
            self.assertFalse(lock2.acquire())
            lock1.release()
            self.assertFalse(lock_path.exists())
            self.assertTrue(lock2.acquire())
            lock2.release()

    def test_book_crud_hold_and_reorder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book_dir = Path(tmp) / "MyBook"
            bm = BookManager()
            book = bm.create_book(book_dir, "나의 첫 단행본", author="홍길동")
            self.assertEqual(book["title"], "나의 첫 단행본")
            self.assertTrue((book_dir / "book.json").is_file())
            self.assertTrue((book_dir / "manuscripts").is_dir())

            with self.assertRaises(FileExistsError):
                bm.create_book(book_dir, "중복")

            ch1_id = book["parts"][0]["chapters"][0]["id"]
            sc1_id = book["parts"][0]["chapters"][0]["scenes"][0]["id"]
            sc2 = bm.create_scene(ch1_id, "씬 2")
            bm.rename_scene(sc2["id"], "씬 2 · 수정")
            bm.update_scene_status(sc2["id"], "revise")
            # Immutable scene_id file path
            self.assertTrue((book_dir / "manuscripts" / f"{sc2['id']}.md").is_file())

            # Cannot delete non-empty chapter or part
            with self.assertRaises(ValueError):
                bm.delete_chapter(ch1_id)
            with self.assertRaises(ValueError):
                bm.delete_part(book["parts"][0]["id"])

            # Hold and restore
            bm.move_scene_to_hold(sc2["id"])
            self.assertEqual(len(bm.get_book()["hold_scenes"]), 1)
            self.assertEqual(len(bm.all_active_scenes()), 1)
            bm.restore_scene_from_hold(sc2["id"])
            self.assertEqual(len(bm.get_book()["hold_scenes"]), 0)
            self.assertEqual(len(bm.all_active_scenes()), 2)

            # Reorder validation: missing scene rejected
            part_id = book["parts"][0]["id"]
            with self.assertRaises(ValueError):
                bm.reorder_tree([{"id": part_id, "chapters": [{"id": ch1_id, "scenes": [sc1_id]}]}])

            # Valid reverse reorder
            reordered = bm.reorder_tree([{"id": part_id, "chapters": [{"id": ch1_id, "scenes": [sc2["id"], sc1_id]}]}])
            self.assertEqual([s["id"] for s in reordered["parts"][0]["chapters"][0]["scenes"]], [sc2["id"], sc1_id])


class TestEditorStore(unittest.TestCase):
    def _setup_book(self, tmp: str) -> tuple[Path, BookManager, EditorStore, str]:
        book_dir = Path(tmp) / "Book"
        bm = BookManager()
        book = bm.create_book(book_dir, "테스트 책")
        scene_id = book["parts"][0]["chapters"][0]["scenes"][0]["id"]
        store = EditorStore(book_dir, snapshot_delay=0.05)
        store.initialize()
        return book_dir, bm, store, scene_id

    def test_journal_chain_checkpoints_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book_dir, _, store, sid = self._setup_book(tmp)
            state = store.ensure_scene(sid)
            self.assertEqual(state["revision"], 0)

            # Edit with Hangul + emoji (surrogate/non-BMP codepoints)
            res1 = store.apply_operation(
                scene_id=sid,
                base_revision=0,
                start_offset=0,
                delete_count=0,
                insert_text="첫 문장 😀입니다.",
            )
            self.assertFalse(res1["conflict"])
            rev = res1["state"]["revision"]
            self.assertEqual(rev, 1)

            # Conflict check
            conflict = store.apply_operation(
                scene_id=sid,
                base_revision=0,
                start_offset=0,
                delete_count=0,
                insert_text="충돌",
            )
            self.assertTrue(conflict["conflict"])

            # Delete emoji and check deleted_text recorded accurately
            res2 = store.apply_operation(
                scene_id=sid,
                base_revision=rev,
                start_offset=5,
                delete_count=1,
                insert_text="",
            )
            rev = res2["state"]["revision"]
            self.assertEqual(res2["state"]["content"], "첫 문장 입니다.")

            # Apply enough ops to cross CHECKPOINT_INTERVAL (200)
            for i in range(CHECKPOINT_INTERVAL + 2):
                r = store.apply_operation(
                    scene_id=sid,
                    base_revision=rev,
                    start_offset=len(res2["state"]["content"]) + i,
                    delete_count=0,
                    insert_text="a",
                )
                rev = r["state"]["revision"]

            # Debounced flush + explicit flush
            time.sleep(0.12)
            store.flush_all()
            md_path = book_dir / "manuscripts" / f"{sid}.md"
            self.assertIn("첫 문장 입니다.", md_path.read_text(encoding="utf-8"))

            integrity = store.verify_journal_integrity()
            self.assertTrue(integrity["ok"], integrity)
            self.assertTrue(integrity["chain_valid"])
            self.assertTrue(integrity["replay_valid"])

            with closing(sqlite3.connect(str(store.db_path))) as conn:
                cp_count = conn.execute("SELECT COUNT(*) FROM checkpoints WHERE scene_id=?", (sid,)).fetchone()[0]
                del_txt = conn.execute("SELECT deleted_text FROM journal WHERE scene_id=? AND revision=2", (sid,)).fetchone()[0]
            self.assertGreaterEqual(cp_count, 2)
            self.assertEqual(del_txt, "😀")

            # Tamper with 1 row in SQLite and confirm detection!
            with closing(sqlite3.connect(str(store.db_path))) as conn:
                with conn:
                    conn.execute("UPDATE journal SET insert_text='위조' WHERE revision=1")
            tampered = store.verify_journal_integrity()
            self.assertFalse(tampered["ok"])
            self.assertFalse(tampered["chain_valid"])

    def test_crash_recovery_external_reload_restore_and_trash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book_dir, bm, store, sid = self._setup_book(tmp)
            # Slow timer to simulate crash before disk flush
            slow_store = EditorStore(book_dir, snapshot_delay=30.0)
            slow_store.initialize()
            slow_store.ensure_scene(sid)
            slow_store.apply_operation(scene_id=sid, base_revision=0, start_offset=0, delete_count=0, insert_text="미저장 본문")
            # Cancel timer without flushing, simulate restart
            slow_store._cancel_timer(sid)

            restarted = EditorStore(book_dir, snapshot_delay=0.05)
            restarted.initialize()
            rec = restarted.ensure_scene(sid)
            self.assertTrue(rec["recovered_from_journal"])
            self.assertEqual(rec["content"], "미저장 본문")
            restarted.flush_all()

            # External MD modification reload
            md_path = book_dir / "manuscripts" / f"{sid}.md"
            md_path.write_text("외부 편집기 수정본", encoding="utf-8")
            ext = restarted.ensure_scene(sid)
            self.assertEqual(ext["content"], "외부 편집기 수정본")

            # Non-destructive restore
            restored = restarted.restore_content(sid, "미저장 본문", trigger_label="테스트 복원")
            self.assertEqual(restored["content"], "미저장 본문")
            snaps = restarted.list_snapshots(sid)
            self.assertTrue(any(s["trigger"] == "before_restore" for s in snaps))

            # Trash & restore
            trash_item = restarted.trash_scene(sid, title="씬 1", chapter_id=bm.get_book()["parts"][0]["chapters"][0]["id"])
            self.assertFalse(md_path.exists())
            self.assertEqual(len(restarted.list_trash()), 1)

            # Refuse restore if target exists
            md_path.write_text("충돌 파일", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                restarted.restore_trash(trash_item["id"])
            md_path.unlink()

            restored_trash = restarted.restore_trash(trash_item["id"])
            self.assertEqual(restored_trash["document"]["content"], "미저장 본문")
            self.assertEqual(len(restarted.list_trash()), 0)

            integrity = restarted.verify_journal_integrity()
            self.assertTrue(integrity["ok"], integrity)
            restarted.close()

    def test_auxiliary_stores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, store, sid = self._setup_book(tmp)
            store.save_free_memos([{"body": "자유 메모 1"}])
            store.save_drawer_items([{"source_scene_id": sid, "text": "보관 문단"}])
            nc = store.get_notes_cuts()
            self.assertEqual(len(nc["free_memos"]), 1)
            self.assertEqual(len(nc["drawer"]), 1)

            self.assertEqual(store.set_line_indents(sid, [1, 2, 0, 0]), [1, 2])
            self.assertEqual(store.get_line_indents(sid), [1, 2])

            prefs = store.set_editor_prefs({"font_family": "Batang", "font_size": 20, "line_height": 1.9, "indent_mode": "fullwidth", "indent_on_enter": True, "export_first_line_indent": True})
            self.assertEqual(prefs["font_size"], 20.0)

            transforms = store.set_text_transforms([
                {"source": "--", "target": "―", "kind": "replace", "keep_boundary": False, "trigger_keys": ["Space", "Enter"], "enabled": True},
                {"source": "\"", "target": "“", "suffix": "”", "kind": "stateful", "end_keys": ["Enter"], "enabled": True},
            ])
            self.assertEqual(len(transforms), 2)


class TestTimestampProof(unittest.TestCase):
    def test_tsq_build_and_tsr_parse(self) -> None:
        digest = bytes.fromhex(text_hash("hello"))
        tsq = build_tsq(digest, nonce=123456789)
        self.assertEqual(tsq[0], 0x30)
        # SHA-256 OID bytes present
        self.assertIn(bytes.fromhex("0609608648016503040201"), tsq)
        self.assertIn(digest, tsq)

        ok_status = parse_tsr_status(_fake_tsr_bytes(0, True))
        self.assertTrue(ok_status["valid_der"])
        self.assertTrue(ok_status["granted"])
        self.assertEqual(ok_status["status_code"], 0)

        rej_status = parse_tsr_status(_fake_tsr_bytes(2, False))
        self.assertTrue(rej_status["valid_der"])
        self.assertFalse(rej_status["granted"])

        bad_status = parse_tsr_status(b"\x00\x01")
        self.assertFalse(bad_status["valid_der"])
        self.assertFalse(bad_status["granted"])

    def test_create_daily_proof_online_and_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book_dir = Path(tmp) / "Book"
            bm = BookManager()
            book = bm.create_book(book_dir, "증명 테스트")
            sid = book["parts"][0]["chapters"][0]["scenes"][0]["id"]
            store = EditorStore(book_dir, snapshot_delay=0.05)
            store.initialize()
            store.ensure_scene(sid)
            store.apply_operation(scene_id=sid, base_revision=0, start_offset=0, delete_count=0, insert_text="집필 내용")

            # Mocked online TSA
            def fake_online(sha_hex: str, **_kw):
                return {
                    "ok": True,
                    "tsa_url": "https://mock.tsa/tsr",
                    "tsq_bytes": build_tsq(bytes.fromhex(sha_hex)),
                    "tsr_bytes": _fake_tsr_bytes(0, True),
                    "stamped_at": "2026-12-07T19:00:00+09:00",
                }

            rec = create_daily_proof(book_dir, bm, store, tsa_enabled=True, requester=fake_online, proof_date="2026-12-07")
            self.assertEqual(rec["tsa_status"], "stamped")
            self.assertTrue(rec["has_tsr"])
            self.assertTrue((book_dir / "proofs" / "2026-12-07" / "proof_manifest.tsr").is_file())

            # Offline fallback
            def fake_offline(_sha_hex: str, **_kw):
                return {"ok": False, "error": "network unreachable"}

            rec2 = create_daily_proof(book_dir, bm, store, tsa_enabled=True, requester=fake_offline, proof_date="2026-12-08")
            self.assertEqual(rec2["tsa_status"], "offline_pending")
            self.assertFalse(rec2["has_tsr"])
            self.assertTrue((book_dir / "proofs" / "2026-12-08" / "proof_manifest.tsq").is_file())

            proofs = list_daily_proofs(book_dir)
            self.assertEqual(len(proofs), 2)


class TestWorkshopAPI(unittest.TestCase):
    def test_end_to_end_api_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            global_dir = Path(tmp) / "global"
            book_dir = Path(tmp) / "NovelBook"
            api = WorkshopAPI(global_dir=global_dir, snapshot_delay=0.05)

            boot0 = api.get_bootstrap()
            self.assertTrue(boot0["ok"])
            self.assertFalse(boot0["has_book"])

            created = api.create_book(str(book_dir), "단행본 테스트", "작가A")
            self.assertTrue(created["ok"])
            self.assertTrue(created["has_book"])
            ch1_id = created["book"]["parts"][0]["chapters"][0]["id"]
            sc1_id = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]

            opened = api.open_scene(sc1_id)
            self.assertTrue(opened["ok"])

            op = api.apply_operation(sc1_id, 0, 0, 0, "지아는 서울로 갔다. 지아가 웃었다.")
            self.assertTrue(op["ok"])

            rep = api.replace_in_book("지아", "하준", enable_josa=True)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["total_count"], 2)

            sc_after = api.open_scene(sc1_id)
            self.assertEqual(sc_after["document"]["content"], "하준은 서울로 갔다. 하준이 웃었다.")

            snap = api.create_milestone(sc1_id, "초고 완료")
            self.assertTrue(snap["ok"])

            trashed = api.trash_scene(sc1_id)
            self.assertTrue(trashed["ok"])
            self.assertEqual(len(api.list_trash()["items"]), 1)

            restored = api.restore_trash(trashed["trash"]["id"])
            self.assertTrue(restored["ok"])
            self.assertEqual(len(api.list_trash()["items"]), 0)

            ch_view = api.open_chapter_scenes(ch1_id)
            self.assertTrue(ch_view["ok"])
            self.assertEqual(len(ch_view["scenes"]), 1)

            integrity = api.verify_integrity()
            self.assertTrue(integrity["ok"], integrity)

            shut = api.shutdown()
            self.assertTrue(shut["ok"])


if __name__ == "__main__":
    unittest.main()
