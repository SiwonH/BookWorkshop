"""Phase 8 tests: single-writer edit lock, handover, all-scene offline prefetch, and native server mode."""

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

ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "app" / "web"
ANDROID_MAIN_KT = ROOT_DIR / "android" / "app" / "src" / "main" / "java" / "com" / "bookworkshop" / "android" / "MainActivity.kt"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.book_manager import AppStateStore
from app.main import DesktopShellBridge, WorkshopAPI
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


class TestPhase8EditLockAndClientMode(unittest.TestCase):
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

                # Initially no holder
                st0 = api.get_edit_lock_status("dev_a")
                self.assertTrue(st0["ok"])
                self.assertTrue(st0["enabled"])
                self.assertFalse(st0["has_holder"])

                # Device A acquires lock
                acq_a = api.request_edit_lock("dev_a", "PC 앱 (Windows)", False)
                self.assertEqual(acq_a["status"], "granted")
                self.assertTrue(acq_a["held_by_me"])
                epoch1 = acq_a["epoch"]
                self.assertEqual(epoch1, 1)

                # Device B sees locked_by_other and requests handover -> waiting
                st_b = api.get_edit_lock_status("dev_b")
                self.assertTrue(st_b["locked_by_other"])
                self.assertEqual(st_b["holder_label"], "PC 앱 (Windows)")

                wait_b = api.request_edit_lock("dev_b", "Android 앱", False)
                self.assertEqual(wait_b["status"], "waiting")
                self.assertTrue(wait_b["locked_by_other"])

                # Device A heartbeat sees handover request and flushes/releases
                hb_a = api.heartbeat_edit_lock("dev_a", epoch1)
                self.assertTrue(hb_a["still_holder"])
                self.assertTrue(hb_a["handover_requested"])
                self.assertEqual(hb_a["handover_requester_label"], "Android 앱")

                # Device A writes final sentence before handover
                op_a = api.apply_operation(sid, 0, 0, 0, "PC 마지막 문장", "dev_a", epoch1)
                self.assertTrue(op_a["ok"])
                rev1 = op_a["state"]["revision"]

                # Atomic handoff on release -> Device B immediately owns epoch 2
                rel_a = api.release_edit_lock("dev_a")
                self.assertTrue(rel_a["ok"])
                self.assertEqual(rel_a["holder_id"], "dev_b")
                self.assertEqual(rel_a["epoch"], 2)

                st_b2 = api.get_edit_lock_status("dev_b")
                self.assertTrue(st_b2["held_by_me"])
                self.assertEqual(st_b2["epoch"], 2)

                # Stale Device A write at matching revision is blocked with lock_lost
                lost_a = api.apply_operation(sid, rev1, 0, 0, "X", "dev_a", epoch1)
                self.assertFalse(lost_a["ok"])
                self.assertTrue(lost_a["lock_lost"])

                # Device B writes new text, then stale Device A write at old revision triggers conflict
                op_b = api.apply_operation(sid, rev1, len("PC 마지막 문장"), 0, " + 폰 이어쓰기", "dev_b", 2)
                self.assertTrue(op_b["ok"])
                conflict_a = api.apply_operation(sid, rev1, 0, 0, "충돌", "dev_a", epoch1)
                self.assertTrue(conflict_a["ok"])
                self.assertTrue(conflict_a["conflict"])

                # Force takeover by Device C revokes Device B
                force_c = api.request_edit_lock("dev_c", "웹 브라우저", True)
                self.assertEqual(force_c["status"], "granted")
                self.assertTrue(force_c["forced"])
                self.assertEqual(force_c["epoch"], 3)

                hb_b = api.heartbeat_edit_lock("dev_b", 2)
                self.assertFalse(hb_b["still_holder"])
                self.assertTrue(hb_b["revoked"])

                # Beacon HTTP endpoint releases lock cleanly
                code, res = _http_post(host, port, "/api/lock/release", {"client_id": "dev_c"})
                self.assertEqual(code, 200)
                self.assertTrue(res["ok"])
                self.assertFalse(api.get_edit_lock_status("dev_c")["has_holder"])
            finally:
                srv.stop()

    def test_all_scene_offline_prefetch_delta_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api = WorkshopAPI(global_dir=tmp_dir / "global", books_dir=tmp_dir / "books", app_mode="server")
            try:
                created = api.create_book("", "프리페치 테스트", "작가")
                self.assertTrue(created["ok"])
                ch_id = created["book"]["parts"][0]["chapters"][0]["id"]
                sid1 = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]
                sc2 = api.create_scene(ch_id, "2화")
                sid2 = sc2["scene"]["id"]
                sc3 = api.create_scene(ch_id, "보류 예정")
                sid3 = sc3["scene"]["id"]
                api.move_scene_to_hold(sid3)

                api.apply_operation(sid1, 0, 0, 0, "첫 화 내용")
                api.apply_operation(sid2, 0, 0, 0, "두 번째 화 내용")

                # Full initial fetch includes active + hold scenes
                full = api.export_offline_cache_bundle({})
                self.assertTrue(full["ok"])
                self.assertEqual(full["total_scenes"], 3)
                self.assertEqual(full["updated_count"], 3)
                self.assertEqual(set(full["all_scene_ids"]), {sid1, sid2, sid3})

                known = {item["scene_id"]: item["document"]["revision"] for item in full["scenes"]}
                unchanged = api.export_offline_cache_bundle(known)
                self.assertTrue(unchanged["ok"])
                self.assertEqual(unchanged["total_scenes"], 3)
                self.assertEqual(unchanged["updated_count"], 0)

                # Edit only scene 2 -> delta returns only scene 2
                api.apply_operation(sid2, known[sid2], 0, 0, "수정됨: ")
                delta = api.export_offline_cache_bundle(known)
                self.assertTrue(delta["ok"])
                self.assertEqual(delta["updated_count"], 1)
                self.assertEqual(delta["scenes"][0]["scene_id"], sid2)
                self.assertTrue(delta["scenes"][0]["document"]["content"].startswith("수정됨: "))
            finally:
                api.shutdown(run_close_backup=False)

    def test_server_connection_settings_validation_and_health_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            srv = BookWorkshopWebServer(
                host="127.0.0.1",
                port=0,
                global_dir=tmp_dir / "srv_global",
                books_dir=tmp_dir / "srv_books",
            )
            host, port = srv.start(background=True)
            api = WorkshopAPI(global_dir=tmp_dir / "cli_global", books_dir=tmp_dir / "cli_books", app_mode="normal")
            try:
                url = f"http://{host}:{port}/"
                probe = api.test_server_connection(url)
                self.assertTrue(probe["ok"], probe)
                self.assertEqual(probe["normalized_url"], f"http://{host}:{port}")
                self.assertFalse(probe["auth_required"])

                bad_probe = api.test_server_connection("ftp://invalid.example.com")
                self.assertFalse(bad_probe["ok"])

                saved = api.set_server_connection("server", url)
                self.assertTrue(saved["ok"])
                self.assertEqual(saved["client_mode"], "server")
                self.assertEqual(saved["server_url"], f"http://{host}:{port}")

                store = AppStateStore(tmp_dir / "cli_global")
                self.assertEqual(store.load()["client_mode"], "server")
                self.assertEqual(store.load()["server_url"], f"http://{host}:{port}")

                # DesktopShellBridge exposes no get_bootstrap and switches back to local mode
                shell = DesktopShellBridge(store, f"http://{host}:{port}")
                self.assertFalse(hasattr(shell, "get_bootstrap"))
                self.assertEqual(shell.get_shell_info()["client_mode"], "server")
                sw = shell.switch_to_local_mode()
                self.assertTrue(sw["ok"])
                self.assertEqual(store.load()["client_mode"], "local")
            finally:
                api.shutdown(run_close_backup=False)
                srv.stop()

    def test_js_locked_start_handover_wait_offline_unlock_and_prefetch(self) -> None:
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

