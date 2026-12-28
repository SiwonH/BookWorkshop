"""Phase 8 tests: single-writer edit lock, handover, all-scene prefetch, and transparent local-UI remote API proxy."""

from __future__ import annotations

import http.client
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "app" / "web"
ANDROID_MAIN_KT = ROOT_DIR / "android" / "app" / "src" / "main" / "java" / "com" / "bookworkshop" / "android" / "MainActivity.kt"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.book_manager import AppStateStore
from app.main import JsApiProxy, WorkshopAPI
from app.web_server import BookWorkshopWebServer


def _http_post(host: str, port: int, path: str, body: dict) -> tuple[int, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn.request("POST", path, body=payload, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


class TestPhase8EditLockAndRemoteProxy(unittest.TestCase):
    def test_server_edit_lock_handover_force_takeover_and_beacon_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            srv = BookWorkshopWebServer(
                host="127.0.0.1",
                port=0,
                global_dir=tmp_dir / "global",
                books_dir=tmp_dir / "books",
            )
            host, port = srv.start(background=True)
            try:
                api = srv.api
                created = api.create_book("", "단일 저널 잠금 테스트", "작가")
                self.assertTrue(created["ok"])
                sid = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
                api.open_scene(sid)

                st0 = api.get_edit_lock_status("dev_a")
                self.assertTrue(st0["ok"] and st0["enabled"] and not st0["has_holder"])

                acq_a = api.request_edit_lock("dev_a", "PC 앱 (Windows)", False)
                self.assertEqual(acq_a["status"], "granted")
                epoch1 = acq_a["epoch"]

                st_b = api.get_edit_lock_status("dev_b")
                self.assertTrue(st_b["locked_by_other"])
                self.assertEqual(st_b["holder_label"], "PC 앱 (Windows)")

                wait_b = api.request_edit_lock("dev_b", "Android 앱", False)
                self.assertEqual(wait_b["status"], "waiting")

                hb_a = api.heartbeat_edit_lock("dev_a", epoch1)
                self.assertTrue(hb_a["still_holder"] and hb_a["handover_requested"])

                op_a = api.apply_operation(sid, 0, 0, 0, "PC 마지막 문장", "dev_a", epoch1)
                self.assertTrue(op_a["ok"])
                rev1 = op_a["state"]["revision"]

                rel_a = api.release_edit_lock("dev_a")
                self.assertTrue(rel_a["ok"])
                self.assertEqual(rel_a["holder_id"], "dev_b")
                self.assertEqual(rel_a["epoch"], 2)

                lost_a = api.apply_operation(sid, rev1, 0, 0, "X", "dev_a", epoch1)
                self.assertFalse(lost_a["ok"])
                self.assertTrue(lost_a["lock_lost"])

                op_b = api.apply_operation(sid, rev1, len("PC 마지막 문장"), 0, " + 폰 이어쓰기", "dev_b", 2)
                self.assertTrue(op_b["ok"])
                conflict_a = api.apply_operation(sid, rev1, 0, 0, "충돌", "dev_a", epoch1)
                self.assertTrue(conflict_a["ok"] and conflict_a["conflict"])

                force_c = api.request_edit_lock("dev_c", "PC 앱 (Windows)", True)
                self.assertEqual(force_c["status"], "granted")
                self.assertTrue(force_c["forced"])

                hb_b = api.heartbeat_edit_lock("dev_b", 2)
                self.assertFalse(hb_b["still_holder"])
                self.assertTrue(hb_b["revoked"])

                code, res = _http_post(host, port, "/api/lock/release", {"client_id": "dev_c"})
                self.assertEqual(code, 200)
                self.assertTrue(res["ok"])
                self.assertFalse(api.get_edit_lock_status("dev_c")["has_holder"])
            finally:
                srv.stop()

    def test_all_scene_offline_prefetch_delta_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api = WorkshopAPI(global_dir=tmp_dir / "global", books_dir=tmp_dir / "books", app_mode="server", force_local=True)
            try:
                created = api.create_book("", "프리페치 테스트", "작가")
                ch_id = created["book"]["parts"][0]["chapters"][0]["id"]
                sid1 = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
                sid2 = api.create_scene(ch_id, "2화")["scene"]["id"]
                sid3 = api.create_scene(ch_id, "보류 예정")["scene"]["id"]
                api.move_scene_to_hold(sid3)

                api.apply_operation(sid1, 0, 0, 0, "첫 화 내용")
                api.apply_operation(sid2, 0, 0, 0, "두 번째 화 내용")

                full = api.export_offline_cache_bundle({})
                self.assertTrue(full["ok"])
                self.assertEqual(full["total_scenes"], 3)
                self.assertEqual(full["updated_count"], 3)

                known = {item["scene_id"]: item["document"]["revision"] for item in full["scenes"]}
                unchanged = api.export_offline_cache_bundle(known)
                self.assertEqual(unchanged["updated_count"], 0)

                api.apply_operation(sid2, known[sid2], 0, 0, "수정됨: ")
                delta = api.export_offline_cache_bundle(known)
                self.assertEqual(delta["updated_count"], 1)
                self.assertEqual(delta["scenes"][0]["scene_id"], sid2)
            finally:
                api.shutdown(run_close_backup=False)

    def test_transparent_remote_proxy_live_switch_downloads_and_shutdown_lock_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            srv = BookWorkshopWebServer(
                host="127.0.0.1",
                port=0,
                global_dir=tmp_dir / "srv_global",
                books_dir=tmp_dir / "srv_books",
            )
            host, port = srv.start(background=True)
            url = f"http://{host}:{port}"

            cli_global = tmp_dir / "cli_global"
            cli_books = tmp_dir / "cli_books"
            api = WorkshopAPI(global_dir=cli_global, books_dir=cli_books, app_mode="normal")
            proxy = JsApiProxy(api)
            try:
                # Starts local
                boot_local = proxy.get_bootstrap()
                self.assertTrue(boot_local["ok"])
                self.assertFalse(boot_local["remote_mode"])
                self.assertFalse(api.is_remote_active())

                # Health probe
                probe = proxy.test_server_connection(url + "/")
                self.assertTrue(probe["ok"], probe)
                self.assertEqual(probe["normalized_url"], url)
                self.assertFalse(proxy.test_server_connection("ftp://invalid.example.com")["ok"])

                # Live switch Local -> Server (NO restart!)
                sw_srv = proxy.set_server_connection("server", url)
                self.assertTrue(sw_srv["ok"] and sw_srv["live_switched"])
                self.assertTrue(api.is_remote_active())

                # Forwarded book/scene/journal/lock operations hit server DB only
                created = proxy.create_book("", "원격 단일 DB 테스트", "작가")
                self.assertTrue(created["ok"], created)
                self.assertTrue(created["remote_mode"])
                self.assertEqual(created["server_url"], url)
                sid = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]

                acq = proxy.request_edit_lock("pc_test_1", "PC 앱 (Windows)", False)
                self.assertEqual(acq["status"], "granted")
                op = proxy.apply_operation(sid, 0, 0, 0, "원격으로 기록된 문장", "pc_test_1", acq["epoch"])
                self.assertTrue(op["ok"], op)
                self.assertEqual(srv.api.open_scene(sid)["document"]["content"], "원격으로 기록된 문장")
                self.assertEqual(proxy.export_offline_cache_bundle({})["total_scenes"], 1)

                # Remote export downloads locally via open_path_in_explorer (no Windows explorer spawn in test)
                exp = proxy.export_book({"formats": ["md"]})
                self.assertTrue(exp["ok"], exp)
                md_path = next(f["path"] for f in exp["export"]["files"] if f["format"] == "md")
                with patch("app.main.subprocess.Popen") as mock_popen:
                    dl = proxy.open_path_in_explorer(md_path)
                    self.assertTrue(dl["ok"] and dl["downloaded"], dl)
                    self.assertTrue(Path(dl["path"]).is_file())
                    self.assertIn("원격으로 기록된 문장", Path(dl["path"]).read_text(encoding="utf-8"))
                    if sys.platform == "win32":
                        mock_popen.assert_called_once()

                # check_app_update stays local (does NOT forward to server)
                with patch("app.main.check_github_update", return_value={"ok": True, "configured": False, "has_update": False}) as mock_upd:
                    upd = proxy.check_app_update()
                    self.assertTrue(upd["ok"])
                    mock_upd.assert_called_once()

                # Live switch Server -> Local releases lock on server & restores local mode
                sw_loc = proxy.switch_to_local_mode(True)
                self.assertTrue(sw_loc["ok"] and sw_loc["live_switched"] and sw_loc["auto_pull_gdrive"])
                self.assertFalse(sw_loc["remote_mode"])
                self.assertFalse(api.is_remote_active())
                self.assertFalse(srv.api.get_edit_lock_status("pc_test_1")["has_holder"])
                self.assertEqual(AppStateStore(cli_global).load()["client_mode"], "local")

                # Re-enter server mode, acquire lock, and confirm shutdown() releases lock via beacon endpoint
                self.assertTrue(proxy.set_server_connection("server", url)["ok"])
                self.assertEqual(proxy.request_edit_lock("pc_test_2", "PC 앱 (Windows)", False)["status"], "granted")
                api.shutdown(run_close_backup=False)
                self.assertFalse(srv.api.get_edit_lock_status("pc_test_2")["has_holder"])
            finally:
                api.shutdown(run_close_backup=False)
                srv.stop()

    def test_startup_unreachable_and_auth_required_bootstrap_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # 1. Unreachable server returns network_error=True, remote_mode=True
            dead_global = tmp_dir / "dead_global"
            AppStateStore(dead_global).update(client_mode="server", server_url="http://127.0.0.1:1")
            dead_api = WorkshopAPI(global_dir=dead_global, books_dir=tmp_dir / "dead_books", app_mode="normal")
            try:
                boot = dead_api.get_bootstrap()
                self.assertFalse(boot["ok"])
                self.assertTrue(boot["remote_mode"])
                self.assertTrue(boot["network_error"])
                self.assertFalse(boot["has_offline_cache"])
                dead_api.remote_cache_put("snapshots", "bootstrap", {"ok": True})
                self.assertTrue(dead_api.get_bootstrap()["has_offline_cache"])
            finally:
                dead_api.shutdown(run_close_backup=False)

            # 2. Password-protected server returns auth_required=True until login
            srv = BookWorkshopWebServer(
                host="127.0.0.1",
                port=0,
                global_dir=tmp_dir / "srv_global",
                books_dir=tmp_dir / "srv_books",
                password="pw123",
            )
            host, port = srv.start(background=True)
            url = f"http://{host}:{port}"
            pw_global = tmp_dir / "pw_global"
            AppStateStore(pw_global).update(client_mode="server", server_url=url)
            pw_api = WorkshopAPI(global_dir=pw_global, books_dir=tmp_dir / "pw_books", app_mode="normal")
            try:
                b1 = pw_api.get_bootstrap()
                self.assertFalse(b1["ok"])
                self.assertTrue(b1["remote_mode"])
                self.assertTrue(b1["auth_required"])
                self.assertFalse(pw_api.server_auth_login("bad")["ok"])
                self.assertTrue(pw_api.server_auth_login("pw123")["ok"])
                b2 = pw_api.get_bootstrap()
                self.assertTrue(b2["ok"] and b2["remote_mode"])
            finally:
                pw_api.shutdown(run_close_backup=False)
                srv.stop()

    def test_android_main_activity_local_ui_only(self) -> None:
        self.assertNotIn("mobileUnlockFab", (WEB_DIR / "index.html").read_text(encoding="utf-8"))
        layout_css = (WEB_DIR / "styles" / "layout.css").read_text(encoding="utf-8")
        self.assertNotIn("body.platform-android #lockModeBtn", layout_css)
        self.assertNotIn("mobile-unlock-fab", layout_css)

        src = ANDROID_MAIN_KT.read_text(encoding="utf-8")
        # Must always boot local Chaquopy Python + local WebView UI
        for required in (
            "bootPythonBackend()",
            "setupAndShowWebView()",
            "BookWorkshopJsBridge",
            "AndroidAppUpdater",
            "notifyUiReady",
            "revealWebViewIfPending",
            "saveLaunchTheme",
            "bw_launch_theme",
        ):
            self.assertIn(required, src)
        # Must NOT contain remote browser/shell WebView code
        for removed in (
            "AndroidShellBridge",
            "BookWorkshopAndroidShell",
            "RemoteUiOnlyBridge",
            "setupAndShowRemoteServerWebView",
            "buildRemoteConnectingHtml",
            "checkShellUpdateAsync",
            "installShellUpdateAsync",
        ):
            self.assertNotIn(removed, src, f"Removed remote WebView symbol still present in MainActivity.kt: {removed}")

    def test_server_manual_gdrive_oauth_flow(self) -> None:
        import urllib.parse

        class _FakeResp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self) -> bytes:
                return self._payload

        seen_urls: list[str] = []

        def fake_urlopen(req, timeout=30):
            url = req.full_url
            seen_urls.append(url)
            if "oauth2.googleapis.com/token" in url:
                return _FakeResp(json.dumps({
                    "access_token": "tok_access_123",
                    "refresh_token": "tok_refresh_456",
                    "expires_in": 3600,
                }).encode("utf-8"))
            if "googleapis.com/oauth2/v2/userinfo" in url:
                return _FakeResp(json.dumps({"email": "writer@example.com"}).encode("utf-8"))
            raise AssertionError(f"Unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api = WorkshopAPI(global_dir=tmp_dir / "global", books_dir=tmp_dir / "books", app_mode="server", force_local=True)
            try:
                api.gdrive_auth.save_client("demo-id.apps.googleusercontent.com", "demo-secret")
                api.gdrive_client._http_opener = fake_urlopen
                api.gdrive_client._browser_opener = lambda _u: (_ for _ in ()).throw(AssertionError("browser must not open"))

                started = api.start_server_gdrive_login()
                self.assertTrue(started["ok"])
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(started["auth_url"]).query)
                self.assertEqual(qs["code_challenge_method"], ["S256"])

                delegated = api.login_gdrive()
                self.assertTrue(delegated["ok"] and delegated["manual_flow"])
                qs2 = urllib.parse.parse_qs(urllib.parse.urlparse(delegated["auth_url"]).query)
                state_val = qs2["state"][0]

                self.assertFalse(api.complete_server_gdrive_login("http://127.0.0.1:49152/callback?state=wrong&code=abc")["ok"])

                done = api.complete_server_gdrive_login(
                    f"http://127.0.0.1:49152/callback?state={urllib.parse.quote(state_val)}&code=good_code_789"
                )
                self.assertTrue(done["ok"] and done["status"]["signed_in"], done)
                self.assertEqual(done["status"]["email"], "writer@example.com")
                self.assertTrue((tmp_dir / "global" / "gdrive_token.json").is_file())
                self.assertTrue(any("oauth2.googleapis.com/token" in u for u in seen_urls))

                api.start_server_gdrive_login()
                denied = api.complete_server_gdrive_login("http://127.0.0.1:49152/callback?error=access_denied")
                self.assertFalse(denied["ok"])
            finally:
                api.shutdown(run_close_backup=False)

    def test_js_connecting_password_modals_handover_prefetch_and_offline_alert(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            return

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        html_ids = sorted(set(re.findall(r'\bid="([^"]+)"', html)))
        has_hidden = {}
        for m in re.finditer(r'<[^>]*\bid=["\']([^"\']+)["\'][^>]*>', html):
            cls_match = re.search(r'class=["\']([^"\']*)["\']', m.group(0))
            has_hidden[m.group(1)] = bool(cls_match and "hidden" in cls_match.group(1).split())
        scripts = re.findall(r'<script[^>]+src=["\']([^"\']+\.js)["\']', html)

        node_script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const config = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

class MockClassList {
  constructor() { this.set = new Set(); }
  add(...c) { c.forEach((x) => x && this.set.add(x)); }
  remove(...c) { c.forEach((x) => this.set.delete(x)); }
  contains(c) { return this.set.has(c); }
  toggle(c, force) {
    if (force === undefined) {
      if (this.set.has(c)) { this.set.delete(c); return false; }
      this.set.add(c); return true;
    }
    if (force) this.set.add(c); else this.set.delete(c);
    return Boolean(force);
  }
}

class MockNode {
  constructor(tag, id = "") {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.id = id;
    this.nodeType = tag === "#text" ? 3 : (tag === "#frag" ? 11 : 1);
    this.className = "";
    this.classList = new MockClassList();
    this.dataset = {};
    this.style = { props: {}, setProperty(k, v) { this.props[k] = v; }, removeProperty(k) { delete this.props[k]; } };
    this.listeners = {};
    this.childNodes = [];
    this.nodeValue = "";
    this._text = "";
    this.innerHTML = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
  }
  get textContent() {
    if (this.nodeType === 3) return this.nodeValue;
    if (this.childNodes.length) return this.childNodes.map((c) => c.textContent).join("");
    return this._text;
  }
  set textContent(v) {
    if (this.nodeType === 3) this.nodeValue = String(v ?? "");
    else { this._text = String(v ?? ""); this.childNodes = []; }
  }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  removeEventListener() {}
  async dispatchEvent(e) {
    const fns = this.listeners[e.type] || [];
    for (const fn of fns) await fn({ preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...e });
  }
  appendChild(n) {
    if (!n) return n;
    if (n.nodeType === 11) { for (const ch of n.childNodes) this.appendChild(ch); return n; }
    this.childNodes.push(n);
    return n;
  }
  append(...ns) { ns.forEach((n) => this.appendChild(n)); }
  replaceChildren(...ns) { this.childNodes = []; this.append(...ns); }
  remove() {}
  focus() {}
  select() {}
  contains(n) { return n === this || this.childNodes.some((c) => c.contains && c.contains(n)); }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { top: 0, bottom: 100, left: 0, right: 100, width: 100, height: 100 }; }
}

