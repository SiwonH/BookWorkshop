"""Phase 3 tests: timeline reconstruction, diff, non-destructive restore, and HTML + TSR proof export."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.book_manager import BookManager
from app.editor_store import CHECKPOINT_INTERVAL, EditorStore
from app.main import WorkshopAPI
from app.replay_store import ReplayStore
from app.timestamp_proof import _der_int, _der_tlv, build_tsq, create_daily_proof


def _fake_tsr(status_code: int = 0) -> bytes:
    pki = _der_tlv(0x30, _der_int(status_code))
    tok = _der_tlv(0x30, b"\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02")
    return _der_tlv(0x30, pki + tok)


class TestPhase3Replay(unittest.TestCase):
    def _build_rich_scene(self, tmp: str) -> tuple[Path, BookManager, EditorStore, ReplayStore, str]:
        book_dir = Path(tmp) / "ProofBook"
        bm = BookManager()
        book = bm.create_book(book_dir, "증명 테스트 단행본", author="작가")
        sid = book["parts"][0]["chapters"][0]["scenes"][0]["id"]
        store = EditorStore(book_dir, snapshot_delay=0.05)
        store.initialize()
        store.ensure_scene(sid)

        rev = 0
        text = ""
        for ch in "첫 번째 문장입니다.\n두 번째 문단 시작":
            r = store.apply_operation(scene_id=sid, base_revision=rev, start_offset=len(text), delete_count=0, insert_text=ch)
            rev = r["state"]["revision"]
            text = r["state"]["content"]

        store.create_snapshot(sid, "milestone", label="초반 도입")

        # > 50 char paste (flagged as large insert)
        large_chunk = "\n" + ("다" * 65)
        r_large = store.apply_operation(scene_id=sid, base_revision=rev, start_offset=len(text), delete_count=0, insert_text=large_chunk)
        rev = r_large["state"]["revision"]
        text = r_large["state"]["content"]

        # Cross CHECKPOINT_INTERVAL (200)
        for _ in range(CHECKPOINT_INTERVAL + 5):
            r_more = store.apply_operation(scene_id=sid, base_revision=rev, start_offset=len(text), delete_count=0, insert_text="x")
            rev = r_more["state"]["revision"]
            text = r_more["state"]["content"]

        store.flush_all()
        replay = ReplayStore(book_dir, bm, store)
        return book_dir, bm, store, replay, sid

    def test_timeline_sessions_large_inserts_and_fast_reconstruction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, store, replay, sid = self._build_rich_scene(tmp)
            tl = replay.get_scene_timeline(sid)

            self.assertGreater(tl["stats"]["total_ops"], CHECKPOINT_INTERVAL + 10)
            self.assertEqual(tl["stats"]["mismatched_hashes"], 0)
            self.assertEqual(tl["stats"]["large_inserts_count"], 1)
            self.assertGreaterEqual(len(tl["sessions"]), 1)
            self.assertTrue(any(m["label"] == "초반 도입" for m in tl["milestones"]))
            self.assertEqual(len(tl["steps"]), tl["stats"]["total_ops"])

            tl_light = replay.get_scene_timeline(sid, include_steps=False, verify_hashes=False)
            self.assertEqual(tl_light["steps"], [])
            for k in ("total_ops", "sessions_count", "large_inserts_count", "final_metrics"):
                self.assertEqual(tl_light["stats"][k], tl["stats"][k])
            self.assertEqual(tl_light["sessions"], tl["sessions"])
            self.assertEqual(tl_light["milestones"], tl["milestones"])

            # Reconstruct at early, pre-checkpoint, exact-checkpoint, post-checkpoint, and final steps
            s0 = replay.reconstruct_scene_at(sid, 0, include_diff=True)
            self.assertTrue(s0["hash_matched"])
            self.assertEqual(s0["content"], "")
            self.assertFalse(s0["diff"]["identical"])

            s11 = replay.reconstruct_scene_at(sid, 11, include_diff=True)
            self.assertTrue(s11["hash_matched"])
            self.assertEqual(s11["content"], "첫 번째 문장입니다.")

            for step_probe in (CHECKPOINT_INTERVAL - 1, CHECKPOINT_INTERVAL, CHECKPOINT_INTERVAL + 2):
                s_cp = replay.reconstruct_scene_at(sid, step_probe, include_diff=True)
                self.assertTrue(s_cp["hash_matched"], f"hash mismatch at step {step_probe}")

            s_mid = replay.reconstruct_scene_at(sid, 202, include_diff=True)
            self.assertTrue(s_mid["hash_matched"])

            last_idx = tl["stats"]["total_ops"] - 1
            s_last = replay.reconstruct_scene_at(sid, last_idx, include_diff=True)
            self.assertTrue(s_last["hash_matched"])
            self.assertTrue(s_last["diff"]["identical"])

            store.close()

    def test_non_destructive_restore_preserves_timeline_and_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, store, replay, sid = self._build_rich_scene(tmp)
            tl_before = replay.get_scene_timeline(sid)
            early = replay.reconstruct_scene_at(sid, 11, include_diff=False)

            restored_doc = store.restore_content(sid, early["content"], trigger_label="과거 시점 테스트")
            self.assertEqual(restored_doc["content"], "첫 번째 문장입니다.")

            tl_after = replay.get_scene_timeline(sid)
            self.assertEqual(tl_after["stats"]["total_ops"], tl_before["stats"]["total_ops"] + 1)
            self.assertTrue(any(m["trigger"] == "before_restore" for m in tl_after["milestones"]))

            integrity = store.verify_journal_integrity()
            self.assertTrue(integrity["ok"], integrity)
            store.close()

    def test_export_scene_html_and_book_zip_with_embedded_tsr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book_dir, bm, store, replay, sid = self._build_rich_scene(tmp)

            def fake_tsa(sha_hex: str, **_kw):
                return {
                    "ok": True,
                    "tsa_url": "https://freetsa.org/tsr",
                    "tsq_bytes": build_tsq(bytes.fromhex(sha_hex)),
                    "tsr_bytes": _fake_tsr(0),
                    "stamped_at": "2026-12-07T19:30:00+09:00",
                }

            create_daily_proof(book_dir, bm, store, tsa_enabled=True, requester=fake_tsa, proof_date="2026-12-07")

            scene_res = replay.export_scene_proof_html(sid)
            html_file = Path(scene_res["html_path"])
            self.assertTrue(html_file.is_file())
            self.assertEqual(scene_res["stamped_days"], 1)
            html_text = html_file.read_text(encoding="utf-8")
            self.assertIn("freetsa.org", html_text)
            self.assertIn("tsr_b64", html_text)
            self.assertNotIn("200자 원고지", html_text)
            self.assertNotIn("원고지", html_text)
            self.assertNotIn("노벨피아", html_text)

            bundle_res = replay.export_book_proof_bundle(include_zip=True)
            self.assertEqual(bundle_res["html_path"], "")
            zip_file = Path(bundle_res["zip_path"])
            self.assertTrue(zip_file.is_file())
            loose_bundle_htmls = list((book_dir / "proofs" / "reports").glob("*_AI미사용_증명서_*.html"))
            self.assertEqual(loose_bundle_htmls, [])
            with zipfile.ZipFile(zip_file, "r") as zf:
                names = set(zf.namelist())
                manifest_raw = zf.read("proofs/2026-12-07/proof_manifest.json").decode("utf-8")
                md_bytes = zf.read(f"manuscripts/{sid}.md")
            self.assertIn("타임랩스_증명서.html", names)
            self.assertIn("검증방법_안내.txt", names)
            self.assertIn("book.json", names)
            self.assertIn(f"manuscripts/{sid}.md", names)
            self.assertIn("proofs/2026-12-07/proof_manifest.tsr", names)
            self.assertIn("proofs/2026-12-07/proof_manifest.tsq", names)
            self.assertIn("proofs/2026-12-07/proof_manifest.json", names)

            import hashlib
            import json
            manifest_obj = json.loads(manifest_raw)
            zip_md_sha = hashlib.sha256(md_bytes).hexdigest()
            manifest_scene = next(s for s in manifest_obj["scenes"] if s["scene_id"] == sid)
            self.assertEqual(zip_md_sha, manifest_scene["sha256"])

            store.close()

    def test_workshop_api_replay_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            global_dir = Path(tmp) / "global"
            book_dir = Path(tmp) / "Book"
            api = WorkshopAPI(global_dir=global_dir, snapshot_delay=0.05)
            created = api.create_book(str(book_dir), "API 타임랩스 테스트", "테스터")
            sid = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
            api.open_scene(sid)
            api.apply_operation(sid, 0, 0, 0, "안녕")
            api.apply_operation(sid, 1, 2, 0, "하세요")

            tl = api.get_scene_timeline(sid)
            self.assertTrue(tl["ok"])
            self.assertEqual(tl["stats"]["total_ops"], 3)

            rec = api.reconstruct_scene_at(sid, 1, True)
            self.assertTrue(rec["ok"])
            self.assertEqual(rec["content"], "안녕")

            exp_html = api.export_scene_proof_html(sid)
            self.assertTrue(exp_html["ok"])
            self.assertTrue(Path(exp_html["html_path"]).is_file())

            exp_bundle = api.export_book_proof_bundle(True)
            self.assertTrue(exp_bundle["ok"])
            self.assertTrue(Path(exp_bundle["zip_path"]).is_file())

            api.shutdown()


if __name__ == "__main__":
    unittest.main()
