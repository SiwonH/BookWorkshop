"""Phase 7 tests: headless DB/API-only HTTP server, auth/RemoteServerClient, downloads, and disk offline outbox."""

from __future__ import annotations

import gzip
import http.client
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "app" / "web"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.remote_client import RemoteCacheStore, RemoteServerClient
from app.web_server import BookWorkshopWebServer


class _HttpClient:
    """Reusable HTTP/1.1 keep-alive test client."""

    def __init__(self, host: str, port: int, *, timeout: float = 10.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._conn: http.client.HTTPConnection | None = None

    def __enter__(self) -> "_HttpClient":
        self._ensure_conn()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()

    def _ensure_conn(self) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def request(
        self,
        path: str,
        *,
        method: str = "GET",
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        req_headers = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        conn = self._ensure_conn()
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        if hdrs.get("connection", "").lower() == "close" or resp.will_close:
            self.close()
        return resp.status, hdrs, raw


class TestPhase7ApiOnlyServerAndOfflineCache(unittest.TestCase):
    def test_api_only_server_blocks_browser_ui_and_serves_rpc_and_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            srv = BookWorkshopWebServer(
                host="127.0.0.1",
                port=0,
                global_dir=tmp_dir / "global",
                books_dir=tmp_dir / "books",
            )
            host, port = srv.start(background=True)
            client = _HttpClient(host, port)
            stopped = False
            try:
                # 1. Health check reports api_only=True
                st, hdrs, raw = client.request("/api/health")
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("connection", "").lower(), "keep-alive")
                self.assertIn("no-store", hdrs.get("cache-control", ""))
                health = json.loads(raw.decode("utf-8"))
                self.assertTrue(health["ok"])
                self.assertEqual(health["mode"], "server")
                self.assertTrue(health["api_only"])
                self.assertFalse(health["auth_required"])

                # 2. All browser UI / static / login routes must return 404 JSON (zero HTML/CSS/JS served)
                for ui_path in ("/", "/index.html", "/login", "/sw.js", "/manifest.webmanifest", "/js/app.js", "/styles/layout.css"):
                    st, hdrs, raw = client.request(ui_path)
                    self.assertEqual(st, 404, f"{ui_path} should return 404 in API-only mode, got {st}")
                    self.assertIn("application/json", hdrs.get("content-type", ""))
                    body_json = json.loads(raw.decode("utf-8"))
                    self.assertFalse(body_json["ok"])
                    self.assertTrue(body_json["api_only"])

                # 3. RPC calls via POST /api/call (gzipped, keep-alive)
                def rpc(method: str, *args):
                    code, rh, rb = client.request(
                        "/api/call",
                        method="POST",
                        body={"method": method, "args": list(args)},
                        headers={"Accept-Encoding": "gzip"},
                    )
                    self.assertEqual(rh.get("connection", "").lower(), "keep-alive")
                    self.assertIn("no-store", rh.get("cache-control", ""))
                    decoded = gzip.decompress(rb) if rh.get("content-encoding") == "gzip" else rb
                    return code, json.loads(decoded.decode("utf-8"))

                code, boot = rpc("get_bootstrap")
                self.assertEqual(code, 200)
                self.assertTrue(boot["ok"])
                self.assertEqual(boot["app_mode"], "server")

                code, created = rpc("create_book", "", "서버 공방 테스트", "작가")
                self.assertEqual(code, 200)
                self.assertTrue(created["ok"], created)
                sid = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]

                code, opened = rpc("open_scene", sid)
                self.assertEqual(code, 200)
                self.assertTrue(opened["ok"])

                code, op1 = rpc("apply_operation", sid, 0, 0, 0, "첫 문장입니다.")
                self.assertEqual(code, 200)
                self.assertTrue(op1["ok"])
                rev1 = op1["state"]["revision"]

                code, ow = rpc("force_overwrite_scene", sid, "오프라인에서 고친 문장입니다.", "충돌 전 자동 백업")
                self.assertEqual(code, 200)
                self.assertTrue(ow["ok"], ow)
                self.assertEqual(ow["document"]["content"], "오프라인에서 고친 문장입니다.")
                self.assertGreater(ow["state"]["revision"], rev1)

                code, exp = rpc("export_book", {"formats": ["txt", "md", "epub"]})
                self.assertEqual(code, 200)
                self.assertTrue(exp["ok"], exp)
                md_file = next(f for f in exp["export"]["files"] if f["format"] == "md")

                code, dl_meta = rpc("open_path_in_explorer", md_file["path"])
                self.assertEqual(code, 200)
                self.assertTrue(dl_meta["ok"])
                self.assertTrue(dl_meta["download_url"].startswith("/api/download?rel="))

                st, hdrs, dl_bytes = client.request(dl_meta["download_url"])
                self.assertEqual(st, 200)
                self.assertIn("attachment", hdrs.get("content-disposition", ""))
                self.assertIn("오프라인에서 고친 문장입니다.", dl_bytes.decode("utf-8"))

                # Blocked private methods & unsafe download paths
                for bad in ("shutdown", "attach_window", "_lock", "handle_window_closing"):
                    bad_code, bad_res = rpc(bad)
                    self.assertEqual(bad_code, 403)
                    self.assertFalse(bad_res["ok"])

                for bad_rel in ("../secret.txt", "journal.db", "journal.db-wal", "exports/../../journal.db"):
                    st, _, _ = client.request(f"/api/download?rel={urllib.parse.quote(bad_rel)}")
                    self.assertIn(st, (403, 404), f"{bad_rel} should be blocked, got {st}")

                # Fast clean stop
                t0 = time.monotonic()
                srv.stop()
                stopped = True
                self.assertLess(time.monotonic() - t0, 1.5)
            finally:
                client.close()
                if not stopped:
                    srv.stop()

    def test_password_auth_and_remote_client_cookie_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            srv = BookWorkshopWebServer(
                host="127.0.0.1",
                port=0,
                global_dir=tmp_dir / "srv_global",
                books_dir=tmp_dir / "srv_books",
                password="test-secret-pw",
            )
            host, port = srv.start(background=True)
            url = f"http://{host}:{port}"
            cli_global = tmp_dir / "cli_global"
            try:
                with _HttpClient(host, port) as raw_cli:
                    # GET / still returns 404 JSON (never redirects to HTML /login)
                    st, hdrs, raw = raw_cli.request("/")
                    self.assertEqual(st, 404)
                    self.assertIn("application/json", hdrs.get("content-type", ""))
                    self.assertTrue(json.loads(raw.decode("utf-8"))["api_only"])

                    # Unauthenticated download & call return 401 JSON
                    st, _, raw = raw_cli.request("/api/download?rel=exports/a.md")
                    self.assertEqual(st, 401)
                    st, _, raw = raw_cli.request("/api/call", method="POST", body={"method": "get_bootstrap", "args": []})
                    self.assertEqual(st, 401)
                    self.assertTrue(json.loads(raw.decode("utf-8"))["auth_required"])

                rc1 = RemoteServerClient(url, cli_global)
                try:
                    unauth = rc1.call("get_bootstrap", [])
                    self.assertFalse(unauth["ok"])
                    self.assertTrue(unauth["auth_required"])

                    bad_login = rc1.login("wrong-pw")
                    self.assertFalse(bad_login["ok"])

                    ok_login = rc1.login("test-secret-pw")
                    self.assertTrue(ok_login["ok"], ok_login)
                    self.assertTrue((cli_global / "server_session.json").is_file())

                    boot = rc1.call("get_bootstrap", [])
                    self.assertTrue(boot["ok"], boot)
                finally:
                    rc1.close()

                # New client instance reuses persisted cookie automatically
                rc2 = RemoteServerClient(url, cli_global)
                try:
                    self.assertTrue(rc2.auth_status()["authenticated"])
                    self.assertTrue(rc2.call("get_bootstrap", [])["ok"])
                    rc2.logout()
                    self.assertFalse(rc2.auth_status()["authenticated"])
                    self.assertTrue(rc2.call("get_bootstrap", [])["auth_required"])
                finally:
                    rc2.close()
            finally:
                srv.stop()

    def test_remote_cache_store_disk_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            c1 = RemoteCacheStore(tmp_dir)
            self.assertTrue(c1.put("outbox", "sc_1", {"scene_id": "sc_1", "localContent": "저장 테스트"}))
            self.assertTrue(c1.put("snapshots", "bootstrap", {"key": "bootstrap", "value": {"ok": True}}))
            self.assertTrue(c1.put("snapshots", "scene:sc_1", {"key": "scene:sc_1", "value": {"rev": 1}}))

            # Snapshots are stored as per-key compact JSON files under remote_cache/snapshots/
            snap_dir = tmp_dir / "remote_cache" / "snapshots"
            self.assertTrue(snap_dir.is_dir())
            snap_files = sorted(snap_dir.glob("*.json"))
            self.assertEqual(len(snap_files), 2)
            self.assertFalse((tmp_dir / "remote_cache" / "snapshots.json").exists())

            # Unchanged put() skips disk rewrite
            key_path = c1._snapshot_key_path("scene:sc_1")
            mtime_before = key_path.stat().st_mtime_ns
            self.assertTrue(c1.put("snapshots", "scene:sc_1", {"key": "scene:sc_1", "value": {"rev": 1}}))
            self.assertEqual(key_path.stat().st_mtime_ns, mtime_before)

            # New instance reads persisted outbox and per-key snapshots
            c2 = RemoteCacheStore(tmp_dir)
            self.assertEqual(c2.get("outbox", "sc_1")["localContent"], "저장 테스트")
            self.assertEqual(c2.get("snapshots", "scene:sc_1")["value"]["rev"], 1)
            self.assertEqual(len(c2.list_all("outbox")), 1)
            self.assertTrue(c2.delete("outbox", "sc_1"))
            self.assertIsNone(c2.get("outbox", "sc_1"))
            self.assertTrue(c2.delete("snapshots", "scene:sc_1"))
            self.assertIsNone(c2.get("snapshots", "scene:sc_1"))
            self.assertEqual(len(list(snap_dir.glob("*.json"))), 1)
            self.assertTrue(c2.clear_store("snapshots"))
            self.assertEqual(len(list(snap_dir.glob("*.json"))), 0)
            with self.assertRaises(ValueError):
                c2.put("invalid_store", "k", "v")

            # Legacy snapshots.json backward-compatibility & migration on delete
            legacy_dir = tmp_dir / "legacy_cache"
            legacy_rc = legacy_dir / "remote_cache"
            legacy_rc.mkdir(parents=True, exist_ok=True)
            legacy_file = legacy_rc / "snapshots.json"
            legacy_file.write_text(
                json.dumps({"scene:old1": {"v": 1}, "scene:old2": {"v": 2}}, ensure_ascii=False),
                encoding="utf-8",
            )
            c3 = RemoteCacheStore(legacy_dir)
            self.assertEqual(c3.get("snapshots", "scene:old1"), {"v": 1})
            self.assertEqual(c3.get("snapshots", "scene:old2"), {"v": 2})
            self.assertTrue(c3.delete("snapshots", "scene:old1"))
            self.assertFalse(legacy_file.exists())
            c4 = RemoteCacheStore(legacy_dir)
            self.assertIsNone(c4.get("snapshots", "scene:old1"))
            self.assertEqual(c4.get("snapshots", "scene:old2"), {"v": 2})

    def test_js_local_ui_remote_mode_disk_outbox_reconnect_and_conflict(self) -> None:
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