const byId = {};
for (const id of config.htmlIds) {
  const el = new MockNode("div", id);
  if (config.hasHidden[id]) el.classList.add("hidden");
  byId[id] = el;
}
const docListeners = {};
const mockDoc = {
  readyState: "loading",
  visibilityState: "visible",
  hidden: false,
  documentElement: Object.assign(new MockNode("html"), { setAttribute() {}, getAttribute() { return "light"; } }),
  body: new MockNode("body"),
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => new MockNode(tag),
  createTextNode: (t) => { const n = new MockNode("#text"); n.textContent = t; return n; },
  createDocumentFragment: () => new MockNode("#frag"),
  createTreeWalker: () => ({ nextNode: () => null }),
  createRange: () => ({ setStart() {}, setEnd() {}, cloneRange() { return this; }, getBoundingClientRect() { return { top: 0, bottom: 20, height: 20, width: 1 }; } }),
  addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
  querySelector: () => null,
  querySelectorAll: (sel) => sel === ".modal-backdrop" ? [byId.serverConnectingModal, byId.serverPasswordModal] : [],
};

const srv = {
  mode: "unreachable", // unreachable -> auth -> online -> offline
  holderId: "pc_other",
  holderLabel: "다른 PC",
  holderStale: false,
  epoch: 1,
  pollCount: 0,
  autoHandoverAfterPolls: 2,
  bootDelayMs: 0,
  inFlightBoots: 0,
  maxInFlightBoots: 0,
  delayedBootReturnRemote: false,
  scenes: {
    sc_1: { content: "1화 초안", rev: 1, title: "1화" },
    sc_2: { content: "2화 미리캐시 원고", rev: 3, title: "2화" },
  },
};
const diskCache = { outbox: {}, snapshots: {} };