// Shared simulated server state
const srv = {
  online: true,
  holderId: "pc_device",
  holderLabel: "PC 앱 (Windows)",
  holderStale: false,
  epoch: 1,
  pollCount: 0,
  autoHandoverAfterPolls: 2,
  scenes: {
    sc_1: { content: "1화 초안", rev: 1, title: "1화" },
    sc_2: { content: "2화 미리캐시 원고", rev: 3, title: "2화" },
  },
};

function jsonResp(obj, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => obj };
}

function lockPayload(cid) {
  return {
    ok: true,
    enabled: true,
    has_holder: Boolean(srv.holderId),
    held_by_me: Boolean(srv.holderId && srv.holderId === cid),
    locked_by_other: Boolean(srv.holderId && srv.holderId !== cid),
    holder_id: srv.holderId,
    holder_label: srv.holderLabel,
    epoch: srv.epoch,
    holder_last_seen_sec: srv.holderStale ? 120 : 1,
    holder_stale: srv.holderStale,
  };
}

const mockBoot = {
  ok: true,
  app_version: "1.0.7",
  app_mode: "server",
  has_book: true,
  book_dir: "/srv/books/demo",
  last_scene_id: "sc_1",
  gdrive_status: { oauth_configured: false, signed_in: false, available: false },
  edit_lock: lockPayload(""),
  book: {
    title: "단일 저널 테스트",
    author: "작가",
    subtitle: "",
    front_matter: {},
    back_matter: {},
    parts: [{
      id: "pt_1", title: "1부", collapsed: false, with_spaces: 10,
      chapters: [{
        id: "ch_1", title: "1장", collapsed: false, with_spaces: 10,
        scenes: [
          { id: "sc_1", title: "1화", metrics: { with_spaces: 5, without_spaces: 4, lines: 1, paragraphs: 1 } },
          { id: "sc_2", title: "2화", metrics: { with_spaces: 9, without_spaces: 7, lines: 1, paragraphs: 1 } },
        ],
      }],
    }],
    hold_scenes: [],
    totals: { with_spaces: 14, without_spaces: 11 },
  },
  app_state: { theme: "light", palette: "pink", recent_books: [], tsa_enabled: true, github_repo: "", auto_check_updates: false, client_mode: "server", server_url: "https://book.example.com" },
  editor_prefs: { source: "global", global: {}, book_override: {}, effective: { font_family: "serif", font_size: 18, line_height: 1.9, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true } },
  text_transforms: { source: "global", global: [], book_override: [], effective: [] },
  notes_cuts: { free_memos: [], drawer: [] },
};