const bodyNode = new MockNode("body");
const documentElement = new MockNode("html");
documentElement.setAttribute = () => {};
documentElement.getAttribute = () => "light";
const docListeners = {};
const winListeners = {};
const mockDocument = {
  readyState: "loading",
  visibilityState: "visible",
  hidden: false,
  documentElement,
  body: bodyNode,
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => new MockNode(tag),
  createTextNode: (t) => { const n = new MockNode("#text"); n.nodeValue = String(t ?? ""); return n; },
  createDocumentFragment: () => new MockNode("#frag"),
  createTreeWalker: () => ({ nextNode: () => null }),
  createRange: () => ({ setStart() {}, setEnd() {}, cloneRange() { return this; }, getBoundingClientRect() { return { top: 0, bottom: 20, height: 20, width: 1 }; } }),
  addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
  querySelector: () => null,
  querySelectorAll: () => [],
};

let online = true;
let forceConflict = false;
let serverContent = "초기 문장";
let serverRevision = 1;
let lockHolder = "";
let lockEpoch = 0;
const diskCache = { outbox: {}, snapshots: {} };
const rpcLog = [];

const mockBoot = {
  ok: true,
  app_version: "1.0.14",
  app_mode: "normal",
  remote_mode: true,
  server_url: "http://192.168.45.130:8090",
  server_version: "1.0.14",
  has_book: true,
  book_dir: "/srv/books/demo",
  last_scene_id: "sc_1",
  gdrive_status: { oauth_configured: false, signed_in: false, available: false },
  edit_lock: { enabled: true, has_holder: false, holder_id: "", holder_label: "", epoch: 0 },
  book: {
    title: "로컬 UI 테스트",
    author: "작가",
    subtitle: "",
    front_matter: {},
    back_matter: {},
    parts: [{
      id: "pt_1", title: "1부", collapsed: false, with_spaces: 5,
      chapters: [{
        id: "ch_1", title: "1장", collapsed: false, with_spaces: 5,
        scenes: [{ id: "sc_1", title: "씬 1", metrics: { with_spaces: 5, without_spaces: 4, lines: 1, paragraphs: 1 } }],
      }],
    }],
    hold_scenes: [],
    totals: { with_spaces: 5, without_spaces: 4 },
  },
  app_state: { theme: "light", palette: "pink", recent_books: [], tsa_enabled: true, github_repo: "", auto_check_updates: false, client_mode: "server", server_url: "http://192.168.45.130:8090" },
  editor_prefs: { source: "global", global: {}, book_override: {}, effective: { font_family: "serif", font_size: 18, line_height: 1.9, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true } },
  text_transforms: { source: "global", global: [], book_override: [], effective: [] },
  notes_cuts: { free_memos: [], drawer: [] },
};