function lockPayload(cid) {
  return {
    ok: true, enabled: true, has_holder: Boolean(srv.holderId),
    held_by_me: Boolean(srv.holderId && srv.holderId === cid),
    locked_by_other: Boolean(srv.holderId && srv.holderId !== cid),
    holder_id: srv.holderId, holder_label: srv.holderLabel, epoch: srv.epoch,
    holder_last_seen_sec: srv.holderStale ? 120 : 1, holder_stale: srv.holderStale,
  };
}
const remoteBoot = {
  ok: true, app_version: "1.0.14", app_mode: "normal", remote_mode: true,
  server_url: "http://192.168.45.130:8090", server_version: "1.0.14",
  has_book: true, book_dir: "/srv/books/demo", last_scene_id: "sc_1",
  gdrive_status: { oauth_configured: false, signed_in: false, available: false },
  edit_lock: lockPayload(""),
  book: {
    title: "단일 저널 테스트", author: "작가", subtitle: "", front_matter: {}, back_matter: {},
    parts: [{ id: "pt_1", title: "1부", collapsed: false, with_spaces: 10, chapters: [{ id: "ch_1", title: "1장", collapsed: false, with_spaces: 10, scenes: [
      { id: "sc_1", title: "1화", metrics: { with_spaces: 5, without_spaces: 4, lines: 1, paragraphs: 1 } },
      { id: "sc_2", title: "2화", metrics: { with_spaces: 9, without_spaces: 7, lines: 1, paragraphs: 1 } },
    ] }] }],
    hold_scenes: [], totals: { with_spaces: 14, without_spaces: 11 },
  },
  app_state: { theme: "light", palette: "pink", recent_books: [], tsa_enabled: true, github_repo: "", auto_check_updates: false, client_mode: "server", server_url: "http://192.168.45.130:8090" },
  editor_prefs: { source: "global", global: {}, book_override: {}, effective: { font_family: "serif", font_size: 18, line_height: 1.9, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true } },
  text_transforms: { source: "global", global: [], book_override: [], effective: [] },
  notes_cuts: { free_memos: [], drawer: [] },
};

const api = {
  async remote_cache_put(s, k, v) { diskCache[s][k] = v; return { ok: true }; },
  async remote_cache_get(s, k) { return { ok: true, value: diskCache[s][k] || null }; },
  async remote_cache_delete(s, k) { delete diskCache[s][k]; return { ok: true }; },
  async remote_cache_list(s) { return { ok: true, items: Object.values(diskCache[s]) }; },
  async get_bootstrap() {
    srv.inFlightBoots += 1;
    if (srv.inFlightBoots > srv.maxInFlightBoots) srv.maxInFlightBoots = srv.inFlightBoots;
    try {
      if (srv.bootDelayMs > 0) {
        const retRemote = srv.delayedBootReturnRemote;
        await new Promise((r) => setTimeout(r, srv.bootDelayMs));
        if (retRemote) return { ...remoteBoot, edit_lock: lockPayload("") };
      }
      if (srv.mode === "unreachable") return { ok: false, remote_mode: true, network_error: true, server_url: "http://192.168.45.130:8090", error: "refused", app_state: remoteBoot.app_state };
      if (srv.mode === "auth") return { ok: false, remote_mode: true, auth_required: true, server_url: "http://192.168.45.130:8090", error: "서버 비밀번호 로그인이 필요합니다.", app_state: remoteBoot.app_state };
      return { ...remoteBoot, edit_lock: lockPayload("") };
    } finally {
      srv.inFlightBoots -= 1;
    }
  },
  async server_auth_login(pw) {
    if (pw !== "secret") return { ok: false, error: "비밀번호가 올바르지 않습니다." };
    srv.mode = "online";
    return { ok: true };
  },
  async get_edit_lock_status(cid) {
    if (srv.mode !== "online") return { ok: false, network_error: true, error: "offline" };
    if (srv.holderId === "pc_other" && srv.autoHandoverAfterPolls > 0) {
      srv.pollCount += 1;
      if (srv.pollCount >= srv.autoHandoverAfterPolls) {
        srv.scenes.sc_1.content = "다른 PC 마지막 저장본!";
        srv.scenes.sc_1.rev = 2;
        srv.holderId = cid;
        srv.epoch += 1;
      }
    }
    return lockPayload(cid);
  },
  async request_edit_lock(cid, label, force) {
    if (srv.mode !== "online") return { ok: false, network_error: true, error: "offline" };
    if (!srv.holderId || srv.holderId === cid || force) {
      srv.holderId = cid; srv.holderLabel = label; srv.epoch += 1; srv.holderStale = false;
      return { ...lockPayload(cid), status: "granted", forced: Boolean(force) };
    }
    srv.pollCount = 0;
    return { ...lockPayload(cid), status: "waiting" };
  },
  async heartbeat_edit_lock(cid) { return { ...lockPayload(cid), still_holder: srv.holderId === cid, revoked: srv.holderId !== cid, handover_requested: false }; },
  async release_edit_lock(cid) { if (srv.holderId === cid) srv.holderId = ""; return { ...lockPayload(cid), released: true }; },
  async export_offline_cache_bundle() {
    return {
      ok: true, total_scenes: 2, updated_count: 2, all_scene_ids: ["sc_1", "sc_2"],
      scenes: Object.entries(srv.scenes).map(([sid, sc]) => ({
        scene_id: sid,
        document: { scene_id: sid, content: sc.content, revision: sc.rev, disk_revision: sc.rev, dirty: false },
        indents: [0],
        meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: sid, title: sc.title } },
      })),
    };
  },
  async open_scene(sid) {
    const sc = srv.scenes[sid];
    return { ok: true, document: { scene_id: sid, content: sc.content, revision: sc.rev, disk_revision: sc.rev, dirty: false }, meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: sid, title: sc.title } }, indents: [0] };
  },
  async switch_to_local_mode(pullGdrive) {
    return { ...remoteBoot, remote_mode: false, server_url: "", auto_pull_gdrive: Boolean(pullGdrive), app_state: { ...remoteBoot.app_state, client_mode: "local" } };
  },
};