const errors = [];
const sandbox = {
  console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(" ")) },
  document: mockDocument,
  location: { protocol: "https:", hostname: "book.example.com", origin: "https://book.example.com", replace() {} },
  navigator: { onLine: true, userAgent: "Android", serviceWorker: { register: async () => {} } },
  fetch: async (_url, opts) => {
    const req = JSON.parse(opts.body || "{}");
    const method = req.method;
    const args = req.args || [];
    if (!srv.online) throw new TypeError("Failed to fetch");
    if (method === "get_bootstrap") return jsonResp({ ...mockBoot, edit_lock: lockPayload("") });
    if (method === "get_edit_lock_status") {
      const cid = args[0] || "";
      if (srv.holderId === "pc_device" && srv.autoHandoverAfterPolls > 0) {
        srv.pollCount += 1;
        if (srv.pollCount >= srv.autoHandoverAfterPolls) {
          // Simulate PC flushing its final edit & handing lock over
          srv.scenes.sc_1.content = "PC 마지막 저장본!";
          srv.scenes.sc_1.rev = 2;
          srv.holderId = cid;
          srv.holderLabel = "Android 브라우저";
          srv.epoch += 1;
        }
      }
      return jsonResp(lockPayload(cid));
    }
    if (method === "request_edit_lock") {
      const [cid, label, force] = args;
      if (!srv.holderId || srv.holderId === cid || force) {
        srv.holderId = cid;
        srv.holderLabel = label || "Android 브라우저";
        srv.epoch += 1;
        srv.holderStale = false;
        return jsonResp({ ...lockPayload(cid), status: "granted", forced: Boolean(force) });
      }
      srv.pollCount = 0;
      return jsonResp({ ...lockPayload(cid), status: "waiting" });
    }
    if (method === "heartbeat_edit_lock") {
      return jsonResp({ ...lockPayload(args[0] || ""), still_holder: srv.holderId === args[0], revoked: srv.holderId !== args[0], handover_requested: false });
    }
    if (method === "release_edit_lock") {
      if (srv.holderId === args[0]) srv.holderId = "";
      return jsonResp({ ...lockPayload(args[0] || ""), released: true });
    }
    if (method === "export_offline_cache_bundle") {
      return jsonResp({
        ok: true,
        total_scenes: 2,
        updated_count: 2,
        all_scene_ids: ["sc_1", "sc_2"],
        scenes: Object.entries(srv.scenes).map(([sid, sc]) => ({
          scene_id: sid,
          document: { scene_id: sid, content: sc.content, revision: sc.rev, disk_revision: sc.rev, dirty: false },
          indents: [0],
          meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: sid, title: sc.title } },
        })),
      });
    }
    if (method === "open_scene") {
      const sid = args[0];
      const sc = srv.scenes[sid];
      return jsonResp({
        ok: true,
        document: { scene_id: sid, content: sc.content, revision: sc.rev, disk_revision: sc.rev, dirty: false },
        meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: sid, title: sc.title } },
        indents: [0],
      });
    }
    if (method === "apply_operation") {
      const [sid, baseRev, start, del, ins] = args;
      const sc = srv.scenes[sid];
      if (baseRev !== sc.rev) return jsonResp({ ok: true, conflict: true });
      const arr = Array.from(sc.content);
      arr.splice(start, del, ...Array.from(ins));
      sc.content = arr.join("");
      sc.rev += 1;
      return jsonResp({ ok: true, conflict: false, state: { revision: sc.rev, disk_revision: sc.rev, dirty: false, metrics: { with_spaces: Array.from(sc.content).length, without_spaces: Array.from(sc.content).length, lines: 1, paragraphs: 1 } } });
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

(async () => {
  for (const fn of docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 420)); // wait for background prefetch

  // 1. Starts locked with warning banner showing PC holder
  const startsLocked = byId.manuscriptEditor.contentEditable === "false";
  const bannerWarning = byId.editLockBanner.classList.contains("is-warning") && byId.editLockBannerText.textContent.includes("PC 앱 (Windows)");
  const fabShown = !byId.mobileUnlockFab.classList.contains("hidden");

  // 2. Click unlock -> waits -> PC hands over final edit -> reloads updated text & unlocks
  await byId.editLockActionBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 950));
  const unlockedAfterHandover = byId.manuscriptEditor.contentEditable === "true" && byId.editLockBanner.classList.contains("hidden");
  const receivedPcFinalText = byId.manuscriptEditor.textContent === "PC 마지막 저장본!";

  // 3. Lock again and go offline -> open prefetched Scene 2 & unlock offline
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 60));
  srv.online = false;
  sandbox.navigator.onLine = false;
  await sandbox.BW.editor.openScene("sc_2");
  const prefetchedLoadedOffline = byId.manuscriptEditor.textContent === "2화 미리캐시 원고";
  await byId.editLockActionBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 40));
  const offlineUnlockedOk = byId.manuscriptEditor.contentEditable === "true";

  // 4. Online again with stale unresponsive PC holder -> force-unlock confirm dialog opens and succeeds
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 80));
  srv.online = true;
  sandbox.navigator.onLine = true;
  srv.holderId = "dead_pc";
  srv.holderLabel = "꺼진 PC";
  srv.holderStale = true;
  srv.autoHandoverAfterPolls = 0; // never hands over automatically
  sandbox.BW.editor.requestUnlockWithHandover();
  const waitDeadline = Date.now() + 3200;
  while (byId.dialogModal.classList.contains("hidden") && Date.now() < waitDeadline) {
    await new Promise((r) => setTimeout(r, 50));
  }
  const forceDialogShown = !byId.dialogModal.classList.contains("hidden") && byId.dialogTitle.textContent.includes("연락이 닿지 않습니다");
  await byId.dialogConfirmBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 120));
  const forcedUnlocked = byId.manuscriptEditor.contentEditable === "true" && srv.holderId === sandbox.BW.device.getId();

  // Clean up heartbeat timer so Node exits promptly
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 40));

  process.stdout.write(JSON.stringify({
    errors,
    startsLocked,
    bannerWarning,
    fabShown,
    unlockedAfterHandover,
    receivedPcFinalText,
    prefetchedLoadedOffline,
    offlineUnlockedOk,
    forceDialogShown,
    forcedUnlocked,
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "phase8_smoke.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Phase 8 JS smoke failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["errors"], [], f"Console errors: {data['errors']}")
            self.assertTrue(data["startsLocked"])
            self.assertTrue(data["bannerWarning"])
            self.assertTrue(data["fabShown"])
            self.assertTrue(data["unlockedAfterHandover"])
            self.assertTrue(data["receivedPcFinalText"])
            self.assertTrue(data["prefetchedLoadedOffline"])
            self.assertTrue(data["offlineUnlockedOk"])
            self.assertTrue(data["forceDialogShown"])
            self.assertTrue(data["forcedUnlocked"])

    def test_android_main_activity_server_mode_hooks_present(self) -> None:
        src = ANDROID_MAIN_KT.read_text(encoding="utf-8")
        for token in (
            "BookWorkshopAndroidShell",
            "AndroidShellBridge",
            "RemoteUiOnlyBridge",
            "setupAndShowRemoteServerWebView",
            "getSharedPreferences",
            "DownloadManager",
            "CookieManager",
            "switchToLocalMode",
            "switchToLocalModeWithGdrivePull",
            "pending_gdrive_pull.flag",
            "probeServerHealthSync",
            "probeServerAsync",
            "openRemoteUrl",
            "buildRemoteConnectingHtml",
            "setServerConfig",
            "checkShellUpdateAsync",
            "installShellUpdateAsync",
            "_onAndroidShellResultBase64",
            "android_version_code",
        ):
            self.assertIn(token, src, f"Missing Android server-mode hook: {token}")
        remote_bridge_match = re.search(r"inner class RemoteUiOnlyBridge\s*\{([^}]*)\}", src, re.DOTALL)
        self.assertIsNotNone(remote_bridge_match)
        self.assertNotIn("fun invoke(", remote_bridge_match.group(1))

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
            api = WorkshopAPI(global_dir=tmp_dir / "global", books_dir=tmp_dir / "books", app_mode="server")
            try:
                api.gdrive_auth.save_client("demo-id.apps.googleusercontent.com", "demo-secret")
                api.gdrive_client._http_opener = fake_urlopen
                api.gdrive_client._browser_opener = lambda _u: (_ for _ in ()).throw(AssertionError("browser must not open"))

                started = api.start_server_gdrive_login()
                self.assertTrue(started["ok"])
                auth_url = started["auth_url"]
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)
                self.assertEqual(qs["code_challenge_method"], ["S256"])
                self.assertTrue(qs["code_challenge"][0])
                self.assertEqual(qs["redirect_uri"], ["http://127.0.0.1:49152/callback"])
                state_val = qs["state"][0]

                # login_gdrive in server mode must also return manual_flow=True without opening browser
                delegated = api.login_gdrive()
                self.assertTrue(delegated["ok"])
                self.assertTrue(delegated["manual_flow"])
                qs2 = urllib.parse.parse_qs(urllib.parse.urlparse(delegated["auth_url"]).query)
                state_val = qs2["state"][0]

                # Mismatched state is rejected without clearing valid session
                bad_state = api.complete_server_gdrive_login("http://127.0.0.1:49152/callback?state=wrong&code=abc")
                self.assertFalse(bad_state["ok"])
                self.assertIn("state", bad_state["error"])

                # Valid callback URL completes token exchange and persists token
                done = api.complete_server_gdrive_login(
                    f"http://127.0.0.1:49152/callback?state={urllib.parse.quote(state_val)}&code=good_code_789"
                )
                self.assertTrue(done["ok"], done)
                self.assertTrue(done["status"]["signed_in"])
                self.assertEqual(done["status"]["email"], "writer@example.com")
                self.assertTrue((tmp_dir / "global" / "gdrive_token.json").is_file())
                self.assertTrue(any("oauth2.googleapis.com/token" in u for u in seen_urls))

                # access_denied error clears session cleanly
                api.start_server_gdrive_login()
                denied = api.complete_server_gdrive_login("http://127.0.0.1:49152/callback?error=access_denied")
                self.assertFalse(denied["ok"])
                self.assertIn("access_denied", denied["error"])
            finally:
                api.shutdown(run_close_backup=False)

    def test_desktop_startup_probe_connecting_html_and_gdrive_pull_flag(self) -> None:
        from app.main import PENDING_GDRIVE_PULL_FLAG, _build_desktop_connecting_html, _probe_server_health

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
            try:
                ok_probe = _probe_server_health(url, timeout=1.5)
                self.assertTrue(ok_probe["ok"], ok_probe)
                self.assertEqual(ok_probe["version"], srv.api.get_bootstrap()["app_version"])

                conn_html = _build_desktop_connecting_html(url, "timeout")
                self.assertIn("서버에 연결하는 중", conn_html)
                self.assertIn("switch_to_local_mode(Boolean(pullGdrive))", conn_html)
                self.assertIn("open_remote_url()", conn_html)
                self.assertIn("set_server_url(val)", conn_html)
                self.assertIn("Google Drive 최신본 받기", conn_html)

                store = AppStateStore(tmp_dir / "cli_global")
                store.update(client_mode="server", server_url=url)
                shell = DesktopShellBridge(store, url)
                self.assertTrue(shell.probe_server()["ok"])

                sw = shell.switch_to_local_mode(True)
                self.assertTrue(sw["ok"])
                self.assertEqual(store.load()["client_mode"], "local")
                flag_path = (tmp_dir / "cli_global") / PENDING_GDRIVE_PULL_FLAG
                self.assertTrue(flag_path.is_file())

                api = WorkshopAPI(global_dir=tmp_dir / "cli_global", books_dir=tmp_dir / "cli_books", app_mode="normal")
                try:
                    boot1 = api.get_bootstrap()
                    self.assertTrue(boot1["auto_pull_gdrive"])
                    self.assertFalse(flag_path.exists())
                    boot2 = api.get_bootstrap()
                    self.assertFalse(boot2["auto_pull_gdrive"])
                finally:
                    api.shutdown(run_close_backup=False)
            finally:
                srv.stop()

        dead_probe = _probe_server_health("http://127.0.0.1:1", timeout=0.5)
        self.assertFalse(dead_probe["ok"])

    def test_js_mid_session_disconnect_alert_after_threshold_and_recovery(self) -> None:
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
function jsonResp(obj, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => obj };
}
const mockBoot = {
  ok: true,
  app_version: "1.0.11",
  app_mode: "server",
  has_book: true,
  book_dir: "/srv/books/demo",
  last_scene_id: "sc_1",
  gdrive_status: { oauth_configured: false, signed_in: false, available: false },
  edit_lock: { enabled: true, has_holder: false, holder_id: "", holder_label: "", epoch: 0 },
  book: {
    title: "장기 단절 테스트",
    author: "작가",
    subtitle: "",
    front_matter: {},
    back_matter: {},
    parts: [{ id: "pt_1", title: "1부", collapsed: false, with_spaces: 5, chapters: [{ id: "ch_1", title: "1장", collapsed: false, with_spaces: 5, scenes: [{ id: "sc_1", title: "1화", metrics: { with_spaces: 5, without_spaces: 4, lines: 1, paragraphs: 1 } }] }] }],
    hold_scenes: [],
    totals: { with_spaces: 5, without_spaces: 4 },
  },
  app_state: { theme: "light", palette: "pink", recent_books: [], tsa_enabled: true, github_repo: "", auto_check_updates: false, client_mode: "server", server_url: "https://book.example.com" },
  editor_prefs: { source: "global", global: {}, book_override: {}, effective: { font_family: "serif", font_size: 18, line_height: 1.9, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true } },
  text_transforms: { source: "global", global: [], book_override: [], effective: [] },
  notes_cuts: { free_memos: [], drawer: [] },
};

const errors = [];
const sandbox = {
  console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(" ")) },
  document: mockDocument,
  location: { protocol: "https:", hostname: "book.example.com", origin: "https://book.example.com", replace() {} },
  navigator: { onLine: true, userAgent: "Windows", serviceWorker: { register: async () => {} } },
  fetch: async (_url, opts) => {
    const req = JSON.parse(opts.body || "{}");
    const method = req.method;
    if (!online) throw new TypeError("Failed to fetch");
    if (method === "get_bootstrap") return jsonResp(mockBoot);
    if (method === "get_edit_lock_status") return jsonResp({ ok: true, enabled: true, has_holder: false, held_by_me: false, locked_by_other: false, epoch: 0 });
    if (method === "export_offline_cache_bundle") return jsonResp({ ok: true, total_scenes: 1, updated_count: 0, all_scene_ids: ["sc_1"], scenes: [] });
    if (method === "open_scene") return jsonResp({ ok: true, document: { scene_id: "sc_1", content: "초안", revision: 1, disk_revision: 1, dirty: false }, meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: "sc_1", title: "1화" } }, indents: [0] });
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

