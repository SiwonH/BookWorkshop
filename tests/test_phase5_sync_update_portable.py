"""Phase 5 tests: auto books allocation, GitHub Releases updater, multi-PC sync, portable ZIP, and guest mode."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.book_manager import (
    allocate_book_dir,
    export_book_zip,
    import_book_zip,
    sanitize_folder_name,
)
from app.editor_store import EditorStore
from app.gdrive_backup import (
    GDriveBackupManager,
    list_remote_books,
    read_pending_backup,
    restore_remote_book_by_slug,
)
from app.gdrive_client import (
    GDriveAuthStore,
    _fallback_client_secret_paths,
    build_pkce_pair,
    parse_client_secret_json,
)
from app.main import WorkshopAPI, run_background_backup
from app.updater import (
    check_github_update,
    download_and_stage_update,
    is_newer_version,
    normalize_github_repo,
)
from tests.test_phase4_publish_backup import LocalFakeDriveClient, _fake_tsr


class TestPhase5Features(unittest.TestCase):
    def test_sanitize_and_allocate_book_dir_and_blank_create(self) -> None:
        self.assertEqual(sanitize_folder_name('소설: "새벽" / <초고>'), "소설_ _새벽_ _ _초고_")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            books_root = tmp_dir / "books"

            p1 = allocate_book_dir(books_root, "밤의 공방")
            self.assertEqual(p1, (books_root / "밤의 공방").resolve())
            p1.mkdir(parents=True, exist_ok=True)
            p2 = allocate_book_dir(books_root, "밤의 공방")
            self.assertEqual(p2, (books_root / "밤의 공방_2").resolve())

            api = WorkshopAPI(global_dir=tmp_dir / "global", books_dir=books_root, snapshot_delay=0.05)
            try:
                res = api.create_book("", "달빛 산책", "작가")
                self.assertTrue(res["ok"], res)
                self.assertTrue(Path(res["book_dir"]).is_dir())
                self.assertEqual(Path(res["book_dir"]).parent, books_root.resolve())
                self.assertEqual(Path(res["book_dir"]).name, "달빛 산책")
                self.assertEqual(res["app_mode"], "normal")
                self.assertIn("app_version", res)
            finally:
                api.shutdown()

    def test_github_releases_updater_pure_https(self) -> None:
        self.assertEqual(normalize_github_repo("https://github.com/writer/BookWorkshop.git"), "writer/BookWorkshop")
        self.assertEqual(normalize_github_repo(""), "")
        with self.assertRaises(ValueError):
            normalize_github_repo("invalid_repo_format")

        self.assertTrue(is_newer_version("v1.2.0", "1.0.0"))
        self.assertFalse(is_newer_version("v1.0.0", "1.0.0"))
        self.assertFalse(is_newer_version("v0.9.9", "1.0.0"))

        unconf = check_github_update("", "1.0.0")
        self.assertTrue(unconf["ok"])
        self.assertFalse(unconf["configured"])
        self.assertFalse(unconf["has_update"])

        def fake_fetch(_url: str, _timeout: float) -> dict:
            return {
                "tag_name": "v1.1.0",
                "html_url": "https://github.com/writer/BookWorkshop/releases/tag/v1.1.0",
                "body": "버그 수정 및 속도 개선",
                "assets": [
                    {
                        "name": "BookWorkshop.exe",
                        "size": 20480000,
                        "browser_download_url": "https://github.com/writer/BookWorkshop/releases/download/v1.1.0/BookWorkshop.exe",
                    }
                ],
            }

        res = check_github_update("writer/BookWorkshop", "1.0.0", fetcher=fake_fetch)
        self.assertTrue(res["ok"])
        self.assertTrue(res["configured"])
        self.assertTrue(res["has_update"])
        self.assertEqual(res["latest_version"], "1.1.0")

        with tempfile.TemporaryDirectory() as tmp:
            exe_path = Path(tmp) / "BookWorkshop.exe"
            exe_path.write_bytes(b"MZ" + b"\x00" * 2048)

            def fake_dl(_url: str, dest: Path, _timeout: float) -> int:
                payload = b"MZ" + b"\x90" * 4096
                dest.write_bytes(payload)
                return len(payload)

            staged = download_and_stage_update(res["download_url"], exe_path, downloader=fake_dl)
            self.assertTrue(staged["ok"])
            self.assertTrue(Path(staged["staged_path"]).is_file())

    def test_multi_pc_remote_list_check_newer_and_sync_pull(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            remote_root = tmp_dir / "fake_gdrive"
            client = LocalFakeDriveClient(remote_root)

            # PC 1: create, write, and back up to Google Drive
            pc1_dir = tmp_dir / "pc1_book"
            from app.book_manager import BookManager

            bm1 = BookManager()
            bm1.create_book(pc1_dir, "장거리 여행", "지은이")
            sid = bm1.get_book()["parts"][0]["chapters"][0]["scenes"][0]["id"]
            st1 = EditorStore(pc1_dir, snapshot_delay=0.05)
            st1.initialize()
            st1.ensure_scene(sid)
            st1.apply_operation(scene_id=sid, base_revision=0, start_offset=0, delete_count=0, insert_text="첫 번째 PC에서 쓴 초고.")
            st1.flush_all()

            mgr1 = GDriveBackupManager(
                pc1_dir,
                bm1,
                st1,
                client=client,
                tsa_requester=lambda *_args, **_kw: {"ok": True, "tsa_url": "https://fake.tsa", "tsr_bytes": _fake_tsr()},
            )
            up1 = mgr1.run_backup(reason="pc1_init", proof_date="2026-12-01")
            self.assertTrue(up1["ok"], up1)
            st1.close()

            # PC 2 (fresh empty PC, NO book open): list remote books and restore by slug
            listed = list_remote_books("BookWorkshop_Backup", client=client)
            self.assertTrue(listed["ok"], listed)
            self.assertEqual([b["slug"] for b in listed["books"]], ["장거리 여행"])

            pc2_dir = tmp_dir / "pc2_book"
            rest = restore_remote_book_by_slug("BookWorkshop_Backup", "장거리 여행", pc2_dir, client=client)
            self.assertTrue(rest["ok"], rest)

            bm2 = BookManager()
            bm2.load_book(pc2_dir)
            st2 = EditorStore(pc2_dir, snapshot_delay=0.05)
            st2.initialize()
            doc2 = st2.ensure_scene(sid)
            self.assertEqual(doc2["content"], "첫 번째 PC에서 쓴 초고.")

            # PC 2 edits & uploads newer backup
            st2.apply_operation(scene_id=sid, base_revision=doc2["revision"], start_offset=len(doc2["content"]), delete_count=0, insert_text=" 두 번째 PC에서 이어 씀.")
            st2.flush_all()
            mgr2 = GDriveBackupManager(
                pc2_dir,
                bm2,
                st2,
                client=client,
                tsa_requester=lambda *_args, **_kw: {"ok": True, "tsa_url": "https://fake.tsa", "tsr_bytes": _fake_tsr()},
            )
            up2 = mgr2.run_backup(reason="pc2_update", proof_date="2026-12-08")
            self.assertTrue(up2["ok"], up2)
            st2.close()

            db_dir = remote_root / "BookWorkshop_Backup" / "장거리 여행" / "db"
            newer_db = db_dir / "journal_2099-01-01_000000.db"
            shutil.copy2(next(db_dir.glob("journal_*.db")), newer_db)

            st1_re = EditorStore(pc1_dir, snapshot_delay=0.05)
            st1_re.initialize()
            mgr1_re = GDriveBackupManager(pc1_dir, bm1, st1_re, client=client)
            chk = mgr1_re.check_remote_newer()
            self.assertTrue(chk["ok"])
            self.assertTrue(chk["has_newer"])

            pulled = mgr1_re.sync_pull_into_current()
            self.assertTrue(pulled["ok"], pulled)
            self.assertTrue(Path(pulled["safety_backup_dir"]).is_dir())

            st1_after = EditorStore(pc1_dir, snapshot_delay=0.05)
            st1_after.initialize()
            doc1_after = st1_after.ensure_scene(sid)
            self.assertIn("두 번째 PC에서 이어 씀.", doc1_after["content"])
            st1_after.close()

    def test_gdrive_oauth_store_pkce_and_public_pc_wipe(self) -> None:
        cid, csec = parse_client_secret_json({"installed": {"client_id": "123.apps.googleusercontent.com", "client_secret": "sec_abc"}})
        self.assertEqual(cid, "123.apps.googleusercontent.com")
        self.assertEqual(csec, "sec_abc")
        verifier, challenge = build_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertGreaterEqual(len(challenge), 43)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api = WorkshopAPI(global_dir=tmp_dir / "global", books_dir=tmp_dir / "books", snapshot_delay=0.05)
            api.create_book("", "공용피씨 테스트", "작가")
            api.save_gdrive_oauth_client(cid, csec)
            self.assertTrue(api.gdrive_auth.has_client())

            # Normal mode persists token to disk
            api.gdrive_auth.save_token({"access_token": "a1", "refresh_token": "r1", "expires_at": 9999999999, "email": "u@g.com"}, public_pc_mode=False)
            self.assertTrue(api.gdrive_auth.token_path.is_file())

            # Public PC mode wipes disk token and clears everything on shutdown
            api.gdrive_auth.save_token({"access_token": "a2", "refresh_token": "r2", "expires_at": 9999999999, "email": "u@g.com"}, public_pc_mode=True)
            self.assertFalse(api.gdrive_auth.token_path.is_file())
            self.assertTrue(api.gdrive_auth.is_public_pc_mode())
            api.shutdown(run_close_backup=True)
            self.assertFalse(api.gdrive_auth.is_signed_in())
            self.assertFalse(api.gdrive_auth.token_path.is_file())
            self.assertEqual(api.app_state.load()["last_book_path"], "")

    def test_bundled_meipass_client_secret_fallback(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            fake_meipass = Path(tmp) / "mei"
            fake_meipass.mkdir()
            secret_file = fake_meipass / "client_secret.json"
            secret_file.write_text('{"installed":{"client_id":"bundled_cid","client_secret":"bundled_sec"}}', encoding="utf-8")

            with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", str(fake_meipass), create=True):
                paths = _fallback_client_secret_paths()
                self.assertIn(secret_file.resolve(), paths)
                store = GDriveAuthStore(Path(tmp) / "global")
                self.assertTrue(store.has_client())
                self.assertEqual(store.get_client(), ("bundled_cid", "bundled_sec"))

    def test_last_scene_persistence_and_bootstrap_gdrive_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            global_dir = tmp_dir / "global"
            books_dir = tmp_dir / "books"

            api1 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, snapshot_delay=0.05)
            boot1 = api1.create_book("", "기억 테스트", "작가")
            ch_id = boot1["book"]["parts"][0]["chapters"][0]["id"]
            sc2 = api1.create_scene(ch_id, "두 번째 씬")["scene"]["id"]
            api1.open_scene(sc2)
            self.assertIn("gdrive_status", api1.get_bootstrap())
            api1.shutdown()

            api2 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, snapshot_delay=0.05)
            try:
                boot2 = api2.get_bootstrap()
                self.assertEqual(boot2["last_scene_id"], sc2)
            finally:
                api2.shutdown()

    def test_portable_zip_export_import_and_zipslip_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api = WorkshopAPI(global_dir=tmp_dir / "global", books_dir=tmp_dir / "books", snapshot_delay=0.05)
            try:
                boot = api.create_book("", "휴대용 테스트", "작가")
                sid = boot["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
                api.apply_operation(sid, 0, 0, 0, "ZIP으로 옮기는 소설 원고.")
                zip_out = tmp_dir / "portable.zip"
                exp = api.export_book_zip(str(zip_out))
                self.assertTrue(exp["ok"], exp)
                self.assertTrue(zip_out.is_file())
            finally:
                api.shutdown()

            dest_dir = tmp_dir / "imported_book"
            imp = import_book_zip(zip_out, dest_dir)
            self.assertTrue(imp["ok"], imp)
            self.assertTrue((dest_dir / "book.json").is_file())
            self.assertTrue(imp["integrity"]["ok"])

            bad_zip = tmp_dir / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("book.json", "{}")
                zf.writestr("../evil.txt", "nope")
            with self.assertRaises(ValueError):
                import_book_zip(bad_zip, tmp_dir / "evil_dest")

    def test_close_instant_without_edits_and_bg_or_modal_with_edits(self) -> None:
        import json
        import re
        import threading
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            global_dir = tmp_dir / "global"
            books_dir = tmp_dir / "books"
            remote_root = tmp_dir / "fake_gdrive"
            fake_client = LocalFakeDriveClient(remote_root)

            # Session 1: create book & edit, then close
            api1 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, snapshot_delay=0.05)
            boot = api1.create_book("", "종료 테스트", "작가")
            book_dir = Path(boot["book_dir"])
            sid = boot["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
            api1.apply_operation(sid, 0, 0, 0, "첫 문장 작성.")
            api1.shutdown()

            # Session 2: reopen book & scene without edits -> instant close, no pending marker
            api2 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, snapshot_delay=0.05)
            try:
                api2.gdrive_client = fake_client
                if api2.backup_manager is not None:
                    api2.backup_manager.client = fake_client
                api2.open_scene(sid)
                self.assertIsNotNone(api2.backup_scheduler)
                self.assertFalse(api2.backup_scheduler.has_pending_changes())
                self.assertTrue(api2.handle_window_closing(run_close_backup=True))
                self.assertIsNone(read_pending_backup(book_dir))
            finally:
                api2.shutdown()

            # Session 3: normal mode edit -> instant close + detached --bg-backup worker
            api3 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, snapshot_delay=0.05)
            try:
                api3.gdrive_client = fake_client
                assert api3.backup_manager is not None
                api3.backup_manager.client = fake_client
                opened3 = api3.open_scene(sid)
                doc3 = opened3["document"]
                api3.apply_operation(sid, doc3["revision"], len(doc3["content"]), 0, " 일반종료.")
                with patch.object(api3, "_spawn_background_backup", return_value=True) as mock_spawn:
                    self.assertTrue(api3.handle_window_closing(run_close_backup=True))
                mock_spawn.assert_called_once_with(book_dir.resolve(), global_dir.resolve())
                self.assertIsNotNone(read_pending_backup(book_dir))
                rc = run_background_backup(
                    book_dir,
                    global_dir,
                    client=fake_client,
                    tsa_requester=lambda *_a, **_kw: {"ok": True, "tsa_url": "https://fake.tsa", "tsr_bytes": _fake_tsr()},
                )
                self.assertEqual(rc, 0)
                self.assertIsNone(read_pending_backup(book_dir))
                last_bg = json.loads((global_dir / "last_bg_backup.json").read_text(encoding="utf-8"))
                self.assertTrue(last_bg["ok"])
            finally:
                api3.shutdown()

            # Session 4: public PC mode edit -> non-blocking progress modal + destroy
            api4 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, snapshot_delay=0.05)
            api4.save_gdrive_oauth_client("cid_pub", "csec_pub")
            api4.gdrive_auth.save_token(
                {"access_token": "tok", "refresh_token": "ref", "expires_at": 9999999999, "email": "u@g.com"},
                public_pc_mode=True,
            )
            destroyed = threading.Event()
            js_calls: list[str] = []
            closing_tid = threading.get_ident()
            js_tids: list[int] = []

            class MockWindow:
                def set_title(self, _t: str) -> None:
                    pass

                def run_js(self, code: str) -> None:
                    js_tids.append(threading.get_ident())
                    js_calls.append(code)

                def destroy(self) -> None:
                    destroyed.set()

            try:
                api4.gdrive_client = fake_client
                assert api4.backup_manager is not None
                api4.backup_manager.client = fake_client
                api4.backup_manager._tsa_requester = lambda *_a, **_kw: {
                    "ok": True,
                    "tsa_url": "https://fake.tsa",
                    "tsr_bytes": _fake_tsr(),
                }
                api4.attach_window(MockWindow())
                opened4 = api4.open_scene(sid)
                doc4 = opened4["document"]
                op_res = api4.apply_operation(sid, doc4["revision"], len(doc4["content"]), 0, " 공용종료.")
                self.assertTrue(op_res["ok"], op_res)
                self.assertTrue(api4.backup_scheduler.has_pending_changes())

                should_close_now = api4.handle_window_closing(run_close_backup=True)
                self.assertFalse(should_close_now)
                self.assertTrue(destroyed.wait(timeout=5.0), "Background shutdown never destroyed window")
                self.assertTrue(js_tids)
                self.assertTrue(all(tid != closing_tid for tid in js_tids), "run_js called synchronously on UI closing thread")

                steps: list[str] = []
                for call in js_calls:
                    m = re.search(r"onShutdownProgress\((\{.*\})\);", call)
                    if m:
                        steps.append(json.loads(m.group(1))["step"])
                for expected in ("flush", "snapshot", "proof", "upload", "done"):
                    self.assertIn(expected, steps, f"Missing '{expected}' stage in {steps}")
            finally:
                api4.shutdown()

    def test_idle_debounce_auto_backup_and_explorer_space_path(self) -> None:
        import time
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            global_dir = tmp_dir / "global"
            book_with_spaces = tmp_dir / "내 작품 공방" / "공백 있는 책"
            remote_root = tmp_dir / "fake_gdrive"
            fake_client = LocalFakeDriveClient(remote_root)

            api = WorkshopAPI(global_dir=global_dir, books_dir=tmp_dir / "내 작품 공방", snapshot_delay=0.05)
            try:
                boot = api.create_book(str(book_with_spaces), "여백 테스트", "작가")
                sid = boot["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
                assert api.backup_manager is not None
                api.backup_manager.client = fake_client
                api.backup_manager._tsa_requester = lambda *_a, **_kw: {
                    "ok": True,
                    "tsa_url": "https://fake.tsa",
                    "tsr_bytes": _fake_tsr(),
                }
                api.open_scene(sid)
                api.apply_operation(sid, 0, 0, 0, "멈추면 자동 백업된다.")
                assert api.backup_scheduler is not None
                self.assertTrue(api.backup_scheduler.has_pending_changes())
                api.backup_scheduler.notify_change(delay_seconds=0.12)

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and api.backup_scheduler.has_pending_changes():
                    time.sleep(0.05)
                self.assertFalse(api.backup_scheduler.has_pending_changes())

                bundle = api.export_book_proof_bundle(True)
                self.assertTrue(bundle["ok"], bundle)
                with patch("app.main.subprocess.Popen") as mock_popen, patch.object(sys, "platform", "win32"):
                    res = api.open_path_in_explorer(bundle["zip_path"])
                self.assertTrue(res["ok"], res)
                mock_popen.assert_called_once()
                cmd_arg = mock_popen.call_args.args[0]
                self.assertIsInstance(cmd_arg, str)
                self.assertTrue(cmd_arg.startswith('explorer /select,"'))
                self.assertIn("내 작품 공방", cmd_arg)
            finally:
                api.shutdown()

    def test_attach_window_does_not_call_set_title_before_shown(self) -> None:
        import threading
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            global_dir = tmp_dir / "global"
            books_dir = tmp_dir / "books"

            api1 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, snapshot_delay=0.05)
            api1.create_book("", "제목 테스트", "작가")
            api1.shutdown()

            api2 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, snapshot_delay=0.05)
            try:
                self.assertEqual(api2.current_window_title(), "BookWorkshop — 제목 테스트")
                shown_ev = threading.Event()
                titles: list[str] = []

                class MockTitleWindow:
                    events = SimpleNamespace(shown=shown_ev)

                    def set_title(self, title: str) -> None:
                        if not shown_ev.is_set():
                            raise AssertionError("set_title must not be called before shown")
                        titles.append(title)

                api2.attach_window(MockTitleWindow())
                api2._update_window_title("제목 테스트")
                self.assertEqual(titles, [])

                shown_ev.set()
                api2._update_window_title("새 제목")
                self.assertEqual(titles, ["BookWorkshop — 새 제목"])
            finally:
                api2.shutdown()

    def test_bundle_package_install_integrity_and_prefer_bundle_check(self) -> None:
        import json
        import time
        from unittest.mock import patch
        from app.updater import (
            build_app_bundle_zip,
            check_github_update,
            download_and_install_bundle,
            launch_windows_relaunch,
            launch_windows_self_replace,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src_app = tmp_dir / "src_app"
            shutil.copytree(ROOT_DIR / "app", src_app, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            # Add forbidden client_secret.json inside source to verify exclusion
            (src_app / "client_secret.json").write_text('{"installed":{"client_id":"secret"}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                build_app_bundle_zip(src_app, tmp_dir / "bad.zip", version="1.0.5")
            (src_app / "client_secret.json").unlink()

            zip_path = tmp_dir / "app_bundle.zip"
            built = build_app_bundle_zip(src_app, zip_path, version="1.0.5")
            self.assertTrue(built["ok"])
            self.assertGreater(built["file_count"], 5)
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
                self.assertIn("bundle_manifest.json", names)
                self.assertIn("app/__init__.py", names)
                self.assertTrue(all("__pycache__" not in n for n in names))
                self.assertTrue(all("client_secret.json" not in n.lower() for n in names))

            # check_github_update prefers bundle when present, falls back to exe
            def rel_with_both(_url: str, _t: float) -> dict:
                return {
                    "tag_name": "v1.0.5",
                    "assets": [
                        {"name": "BookWorkshop.exe", "size": 20_000_000, "browser_download_url": "https://example.com/BookWorkshop.exe"},
                        {"name": "app_bundle.zip", "size": built["size"], "browser_download_url": "https://example.com/app_bundle.zip"},
                    ],
                }

            pref_bundle = check_github_update("writer/BookWorkshop", "1.0.0", prefer_bundle=True, fetcher=rel_with_both)
            self.assertTrue(pref_bundle["has_update"])
            self.assertEqual(pref_bundle["update_type"], "bundle")
            self.assertEqual(pref_bundle["asset_name"], "app_bundle.zip")

            pref_exe = check_github_update("writer/BookWorkshop", "1.0.0", prefer_bundle=False, fetcher=rel_with_both)
            self.assertEqual(pref_exe["update_type"], "exe")
            self.assertEqual(pref_exe["asset_name"], "BookWorkshop.exe")

            bundles_dir = tmp_dir / "bundles"

            def copy_zip_dl(dest_src: Path):
                def _dl(_url: str, dest: Path, _t: float) -> int:
                    shutil.copy2(dest_src, dest)
                    return dest.stat().st_size
                return _dl

            # Install v1.0.1 -> v1.0.2 -> v1.0.3 -> v1.0.4 -> v1.0.5 and verify pruning + active/previous
            for v in ("1.0.1", "1.0.2", "1.0.3", "1.0.4", "1.0.5"):
                z_v = tmp_dir / f"bundle_{v}.zip"
                build_app_bundle_zip(src_app, z_v, version=v)
                res_v = download_and_install_bundle(
                    f"https://example.com/{v}/app_bundle.zip",
                    v,
                    bundles_dir,
                    downloader=copy_zip_dl(z_v),
                )
                self.assertTrue(res_v["ok"])
                time.sleep(0.02)

            active_data = json.loads((bundles_dir / "active.json").read_text(encoding="utf-8"))
            self.assertEqual(active_data["version"], "1.0.5")
            self.assertEqual(active_data["dir"], "v1.0.5")
            self.assertEqual(active_data["previous_dir"], "v1.0.4")
            kept_dirs = [d.name for d in bundles_dir.iterdir() if d.is_dir() and d.name.startswith("v")]
            self.assertLessEqual(len(kept_dirs), 3)
            self.assertIn("v1.0.5", kept_dirs)
            self.assertIn("v1.0.4", kept_dirs)

            # Reject ZipSlip
            zipslip_zip = tmp_dir / "zipslip.zip"
            with zipfile.ZipFile(zipslip_zip, "w") as zf:
                zf.writestr("../evil.txt", b"bad")
                zf.writestr("app/__init__.py", b'APP_VERSION = "9.9.9"\n')
            with self.assertRaises(ValueError):
                download_and_install_bundle("https://example.com/z.zip", "9.9.9", bundles_dir, downloader=copy_zip_dl(zipslip_zip))

            # Reject SHA-256 tamper
            tamper_zip = tmp_dir / "tamper.zip"
            build_app_bundle_zip(src_app, tamper_zip, version="1.0.6")
            tamper_mod = tmp_dir / "tamper_mod.zip"
            with zipfile.ZipFile(tamper_zip, "r") as zin, zipfile.ZipFile(tamper_mod, "w") as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    if item.filename == "app/__init__.py":
                        data = b'APP_VERSION = "1.0.6"\n# tampered\n'
                    zout.writestr(item, data)
            with self.assertRaises(RuntimeError):
                download_and_install_bundle("https://example.com/t.zip", "1.0.6", bundles_dir, downloader=copy_zip_dl(tamper_mod))

            # Reject Python syntax error inside bundle
            bad_py_app = tmp_dir / "bad_py_app"
            shutil.copytree(src_app, bad_py_app)
            (bad_py_app / "broken.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
            bad_py_zip = tmp_dir / "bad_py.zip"
            build_app_bundle_zip(bad_py_app, bad_py_zip, version="1.0.7")
            with self.assertRaises(SyntaxError):
                download_and_install_bundle("https://example.com/b.zip", "1.0.7", bundles_dir, downloader=copy_zip_dl(bad_py_zip))

            # Korean + space paths in relaunch / self-replace PowerShell WaitForExit scripts
            kor_dir = tmp_dir / "공방 작업실" / "Book Workshop"
            kor_dir.mkdir(parents=True, exist_ok=True)
            kor_exe = kor_dir / "BookWorkshop.exe"
            kor_exe.write_bytes(b"MZ" + b"\x00" * 512)
            staged_exe = kor_dir / "BookWorkshop.exe.new"
            staged_exe.write_bytes(b"MZ" + b"\x00" * 512)

            with patch("app.updater.subprocess.Popen") as mock_popen:
                relaunch_ps1 = launch_windows_relaunch(kor_exe, 43210)
                replace_ps1 = launch_windows_self_replace(staged_exe, kor_exe, 43210)
            self.assertEqual(mock_popen.call_count, 2)
            self.assertEqual(relaunch_ps1.suffix, ".ps1")
            self.assertEqual(replace_ps1.suffix, ".ps1")
            relaunch_raw = relaunch_ps1.read_bytes()
            replace_raw = replace_ps1.read_bytes()
            self.assertTrue(relaunch_raw.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(replace_raw.startswith(b"\xef\xbb\xbf"))
            relaunch_txt = relaunch_raw.decode("utf-8-sig")
            replace_txt = replace_raw.decode("utf-8-sig")
            relaunch_ps1.unlink(missing_ok=True)
            replace_ps1.unlink(missing_ok=True)
            self.assertIn("WaitForExit(15000)", relaunch_txt)
            self.assertIn("Start-Process", relaunch_txt)
            self.assertIn(str(kor_exe.resolve()), relaunch_txt)
            self.assertNotIn("tasklist", relaunch_txt.lower())
            self.assertIn("WaitForExit(15000)", replace_txt)
            self.assertIn("Move-Item", replace_txt)
            self.assertIn(str(kor_exe.resolve()), replace_txt)
            self.assertNotIn("tasklist", replace_txt.lower())

            # Real end-to-end PowerShell WaitForExit relaunch verification in Korean-named folder
            if sys.platform == "win32":
                import subprocess
                marker = kor_dir / "relaunched_ok.txt"
                target_py = kor_dir / "relaunch_target.py"
                target_py.write_text(
                    f"from pathlib import Path\nPath({str(marker)!r}).write_text('ok', encoding='utf-8')\n",
                    encoding="utf-8",
                )
                dummy = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(0.35)"],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                py_gui = Path(sys.executable).with_name("pythonw.exe")
                relaunch_exe = py_gui if py_gui.is_file() else Path(sys.executable)
                real_ps1 = launch_windows_relaunch(relaunch_exe, dummy.pid, extra_args=[str(target_py)])
                try:
                    dummy.wait(timeout=5.0)
                    deadline = time.monotonic() + 20.0
                    while time.monotonic() < deadline and not marker.is_file():
                        time.sleep(0.05)
                    self.assertTrue(marker.is_file(), "PowerShell WaitForExit relaunch did not run target")
                    deadline_clean = time.monotonic() + 3.0
                    while time.monotonic() < deadline_clean and real_ps1.exists():
                        time.sleep(0.05)
                    self.assertFalse(real_ps1.exists(), "Relaunch .ps1 helper should clean itself up")
                finally:
                    real_ps1.unlink(missing_ok=True)

    def test_launcher_candidate_resolution_and_corrupt_bundle_fallback(self) -> None:
        import json
        import launcher

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            bundled_root = tmp_dir / "bundled"
            bundles_dir = tmp_dir / "bundles"

            for ver_label, root_p in (("1.0.2", bundled_root), ("1.0.1", bundles_dir / "v1.0.1"), ("1.0.5", bundles_dir / "v1.0.5")):
                app_dir = root_p / "app"
                (app_dir / "web").mkdir(parents=True, exist_ok=True)
                (app_dir / "__init__.py").write_text(f'APP_VERSION = "{ver_label}"\n', encoding="utf-8")
                (app_dir / "main.py").write_text("def cli_main(argv):\n    return 0\n", encoding="utf-8")
                (app_dir / "web" / "index.html").write_text("<html></html>", encoding="utf-8")

            # Stale cached bundle (1.0.1 < 1.0.2 bundled) must be skipped
            (bundles_dir / "active.json").write_text(
                json.dumps({"version": "1.0.1", "dir": "v1.0.1", "previous_dir": ""}),
                encoding="utf-8",
            )
            cands_stale = launcher.resolve_app_candidates(bundled_root, bundles_dir)
            self.assertEqual([k for k, _ in cands_stale], ["bundled"])

            # Newer active bundle (1.0.5) + previous (1.0.1 skipped because < 1.0.2) -> active then bundled
            (bundles_dir / "active.json").write_text(
                json.dumps({"version": "1.0.5", "dir": "v1.0.5", "previous_dir": "v1.0.1"}),
                encoding="utf-8",
            )
            cands_active = launcher.resolve_app_candidates(bundled_root, bundles_dir)
            self.assertEqual([k for k, _ in cands_active], ["active", "bundled"])

            # Corrupt v1.0.5 main.py (import error) -> launcher automatically disables it and falls back cleanly
            (bundles_dir / "v1.0.5" / "app" / "main.py").write_text("raise ImportError('broken bundle')\n", encoding="utf-8")
            (bundled_root / "app" / "main.py").write_text("def cli_main(argv):\n    return 42 if '--probe' in argv else 0\n", encoding="utf-8")
            orig_sys_path = list(sys.path)
            saved_app_mods = {
                k: v for k, v in sys.modules.items()
                if k == "app" or k.startswith("app.")
            }
            try:
                rc = launcher.load_and_run(["--probe"], bundled_root=bundled_root, bundles_dir=bundles_dir)
            finally:
                sys.path[:] = orig_sys_path
                launcher._purge_app_modules()
                sys.modules.update(saved_app_mods)
            self.assertEqual(rc, 42)
            # Ensure active.json cleared broken v1.0.5
            active_after = json.loads((bundles_dir / "active.json").read_text(encoding="utf-8"))
            self.assertEqual(active_after["dir"], "")

    def test_network_update_does_not_block_timeline_or_open_and_unchanged_indents_skip_write(self) -> None:
        import threading
        import time
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api = WorkshopAPI(global_dir=tmp_dir / "global", books_dir=tmp_dir / "books", snapshot_delay=0.05)
            try:
                boot = api.create_book("", "동시성 테스트", "작가")
                sid = boot["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
                api.open_scene(sid)
                api.apply_operation(sid, 0, 0, 0, "테스트 문장")
                api.set_update_settings("writer/BookWorkshop", True)

                # Unchanged empty indents should NOT rewrite line_indents.json
                ind_path = Path(boot["book_dir"]) / "line_indents.json"
                mtime0 = ind_path.stat().st_mtime_ns
                time.sleep(0.02)
                api.set_line_indents(sid, [])
                self.assertEqual(ind_path.stat().st_mtime_ns, mtime0)

                # First non-empty indent updates it; identical rewrite leaves mtime untouched
                api.set_line_indents(sid, [1])
                self.assertTrue(ind_path.is_file())
                mtime1 = ind_path.stat().st_mtime_ns
                time.sleep(0.02)
                api.set_line_indents(sid, [1])
                self.assertEqual(ind_path.stat().st_mtime_ns, mtime1)

                # Slow network check (0.45s) must not block get_scene_timeline or open_scene
                entered = threading.Event()

                def slow_check(*_a, **_kw):
                    entered.set()
                    time.sleep(0.45)
                    return {"ok": True, "configured": True, "has_update": False, "current_version": "1.0.0"}

                update_res: dict = {}
                with patch("app.main.check_github_update", side_effect=slow_check):
                    t_bg = threading.Thread(target=lambda: update_res.update(api.check_app_update()))
                    t_bg.start()
                    self.assertTrue(entered.wait(timeout=2.0))

                    t0 = time.perf_counter()
                    tl = api.get_scene_timeline(sid)
                    op = api.open_scene(sid)
                    elapsed = time.perf_counter() - t0
                    t_bg.join(timeout=2.0)

                self.assertTrue(tl["ok"])
                self.assertEqual(tl["steps"], [])
                self.assertTrue(op["ok"])
                self.assertTrue(update_res.get("ok"))
                self.assertLess(elapsed, 0.25)
            finally:
                api.shutdown()

    def test_qr_svg_iso_roundtrip_and_rs_syndrome(self) -> None:
        from app import qr_svg

        def gf_eval(poly: list[int], x_val: int) -> int:
            acc = 0
            for coef in poly:
                acc = qr_svg._gf_mul(acc, x_val) ^ coef
            return acc

        def read_format_copy1(m: list[list[bool]]) -> int:
            bits = []
            for i in range(6):
                bits.append(1 if m[8][i] else 0)
            bits.append(1 if m[8][7] else 0)
            bits.append(1 if m[8][8] else 0)
            bits.append(1 if m[7][8] else 0)
            for i in range(6):
                bits.append(1 if m[5 - i][8] else 0)
            val = 0
            for b in bits:
                val = (val << 1) | b
            return val

        def read_format_copy2(m: list[list[bool]]) -> int:
            size = len(m)
            bits = []
            for i in range(7):
                bits.append(1 if m[size - 1 - i][8] else 0)
            for i in range(8):
                bits.append(1 if m[8][size - 8 + i] else 0)
            val = 0
            for b in bits:
                val = (val << 1) | b
            return val

        def decode_and_verify(text: str) -> tuple[int, str]:
            m = qr_svg.encode_qr_matrix(text)
            size = len(m)
            self.assertEqual((size - 17) % 4, 0)
            version = (size - 17) // 4
            self.assertTrue(1 <= version <= 10)

            # Finder patterns & dark module
            for tr, tc in ((0, 0), (0, size - 7), (size - 7, 0)):
                for dr in range(7):
                    for dc in range(7):
                        expected = dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                        self.assertEqual(m[tr + dr][tc + dc], expected, f"Finder mismatch v{version} ({tr+dr},{tc+dc})")
            self.assertTrue(m[4 * version + 9][8])

            # Timing patterns
            for i in range(8, size - 8):
                self.assertEqual(m[6][i], i % 2 == 0)
                self.assertEqual(m[i][6], i % 2 == 0)

            # Format info copies match a valid ECC-M mask
            f1 = read_format_copy1(m)
            f2 = read_format_copy2(m)
            self.assertEqual(f1, f2, f"Format info copies diverge on v{version}")
            mask_id = -1
            for cand_mask in range(8):
                if qr_svg._format_bits_ecc_m(cand_mask) == f1:
                    mask_id = cand_mask
                    break
            self.assertGreaterEqual(mask_id, 0, f"Invalid format info {f1:#x} on v{version}")

            # Extract masked bits using fresh function mask map, unmask, and reconstruct codewords
            _base, is_func = qr_svg._build_base_matrix(version)
            raw_bits: list[int] = []
            upward = True
            col = size - 1
            while col >= 1:
                if col == 6:
                    col -= 1
                    continue
                rows = range(size - 1, -1, -1) if upward else range(size)
                for r in rows:
                    for dc in (0, -1):
                        c = col + dc
                        if not is_func[r][c]:
                            bit = m[r][c]
                            if qr_svg._mask_condition(mask_id, r, c):
                                bit = not bit
                            raw_bits.append(1 if bit else 0)
                upward = not upward
                col -= 2

            ec_len, groups = qr_svg._ECC_M_SPECS[version]
            block_data_lens = [cw for cnt, cw in groups for _ in range(cnt)]
            num_blocks = len(block_data_lens)
            total_cw = sum(block_data_lens) + num_blocks * ec_len
            codewords = [
                int("".join(str(b) for b in raw_bits[i * 8 : (i + 1) * 8]), 2)
                for i in range(total_cw)
            ]

            # De-interleave data & ECC blocks and check RS syndrome == 0 for every block
            data_blocks: list[list[int]] = [[] for _ in range(num_blocks)]
            idx = 0
            max_data_len = max(block_data_lens)
            for pos in range(max_data_len):
                for b_idx in range(num_blocks):
                    if pos < block_data_lens[b_idx]:
                        data_blocks[b_idx].append(codewords[idx])
                        idx += 1
            ecc_blocks: list[list[int]] = [[] for _ in range(num_blocks)]
            for _pos in range(ec_len):
                for b_idx in range(num_blocks):
                    ecc_blocks[b_idx].append(codewords[idx])
                    idx += 1

            for b_idx in range(num_blocks):
                full_block = data_blocks[b_idx] + ecc_blocks[b_idx]
                for root_exp in range(ec_len):
                    syndrome = gf_eval(full_block, qr_svg._GF_EXP[root_exp])
                    self.assertEqual(syndrome, 0, f"RS syndrome != 0 on v{version} block {b_idx} root {root_exp}")

            # Decode Byte-mode payload
            data_stream: list[int] = []
            for blk in data_blocks:
                for byte in blk:
                    for shift in range(7, -1, -1):
                        data_stream.append((byte >> shift) & 1)
            mode = int("".join(str(b) for b in data_stream[:4]), 2)
            self.assertEqual(mode, 0b0100)
            count_bits = 8 if version <= 9 else 16
            length = int("".join(str(b) for b in data_stream[4 : 4 + count_bits]), 2)
            start = 4 + count_bits
            out_bytes = bytes(
                int("".join(str(b) for b in data_stream[start + i * 8 : start + (i + 1) * 8]), 2)
                for i in range(length)
            )
            return version, out_bytes.decode("utf-8")

        cases = [
            "https://a.co",
            "https://github.com/SiwonH/BookWorkshop/releases/download/v1.0.3/BookWorkshop-android-debug.apk",
            "https://github.com/SiwonH/BookWorkshop/releases/download/v1.0.3/BookWorkshop-android-debug.apk?pad=" + ("x" * 92),
        ]
        versions = []
        for url in cases:
            ver, decoded = decode_and_verify(url)
            self.assertEqual(decoded, url)
            versions.append(ver)
            svg = qr_svg.render_qr_svg(url)
            self.assertIn("<svg", svg)
            self.assertIn('fill="#ffffff"', svg)
            self.assertIn("<path", svg)
            self.assertIn('shape-rendering="crispEdges"', svg)
        self.assertEqual(versions[0], 1)
        self.assertGreaterEqual(versions[2], 9)

        with self.assertRaises(ValueError):
            qr_svg.encode_qr_matrix("")
        with self.assertRaises(ValueError):
            qr_svg.encode_qr_matrix("x" * 220)

    def test_multi_release_installers_and_open_external_url(self) -> None:
        from unittest.mock import patch
        from app.updater import get_latest_release_installers

        mock_releases = [
            {
                "tag_name": "v9.9.9-pre",
                "prerelease": True,
                "draft": False,
                "assets": [{"name": "BookWorkshop.exe", "size": 1, "browser_download_url": "https://example.com/pre.exe"}],
            },
            {
                "tag_name": "v1.0.4",
                "draft": False,
                "prerelease": False,
                "html_url": "https://github.com/SiwonH/BookWorkshop/releases/tag/v1.0.4",
                "assets": [{"name": "app_bundle.zip", "size": 155000, "browser_download_url": "https://github.com/SiwonH/BookWorkshop/releases/download/v1.0.4/app_bundle.zip"}],
            },
            {
                "tag_name": "v1.0.3",
                "draft": False,
                "prerelease": False,
                "html_url": "https://github.com/SiwonH/BookWorkshop/releases/tag/v1.0.3",
                "assets": [{"name": "BookWorkshop-android-debug.apk", "size": 32541803, "browser_download_url": "https://github.com/SiwonH/BookWorkshop/releases/download/v1.0.3/BookWorkshop-android-debug.apk"}],
            },
            {
                "tag_name": "v1.0.0",
                "draft": False,
                "prerelease": False,
                "html_url": "https://github.com/SiwonH/BookWorkshop/releases/tag/v1.0.0",
                "assets": [{"name": "BookWorkshop.exe", "size": 20545172, "browser_download_url": "https://github.com/SiwonH/BookWorkshop/releases/download/v1.0.0/BookWorkshop.exe"}],
            },
        ]

        res = get_latest_release_installers("SiwonH/BookWorkshop", fetcher=lambda _u, _t: mock_releases)
        self.assertTrue(res["ok"] and res["configured"])
        self.assertEqual(res["exe"]["tag"], "v1.0.0")
        self.assertEqual(res["apk"]["tag"], "v1.0.3")
        self.assertEqual(res["bundle"]["tag"], "v1.0.4")

        opened_urls: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api = WorkshopAPI(
                global_dir=tmp_dir / "global",
                books_dir=tmp_dir / "books",
                browser_opener=lambda u: opened_urls.append(u) or True,
            )
            try:
                api.set_update_settings("SiwonH/BookWorkshop", True)
                with patch("app.main.get_latest_release_installers", return_value=res):
                    dl = api.get_installer_downloads()
                self.assertTrue(dl["ok"])
                self.assertIn("<svg", dl["exe"]["qr_svg"])
                self.assertIn("<svg", dl["apk"]["qr_svg"])

                ok_open = api.open_external_url("https://github.com/SiwonH/BookWorkshop/releases")
                self.assertTrue(ok_open["ok"])
                self.assertEqual(opened_urls, ["https://github.com/SiwonH/BookWorkshop/releases"])

                for bad_url in ("http://example.com/a.apk", "javascript:alert(1)", "file:///etc/passwd"):
                    bad_res = api.open_external_url(bad_url)
                    self.assertFalse(bad_res["ok"])
            finally:
                api.shutdown()

    def test_clean_subprocess_env_and_ps1_strip_pyinstaller_vars(self) -> None:
        import os
        from unittest.mock import patch
        from app.updater import (
            clean_subprocess_env,
            launch_windows_relaunch,
            launch_windows_self_replace,
        )

        dead_mei = str(Path(tempfile.gettempdir()) / "_MEI0000dead")
        poisoned = {
            "SYSTEMROOT": r"C:\Windows",
            "PATH": os.pathsep.join([dead_mei, r"C:\Windows\System32"]),
            "_MEIPASS": dead_mei,
            "_MEIPASS2": dead_mei,
            "_PYI_APPLICATION_HOME_DIR": dead_mei,
            "_PYI_ARCHIVE_FILE": r"D:\BookWorkshop.exe",
            "_PYI_PARENT_PROCESS_LEVEL": "1",
            "_PYI_SPLASH_IPC": "1234",
            "PYTHONHOME": dead_mei,
            "PYTHONPATH": dead_mei,
            "TCL_LIBRARY": dead_mei,
            "TK_LIBRARY": dead_mei,
            "MY_KEEP_VAR": "ok",
        }
        with patch.object(sys, "_MEIPASS", dead_mei, create=True):
            cleaned = clean_subprocess_env(poisoned)

        for bad_key in (
            "_MEIPASS",
            "_MEIPASS2",
            "_PYI_APPLICATION_HOME_DIR",
            "_PYI_ARCHIVE_FILE",
            "_PYI_PARENT_PROCESS_LEVEL",
            "_PYI_SPLASH_IPC",
            "PYTHONHOME",
            "PYTHONPATH",
            "TCL_LIBRARY",
            "TK_LIBRARY",
        ):
            self.assertNotIn(bad_key, cleaned)
        self.assertEqual(cleaned["SYSTEMROOT"], r"C:\Windows")
        self.assertEqual(cleaned["MY_KEEP_VAR"], "ok")
        self.assertEqual(cleaned["PATH"], r"C:\Windows\System32")
        self.assertEqual(cleaned["PYINSTALLER_RESET_ENVIRONMENT"], "1")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            fake_exe = tmp_dir / "BookWorkshop.exe"
            fake_exe.write_bytes(b"MZ" + b"\x00" * 64)
            fake_staged = tmp_dir / "BookWorkshop.exe.new"
            fake_staged.write_bytes(b"MZ" + b"\x00" * 64)

            with patch("app.updater._spawn_detached_ps1") as mock_spawn:
                ps1_relaunch = launch_windows_relaunch(fake_exe, 999999)
                ps1_replace = launch_windows_self_replace(fake_staged, fake_exe, 999999)
                self.assertEqual(mock_spawn.call_count, 2)
                try:
                    for script in (ps1_relaunch, ps1_replace):
                        body = script.read_text(encoding="utf-8-sig")
                        self.assertIn("_PYI_*", body)
                        self.assertIn("_MEIPASS*", body)
                        self.assertIn("Remove-Item -ErrorAction SilentlyContinue", body)
                        self.assertIn("$env:PYINSTALLER_RESET_ENVIRONMENT = '1'", body)
                        self.assertIn("Start-Sleep -Milliseconds 600", body)
                finally:
                    ps1_relaunch.unlink(missing_ok=True)
                    ps1_replace.unlink(missing_ok=True)

    def test_gdrive_interactive_login_sync_exchange_error_and_foreground_retry(self) -> None:
        import io
        import json
        import threading
        import urllib.error
        import urllib.parse
        import urllib.request
        from app.gdrive_client import GDriveClient

        class _FakeResp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def read(self) -> bytes:
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *_a) -> None:
                return None

        def _hit_callback(auth_url: str, *, code: str = "abc_code") -> tuple[int, str]:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)
            cb = f"{qs['redirect_uri'][0]}?{urllib.parse.urlencode({'code': code, 'state': qs['state'][0]})}"
            with urllib.request.urlopen(cb, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")

        # Case 1: token saved BEFORE callback HTML returns success
        with tempfile.TemporaryDirectory() as tmp:
            global_dir = Path(tmp) / "global"
            auth = GDriveAuthStore(global_dir)
            auth.save_client("cid_1", "csec_1")
            captured: dict[str, object] = {}

            def _ok_http(req, timeout=60.0):
                if "oauth2.googleapis.com/token" in req.full_url:
                    return _FakeResp(json.dumps({"access_token": "tok_1", "refresh_token": "ref_1", "expires_in": 3600}).encode("utf-8"))
                return _FakeResp(json.dumps({"email": "writer@example.com"}).encode("utf-8"))

            def _browser_ok(url: str) -> None:
                def _run() -> None:
                    status, body = _hit_callback(url)
                    captured["status"] = status
                    captured["body"] = body
                    captured["token_exists_at_response"] = auth.token_path.is_file()
                t = threading.Thread(target=_run, daemon=True)
                captured["thread"] = t
                t.start()

            client = GDriveClient(auth, http_opener=_ok_http, browser_opener=_browser_ok)
            res = client.interactive_login(timeout=5.0, retry_delay=0.01)
            captured["thread"].join(timeout=5.0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["email"], "writer@example.com")
            self.assertEqual(captured["status"], 200)
            self.assertIn("Google 로그인이 완료되었습니다", str(captured["body"]))
            self.assertTrue(captured["token_exists_at_response"])
            self.assertFalse(client.status_info()["pending_login"])
            self.assertEqual(client.status_info()["last_login_error"], "")

        # Case 2: OAuth HTTP 400 error -> browser shows failure (never false success), error retained in status
        with tempfile.TemporaryDirectory() as tmp:
            global_dir = Path(tmp) / "global"
            auth = GDriveAuthStore(global_dir)
            auth.save_client("cid_2", "csec_2")
            captured = {}

            def _err_http(req, timeout=60.0):
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    hdrs={},
                    fp=io.BytesIO(b'{"error":"invalid_grant","error_description":"bad code"}'),
                )

            def _browser_err(url: str) -> None:
                def _run() -> None:
                    status, body = _hit_callback(url)
                    captured["status"] = status
                    captured["body"] = body
                t = threading.Thread(target=_run, daemon=True)
                captured["thread"] = t
                t.start()

            client = GDriveClient(auth, http_opener=_err_http, browser_opener=_browser_err)
            with self.assertRaises(RuntimeError):
                client.interactive_login(timeout=5.0, retry_delay=0.01)
            captured["thread"].join(timeout=5.0)
            self.assertEqual(captured["status"], 200)
            self.assertIn("Google 로그인 실패", str(captured["body"]))
            self.assertNotIn("완료되었습니다", str(captured["body"]))
            self.assertFalse(auth.token_path.is_file())
            self.assertTrue(client.status_info()["last_login_error"])

        # Case 3: Background URLError -> pending_foreground -> complete_pending_gdrive_login succeeds
        with tempfile.TemporaryDirectory() as tmp:
            global_dir = Path(tmp) / "global"
            api = WorkshopAPI(global_dir=global_dir, books_dir=Path(tmp) / "books", snapshot_delay=0.05)
            try:
                api.save_gdrive_oauth_client("cid_3", "csec_3")
                captured = {}
                state = {"online": False}

                def _flaky_http(req, timeout=60.0):
                    if not state["online"]:
                        raise urllib.error.URLError("Network is unreachable")
                    if "oauth2.googleapis.com/token" in req.full_url:
                        return _FakeResp(json.dumps({"access_token": "tok_3", "refresh_token": "ref_3", "expires_in": 3600}).encode("utf-8"))
                    return _FakeResp(json.dumps({"email": "mobile@example.com"}).encode("utf-8"))

                def _browser_pending(url: str) -> None:
                    def _run() -> None:
                        status, body = _hit_callback(url)
                        captured["status"] = status
                        captured["body"] = body
                    t = threading.Thread(target=_run, daemon=True)
                    captured["thread"] = t
                    t.start()

                api.gdrive_client._http_opener = _flaky_http
                api.gdrive_client._browser_opener = _browser_pending

                first = api.login_gdrive(False)
                captured["thread"].join(timeout=5.0)
                self.assertTrue(first["ok"], first)
                self.assertTrue(first["pending_foreground"])
                self.assertIn("BookWorkshop 앱으로 돌아가면", str(captured["body"]))
                self.assertFalse(api.gdrive_auth.token_path.is_file())
                self.assertTrue(api.gdrive_client.status_info()["pending_login"])

                state["online"] = True
                second = api.complete_pending_gdrive_login()
                self.assertTrue(second["ok"], second)
                self.assertTrue(second["completed"])
                self.assertTrue(second["status"]["signed_in"])
                self.assertEqual(second["status"]["email"], "mobile@example.com")
                self.assertTrue(api.gdrive_auth.token_path.is_file())
                self.assertFalse(second["status"]["pending_login"])
                self.assertEqual(second["status"]["last_login_error"], "")
            finally:
                api.shutdown()

        # Case 4: Android deep-link return HTML + disk-persisted pending OAuth surviving full restart
        with tempfile.TemporaryDirectory() as tmp:
            global_dir = Path(tmp) / "global"
            books_dir = Path(tmp) / "books"
            captured = {}
            api1 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, app_mode="android", snapshot_delay=0.05)
            try:
                self.assertEqual(api1.gdrive_client._return_deep_link, "bookworkshop://oauth-return")
                api1.save_gdrive_oauth_client("cid_4", "csec_4")

                def _offline_http(req, timeout=60.0):
                    raise urllib.error.URLError("Network is unreachable")

                def _browser_android(url: str) -> None:
                    def _run() -> None:
                        status, body = _hit_callback(url)
                        captured["status"] = status
                        captured["body"] = body
                    t = threading.Thread(target=_run, daemon=True)
                    captured["thread"] = t
                    t.start()

                api1.gdrive_client._http_opener = _offline_http
                api1.gdrive_client._browser_opener = _browser_android
                first = api1.login_gdrive(False)
                captured["thread"].join(timeout=5.0)
                self.assertTrue(first["ok"] and first["pending_foreground"], first)
                body_html = str(captured["body"])
                self.assertIn("bookworkshop://oauth-return?status=pending", body_html)
                self.assertIn("window.location.href", body_html)
                self.assertIn("BookWorkshop으로 돌아가기", body_html)
                self.assertTrue((global_dir / "gdrive_pending_oauth.json").is_file())
            finally:
                api1.shutdown()

            # Simulate force-close & relaunch with a brand-new WorkshopAPI instance
            api2 = WorkshopAPI(global_dir=global_dir, books_dir=books_dir, app_mode="android", snapshot_delay=0.05)
            try:
                boot2 = api2.get_bootstrap()
                self.assertTrue(boot2["gdrive_status"]["pending_login"])
                self.assertFalse(boot2["gdrive_status"]["signed_in"])

                def _online_http(req, timeout=60.0):
                    if "oauth2.googleapis.com/token" in req.full_url:
                        return _FakeResp(json.dumps({"access_token": "tok_4", "refresh_token": "ref_4", "expires_in": 3600}).encode("utf-8"))
                    return _FakeResp(json.dumps({"email": "relaunch@example.com"}).encode("utf-8"))

                api2.gdrive_client._http_opener = _online_http
                done = api2.complete_pending_gdrive_login()
                self.assertTrue(done["ok"] and done["completed"] and done["status"]["signed_in"], done)
                self.assertEqual(done["status"]["email"], "relaunch@example.com")
                self.assertTrue((global_dir / "gdrive_token.json").is_file())
                self.assertFalse((global_dir / "gdrive_pending_oauth.json").exists())
            finally:
                api2.shutdown()


if __name__ == "__main__":
    unittest.main()
