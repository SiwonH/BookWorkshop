"""Phase 7 tests: HTTP/PWA web server mode, gzip/caching, optional auth, downloads, and offline outbox."""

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

from app.web_server import BookWorkshopWebServer


class _HttpClient:
    """Reusable HTTP/1.1 keep-alive test client matching browsers and cloudflared."""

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


class TestPhase7WebServerAndPWA(unittest.TestCase):
    def test_web_server_static_gzip_nocache_rpc_and_download(self) -> None:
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
                # 1. Health check (no-store, keep-alive)
                st, hdrs, raw = client.request("/api/health")
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("connection", "").lower(), "keep-alive")
                self.assertIn("no-store", hdrs.get("cache-control", ""))
                health = json.loads(raw.decode("utf-8"))
                self.assertTrue(health["ok"])
                self.assertEqual(health["mode"], "server")
                self.assertFalse(health["auth_required"])
                asset_ver = health["asset_version"]
                self.assertEqual(len(asset_ver), 10)

                # 2. Index HTML (gzipped, keep-alive, bundled CSS/JS with asset version, manifest linked)
                st, hdrs, raw = client.request("/", headers={"Accept-Encoding": "gzip"})
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("connection", "").lower(), "keep-alive")
                self.assertEqual(hdrs.get("content-encoding"), "gzip")
                self.assertIn("no-cache", hdrs.get("cache-control", ""))
                index_html = gzip.decompress(raw).decode("utf-8")
                self.assertIn(f"styles/app.bundle.css?v={asset_ver}", index_html)
                self.assertIn(f"js/app.bundle.js?v={asset_ver}", index_html)
                self.assertEqual(len(re.findall(r'<link[^>]+href="styles/[^"]+"', index_html)), 1)
                self.assertEqual(len(re.findall(r'<script[^>]+src="js/[^"]+"', index_html)), 1)
                self.assertIn("manifest.webmanifest", index_html)

                # 2a. Bundled CSS & JS routes (gzipped, immutable, valid JS syntax)
                st, hdrs, gz_bundle_css = client.request(
                    f"/styles/app.bundle.css?v={asset_ver}",
                    headers={"Accept-Encoding": "gzip"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("content-encoding"), "gzip")
                self.assertIn("immutable", hdrs.get("cache-control", ""))
                self.assertIn("status-pill.offline", gzip.decompress(gz_bundle_css).decode("utf-8"))

                st, hdrs, gz_bundle_js = client.request(
                    f"/js/app.bundle.js?v={asset_ver}",
                    headers={"Accept-Encoding": "gzip"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("content-encoding"), "gzip")
                self.assertIn("immutable", hdrs.get("cache-control", ""))
                bundle_js_text = gzip.decompress(gz_bundle_js).decode("utf-8")
                self.assertIn("bookworkshop_outbox_v1", bundle_js_text)
                self.assertIn("initMacrosModal", bundle_js_text)
                node_bin = shutil.which("node")
                if node_bin:
                    bundle_js_file = tmp_dir / "app.bundle.js"
                    bundle_js_file.write_text(bundle_js_text, encoding="utf-8")
                    chk = subprocess.run([node_bin, "--check", str(bundle_js_file)], capture_output=True, text=True)
                    self.assertEqual(chk.returncode, 0, f"Bundled JS syntax error: {chk.stderr}")

                # 2b. Uncompressed Index HTML omits Content-Length and uses chunked Transfer-Encoding
                st, hdrs, raw_html = client.request("/")
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("transfer-encoding", "").lower(), "chunked")
                self.assertEqual(hdrs.get("connection", "").lower(), "keep-alive")
                self.assertNotIn("content-length", hdrs)
                html_text = raw_html.decode("utf-8")
                self.assertIn("manifest.webmanifest", html_text)
                self.assertIn("</html>", html_text)

                # 3. Service worker stamped with asset_version (never cached immutably)
                st, hdrs, raw = client.request("/sw.js")
                self.assertEqual(st, 200)
                self.assertIn("no-cache", hdrs.get("cache-control", ""))
                self.assertIn(f"bw-shell-{asset_ver}", raw.decode("utf-8"))

                # 4. Versioned static CSS compressed sharply (< 35% of raw) & immutable
                raw_css_size = (WEB_DIR / "styles" / "layout.css").stat().st_size
                st, hdrs, gz_css = client.request(
                    f"/styles/layout.css?v={asset_ver}",
                    headers={"Accept-Encoding": "gzip"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("content-encoding"), "gzip")
                self.assertIn("immutable", hdrs.get("cache-control", ""))
                self.assertLess(len(gz_css), raw_css_size * 0.35)
                self.assertIn("status-pill.offline", gzip.decompress(gz_css).decode("utf-8"))

                # 5. RPC calls via POST /api/call (keep-alive)
                def rpc(method: str, *args):
                    code, rh, rb = client.request(
                        "/api/call",
                        method="POST",
                        body={"method": method, "args": list(args)},
                    )
                    self.assertEqual(rh.get("connection", "").lower(), "keep-alive")
                    self.assertIn("no-store", rh.get("cache-control", ""))
                    return code, json.loads(rb.decode("utf-8"))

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

                code, rev_info = rpc("get_scene_revision", sid)
                self.assertEqual(code, 200)
                self.assertTrue(rev_info["ok"])
                self.assertEqual(rev_info["revision"], rev1)

                # Conflict overwrite preserves milestone backup before replacing
                code, ow = rpc("force_overwrite_scene", sid, "오프라인에서 고친 문장입니다.", "충돌 전 자동 백업")
                self.assertEqual(code, 200)
                self.assertTrue(ow["ok"], ow)
                self.assertEqual(ow["document"]["content"], "오프라인에서 고친 문장입니다.")
                self.assertGreater(ow["state"]["revision"], rev1)

                code, snaps = rpc("list_snapshots", sid)
                self.assertTrue(snaps["ok"])
                self.assertTrue(any(s.get("label") == "충돌 전 자동 백업" for s in snaps["snapshots"]))

                # Export & secure download URL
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

                # Stop must complete quickly even while an idle keep-alive socket is still open
                t0 = time.monotonic()
                srv.stop()
                stopped = True
                self.assertLess(time.monotonic() - t0, 1.5)
            finally:
                client.close()
                if not stopped:
                    srv.stop()

    def test_web_server_password_auth_and_session_cookie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            srv = BookWorkshopWebServer(
                host="127.0.0.1",
                port=0,
                global_dir=tmp_dir / "global",
                books_dir=tmp_dir / "books",
                password="test-secret-pw",
            )
            host, port = srv.start(background=True)
            try:
                with _HttpClient(host, port) as client:
                    # Unauthenticated HTML redirects to /login
                    st, hdrs, _ = client.request("/")
                    self.assertEqual(st, 302)
                    self.assertEqual(hdrs.get("location"), "/login")

                    # Unauthenticated API call returns 401
                    st, _, raw = client.request("/api/call", method="POST", body={"method": "get_bootstrap", "args": []})
                    self.assertEqual(st, 401)
                    self.assertTrue(json.loads(raw.decode("utf-8"))["auth_required"])

                    # Wrong password fails with 401
                    st, _, _ = client.request("/api/auth/login", method="POST", body={"password": "wrong"})
                    self.assertEqual(st, 401)

                    # Correct password sets HttpOnly session cookie
                    st, hdrs, raw = client.request("/api/auth/login", method="POST", body={"password": "test-secret-pw"})
                    self.assertEqual(st, 200)
                    set_cookie = hdrs.get("set-cookie", "")
                    self.assertIn("bw_session=", set_cookie)
                    self.assertIn("HttpOnly", set_cookie)
                    cookie_pair = set_cookie.split(";", 1)[0]

                    # Authenticated RPC succeeds
                    st, _, raw = client.request(
                        "/api/call",
                        method="POST",
                        body={"method": "get_bootstrap", "args": []},
                        headers={"Cookie": cookie_pair},
                    )
                    self.assertEqual(st, 200)
                    self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])

                    # Tampered cookie fails with 401
                    st, _, _ = client.request(
                        "/api/call",
                        method="POST",
                        body={"method": "get_bootstrap", "args": []},
                        headers={"Cookie": cookie_pair + "x"},
                    )
                    self.assertEqual(st, 401)

                    # Logout clears cookie
                    st, hdrs, _ = client.request("/api/auth/logout", method="POST", headers={"Cookie": cookie_pair})
                    self.assertEqual(st, 200)
                    self.assertIn("Max-Age=0", hdrs.get("set-cookie", ""))
            finally:
                srv.stop()

    def test_js_web_server_offline_outbox_reconnect_and_conflict_modal(self) -> None:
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
    this.parentNode = null;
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
    n.parentNode = this;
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
const rpcLog = [];
let swRegistered = "";