const api = {};
function define(name, fn) { api[name] = async (...args) => { rpcLog.push(name); return fn(...args); }; }
define("remote_cache_put", (store, k, v) => { diskCache[store][k] = v; return { ok: true, saved: true }; });
define("remote_cache_get", (store, k) => ({ ok: true, value: diskCache[store][k] || null }));
define("remote_cache_delete", (store, k) => { delete diskCache[store][k]; return { ok: true, deleted: true }; });
define("remote_cache_list", (store) => ({ ok: true, items: Object.values(diskCache[store]) }));
define("get_bootstrap", () => ({ ...mockBoot, edit_lock: { enabled: true, has_holder: Boolean(lockHolder), holder_id: lockHolder, epoch: lockEpoch } }));
define("get_edit_lock_status", (cid) => {
  if (!online) return { ok: false, network_error: true, error: "오프라인" };
  return { ok: true, enabled: true, has_holder: Boolean(lockHolder), held_by_me: lockHolder === cid, locked_by_other: Boolean(lockHolder && lockHolder !== cid), holder_id: lockHolder, holder_label: "PC 앱 (Windows)", epoch: lockEpoch, holder_last_seen_sec: 0, holder_stale: false };
});
define("request_edit_lock", (cid, label) => {
  lockHolder = cid; lockEpoch += 1;
  return { ok: true, status: "granted", enabled: true, has_holder: true, held_by_me: true, locked_by_other: false, holder_id: cid, holder_label: label, epoch: lockEpoch, holder_last_seen_sec: 0, holder_stale: false };
});
define("heartbeat_edit_lock", () => ({ ok: true, enabled: true, still_holder: true, revoked: false, handover_requested: false, epoch: lockEpoch }));
define("release_edit_lock", () => { lockHolder = ""; return { ok: true, released: true, enabled: true, has_holder: false, held_by_me: false, locked_by_other: false, epoch: lockEpoch }; });
define("export_offline_cache_bundle", () => ({ ok: true, total_scenes: 1, updated_count: 0, all_scene_ids: ["sc_1"], scenes: [] }));
define("open_scene", () => ({
  ok: true,
  document: { scene_id: "sc_1", content: serverContent, revision: serverRevision, disk_revision: serverRevision, dirty: false },
  meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: "sc_1", title: "씬 1" } },
  indents: [0],
}));
define("get_scene_revision", () => ({ ok: true, scene_id: "sc_1", revision: serverRevision, disk_revision: serverRevision, dirty: false }));
define("apply_operation", (_sid, baseRev, start, del, ins) => {
  if (!online) return { ok: false, network_error: true, error: "오프라인" };
  if (forceConflict || baseRev !== serverRevision) return { ok: true, conflict: true };
  const arr = Array.from(serverContent);
  arr.splice(start, del, ...Array.from(ins));
  serverContent = arr.join("");
  serverRevision += 1;
  return { ok: true, conflict: false, state: { revision: serverRevision, disk_revision: serverRevision, dirty: false, metrics: { with_spaces: Array.from(serverContent).length, without_spaces: Array.from(serverContent).length, lines: 1, paragraphs: 1 } } };
});
define("force_overwrite_scene", (_sid, text) => {
  serverContent = String(text || "");
  serverRevision += 1;
  return { ok: true, document: { scene_id: "sc_1", content: serverContent, revision: serverRevision, disk_revision: serverRevision, dirty: false }, state: { revision: serverRevision, disk_revision: serverRevision, dirty: false, metrics: { with_spaces: Array.from(serverContent).length, without_spaces: Array.from(serverContent).length, lines: 1, paragraphs: 1 } } };
});