(async () => {
  for (const fn of docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 120));

  sandbox.BW.editor.setOfflineAlertThresholdMs(180);
  online = false;
  sandbox.navigator.onLine = false;
  sandbox.BW.editor.markOfflineDetected();

  // Immediately after disconnect: banner stays hidden (no noisy flash on brief drops)
  const hiddenInitially = byId.offlineAlertBanner.classList.contains("hidden");

  // After threshold elapses: alert banner appears
  await new Promise((r) => setTimeout(r, 320));
  const shownAfterThreshold = !byId.offlineAlertBanner.classList.contains("hidden") && byId.offlineAlertText.textContent.includes("연결되지 않았습니다");

  // Dismiss button hides banner cleanly
  await byId.offlineAlertDismissBtn.dispatchEvent({ type: "click" });
  const hiddenAfterDismiss = byId.offlineAlertBanner.classList.contains("hidden");

  // Network returns -> watch timer auto-probes and marks recovered
  online = true;
  sandbox.navigator.onLine = true;
  await new Promise((r) => setTimeout(r, 260));
  const stayedHiddenAfterRecovery = byId.offlineAlertBanner.classList.contains("hidden");
  sandbox.BW.editor.stopOfflineWatch();

  process.stdout.write(JSON.stringify({
    errors,
    hiddenInitially,
    shownAfterThreshold,
    hiddenAfterDismiss,
    stayedHiddenAfterRecovery,
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "offline_alert_smoke.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Offline alert smoke failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["errors"], [], f"Console errors: {data['errors']}")
            self.assertTrue(data["hiddenInitially"])
            self.assertTrue(data["shownAfterThreshold"])
            self.assertTrue(data["hiddenAfterDismiss"])
            self.assertTrue(data["stayedHiddenAfterRecovery"])

    def test_js_switch_to_local_mode_compat_with_legacy_zero_arg_desktop_bridge(self) -> None:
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
    this.nodeType = tag === "#text" ? 3 : 1;
    this.classList = new MockClassList();
    this.dataset = {};
    this.style = { setProperty() {}, removeProperty() {} };
    this.listeners = {};
    this.childNodes = [];
    this._text = "";
  }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v ?? ""); }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  removeEventListener() {}
  async dispatchEvent(e) {
    for (const fn of this.listeners[e.type] || []) {
      await fn({ preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...e });
    }
  }
  appendChild(n) { this.childNodes.push(n); return n; }
  remove() {}
  focus() {}
  select() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
}

