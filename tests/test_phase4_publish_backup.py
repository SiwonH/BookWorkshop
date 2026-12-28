"""Phase 4 tests: Book typesetting export (DOCX/EPUB3/TXT/MD) and dual Google Drive backup/drill/restore."""

from __future__ import annotations

import json
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from docx import Document

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.book_manager import BookManager
from app.editor_store import EditorStore
from app.export_store import ExportManager
from app.gdrive_backup import DB_ROTATION_KEEP, GDriveBackupManager
from app.gdrive_client import GDriveAuthExpiredError
from app.main import WorkshopAPI
from app.timestamp_proof import _der_int, _der_tlv, build_tsq


def _tiny_png_bytes() -> bytes:
    """Create a valid 1x1 RGBA PNG using Python stdlib only."""
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00\xff")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _fake_tsr() -> bytes:
    pki = _der_tlv(0x30, _der_int(0))
    tok = _der_tlv(0x30, b"\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02")
    return _der_tlv(0x30, pki + tok)


class LocalFakeDriveClient:
    """Simulates GDriveClient REST API behavior against a local filesystem directory."""

    def __init__(self, remote_root: Path, *, fail_auth: bool = False, email: str = "author@example.com") -> None:
        self.remote_root = Path(remote_root).resolve()
        self.remote_root.mkdir(parents=True, exist_ok=True)
        self.fail_auth = fail_auth
        self.email = email

    def status_info(self) -> dict:
        return {
            "oauth_configured": True,
            "signed_in": not self.fail_auth,
            "available": not self.fail_auth,
            "email": self.email,
            "public_pc_mode": False,
        }

    def _check_auth(self) -> None:
        if self.fail_auth:
            raise GDriveAuthExpiredError("invalid_grant: token expired")

    def _dir_for(self, parts: list[str]) -> Path:
        cur = self.remote_root
        for p in parts:
            cur = cur / str(p)
        return cur

    def list_path(self, parts: list[str]) -> list[dict]:
        self._check_auth()
        target = self._dir_for(parts)
        if not target.is_dir():
            return []
        out = []
        for p in sorted(target.iterdir()):
            out.append({
                "id": p.relative_to(self.remote_root).as_posix(),
                "name": p.name,
                "is_dir": p.is_dir(),
                "size": p.stat().st_size if p.is_file() else -1,
                "mod_time": "2026-12-07T19:35:00Z",
            })
        return out

    def upload_file_to_path(self, parts: list[str], filename: str, local_path: Path) -> dict:
        self._check_auth()
        dst_dir = self._dir_for(parts)
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / filename
        shutil.copy2(local_path, dst)
        return {
            "id": dst.relative_to(self.remote_root).as_posix(),
            "name": filename,
            "size": dst.stat().st_size,
            "mod_time": "2026-12-07T19:35:00Z",
        }

    def upload_dir(self, parts: list[str], local_dir: Path) -> list[dict]:
        self._check_auth()
        dst_dir = self._dir_for(parts)
        dst_dir.mkdir(parents=True, exist_ok=True)
        uploaded = []
        if local_dir.is_dir():
            for item in sorted(local_dir.iterdir()):
                if item.is_dir():
                    uploaded.extend(self.upload_dir([*parts, item.name], item))
                elif item.is_file():
                    uploaded.append(self.upload_file_to_path(parts, item.name, item))
        return uploaded

    def download_file_from_path(self, parts: list[str], filename: str, dest_path: Path) -> bool:
        self._check_auth()
        src = self._dir_for(parts) / filename
        if not src.is_file():
            return False
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest_path)
        return True

    def download_dir(self, parts: list[str], local_dir: Path) -> int:
        self._check_auth()
        src_dir = self._dir_for(parts)
        if not src_dir.is_dir():
            return 0
        local_dir.mkdir(parents=True, exist_ok=True)
        count = 0
        for item in sorted(src_dir.iterdir()):
            if item.is_dir():
                count += self.download_dir([*parts, item.name], local_dir / item.name)
            elif item.is_file():
                shutil.copy2(item, local_dir / item.name)
                count += 1
        return count

    def delete_file(self, file_id: str) -> None:
        self._check_auth()
        target = self.remote_root / file_id
        if target.is_file():
            target.unlink()

    def delete_file_at_path(self, parts: list[str], filename: str) -> bool:
        self._check_auth()
        target = self._dir_for(parts) / filename
        if target.is_file():
            target.unlink()
            return True
        return False