const errors = [];
let focusCount = 0;
let addRangeCount = 0;
byId.manuscriptEditor.focus = () => { focusCount += 1; };
byId.editorScroll.scrollTop = 0;
const sandbox = {
  console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(" ")) },
  document: mockDoc,
  location: { protocol: "file:", hostname: "", origin: "null", replace() {} },
  navigator: { onLine: true, userAgent: "Windows" },
  pywebview: { api },
  Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
  NodeFilter: { SHOW_TEXT: 4 },
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (fn) => { fn(); return 0; },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  getSelection: () => ({ rangeCount: 0, isCollapsed: true, anchorNode: null, focusNode: null, removeAllRanges() {}, addRange() { addRangeCount += 1; } }),
  Event: class { constructor(t) { this.type = t; } },
};
sandbox.window = sandbox;
sandbox.window.addEventListener = () => {};
sandbox.window.removeEventListener = () => {};
const ctx = vm.createContext(sandbox);
for (const rel of config.scripts) {
  vm.runInContext(fs.readFileSync(path.join(config.webDir, rel), "utf8"), ctx, { filename: rel });
}

(async () => {
  // 1. Starts unreachable -> DOMContentLoaded runs init() and opens #serverConnectingModal
  for (const fn of docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 40));
  const connModalOpen = !byId.serverConnectingModal.classList.contains("hidden");
  await byId.serverConnectingModal.dispatchEvent({ type: "click", target: byId.serverConnectingModal });
  const connBackdropBlocked = !byId.serverConnectingModal.classList.contains("hidden");

  // 2. Auth required -> opens #serverPasswordModal, login succeeds -> opens book locked
  srv.mode = "auth";
  await sandbox.BW.app.reloadFromBackend();
  const pwModalOpen = !byId.serverPasswordModal.classList.contains("hidden");
  await byId.serverPasswordModal.dispatchEvent({ type: "click", target: byId.serverPasswordModal });
  const pwBackdropBlocked = !byId.serverPasswordModal.classList.contains("hidden");
  byId.serverPasswordInput.value = "secret";
  await byId.serverPasswordSubmitBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 420)); // wait for background prefetch
  const pwModalClosed = byId.serverPasswordModal.classList.contains("hidden");
  const startsLocked = byId.manuscriptEditor.contentEditable === "false";
  const bannerWarning = byId.editLockBanner.classList.contains("is-warning") && byId.editLockBannerText.textContent.includes("다른 PC");

  // 3. Handover waits & loads other PC final text without auto-focus, caret jump, or scroll reset
  byId.editorScroll.scrollTop = 420;
  focusCount = 0;
  addRangeCount = 0;
  await byId.editLockActionBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 950));
  const unlockedAfterHandover = byId.manuscriptEditor.contentEditable === "true" && byId.manuscriptEditor.textContent === "다른 PC 마지막 저장본!";
  const handoverNoFocusOrJump = focusCount === 0 && addRangeCount === 0 && byId.editorScroll.scrollTop === 420;

  // 3b. Scene switch while ALREADY unlocked DOES focus editor
  focusCount = 0;
  addRangeCount = 0;
  await sandbox.BW.editor.openScene("sc_2");
  const openSceneFocusedWhenUnlocked = focusCount > 0;

  // 3c. Server mode direct granted unlock (no other holder) does NOT focus, jump caret, or reset scroll
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 40));
  byId.editorScroll.scrollTop = 260;
  focusCount = 0;
  addRangeCount = 0;
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 40));
  const serverDirectNoFocusOrJump = byId.manuscriptEditor.contentEditable === "true" && focusCount === 0 && addRangeCount === 0 && byId.editorScroll.scrollTop === 260;

  // 4. Prefetched Scene 2 opens offline; Server mode offline unlock does NOT focus, jump caret, or reset scroll
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 40));
  srv.mode = "offline";
  await sandbox.BW.editor.openScene("sc_2");
  const prefetchedOk = byId.manuscriptEditor.textContent === "2화 미리캐시 원고";
  byId.editorScroll.scrollTop = 180;
  focusCount = 0;
  addRangeCount = 0;
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 40));
  const serverOfflineNoFocusOrJump = byId.manuscriptEditor.contentEditable === "true" && focusCount === 0 && addRangeCount === 0 && byId.editorScroll.scrollTop === 180;

  // 5. Mid-session disconnect alert triggers after threshold & clears on recovery
  sandbox.BW.editor.setOfflineAlertThresholdMs(150);
  sandbox.BW.editor.markOfflineDetected();
  const alertHiddenInitially = byId.offlineAlertBanner.classList.contains("hidden");
  await new Promise((r) => setTimeout(r, 320));
  const alertShownAfterThreshold = !byId.offlineAlertBanner.classList.contains("hidden");
  srv.mode = "online";
  await new Promise((r) => setTimeout(r, 260));
  const alertClearedOnRecovery = byId.offlineAlertBanner.classList.contains("hidden");

  // 6. Live switch back to local mode from #switchLocalModeBtn (no restart)
  sandbox.BW.ui.confirmDialog = async () => true;
  await byId.switchLocalModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 60));
  const localStartsLocked = byId.manuscriptEditor.contentEditable === "false" && byId.editLockBanner.classList.contains("hidden");
  byId.editorScroll.scrollTop = 310;
  focusCount = 0;
  addRangeCount = 0;
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  const localUnlockedViaHeader = byId.manuscriptEditor.contentEditable === "true";
  const localNoFocusOrJump = focusCount === 0 && addRangeCount === 0 && byId.editorScroll.scrollTop === 310;
  const liveSwitchedLocal = sandbox.BW.state.remoteMode === false && localStartsLocked && localUnlockedViaHeader && localNoFocusOrJump;

  // 7. Sequential retry & stale-retry discard when switching to local mode mid-flight
  srv.mode = "unreachable";
  srv.bootDelayMs = 0;
  srv.inFlightBoots = 0;
  srv.maxInFlightBoots = 0;
  srv.delayedBootReturnRemote = false;
  await sandbox.BW.app.reloadFromBackend();
  srv.bootDelayMs = 180;
  srv.delayedBootReturnRemote = true;
  // Trigger retry via visibilitychange twice concurrently -> must NOT overlap
  for (const fn of docListeners["visibilitychange"] || []) await fn();
  for (const fn of docListeners["visibilitychange"] || []) await fn();
  const sequentialNoOverlap = srv.maxInFlightBoots === 1;
  // Click local switch while delayed retry is still pending -> stale retry must be ignored
  await new Promise((r) => setTimeout(r, 30));
  await byId.serverConnSwitchLocalBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 240));
  const staleRetryIgnored = sandbox.BW.state.remoteMode === false && byId.serverConnectingModal.classList.contains("hidden");

  sandbox.BW.app.stopServerConnectRetry();
  sandbox.BW.app.stopServerAvailabilityWatch();
  sandbox.BW.editor.stopOfflineWatch();
  sandbox.BW.editor.stopEditLockTimers();

  process.stdout.write(JSON.stringify({
    errors,
    connModalOpen,
    connBackdropBlocked,
    pwModalOpen,
    pwBackdropBlocked,
    pwModalClosed,
    startsLocked,
    bannerWarning,
    unlockedAfterHandover,
    handoverNoFocusOrJump,
    openSceneFocusedWhenUnlocked,
    serverDirectNoFocusOrJump,
    prefetchedOk,
    serverOfflineNoFocusOrJump,
    alertHiddenInitially,
    alertShownAfterThreshold,
    alertClearedOnRecovery,
    liveSwitchedLocal,
    localNoFocusOrJump,
    sequentialNoOverlap,
    staleRetryIgnored,
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "phase8_local_ui_smoke.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Phase 8 JS smoke failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["errors"], [], f"Console errors: {data['errors']}")
            for k, v in data.items():
                if k == "errors":
                    continue
                self.assertTrue(v, f"Assertion '{k}' failed: {data}")

    def test_server_available_banner_suppression_and_fast_probe_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            srv = BookWorkshopWebServer(
                host="127.0.0.1",
                port=0,
                global_dir=tmp_dir / "srv_global",
                books_dir=tmp_dir / "srv_books",
            )
            host, port = srv.start(background=True)
            url = f"http://{host}:{port}"

            cli_global = tmp_dir / "cli_global"
            cli_books = tmp_dir / "cli_books"
            store = AppStateStore(cli_global)
            self.assertFalse(store.load()["suppress_server_available_banner"])

            api = WorkshopAPI(global_dir=cli_global, books_dir=cli_books, app_mode="normal")
            proxy = JsApiProxy(api)
            try:
                boot0 = proxy.get_bootstrap()
                self.assertTrue(boot0["ok"])
                self.assertFalse(boot0["app_state"]["suppress_server_available_banner"])
                self.assertFalse(boot0["has_pending_local_backup"])

                # Suppress banner persists across reload
                sup = proxy.set_server_banner_suppressed(True)
                self.assertTrue(sup["ok"] and sup["suppress_server_available_banner"])
                self.assertTrue(AppStateStore(cli_global).load()["suppress_server_available_banner"])
                self.assertTrue(proxy.get_bootstrap()["app_state"]["suppress_server_available_banner"])

                # Fast probe accepts optional timeout parameter
                probe = proxy.test_server_connection(url, 1.5)
                self.assertTrue(probe["ok"], probe)
                self.assertEqual(probe["normalized_url"], url)
                self.assertIn("latency_ms", probe)

                # Local edits mark pending local backup in both bootstrap and backup status
                created = proxy.create_book("", "로컬 변경 감지 테스트", "작가")
                self.assertTrue(created["ok"])
                sid = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
                proxy.open_scene(sid)
                op = proxy.apply_operation(sid, 0, 0, 0, "로컬에서 새로 작성한 문장")
                self.assertTrue(op["ok"])
                self.assertTrue(proxy.get_bootstrap()["has_pending_local_backup"])
                self.assertTrue(proxy.get_backup_status()["status"]["has_pending_changes"])

                # Explicit server connection automatically resets suppression flag
                sw = proxy.set_server_connection("server", url)
                self.assertTrue(sw["ok"] and sw["live_switched"])
                self.assertFalse(AppStateStore(cli_global).load()["suppress_server_available_banner"])
                self.assertFalse(proxy.get_bootstrap()["app_state"]["suppress_server_available_banner"])
            finally:
                api.shutdown(run_close_backup=False)
                srv.stop()

    def test_unreachable_server_bootstrap_does_not_block_local_switch(self) -> None:
        import concurrent.futures
        import socket
        import threading
        import time

        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(16)
        port = srv_sock.getsockname()[1]
        conns: list[socket.socket] = []
        stop = threading.Event()

        def _accept_loop() -> None:
            srv_sock.settimeout(0.15)
            while not stop.is_set():
                try:
                    c, _ = srv_sock.accept()
                    conns.append(c)
                except OSError:
                    pass

        accept_thread = threading.Thread(target=_accept_loop, daemon=True)
        accept_thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                g = tmp_dir / "global"
                b = tmp_dir / "books"
                AppStateStore(g).update(client_mode="server", server_url=f"http://127.0.0.1:{port}")
                api = WorkshopAPI(global_dir=g, books_dir=b, app_mode="android")
                proxy = JsApiProxy(api)
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                try:
                    t0_hint = time.monotonic()
                    hint = proxy.get_startup_hint()
                    dt_hint = time.monotonic() - t0_hint
                    self.assertTrue(hint["ok"], hint)
                    self.assertTrue(hint["remote_mode"])
                    self.assertEqual(hint["client_mode"], "server")
                    self.assertEqual(hint["server_url"], f"http://127.0.0.1:{port}")
                    self.assertLess(dt_hint, 0.1, f"get_startup_hint took too long: {dt_hint:.3f}s")

                    t0 = time.monotonic()
                    boot = proxy.get_bootstrap()
                    dt_boot = time.monotonic() - t0
                    self.assertFalse(boot["ok"])
                    self.assertTrue(boot["network_error"])
                    self.assertLess(dt_boot, 2.3, f"Single-attempt probe took too long: {dt_boot:.2f}s")

                    f_retry = pool.submit(proxy.get_bootstrap)
                    time.sleep(0.15)
                    t_sw = time.monotonic()
                    sw = proxy.switch_to_local_mode(False)
                    dt_sw = time.monotonic() - t_sw
                    self.assertTrue(sw["ok"] and not sw["remote_mode"], sw)
                    self.assertLess(dt_sw, 0.5, f"switch_to_local_mode blocked behind probe: {dt_sw:.2f}s")

                    retry_res = f_retry.result(timeout=5.0)
                    self.assertFalse(retry_res["ok"])
                    self.assertFalse(api.is_remote_active())
                finally:
                    pool.shutdown(wait=True)
                    api.shutdown(run_close_backup=False)
        finally:
            stop.set()
            accept_thread.join(timeout=1.0)
            for c in conns:
                try:
                    c.close()
                except OSError:
                    pass
            srv_sock.close()

    def test_js_local_mode_server_availability_banner_and_suppression(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            return

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        html_ids = sorted(set(re.findall(r'\bid="([^"]+)"', html)))
        has_hidden = {}
        for m in re.finditer(r'<[^>]*\bid=["\']([^"\']+)["\'][^>]*>', html):
            cls_match = re.search(r'class=["\']([^"\']*)["\']', m.group(0))
            has_hidden[m.group(1)] = bool(cls_match and "hidden" in cls_match.group(1).split())
        scripts = re.findall(r'<script[^>]+src=["\']([^"\']+\.js)["\']', html)

        node_script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const config = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

class MockClassList {
  constructor() { this.set = new Set(); }
  add(...c) { c.forEach((x) => x && this.set.add(x)); }
  remove(...c) { c.forEach((x) => this.set.delete(x)); }
  contains(c) { return this.set.has(c); }
  toggle(c, force) {
    if (force === undefined) {
      if (this.set.has(c)) { this.set.delete(c); return false; }
      this.set.add(c); return true;
    }
    if (force) this.set.add(c); else this.set.delete(c);
    return Boolean(force);
  }
}

class MockNode {
  constructor(tag, id = "") {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.id = id;
    this.nodeType = tag === "#text" ? 3 : (tag === "#frag" ? 11 : 1);
    this.className = "";
    this.classList = new MockClassList();
    this.dataset = {};
    this.style = { props: {}, setProperty(k, v) { this.props[k] = v; }, removeProperty(k) { delete this.props[k]; } };
    this.listeners = {};
    this.childNodes = [];
    this.nodeValue = "";
    this._text = "";
    this.innerHTML = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
  }
  get textContent() {
    if (this.nodeType === 3) return this.nodeValue;
    if (this.childNodes.length) return this.childNodes.map((c) => c.textContent).join("");
    return this._text;
  }
  set textContent(v) {
    if (this.nodeType === 3) this.nodeValue = String(v ?? "");
    else { this._text = String(v ?? ""); this.childNodes = []; }
  }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  removeEventListener() {}
  async dispatchEvent(e) {
    const fns = this.listeners[e.type] || [];
    for (const fn of fns) await fn({ preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...e });
  }
  appendChild(n) {
    if (!n) return n;
    if (n.nodeType === 11) { for (const ch of n.childNodes) this.appendChild(ch); return n; }
    this.childNodes.push(n);
    return n;
  }
  append(...ns) { ns.forEach((n) => this.appendChild(n)); }
  replaceChildren(...ns) { this.childNodes = []; this.append(...ns); }
  remove() {}
  focus() {}
  select() {}
  contains(n) { return n === this || this.childNodes.some((c) => c.contains && c.contains(n)); }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { top: 0, bottom: 100, left: 0, right: 100, width: 100, height: 100 }; }
}

const byId = {};
for (const id of config.htmlIds) {
  const el = new MockNode("div", id);
  if (config.hasHidden[id]) el.classList.add("hidden");
  byId[id] = el;
}
const docListeners = {};
const mockDoc = {
  readyState: "loading",
  visibilityState: "visible",
  hidden: false,
  documentElement: Object.assign(new MockNode("html"), { setAttribute() {}, getAttribute() { return "light"; } }),
  body: new MockNode("body"),
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => new MockNode(tag),
  createTextNode: (t) => { const n = new MockNode("#text"); n.textContent = t; return n; },
  createDocumentFragment: () => new MockNode("#frag"),
  createTreeWalker: () => ({ nextNode: () => null }),
  createRange: () => ({ setStart() {}, setEnd() {}, cloneRange() { return this; }, getBoundingClientRect() { return { top: 0, bottom: 20, height: 20, width: 1 }; } }),
  addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
  querySelector: () => null,
  querySelectorAll: () => [],
};

const st = {
  remoteMode: false,
  serverOnline: false,
  suppressed: false,
  probeCount: 0,
  suppressCalls: [],
  actionOrder: [],
  hasPending: false,
};

function makeBook() {
  return {
    title: "로컬 전환 테스트", author: "작가", subtitle: "", front_matter: {}, back_matter: {},
    parts: [{ id: "pt_1", title: "1부", collapsed: false, with_spaces: 7, chapters: [{ id: "ch_1", title: "1장", collapsed: false, with_spaces: 7, scenes: [
      { id: "sc_1", title: "1화", metrics: { with_spaces: 7, without_spaces: 5, lines: 1, paragraphs: 1 } },
    ] }] }],
    hold_scenes: [], totals: { with_spaces: 7, without_spaces: 5 },
  };
}

function makeBoot(isRemote) {
  return {
    ok: true, app_version: "1.0.15", app_mode: "normal", remote_mode: isRemote,
    server_url: "http://192.168.45.130:8090", server_version: isRemote ? "1.0.15" : "",
    has_book: true, book_dir: isRemote ? "/srv/books/demo" : "C:/books/demo", last_scene_id: "sc_1",
    has_pending_local_backup: isRemote ? false : st.hasPending,
    gdrive_status: { oauth_configured: true, signed_in: true, auth_expired: false, available: true, email: "writer@example.com" },
    book: makeBook(),
    app_state: {
      theme: "light", palette: "pink", recent_books: [], tsa_enabled: true,
      github_repo: "", auto_check_updates: false,
      client_mode: isRemote ? "server" : "local",
      server_url: "http://192.168.45.130:8090",
      suppress_server_available_banner: st.suppressed,
    },
    editor_prefs: { source: "global", global: {}, book_override: {}, effective: { font_family: "serif", font_size: 18, line_height: 1.9, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true } },
    text_transforms: { source: "global", global: [], book_override: [], effective: [] },
    notes_cuts: { free_memos: [], drawer: [] },
  };
}

const api = {
  async get_bootstrap() {
    st.actionOrder.push(st.remoteMode ? "get_bootstrap:server" : "get_bootstrap:local");
    return makeBoot(st.remoteMode);
  },
  async open_scene(sid) {
    return {
      ok: true,
      document: { scene_id: sid, content: "1화 로컬 원고", revision: 1, disk_revision: 1, dirty: false },
      meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: sid, title: "1화" } },
      indents: [0],
    };
  },
  async get_backup_status() {
    return {
      ok: true,
      status: { oauth_configured: true, signed_in: true, auth_expired: false, available: true, has_pending_changes: st.hasPending, remote_base: "BookWorkshop_Backup", library_remote: "서재", remote_target: "BookWorkshop_Backup", history: [] },
      settings: { backup_remote: "BookWorkshop_Backup", library_remote: "서재", sync_library_enabled: false, auto_backup_on_close: true, auto_backup_interval_min: 15, tsa_enabled: true },
    };
  },
  async test_server_connection(url, timeout) {
    st.probeCount += 1;
    if (!st.serverOnline) return { ok: false, error: "unreachable" };
    return { ok: true, normalized_url: url, version: "1.0.15", auth_required: false, latency_ms: 12, timeout_used: timeout };
  },
  async apply_operation(sid, baseRev) {
    st.hasPending = true;
    st.actionOrder.push("apply_operation");
    return { ok: true, conflict: false, state: { revision: baseRev + 1, disk_revision: baseRev, dirty: true, metrics: { with_spaces: 9, without_spaces: 7, lines: 1, paragraphs: 1 } } };
  },
  async flush_scene(sid) {
    st.actionOrder.push("flush_scene");
    return { ok: true, document: { scene_id: sid, disk_revision: 2 } };
  },
  async run_gdrive_backup(reason) {
    st.actionOrder.push(`run_gdrive_backup:${reason}`);
    st.hasPending = false;
    return { ok: true };
  },
  async set_server_connection(mode, url) {
    st.actionOrder.push(`set_server_connection:${mode}:${url}`);
    st.remoteMode = mode === "server";
    if (st.remoteMode) st.suppressed = false;
    return { ok: true, client_mode: mode, server_url: url, live_switched: true };
  },
  async switch_to_local_mode() {
    st.remoteMode = false;
    return makeBoot(false);
  },
  async set_server_banner_suppressed(val) {
    st.suppressed = Boolean(val);
    st.suppressCalls.push(Boolean(val));
    return { ok: true, suppress_server_available_banner: st.suppressed };
  },
  async check_remote_sync() { return { ok: true, has_newer: false }; },
  async set_line_indents() { return { ok: true }; },
  async get_installer_downloads() { return { ok: true, configured: false }; },
  async get_edit_lock_status() { return { ok: true, enabled: true, has_holder: false, locked_by_other: false }; },
  async export_offline_cache_bundle() { return { ok: true, total_scenes: 1, updated_count: 0, scenes: [] }; },
  async remote_cache_put() { return { ok: true }; },
  async remote_cache_get() { return { ok: true, value: null }; },
  async remote_cache_delete() { return { ok: true }; },
  async remote_cache_list() { return { ok: true, items: [] }; },
};

const errors = [];
const sandbox = {
  console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(" ")) },
  document: mockDoc,
  location: { protocol: "file:", hostname: "", origin: "null", replace() {} },
  navigator: { onLine: true, userAgent: "Windows" },
  pywebview: { api },
  Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
  NodeFilter: { SHOW_TEXT: 4 },
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (fn) => { fn(); return 0; },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  getSelection: () => null,
  Event: class { constructor(t) { this.type = t; } },
};
sandbox.window = sandbox;
sandbox.window.addEventListener = () => {};
sandbox.window.removeEventListener = () => {};
const ctx = vm.createContext(sandbox);
for (const rel of config.scripts) {
  vm.runInContext(fs.readFileSync(path.join(config.webDir, rel), "utf8"), ctx, { filename: rel });
}