const errors = [];
const sandbox = {
  console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(" ")) },
  document: mockDocument,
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
sandbox.window.addEventListener = (t, fn) => { (winListeners[t] = winListeners[t] || []).push(fn); };
sandbox.window.removeEventListener = () => {};

const ctx = vm.createContext(sandbox);
for (const rel of config.scripts) {
  vm.runInContext(fs.readFileSync(path.join(config.webDir, rel), "utf8"), ctx, { filename: rel });
}

function setEditorText(txt) {
  const ed = byId.manuscriptEditor;
  const line = new MockNode("div");
  line.dataset.indentLevel = "0";
  const tn = new MockNode("#text");
  tn.nodeValue = txt;
  line.appendChild(tn);
  ed.replaceChildren(line);
}

(async () => {
  for (const fn of docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 100));

  const platformDesktop = sandbox.BW.platform === "desktop" && sandbox.BW.state.remoteMode === true;
  const startsLocked = byId.manuscriptEditor.contentEditable === "false" && byId.editLockBanner.classList.contains("hidden");

  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 80));
  const unlockedAfterClick = byId.manuscriptEditor.contentEditable === "true";

  // 1. Online edit -> syncs to server & clears disk outbox
  setEditorText("초기 문장 추가");
  await byId.manuscriptEditor.dispatchEvent({ type: "input" });
  await new Promise((r) => setTimeout(r, 80));
  const onlineOutboxCount = Object.keys(diskCache.outbox).length;
  const onlineServerSynced = serverContent === "초기 문장 추가";

  // 2. Offline edit -> persisted in local Python disk cache
  online = false;
  sandbox.navigator.onLine = false;
  setEditorText("초기 문장 추가 오프라인");
  await byId.manuscriptEditor.dispatchEvent({ type: "input" });
  await new Promise((r) => setTimeout(r, 80));
  const offlineDiskCount = Object.keys(diskCache.outbox).length;
  const emergencyBtnShown = !byId.offlineEmergencyExportBtn.classList.contains("hidden");

  // 3. Reconnect -> auto-flushes disk outbox
  online = true;
  sandbox.navigator.onLine = true;
  for (const fn of winListeners["online"] || []) await fn();
  await new Promise((r) => setTimeout(r, 120));
  const afterReconnectOutbox = Object.keys(diskCache.outbox).length;
  const afterReconnectContent = serverContent;
  const emergencyBtnHidden = byId.offlineEmergencyExportBtn.classList.contains("hidden");

  // 4. Conflict modal -> preserves draft & resolves via force_overwrite_scene
  forceConflict = true;
  setEditorText("충돌 테스트 문장");
  await byId.manuscriptEditor.dispatchEvent({ type: "input" });
  await new Promise((r) => setTimeout(r, 100));
  const conflictModalOpened = !byId.conflictResolveModal.classList.contains("hidden");
  const conflictLocalPreserved = byId.conflictLocalPreview.textContent === "충돌 테스트 문장";
  forceConflict = false;
  await byId.conflictUseLocalBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 80));
  const conflictClosed = byId.conflictResolveModal.classList.contains("hidden");

  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 40));

  process.stdout.write(JSON.stringify({
    errors,
    platformDesktop,
    startsLocked,
    unlockedAfterClick,
    onlineOutboxCount,
    onlineServerSynced,
    offlineDiskCount,
    emergencyBtnShown,
    afterReconnectOutbox,
    afterReconnectContent,
    emergencyBtnHidden,
    conflictModalOpened,
    conflictLocalPreserved,
    conflictClosed,
    conflictResolvedContent: serverContent,
    hasOverwriteRpc: rpcLog.includes("force_overwrite_scene"),
    hasBootstrapSnapshot: Boolean(diskCache.snapshots.bootstrap),
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "disk_outbox_smoke.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Disk outbox smoke failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["errors"], [], f"Console errors: {data['errors']}")
            self.assertTrue(data["platformDesktop"])
            self.assertTrue(data["startsLocked"])
            self.assertTrue(data["unlockedAfterClick"])
            self.assertEqual(data["onlineOutboxCount"], 0)
            self.assertTrue(data["onlineServerSynced"])
            self.assertGreaterEqual(data["offlineDiskCount"], 1)
            self.assertTrue(data["emergencyBtnShown"])
            self.assertEqual(data["afterReconnectOutbox"], 0)
            self.assertEqual(data["afterReconnectContent"], "초기 문장 추가 오프라인")
            self.assertTrue(data["emergencyBtnHidden"])
            self.assertTrue(data["conflictModalOpened"])
            self.assertTrue(data["conflictLocalPreserved"])
            self.assertTrue(data["conflictClosed"])
            self.assertEqual(data["conflictResolvedContent"], "충돌 테스트 문장")
            self.assertTrue(data["hasOverwriteRpc"])
            self.assertTrue(data["hasBootstrapSnapshot"])


if __name__ == "__main__":
    unittest.main()