class TestPhase4PublishAndBackup(unittest.TestCase):
    def _create_sample_book(self, tmp: str) -> tuple[Path, BookManager, EditorStore]:
        book_dir = Path(tmp) / "NovelBook"
        bm = BookManager()
        book = bm.create_book(book_dir, "그림자의 계절", author="김작가")
        p1_id = book["parts"][0]["id"]
        ch1_id = book["parts"][0]["chapters"][0]["id"]
        sc1_id = book["parts"][0]["chapters"][0]["scenes"][0]["id"]
        sc2 = bm.create_scene(ch1_id, "씬 2 · 숨겨진 제목")
        ch2 = bm.create_chapter(p1_id, "제2장. 균열")
        sc3 = bm.create_scene(ch2["id"], "씬 3 · 새벽")
        sc_hold = bm.create_scene(ch2["id"], "보류된 씬")
        bm.move_scene_to_hold(sc_hold["id"])

        (book_dir / "cover.png").write_bytes(_tiny_png_bytes())
        bm.update_book_meta(
            subtitle="장편소설",
            front_matter={"cover_image": "cover.png", "dedication": "어머니께 바칩니다.", "preface": "이 책을 쓰며."},
            back_matter={"afterword": "끝까지 읽어주셔서 감사합니다.", "colophon": "초판 1쇄 2026년 12월"},
        )

        store = EditorStore(book_dir, snapshot_delay=0.05)
        store.initialize()
        for sid, text in (
            (sc1_id, "첫 번째 장면 본문입니다."),
            (sc2["id"], "두 번째 장면 본문입니다."),
            (sc3["id"], "제2장 본문입니다."),
            (sc_hold["id"], "절대 출판되면 안 되는 보류 씬"),
        ):
            store.ensure_scene(sid)
            store.apply_operation(scene_id=sid, base_revision=0, start_offset=0, delete_count=0, insert_text=text)
        store.flush_all()
        return book_dir, bm, store

    def test_export_book_all_formats_and_scene_merging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book_dir, bm, store = self._create_sample_book(tmp)
            exp = ExportManager(book_dir, bm, store)
            manifest = exp.export_book({
                "formats": ["docx", "epub", "txt", "md"],
                "page_size": "a5",
                "scene_divider": "asterisks",
                "include_cover": True,
                "include_toc": True,
                "include_front_matter": True,
                "include_back_matter": True,
            })

            self.assertEqual(manifest["chapter_count"], 2)
            self.assertEqual(len(manifest["files"]), 4)
            by_fmt = {f["format"]: Path(f["path"]) for f in manifest["files"]}

            # Markdown checks
            md_text = by_fmt["md"].read_text(encoding="utf-8")
            self.assertIn("그림자의 계절", md_text)
            self.assertIn("* * *", md_text)
            self.assertIn("어머니께 바칩니다.", md_text)
            self.assertIn("작가의 말", md_text)
            self.assertNotIn("씬 2 · 숨겨진 제목", md_text)
            self.assertNotIn("보류된 씬", md_text)
            self.assertNotIn("200자 원고지", md_text)
            self.assertNotIn("노벨피아", md_text)

            # TXT BOM checks
            txt_bytes = by_fmt["txt"].read_bytes()
            self.assertTrue(txt_bytes.startswith(b"\xef\xbb\xbf"))
            txt_str = by_fmt["txt"].read_text(encoding="utf-8-sig")
            self.assertIn("첫 번째 장면 본문입니다.", txt_str)
            self.assertNotIn("보류된 씬", txt_str)

            # DOCX checks via python-docx
            docx_doc = Document(str(by_fmt["docx"]))
            joined_docx = "\n".join(p.text for p in docx_doc.paragraphs)
            self.assertIn("그림자의 계절", joined_docx)
            self.assertIn("* * *", joined_docx)
            self.assertIn("초판 1쇄 2026년 12월", joined_docx)
            self.assertNotIn("보류된 씬", joined_docx)

            # EPUB 3 checks
            with zipfile.ZipFile(by_fmt["epub"], "r") as zf:
                names = zf.namelist()
                self.assertEqual(names[0], "mimetype")
                self.assertIn("OEBPS/nav.xhtml", names)
                self.assertIn("OEBPS/content.opf", names)
                self.assertIn("OEBPS/images/cover.png", names)
                ch1_xhtml = zf.read("OEBPS/chapter-0001.xhtml").decode("utf-8")
                self.assertIn("* * *", ch1_xhtml)
                self.assertNotIn("보류된 씬", ch1_xhtml)

            self.assertEqual(len(exp.list_exports()), 1)
            store.close()

    def test_gdrive_dual_backup_rotation_drill_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book_dir, bm, store = self._create_sample_book(tmp)
            exp = ExportManager(book_dir, bm, store)
            remote_fs = Path(tmp) / "fake_remote"
            client = LocalFakeDriveClient(remote_fs)

            def fake_tsa(sha_hex: str, **_kw):
                return {
                    "ok": True,
                    "tsa_url": "https://freetsa.org/tsr",
                    "tsq_bytes": build_tsq(bytes.fromhex(sha_hex)),
                    "tsr_bytes": _fake_tsr(),
                    "stamped_at": "2026-12-07T19:35:00+09:00",
                }

            mgr = GDriveBackupManager(
                book_dir, bm, store, exp,
                client=client, tsa_requester=fake_tsa,
            )
            st = mgr.check_status()
            self.assertTrue(st["available"])

            db_dir = remote_fs / "Leonor_Backup" / "그림자의 계절" / "db"
            db_dir.mkdir(parents=True, exist_ok=True)
            for idx in range(3):
                (db_dir / f"journal_2026-12-0{idx + 1}_100000.db").write_bytes(b"old")

            res = mgr.run_backup(reason="manual", tsa_enabled=True, sync_library=True, proof_date="2026-12-07")
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["backup"]["library_synced"])

            # Verify rotation strictly kept DB_ROTATION_KEEP (3) files in remote db/
            remaining_dbs = sorted(p.name for p in db_dir.iterdir())
            self.assertEqual(len(remaining_dbs), DB_ROTATION_KEEP)
            self.assertIn(res["backup"]["db_filename"], remaining_dbs)

            # Verify daily/ archive includes .tsr + .tsq + proof_manifest.json + manuscripts
            daily_dir = remote_fs / "Leonor_Backup" / "그림자의 계절" / "daily" / "2026-12-07"
            self.assertTrue((daily_dir / "book.json").is_file())
            self.assertTrue((daily_dir / "proof" / "proof_manifest.tsr").is_file())
            self.assertTrue((daily_dir / "proof" / "proof_manifest.json").is_file())
            self.assertTrue((remote_fs / "서재" / "그림자의 계절" / "그림자의 계절.md").is_file())

            # Recovery Drill in isolated sandbox
            drill = mgr.run_recovery_drill()
            self.assertTrue(drill["ok"], drill)
            self.assertGreaterEqual(drill["verified_scenes"], 3)

            # Full restore to a clean target folder
            restore_target = Path(tmp) / "RestoredBook"
            restored = mgr.restore_from_remote(restore_target)
            self.assertTrue(restored["ok"], restored)
            self.assertTrue((restore_target / "book.json").is_file())
            self.assertTrue((restore_target / "journal.db").is_file())
            self.assertTrue((restore_target / "proofs" / "2026-12-07" / "proof_manifest.tsr").is_file())

            # Refuse overwriting an existing book folder
            with self.assertRaises(FileExistsError):
                mgr.restore_from_remote(restore_target)

            store.close()

    def test_gdrive_auth_expiry_detection_and_corrupt_db_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book_dir, bm, store = self._create_sample_book(tmp)
            remote_fs = Path(tmp) / "fake_remote"

            # Auth expiry detection
            seed_client = LocalFakeDriveClient(remote_fs, fail_auth=False)
            mgr_seed = GDriveBackupManager(book_dir, bm, store, client=seed_client)
            # Trigger failure when token expires
            expired_client = LocalFakeDriveClient(remote_fs, fail_auth=True)
            mgr_exp = GDriveBackupManager(book_dir, bm, store, client=expired_client)
            # Force run_backup past status gate using upload error path:
            expired_client.status_info = lambda: {"oauth_configured": True, "signed_in": True, "available": True, "email": "", "public_pc_mode": False}
            res_exp = mgr_exp.run_backup(tsa_enabled=False)
            self.assertFalse(res_exp["ok"])
            self.assertTrue(res_exp["auth_expired"])
            self.assertTrue(mgr_exp.check_status()["auth_expired"])

            # Tampered DB aborts backup before uploading
            with closing(sqlite3.connect(str(store.db_path))) as conn:
                with conn:
                    conn.execute("UPDATE journal SET insert_text='TAMPERED' WHERE event_type='input'")

            ok_client = LocalFakeDriveClient(remote_fs, fail_auth=False)
            mgr_bad = GDriveBackupManager(book_dir, bm, store, client=ok_client)
            res_bad = mgr_bad.run_backup(tsa_enabled=False)
            self.assertFalse(res_bad["ok"])
            self.assertIn("해시 체인", res_bad["error"])

            store.close()

    def test_workshop_api_phase4_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            global_dir = Path(tmp) / "global"
            book_dir = Path(tmp) / "ApiBook"
            api = WorkshopAPI(global_dir=global_dir, snapshot_delay=0.05)
            created = api.create_book(str(book_dir), "출판 API 테스트", "테스터")
            sid = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
            api.open_scene(sid)
            api.apply_operation(sid, 0, 0, 0, "본문 한 줄.")

            exp = api.export_book({"formats": ["docx", "txt"]})
            self.assertTrue(exp["ok"], exp)
            self.assertEqual(len(exp["export"]["files"]), 2)

            lst = api.list_exports()
            self.assertTrue(lst["ok"])
            self.assertEqual(len(lst["exports"]), 1)

            cfg = api.set_backup_settings({
                "backup_remote": "gdrive:CustomBackup",
                "auto_backup_interval_min": 30,
                "sync_library_enabled": True,
            })
            self.assertTrue(cfg["ok"])
            self.assertEqual(cfg["settings"]["backup_remote"], "CustomBackup")
            self.assertEqual(cfg["settings"]["auto_backup_interval_min"], 30)
            self.assertTrue(cfg["settings"]["sync_library_enabled"])

            # Verify legacy BookWorkshop_Backup auto-migrates to Leonor_Backup, custom names stay intact
            from app.book_manager import AppStateStore
            st_legacy = AppStateStore(Path(tmp) / "legacy_global")
            st_legacy.save({"backup_remote": "BookWorkshop_Backup"})
            self.assertEqual(st_legacy.load()["backup_remote"], "Leonor_Backup")
            st_custom = AppStateStore(Path(tmp) / "custom_global")
            st_custom.save({"backup_remote": "MyCustomBackup"})
            self.assertEqual(st_custom.load()["backup_remote"], "MyCustomBackup")

            api.shutdown()


if __name__ == "__main__":
    unittest.main()