(async () => {
  sandbox.BW.app.setServerProbeConfig({ initialDelayMs: 15, baseIntervalMs: 45, maxIntervalMs: 80, minEventGapMs: 0 });
  for (const fn of docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 60));

  // 1. Server unreachable -> banner stays hidden after probing
  const probedWhileOffline = st.probeCount > 0;
  const hiddenWhileOffline = byId.serverAvailableBanner.classList.contains("hidden");

  // 2. Hidden tab stops background polling
  mockDoc.hidden = true;
  mockDoc.visibilityState = "hidden";
  for (const fn of docListeners["visibilitychange"] || []) await fn();
  const countAtHide = st.probeCount;
  await new Promise((r) => setTimeout(r, 120));
  const pausedWhileHidden = st.probeCount === countAtHide;

  // 3. Server comes online + tab visible -> immediate probe shows banner (no backup button yet)
  st.serverOnline = true;
  mockDoc.hidden = false;
  mockDoc.visibilityState = "visible";
  for (const fn of docListeners["visibilitychange"] || []) await fn();
  await new Promise((r) => setTimeout(r, 40));
  const probedOnVisible = st.probeCount > countAtHide;
  const shownWhenOnline = !byId.serverAvailableBanner.classList.contains("hidden");
  const backupBtnHiddenInitially = byId.serverAvailableBackupSwitchBtn.classList.contains("hidden");

  // 4. Local edit marks unbacked changes -> backup+switch button appears (unlock first since local starts locked!)
  const localStartsLocked = byId.manuscriptEditor.contentEditable === "false" && byId.editLockBanner.classList.contains("hidden");
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  const lineDiv = mockDoc.createElement("div");
  lineDiv.textContent = "1화 로컬 원고 수정";
  byId.manuscriptEditor.replaceChildren(lineDiv);
  await byId.manuscriptEditor.dispatchEvent({ type: "input" });
  await new Promise((r) => setTimeout(r, 50));
  const backupBtnShownAfterEdit = localStartsLocked && sandbox.BW.state.localHasUnbackedChanges === true && !byId.serverAvailableBackupSwitchBtn.classList.contains("hidden");

  // 5. Session dismiss hides banner without muting permanently
  await byId.serverAvailableDismissBtn.dispatchEvent({ type: "click" });
  const hiddenAfterDismiss = byId.serverAvailableBanner.classList.contains("hidden");
  const notMutedOnDismiss = st.suppressCalls.length === 0;

  // 6. Backup + switch executes backup -> set_server_connection -> server bootstrap in strict order
  sandbox.BW.app.refreshServerAvailabilityWatch({ immediate: true, clearDismiss: true });
  await new Promise((r) => setTimeout(r, 40));
  st.actionOrder = [];
  await byId.serverAvailableBackupSwitchBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 80));
  const idxBackup = st.actionOrder.indexOf("run_gdrive_backup:manual");
  const idxSetSrv = st.actionOrder.indexOf("set_server_connection:server:http://192.168.45.130:8090");
  const idxBootSrv = st.actionOrder.indexOf("get_bootstrap:server");
  const backupThenSwitchOrder = idxBackup >= 0 && idxSetSrv > idxBackup && idxBootSrv > idxSetSrv && sandbox.BW.state.remoteMode === true;

  // 7. Return to local mode -> mute persistently via "더 이상 띄우지 않기" stops future probes
  const backBoot = await api.switch_to_local_mode();
  await sandbox.BW.app.applyBootstrapPayload(backBoot);
  sandbox.BW.app.refreshServerAvailabilityWatch({ immediate: true, clearDismiss: true });
  await new Promise((r) => setTimeout(r, 40));
  const shownBeforeSuppress = !byId.serverAvailableBanner.classList.contains("hidden");
  await byId.serverAvailableSuppressBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 20));
  const mutedCorrectly = st.suppressCalls[st.suppressCalls.length - 1] === true && byId.serverAvailableBanner.classList.contains("hidden") && byId.serverAvailableNotifyChk.checked === false;
  const countAtSuppress = st.probeCount;
  await new Promise((r) => setTimeout(r, 120));
  const stoppedAfterSuppress = st.probeCount === countAtSuppress;

  // 8. Re-enable via settings checkbox resumes probing and shows banner again
  byId.serverAvailableNotifyChk.checked = true;
  await byId.serverAvailableNotifyChk.dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 50));
  const reenabledCorrectly = st.suppressCalls[st.suppressCalls.length - 1] === false && !byId.serverAvailableBanner.classList.contains("hidden");

  sandbox.BW.app.stopServerAvailabilityWatch();
  sandbox.BW.editor.stopOfflineWatch();
  sandbox.BW.editor.stopEditLockTimers();

  process.stdout.write(JSON.stringify({
    errors,
    probedWhileOffline,
    hiddenWhileOffline,
    pausedWhileHidden,
    probedOnVisible,
    shownWhenOnline,
    backupBtnHiddenInitially,
    backupBtnShownAfterEdit,
    hiddenAfterDismiss,
    notMutedOnDismiss,
    backupThenSwitchOrder,
    shownBeforeSuppress,
    mutedCorrectly,
    stoppedAfterSuppress,
    reenabledCorrectly,
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "phase8_server_avail_banner.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Server availability banner JS test failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["errors"], [], f"Console errors: {data['errors']}")
            for k, v in data.items():
                if k == "errors":
                    continue
                self.assertTrue(v, f"Assertion '{k}' failed: {data}")

    def test_js_atomic_startup_no_modal_when_online_and_direct_modal_when_offline(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            return

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-boot-pending="true"', html)
        head_html = html.split("</head>", 1)[0]
        self.assertNotIn('data-boot-mode', head_html)
        html_ids = sorted(set(re.findall(r'\bid="([^"]+)"', html)))
        has_hidden = {}
        for m in re.finditer(r'<[^>]*\bid=["\']([^"\']+)["\'][^>]*>', html):
            cls_match = re.search(r'class=["\']([^"\']*)["\']', m.group(0))
            has_hidden[m.group(1)] = bool(cls_match and "hidden" in cls_match.group(1).split())
        scripts = re.findall(r'<script[^>]+src=["\']([^"\']+\.js)["\']', html)

        node_script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const config = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

class MockClassList {
  constructor() { this.set = new Set(); }
  add(...c) { c.forEach((x) => x && this.set.add(x)); }
  remove(...c) { c.forEach((x) => this.set.delete(x)); }
  contains(c) { return this.set.has(c); }
  toggle(c, force) {
    if (force === undefined) {
      if (this.set.has(c)) { this.set.delete(c); return false; }
      this.set.add(c); return true;
    }
    if (force) this.set.add(c); else this.set.delete(c);
    return Boolean(force);
  }
}

class MockNode {
  constructor(tag, id = "") {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.id = id;
    this.nodeType = tag === "#text" ? 3 : (tag === "#frag" ? 11 : 1);
    this.className = "";
    this.classList = new MockClassList();
    this.dataset = {};
    this.attrs = {};
    this.style = { props: {}, setProperty(k, v) { this.props[k] = v; }, removeProperty(k) { delete this.props[k]; } };
    this.listeners = {};
    this.childNodes = [];
    this.nodeValue = "";
    this._text = "";
    this.innerHTML = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  getAttribute(k) { return this.attrs[k] || null; }
  get textContent() {
    if (this.nodeType === 3) return this.nodeValue;
    if (this.childNodes.length) return this.childNodes.map((c) => c.textContent).join("");
    return this._text;
  }
  set textContent(v) {
    if (this.nodeType === 3) this.nodeValue = String(v ?? "");
    else { this._text = String(v ?? ""); this.childNodes = []; }
  }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  removeEventListener() {}
  async dispatchEvent(e) {
    const fns = this.listeners[e.type] || [];
    for (const fn of fns) await fn({ preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...e });
  }
  appendChild(n) {
    if (!n) return n;
    if (n.nodeType === 11) { for (const ch of n.childNodes) this.appendChild(ch); return n; }
    this.childNodes.push(n);
    return n;
  }
  append(...ns) { ns.forEach((n) => this.appendChild(n)); }
  replaceChildren(...ns) { this.childNodes = []; this.append(...ns); }
  remove() {}
  focus() {}
  select() {}
  contains(n) { return n === this || this.childNodes.some((c) => c.contains && c.contains(n)); }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { top: 0, bottom: 100, left: 0, right: 100, width: 100, height: 100 }; }
}

function makeHarness(bootFn, switchFn, loginFn = async () => ({ ok: true })) {
  const byId = {};
  for (const id of config.htmlIds) {
    const el = new MockNode("div", id);
    if (config.hasHidden[id]) el.classList.add("hidden");
    byId[id] = el;
  }
  const docListeners = {};
  const htmlEl = new MockNode("html");
  htmlEl.setAttribute("data-theme", "light");
  htmlEl.setAttribute("data-palette", "pink");
  htmlEl.setAttribute("data-boot-pending", "true");
  let notifyReadyCount = 0;
  let savedThemeArgs = null;
  const mockDoc = {
    readyState: "loading",
    visibilityState: "visible",
    hidden: false,
    documentElement: htmlEl,
    body: new MockNode("body"),
    getElementById: (id) => byId[id] || null,
    createElement: (tag) => new MockNode(tag),
    createTextNode: (t) => { const n = new MockNode("#text"); n.textContent = t; return n; },
    createDocumentFragment: () => new MockNode("#frag"),
    createTreeWalker: () => ({ nextNode: () => null }),
    createRange: () => ({ setStart() {}, setEnd() {}, cloneRange() { return this; }, getBoundingClientRect() { return { top: 0, bottom: 20, height: 20, width: 1 }; } }),
    addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const api = {
    get_bootstrap: bootFn,
    switch_to_local_mode: switchFn,
    server_auth_login: loginFn,
    async open_scene(sid) {
      return {
        ok: true,
        document: { scene_id: sid, content: "본문", revision: 1, disk_revision: 1, dirty: false },
        meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: sid, title: "1화" } },
        indents: [0],
      };
    },
    async get_backup_status() { return { ok: true, status: { oauth_configured: false, signed_in: false, history: [] }, settings: {} }; },
    async get_installer_downloads() { return { ok: true, configured: false }; },
    async check_remote_sync() { return { ok: true, has_newer: false }; },
    async get_edit_lock_status() { return { ok: true, enabled: true, has_holder: false, locked_by_other: false }; },
    async export_offline_cache_bundle() { return { ok: true, total_scenes: 1, updated_count: 0, scenes: [] }; },
    async remote_cache_put() { return { ok: true }; },
    async remote_cache_get() { return { ok: true, value: null }; },
    async remote_cache_delete() { return { ok: true }; },
    async remote_cache_list() { return { ok: true, items: [] }; },
  };
  const errors = [];
  const sandbox = {
    console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(" ")) },
    document: mockDoc,
    location: { protocol: "file:", hostname: "", origin: "null", replace() {} },
    navigator: { onLine: true, userAgent: "Android" },
    BookWorkshopAndroid: {
      invoke(reqId, method, argsJson) {
        const args = JSON.parse(argsJson || "[]");
        const fn = api[method];
        Promise.resolve(fn ? fn(...args) : { ok: false, error: `missing ${method}` })
          .then((res) => sandbox.BW._onAndroidResult(reqId, JSON.stringify(res)));
      },
      setSystemBarColor() {},
      saveLaunchTheme(...a) { savedThemeArgs = a; },
      notifyUiReady() { notifyReadyCount += 1; },
      hideKeyboard() {},
    },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
    NodeFilter: { SHOW_TEXT: 4 },
    setTimeout, clearTimeout, setInterval, clearInterval,
    requestAnimationFrame: (fn) => { fn(); return 0; },
    getComputedStyle: () => ({
      getPropertyValue: (k) => ({ "--bg": "#181215", "--surface": "#21181c", "--paper": "#1e161a", "--accent": "#f09bb4", "--text": "#f3e7ec", "--muted": "#b59aa5" }[k] || ""),
    }),
    matchMedia: () => ({ matches: true, addEventListener() {} }),
    getSelection: () => null,
    Event: class { constructor(t) { this.type = t; } },
  };
  sandbox.window = sandbox;
  sandbox.window.addEventListener = () => {};
  sandbox.window.removeEventListener = () => {};
  const ctx = vm.createContext(sandbox);
  for (const rel of config.scripts) {
    vm.runInContext(fs.readFileSync(path.join(config.webDir, rel), "utf8"), ctx, { filename: rel });
  }
  return { byId, docListeners, htmlEl, sandbox, errors, getNotifyCount: () => notifyReadyCount, getSavedTheme: () => savedThemeArgs };
}

function makeBookBoot(isRemote) {
  return {
    ok: true, app_version: "1.0.19", app_mode: "android", remote_mode: isRemote,
    server_url: isRemote ? "http://192.168.45.130:8090" : "",
    server_version: isRemote ? "1.0.19" : "",
    has_book: true, book_dir: isRemote ? "/srv/books/demo" : "/data/books/demo", last_scene_id: "sc_1",
    gdrive_status: { oauth_configured: false, signed_in: false, available: false },
    book: {
      title: "테스트", author: "작가", subtitle: "", front_matter: {}, back_matter: {},
      parts: [{ id: "pt_1", title: "1부", collapsed: false, with_spaces: 2, chapters: [{ id: "ch_1", title: "1장", collapsed: false, with_spaces: 2, scenes: [
        { id: "sc_1", title: "1화", metrics: { with_spaces: 2, without_spaces: 2, lines: 1, paragraphs: 1 } },
      ] }] }],
      hold_scenes: [], totals: { with_spaces: 2, without_spaces: 2 },
    },
    app_state: { theme: "dark", palette: "pink", recent_books: [], tsa_enabled: true, github_repo: "", auto_check_updates: false, client_mode: isRemote ? "server" : "local", server_url: "http://192.168.45.130:8090" },
    editor_prefs: { source: "global", global: {}, book_override: {}, effective: { font_family: "serif", font_size: 18, line_height: 1.9, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true } },
    text_transforms: { source: "global", global: [], book_override: [], effective: [] },
    notes_cuts: { free_memos: [], drawer: [] },
  };
}

function stopAll(h) {
  h.sandbox.BW.app.stopServerConnectRetry();
  h.sandbox.BW.app.stopServerAvailabilityWatch();
  h.sandbox.BW.editor.stopOfflineWatch();
  h.sandbox.BW.editor.stopEditLockTimers();
}

(async () => {
  // Scenario A: online server NEVER opens #serverConnectingModal; clears data-boot-pending and calls notifyUiReady once
  let aModalEverOpened = false;
  const a = makeHarness(
    async () => { await new Promise((r) => setTimeout(r, 30)); return makeBookBoot(true); },
    async () => makeBookBoot(false)
  );
  const origA = a.byId.serverConnectingModal.classList.remove.bind(a.byId.serverConnectingModal.classList);
  a.byId.serverConnectingModal.classList.remove = (...c) => { if (c.includes("hidden")) aModalEverOpened = true; origA(...c); };
  for (const fn of a.docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 60));
  const aNeverOpenedModal = !aModalEverOpened && a.byId.serverConnectingModal.classList.contains("hidden");
  const aBootCleared = !a.htmlEl.getAttribute("data-boot-pending") && !a.htmlEl.getAttribute("data-boot-mode");
  const aNotifiedOnce = a.getNotifyCount() === 1;
  const aLaunchThemeSaved = Array.isArray(a.getSavedTheme()) && a.getSavedTheme()[0] === "#181215" && a.getSavedTheme()[4] === true;
  stopAll(a);

  // Scenario B: offline server keeps native launch overlay while probing, then reveals recovery card directly (no cache btn when has_offline_cache=false)
  const b = makeHarness(
    async () => { await new Promise((r) => setTimeout(r, 80)); return { ok: false, remote_mode: true, network_error: true, has_offline_cache: false, server_url: "http://192.168.45.130:8090", error: "timed out" }; },
    async () => makeBookBoot(false)
  );
  const bInit = Promise.all((b.docListeners["DOMContentLoaded"] || []).map((fn) => fn()));
  await new Promise((r) => setTimeout(r, 25));
  const bHeldWhileProbing = b.htmlEl.getAttribute("data-boot-pending") === "true" && b.byId.serverConnectingModal.classList.contains("hidden") && b.getNotifyCount() === 0;
  await bInit;
  await new Promise((r) => setTimeout(r, 25));
  const bRevealedDirectModal = !b.byId.serverConnectingModal.classList.contains("hidden") && b.htmlEl.getAttribute("data-boot-mode") === "server" && !b.htmlEl.getAttribute("data-boot-pending") && b.getNotifyCount() === 1;
  const bCacheHiddenWhenAbsent = b.byId.serverConnOpenCacheBtn.classList.contains("hidden");
  await b.byId.serverConnSwitchLocalBtn.dispatchEvent({ type: "click" });
  const bSwitchedLocalClean = b.sandbox.BW.state.remoteMode === false && b.byId.serverConnectingModal.classList.contains("hidden") && !b.htmlEl.getAttribute("data-boot-mode");
  stopAll(b);

  // Scenario B2: offline server WITH cache shows #serverConnOpenCacheBtn
  const b2 = makeHarness(
    async () => ({ ok: false, remote_mode: true, network_error: true, has_offline_cache: true, server_url: "http://192.168.45.130:8090", error: "refused" }),
    async () => makeBookBoot(false)
  );
  for (const fn of b2.docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 25));
  const b2CacheShownWhenPresent = !b2.byId.serverConnOpenCacheBtn.classList.contains("hidden");
  stopAll(b2);

  // Scenario C: password-protected server opens #serverPasswordModal directly (no connecting modal)
  let cModalEverOpened = false;
  let cAuthed = false;
  const c = makeHarness(
    async () => cAuthed ? makeBookBoot(true) : { ok: false, remote_mode: true, auth_required: true, server_url: "http://192.168.45.130:8090", error: "비밀번호 필요" },
    async () => makeBookBoot(false),
    async () => { cAuthed = true; return { ok: true }; }
  );
  const origC = c.byId.serverConnectingModal.classList.remove.bind(c.byId.serverConnectingModal.classList);
  c.byId.serverConnectingModal.classList.remove = (...x) => { if (x.includes("hidden")) cModalEverOpened = true; origC(...x); };
  for (const fn of c.docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 25));
  const cAuthDirect = !cModalEverOpened && c.htmlEl.getAttribute("data-boot-mode") === "auth" && !c.byId.serverPasswordModal.classList.contains("hidden") && c.getNotifyCount() === 1;
  c.byId.serverPasswordInput.value = "pw";
  await c.byId.serverPasswordSubmitBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 40));
  const cAuthCleared = !c.htmlEl.getAttribute("data-boot-mode") && c.byId.serverPasswordModal.classList.contains("hidden");
  stopAll(c);

  // Scenario D: local mode never opens connecting modal and notifies ready once
  const d = makeHarness(
    async () => makeBookBoot(false),
    async () => makeBookBoot(false)
  );
  for (const fn of d.docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 30));
  const dLocalClean = d.byId.serverConnectingModal.classList.contains("hidden") && !d.htmlEl.getAttribute("data-boot-pending") && d.getNotifyCount() === 1;
  stopAll(d);

  process.stdout.write(JSON.stringify({
    errors: [...a.errors, ...b.errors, ...b2.errors, ...c.errors, ...d.errors],
    aNeverOpenedModal,
    aBootCleared,
    aNotifiedOnce,
    aLaunchThemeSaved,
    bHeldWhileProbing,
    bRevealedDirectModal,
    bCacheHiddenWhenAbsent,
    bSwitchedLocalClean,
    b2CacheShownWhenPresent,
    cAuthDirect,
    cAuthCleared,
    dLocalClean,
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "phase8_atomic_startup.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Atomic startup JS test failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["errors"], [], f"Console errors: {data['errors']}")
            for k, v in data.items():
                if k == "errors":
                    continue
                self.assertTrue(v, f"Assertion '{k}' failed: {data}")


if __name__ == "__main__":
    unittest.main()