const byId = {};
for (const id of config.htmlIds) {
  const el = new MockNode("div", id);
  if (config.hasHidden[id]) el.classList.add("hidden");
  byId[id] = el;
}

const mockDocument = {
  readyState: "loading",
  visibilityState: "visible",
  documentElement: new MockNode("html"),
  body: new MockNode("body"),
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => new MockNode(tag),
  createTextNode: (t) => { const n = new MockNode("#text"); n.textContent = t; return n; },
  addEventListener() {},
  querySelector: () => null,
  querySelectorAll: () => [],
};
mockDocument.documentElement.setAttribute = () => {};
mockDocument.documentElement.getAttribute = () => "light";

const legacyCalls = [];
const modernCalls = [];

const sandbox = {
  console: { log() {}, warn() {}, error() {} },
  document: mockDocument,
  location: { protocol: "http:", hostname: "192.168.45.130", origin: "http://192.168.45.130:8090", replace() {} },
  navigator: { onLine: true, userAgent: "Windows" },
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (fn) => { fn(); return 0; },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  pywebview: {
    api: {
      async switch_to_local_mode() {
        legacyCalls.push(Array.from(arguments));
        if (arguments.length > 0) {
          throw new TypeError("DesktopShellBridge.switch_to_local_mode() takes 1 positional argument but 2 were given");
        }
        return { ok: true, restarting: true };
      },
      async get_shell_info() {
        return { ok: true, platform: "desktop", client_mode: "server", server_url: "http://192.168.45.130:8090" };
      },
      async set_server_url(url) { return { ok: true, server_url: url }; },
      async open_external_url() { return { ok: true }; },
    },
  },
};
sandbox.window = sandbox;
sandbox.window.addEventListener = () => {};
sandbox.window.removeEventListener = () => {};