function jsonResp(obj, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => obj };
}

const mockBoot = {
  ok: true,
  app_version: "1.0.7",
  app_mode: "server",
  has_book: true,
  book_dir: "/home/userland/bookworkshop/books/demo",
  last_scene_id: "sc_1",
  gdrive_status: { oauth_configured: false, signed_in: false, available: false },
  book: {
    title: "웹 서버 테스트",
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
  app_state: { theme: "light", palette: "pink", recent_books: [], tsa_enabled: true, github_repo: "", auto_check_updates: false },
  editor_prefs: { source: "global", global: {}, book_override: {}, effective: { font_family: "serif", font_size: 18, line_height: 1.9, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true } },
  text_transforms: { source: "global", global: [], book_override: [], effective: [] },
  notes_cuts: { free_memos: [], drawer: [] },
};

const errors = [];
const sandbox = {
  console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(" ")) },
  document: mockDocument,
  location: { protocol: "https:", hostname: "book.example.com", replace() {} },
  navigator: {
    onLine: true,
    serviceWorker: { register: async (p) => { swRegistered = p; } },
  },
  fetch: async (_url, opts) => {
    const req = JSON.parse(opts.body || "{}");
    const method = req.method;
    const args = req.args || [];
    rpcLog.push(method);
    if (!online && method !== "get_bootstrap") {
      throw new TypeError("Failed to fetch");
    }
    if (method === "get_bootstrap") return jsonResp({ ...mockBoot, edit_lock: { enabled: true, has_holder: false, holder_id: "", holder_label: "", epoch: 0 } });
    if (method === "get_edit_lock_status") {
      return jsonResp({ ok: true, enabled: true, has_holder: Boolean(globalThis._p7Holder), held_by_me: globalThis._p7Holder === args[0], locked_by_other: Boolean(globalThis._p7Holder && globalThis._p7Holder !== args[0]), holder_id: globalThis._p7Holder || "", holder_label: globalThis._p7Holder ? "테스트 기기" : "", epoch: globalThis._p7Epoch || 0, holder_last_seen_sec: 0, holder_stale: false });
    }
    if (method === "request_edit_lock") {
      globalThis._p7Holder = args[0];
      globalThis._p7Epoch = (globalThis._p7Epoch || 0) + 1;
      return jsonResp({ ok: true, status: "granted", enabled: true, has_holder: true, held_by_me: true, locked_by_other: false, holder_id: args[0], holder_label: args[1] || "테스트 기기", epoch: globalThis._p7Epoch, holder_last_seen_sec: 0, holder_stale: false });
    }
    if (method === "heartbeat_edit_lock") {
      return jsonResp({ ok: true, enabled: true, still_holder: true, revoked: false, handover_requested: false, epoch: globalThis._p7Epoch || 1 });
    }
    if (method === "release_edit_lock") {
      globalThis._p7Holder = "";
      return jsonResp({ ok: true, released: true, enabled: true, has_holder: false, held_by_me: false, locked_by_other: false, epoch: globalThis._p7Epoch || 0 });
    }
    if (method === "export_offline_cache_bundle") {
      return jsonResp({ ok: true, total_scenes: 1, updated_count: 0, all_scene_ids: ["sc_1"], scenes: [] });
    }
    if (method === "open_scene") {
      return jsonResp({
        ok: true,
        document: { scene_id: "sc_1", content: serverContent, revision: serverRevision, disk_revision: serverRevision, dirty: false },
        meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: "sc_1", title: "씬 1" } },
        indents: [0],
      });
    }
    if (method === "get_scene_revision") {
      return jsonResp({ ok: true, scene_id: "sc_1", revision: serverRevision, disk_revision: serverRevision, dirty: false });
    }
    if (method === "apply_operation") {
      if (forceConflict) {
        return jsonResp({ ok: true, conflict: true });
      }
      const [, baseRev, start, del, ins] = args;
      if (baseRev !== serverRevision) {
        return jsonResp({ ok: true, conflict: true });
      }
      const arr = Array.from(serverContent);
      arr.splice(start, del, ...Array.from(ins));
      serverContent = arr.join("");
      serverRevision += 1;
      return jsonResp({
        ok: true,
        conflict: false,
        state: { revision: serverRevision, disk_revision: serverRevision, dirty: false, metrics: { with_spaces: Array.from(serverContent).length, without_spaces: Array.from(serverContent).length, lines: 1, paragraphs: 1 } },
      });
    }
    if (method === "force_overwrite_scene") {
      serverContent = String(args[1] || "");
      serverRevision += 1;
      return jsonResp({
        ok: true,
        document: { scene_id: "sc_1", content: serverContent, revision: serverRevision, disk_revision: serverRevision, dirty: false },
        state: { revision: serverRevision, disk_revision: serverRevision, dirty: false, metrics: { with_spaces: Array.from(serverContent).length, without_spaces: Array.from(serverContent).length, lines: 1, paragraphs: 1 } },
      });
    }
    return jsonResp({ ok: true });
  },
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
  for (const fn of winListeners["load"] || []) await fn();
  await new Promise((r) => setTimeout(r, 80));

  const platformWeb = sandbox.BW.platform === "web" && bodyNode.classList.contains("platform-web");
  const startsLocked = byId.manuscriptEditor.contentEditable === "false" && !byId.editLockBanner.classList.contains("hidden");

  // Unlock via accessible lock banner before writing
  await byId.editLockActionBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 80));
  const unlockedAfterClick = byId.manuscriptEditor.contentEditable === "true" && byId.editLockBanner.classList.contains("hidden");

  // 1. Online edit -> saved straight to server, outbox empty
  setEditorText("초기 문장 추가");
  await byId.manuscriptEditor.dispatchEvent({ type: "input" });
  await new Promise((r) => setTimeout(r, 60));
  const onlineOutboxCount = (await sandbox.BW.offline.listOutbox()).length;
  const onlineServerSynced = serverContent === "초기 문장 추가";

  // 2. Offline edit -> buffered in outbox, offline status & emergency .md button visible
  online = false;
  sandbox.navigator.onLine = false;
  setEditorText("초기 문장 추가 오프라인");
  await byId.manuscriptEditor.dispatchEvent({ type: "input" });
  await new Promise((r) => setTimeout(r, 60));
  const offlineOutboxCount = (await sandbox.BW.offline.listOutbox()).length;
  const offlinePillSet = byId.saveStatusPill.className.includes("offline");
  const emergencyBtnShown = !byId.offlineEmergencyExportBtn.classList.contains("hidden");

  // 3. Reconnect -> outbox drains cleanly and clears
  online = true;
  sandbox.navigator.onLine = true;
  for (const fn of winListeners["online"] || []) await fn();
  await new Promise((r) => setTimeout(r, 120));
  const afterReconnectOutbox = (await sandbox.BW.offline.listOutbox()).length;
  const afterReconnectContent = serverContent;
  const emergencyBtnHidden = byId.offlineEmergencyExportBtn.classList.contains("hidden");

  // 4. Conflict -> opens modal without losing local draft, user chooses local overwrite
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
  const conflictResolvedContent = serverContent;

  // Release lock cleanly so heartbeat interval stops and Node exits immediately
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 40));

  process.stdout.write(JSON.stringify({
    errors,
    platformWeb,
    startsLocked,
    unlockedAfterClick,
    swRegistered,
    onlineOutboxCount,
    onlineServerSynced,
    offlineOutboxCount,
    offlinePillSet,
    emergencyBtnShown,
    afterReconnectOutbox,
    afterReconnectContent,
    emergencyBtnHidden,
    conflictModalOpened,
    conflictLocalPreserved,
    conflictClosed,
    conflictResolvedContent,
    hasOverwriteRpc: rpcLog.includes("force_overwrite_scene"),
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "web_pwa_smoke.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Web PWA smoke runner failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["errors"], [], f"Console errors: {data['errors']}")
            self.assertTrue(data["platformWeb"])
            self.assertTrue(data["startsLocked"])
            self.assertTrue(data["unlockedAfterClick"])
            self.assertEqual(data["swRegistered"], "sw.js")
            self.assertEqual(data["onlineOutboxCount"], 0)
            self.assertTrue(data["onlineServerSynced"])
            self.assertGreaterEqual(data["offlineOutboxCount"], 1)
            self.assertTrue(data["offlinePillSet"])
            self.assertTrue(data["emergencyBtnShown"])
            self.assertEqual(data["afterReconnectOutbox"], 0)
            self.assertEqual(data["afterReconnectContent"], "초기 문장 추가 오프라인")
            self.assertTrue(data["emergencyBtnHidden"])
            self.assertTrue(data["conflictModalOpened"])
            self.assertTrue(data["conflictLocalPreserved"])
            self.assertTrue(data["conflictClosed"])
            self.assertEqual(data["conflictResolvedContent"], "충돌 테스트 문장")
            self.assertTrue(data["hasOverwriteRpc"])


if __name__ == "__main__":
    unittest.main()