const ctx = vm.createContext(sandbox);
for (const rel of ["js/bridge.js", "js/backup.js"]) {
  vm.runInContext(fs.readFileSync(path.join(config.webDir, rel), "utf8"), ctx, { filename: rel });
}

(async () => {
  // Bind backup events and stub confirmDialog + failing flushCurrent
  sandbox.BW.ui.confirmDialog = async () => true;
  sandbox.BW.editor = { flushCurrent: async () => { throw new Error("server timeout"); } };
  sandbox.BW.backup.bindBackupEvents();

  const leg0 = await sandbox.BW.shell.switchToLocalMode();
  const legTrue = await sandbox.BW.shell.switchToLocalMode(true);

  await byId.switchLocalModeBtn.dispatchEvent({ type: "click" });
  const btnLegacyCount = legacyCalls.length;

  // Switch to modern 1-arg bridge
  sandbox.pywebview.api.switch_to_local_mode = async function (pullGdrive) {
    modernCalls.push(Array.from(arguments));
    return { ok: true, pullGdrive: Boolean(pullGdrive) };
  };
  const modTrue = await sandbox.BW.shell.switchToLocalMode(true);
  const modFalse = await sandbox.BW.shell.switchToLocalMode(false);

  process.stdout.write(JSON.stringify({
    leg0,
    legTrue,
    legacyCalls,
    btnLegacyCount,
    modTrue,
    modFalse,
    modernCalls,
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "legacy_switch_smoke.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Legacy switch test failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertTrue(data["leg0"]["ok"])
            self.assertTrue(data["legTrue"]["ok"])
            self.assertEqual(data["legacyCalls"], [[], [True], [], []])
            self.assertEqual(data["btnLegacyCount"], 4)
            self.assertTrue(data["modTrue"]["ok"])
            self.assertTrue(data["modTrue"]["pullGdrive"])
            self.assertTrue(data["modFalse"]["ok"])
            self.assertEqual(data["modernCalls"], [[True], []])

    def test_desktop_shell_bridge_server_mode_self_update(self) -> None:
        from unittest.mock import patch
        from app.updater import build_app_bundle_zip

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            global_dir = tmp_dir / "global"
            store = AppStateStore(global_dir)
            store.update(
                client_mode="server",
                server_url="http://192.168.45.130:8090",
                github_repo="SiwonH/BookWorkshop",
            )
            bundle_zip = tmp_dir / "app_bundle.zip"
            build_app_bundle_zip(ROOT_DIR / "app", bundle_zip, version="1.9.9")

            shell = DesktopShellBridge(store, "http://192.168.45.130:8090")
            self.assertTrue(shell.get_shell_info().get("app_version"))

            fake_update = {
                "ok": True,
                "configured": True,
                "has_update": True,
                "update_type": "bundle",
                "current_version": "1.0.13",
                "latest_version": "1.9.9",
                "download_url": "https://example.com/app_bundle.zip",
                "bundle_download_url": "https://example.com/app_bundle.zip",
            }
            with patch("app.main.check_github_update", return_value=fake_update), patch(
                "app.updater._default_binary_downloader",
                side_effect=lambda _u, dest, _t: dest.write_bytes(bundle_zip.read_bytes()),
            ):
                chk = shell.check_shell_update()
                self.assertTrue(chk["ok"])
                self.assertEqual(chk["update_target"], "desktop_shell")

                inst = shell.install_shell_update()
                self.assertTrue(inst["ok"], inst)
                self.assertTrue(inst.get("dev_mode"))

            active_file = global_dir / "bundles" / "active.json"
            self.assertTrue(active_file.is_file())
            active = json.loads(active_file.read_text(encoding="utf-8"))
            self.assertEqual(active["version"], "1.9.9")
            self.assertEqual(active["dir"], "v1.9.9")
            # Server mode configuration must stay untouched across self-update
            self.assertEqual(store.load()["client_mode"], "server")
            self.assertEqual(store.load()["server_url"], "http://192.168.45.130:8090")

    def test_js_server_mode_shell_updater_desktop_and_android(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            return

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        html_ids = sorted(set(re.findall(r'\bid="([^"]+)"', html)))
        has_hidden = {}
        for m in re.finditer(r'<[^>]*\bid=["\']([^"\']+)["\'][^>]*>', html):
            cls_match = re.search(r'class=["\']([^"\']*)["\']', m.group(0))
            has_hidden[m.group(1)] = bool(cls_match and "hidden" in cls_match.group(1).split())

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
    this.nodeType = tag === "#text" ? 3 : 1;
    this.classList = new MockClassList();
    this.dataset = {};
    this.style = { setProperty() {}, removeProperty() {} };
    this.listeners = {};
    this.childNodes = [];
    this._text = "";
    this.innerHTML = "";
    this.disabled = false;
  }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v ?? ""); }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  removeEventListener() {}
  async dispatchEvent(e) {
    for (const fn of this.listeners[e.type] || []) {
      await fn({ preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...e });
    }
  }
  appendChild(n) { this.childNodes.push(n); return n; }
  remove() {}
  focus() {}
  select() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
}

function makeEnv(setupExtras) {
  const byId = {};
  for (const id of config.htmlIds) {
    const el = new MockNode("div", id);
    if (config.hasHidden[id]) el.classList.add("hidden");
    byId[id] = el;
  }
  const mockDoc = {
    readyState: "loading",
    visibilityState: "visible",
    documentElement: Object.assign(new MockNode("html"), { setAttribute() {}, getAttribute() { return "light"; } }),
    body: new MockNode("body"),
    getElementById: (id) => byId[id] || null,
    createElement: (tag) => new MockNode(tag),
    createTextNode: (t) => { const n = new MockNode("#text"); n.textContent = t; return n; },
    addEventListener() {},
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const rpcCalls = [];
  const sandbox = {
    console: { log() {}, warn() {}, error() {} },
    document: mockDoc,
    location: { protocol: "http:", hostname: "192.168.45.130", origin: "http://192.168.45.130:8090", replace() {} },
    navigator: { onLine: true, userAgent: "Windows" },
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    TextDecoder,
    fetch: async (_url, opts) => {
      const req = JSON.parse(opts.body || "{}");
      rpcCalls.push(req.method);
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
    setTimeout, clearTimeout, setInterval, clearInterval,
    requestAnimationFrame: (fn) => { fn(); return 0; },
    matchMedia: () => ({ matches: false, addEventListener() {} }),
  };
  sandbox.window = sandbox;
  sandbox.window.addEventListener = () => {};
  sandbox.window.removeEventListener = () => {};
  setupExtras(sandbox);
  const ctx = vm.createContext(sandbox);
  for (const rel of ["js/bridge.js", "js/backup.js"]) {
    vm.runInContext(fs.readFileSync(path.join(config.webDir, rel), "utf8"), ctx, { filename: rel });
  }
  sandbox.BW.state.appMode = "server";
  sandbox.BW.state.appState = { github_repo: "SiwonH/BookWorkshop", auto_check_updates: true };
  sandbox.BW.backup.bindBackupEvents();
  return { sandbox, byId, rpcCalls };
}

(async () => {
  // 1. Desktop server-mode shell updater
  const deskLog = [];
  const d = makeEnv((sb) => {
    sb.pywebview = {
      api: {
        async switch_to_local_mode() { return { ok: true }; },
        async get_shell_info() { return { ok: true, platform: "desktop", client_mode: "server", server_url: "http://192.168.45.130:8090", app_version: "1.0.9" }; },
        async set_server_url(u) { return { ok: true, server_url: u }; },
        async open_external_url() { return { ok: true }; },
        async check_shell_update(repo) {
          deskLog.push(["check", repo]);
          return {
            ok: true, configured: true, has_update: true, update_type: "bundle",
            update_target: "desktop_shell", current_version: "1.0.9", latest_version: "1.0.13",
            asset_size: 210000, download_url: "https://example.com/app_bundle.zip",
            bundle_download_url: "https://example.com/app_bundle.zip",
          };
        },
        async install_shell_update(repo) {
          deskLog.push(["install", repo]);
          return { ok: true, restarting: true };
        },
      },
    };
  });
  await d.sandbox.BW.backup.checkForUpdates(false);
  const deskModalOpen = !d.byId.updatePromptModal.classList.contains("hidden");
  const deskReturnNote = d.byId.updateModalSummary.innerHTML.includes("서버 모드로 자동 복귀");
  await d.byId.updateNowBtn.dispatchEvent({ type: "click" });

  // 2. Android server-mode shell updater (needs_permission -> launched)
  const andLog = [];
  let installAttempt = 0;
  const a = makeEnv((sb) => {
    const reply = (reqId, obj) => {
      const b64 = Buffer.from(JSON.stringify(obj), "utf8").toString("base64");
      setTimeout(() => sb.BW._onAndroidShellResultBase64(reqId, b64), 5);
    };
    sb.BookWorkshopAndroidShell = {
      getShellInfo: () => JSON.stringify({ platform: "android", client_mode: "server", server_url: "http://192.168.45.130:8090", app_version: "1.0.11", android_version_code: 7 }),
      setServerConfig: () => true,
      switchToLocalMode: () => true,
      checkShellUpdateAsync(reqId, repo) {
        andLog.push(["check", repo]);
        reply(reqId, {
          ok: true, configured: true, has_update: true, update_type: "apk",
          update_target: "android_shell", current_version: "1.0.11", latest_version: "1.0.13",
          android_version_code: 7, required_android_code: 8,
          asset_size: 32600000, download_url: "https://example.com/BookWorkshop-android-debug.apk",
          apk_download_url: "https://example.com/BookWorkshop-android-debug.apk",
        });
      },
      installShellUpdateAsync(reqId, apkUrl) {
        andLog.push(["install", apkUrl]);
        installAttempt += 1;
        if (installAttempt === 1) {
          reply(reqId, { ok: true, needs_install_permission: true, message: "이 출처 허용 필요" });
        } else {
          reply(reqId, { ok: true, apk_installer_launched: true, message: "설치 화면 열림" });
        }
      },
    };
  });
  await a.sandbox.BW.backup.checkForUpdates(false);
  const andModalOpen = !a.byId.updatePromptModal.classList.contains("hidden");
  await a.byId.updateNowBtn.dispatchEvent({ type: "click" });
  const andStillOpenAfterPerm = !a.byId.updatePromptModal.classList.contains("hidden");
  await a.byId.updateNowBtn.dispatchEvent({ type: "click" });
  const andClosedAfterLaunch = a.byId.updatePromptModal.classList.contains("hidden");

  process.stdout.write(JSON.stringify({
    deskLog,
    deskRpcCalls: d.rpcCalls,
    deskModalOpen,
    deskReturnNote,
    andLog,
    andRpcCalls: a.rpcCalls,
    andModalOpen,
    andStillOpenAfterPerm,
    andClosedAfterLaunch,
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "shell_updater_smoke.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Shell updater smoke failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["deskLog"], [["check", "SiwonH/BookWorkshop"], ["install", "SiwonH/BookWorkshop"]])
            self.assertNotIn("install_app_update", data["deskRpcCalls"])
            self.assertTrue(data["deskModalOpen"])
            self.assertTrue(data["deskReturnNote"])
            self.assertEqual(
                data["andLog"],
                [
                    ["check", "SiwonH/BookWorkshop"],
                    ["install", "https://example.com/BookWorkshop-android-debug.apk"],
                    ["install", "https://example.com/BookWorkshop-android-debug.apk"],
                ],
            )
            self.assertNotIn("install_app_update", data["andRpcCalls"])
            self.assertTrue(data["andModalOpen"])
            self.assertTrue(data["andStillOpenAfterPerm"])
            self.assertTrue(data["andClosedAfterLaunch"])


if __name__ == "__main__":
    unittest.main()
