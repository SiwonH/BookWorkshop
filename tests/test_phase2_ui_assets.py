"""Phase 2 verification tests: UI assets, 20 themes, bridge method audit, and forbidden term check."""

from __future__ import annotations

import inspect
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
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.main import JsApiProxy, WorkshopAPI


class TestPhase2UIAssets(unittest.TestCase):
    def test_referenced_assets_exist_and_no_es_modules(self) -> None:
        html_path = WEB_DIR / "index.html"
        self.assertTrue(html_path.is_file())
        html = html_path.read_text(encoding="utf-8")

        self.assertNotRegex(html, r'type\s*=\s*["\']module["\']')

        css_refs = re.findall(r'<link[^>]+href=["\']([^"\']+\.css)["\']', html)
        js_refs = re.findall(r'<script[^>]+src=["\']([^"\']+\.js)["\']', html)
        self.assertGreaterEqual(len(css_refs), 2)
        self.assertGreaterEqual(len(js_refs), 9)

        for rel in css_refs + js_refs:
            target = (WEB_DIR / rel).resolve()
            self.assertTrue(target.is_file(), f"Missing referenced asset: {rel}")

    def test_twenty_theme_combinations_present(self) -> None:
        themes_css = (WEB_DIR / "styles" / "themes.css").read_text(encoding="utf-8")
        palettes = ["pink", "peach", "lavender", "sky", "butter", "forest", "sepia", "gold", "nordic", "mono"]
        for pal in palettes:
            for mode in ("light", "dark"):
                pattern = rf'html\[data-palette="{pal}"\]\[data-theme="{mode}"\]'
                self.assertRegex(themes_css, pattern, f"Missing theme selector: {pal}/{mode}")

    def test_no_excluded_webnovel_or_manuscript_paper_terms(self) -> None:
        forbidden = ["200자 원고지", "원고지", "노벨피아"]
        for path in WEB_DIR.rglob("*"):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for term in forbidden:
                self.assertNotIn(term, text, f"Forbidden term '{term}' found in {path.relative_to(ROOT_DIR)}")

    def test_bridge_api_calls_match_workshop_api_methods(self) -> None:
        api_methods = {
            name
            for name, member in inspect.getmembers(WorkshopAPI, predicate=inspect.isfunction)
            if not name.startswith("_")
        }
        called_rpc_methods: set[str] = set()
        called_pywebview_methods: set[str] = set()
        for js_path in (WEB_DIR / "js").glob("*.js"):
            src = js_path.read_text(encoding="utf-8")
            for match in re.finditer(r'callApi\(\s*["\']([A-Za-z0-9_]+)["\']', src):
                called_rpc_methods.add(match.group(1))
            for match in re.finditer(r'pywebview\.api\.([A-Za-z0-9_]+)', src):
                called_pywebview_methods.add(match.group(1))

        self.assertTrue(called_rpc_methods, "Expected JS to call WorkshopAPI methods")
        missing_rpc = sorted(m for m in called_rpc_methods if m not in api_methods)
        missing_pywebview = sorted(m for m in called_pywebview_methods if m not in api_methods)
        self.assertEqual(missing_rpc, [], f"JS references non-existent WorkshopAPI methods: {missing_rpc}")
        self.assertEqual(missing_pywebview, [], f"JS references non-existent PyWebView methods: {missing_pywebview}")

    def test_js_syntax_with_node_if_available(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            return
        for js_path in sorted((WEB_DIR / "js").glob("*.js")):
            res = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Syntax error in {js_path.name}: {res.stderr}")

    def test_no_native_prompt_or_confirm_in_js(self) -> None:
        pattern = re.compile(r"\b(?:window\.)?(?:prompt|confirm)\s*\(")
        for js_path in sorted((WEB_DIR / "js").glob("*.js")):
            text = js_path.read_text(encoding="utf-8")
            self.assertIsNone(
                pattern.search(text),
                f"Native prompt/confirm found in {js_path.relative_to(ROOT_DIR)}",
            )

    def test_no_track_review_artifacts(self) -> None:
        forbidden = ["reviewModeBtn", "trackReviewBar", "trackPopover", "toggleReviewMode"]
        targets = [WEB_DIR / "index.html", *sorted((WEB_DIR / "js").glob("*.js"))]
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, text, f"Track review artifact '{token}' found in {path.relative_to(ROOT_DIR)}")

    def test_no_rclone_references_in_app(self) -> None:
        targets = [*sorted((ROOT_DIR / "app").glob("*.py")), WEB_DIR / "index.html", *sorted((WEB_DIR / "js").glob("*.js"))]
        for path in targets:
            text = path.read_text(encoding="utf-8").lower()
            self.assertNotIn("rclone", text, f"Unexpected 'rclone' reference in {path.relative_to(ROOT_DIR)}")

    def test_js_runtime_bootstrap_and_button_wiring(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            return
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        html_ids = sorted(set(re.findall(r'id=["\']([^"\']+)["\']', html)))
        self.assertNotIn("sceneStatusChip", html_ids)
        has_hidden = {}
        for m in re.finditer(r'<[^>]*\bid=["\']([^"\']+)["\'][^>]*>', html):
            cls_match = re.search(r'class=["\']([^"\']*)["\']', m.group(0))
            has_hidden[m.group(1)] = bool(cls_match and "hidden" in cls_match.group(1).split())
        scripts = re.findall(r'<script[^>]+src=["\']([^"\']+\.js)["\']', html)
        api_methods = [
            name
            for name, _ in inspect.getmembers(WorkshopAPI, predicate=inspect.isfunction)
            if not name.startswith("_")
        ]

        node_script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const config = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const webDir = config.webDir;
const errors = [];

class MockClassList {
  constructor(initial = []) { this.set = new Set(initial); }
  add(...names) { names.forEach((n) => n && this.set.add(n)); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) this.set.add(name); else this.set.delete(name);
    return Boolean(force);
  }
  contains(name) { return this.set.has(name); }
}

class MockNode {
  constructor(tag = "div", id = "") {
    this.tagName = tag.toUpperCase();
    this.nodeType = tag === "#text" ? 3 : (tag === "#frag" ? 11 : 1);
    this.id = id;
    this.nodeValue = "";
    this._text = "";
    this._innerHTML = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.title = "";
    this.className = "";
    this.classList = new MockClassList();
    this.dataset = {};
    this.childNodes = [];
    this.parentNode = null;
    this.parentElement = null;
    this.listeners = {};
    this.style = {
      props: {},
      setProperty(k, v) { this.props[k] = v; },
    };
    this.scrollTop = 0;
  }
  get textContent() {
    return this.nodeType === 3 ? this.nodeValue : this._text;
  }
  set textContent(v) {
    if (this.nodeType === 3) this.nodeValue = String(v ?? "");
    else this._text = String(v ?? "");
  }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) { this._innerHTML = String(v ?? ""); }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  async dispatchEvent(ev) {
    const event = ev || { type: "click" };
    if (!event.target) event.target = this;
    if (!event.preventDefault) event.preventDefault = () => {};
    if (!event.stopPropagation) event.stopPropagation = () => {};
    if (typeof event.target.closest !== "function") {
      event.target.closest = (sel) => (sel.includes(this.id) || this.matches(sel) ? this : null);
    }
    for (const fn of this.listeners[event.type] || []) {
      await fn(event);
    }
  }
  matches(sel) {
    return sel.split(",").some((part) => {
      const p = part.trim();
      if (p.startsWith("#")) return this.id === p.slice(1);
      if (p.startsWith(".")) return this.classList.contains(p.slice(1).split("[")[0]);
      return false;
    });
  }
  closest(sel) { return this.matches(sel) ? this : null; }
  append(...nodes) { nodes.forEach((n) => this.appendChild(n)); }
  appendChild(n) {
    if (!n) return n;
    if (n.nodeType === 11) {
      for (const ch of n.childNodes) this.appendChild(ch);
      return n;
    }
    n.parentNode = this;
    n.parentElement = this;
    this.childNodes.push(n);
    return n;
  }
  replaceChildren(...nodes) {
    this.childNodes = [];
    this.append(...nodes);
  }
  remove() {}
  focus() {}
  select() {}
  contains(node) { return node === this || this.childNodes.includes(node); }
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

const railBtns = ["write", "publish", "backup"].map((view) => {
  const b = new MockNode("button", "");
  b.classList.add("rail-btn");
  if (view === "write") b.classList.add("active");
  b.dataset.view = view;
  return b;
});

const docListeners = {};
const winListeners = {};
const documentElement = new MockNode("html", "");
documentElement.attrs = { "data-theme": "light", "data-palette": "pink" };
documentElement.setAttribute = (k, v) => { documentElement.attrs[k] = v; };
documentElement.getAttribute = (k) => documentElement.attrs[k] || null;
const bodyNode = new MockNode("body", "");

const mockDocument = {
  readyState: "loading",
  documentElement,
  body: bodyNode,
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => new MockNode(tag, ""),
  createTextNode: (t) => { const n = new MockNode("#text", ""); n.nodeValue = String(t ?? ""); return n; },
  createDocumentFragment: () => new MockNode("#frag", ""),
  createTreeWalker: () => ({ nextNode: () => null }),
  createRange: () => ({ setStart() {}, setEnd() {}, cloneRange() { return this; }, getBoundingClientRect() { return { top: 0, bottom: 20, height: 20, width: 1 }; } }),
  addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
  querySelector: () => null,
  querySelectorAll: (sel) => {
    if (sel === ".rail-btn[data-view]") return railBtns;
    if (sel === "[data-close-modal]") return [];
    return [];
  },
};

const apiCalls = [];
const mockBoot = {
  ok: true,
  app_version: "1.0.0",
  app_mode: "normal",
  has_book: true,
  book_dir: "D:/mock_book",
  last_scene_id: "sc_1",
  gdrive_status: { oauth_configured: false, signed_in: false, available: false, email: "", public_pc_mode: false },
  book: {
    title: "테스트 단행본",
    author: "작가",
    subtitle: "",
    front_matter: {},
    back_matter: {},
    parts: [{
      id: "pt_1",
      title: "1부",
      collapsed: false,
      with_spaces: 5,
      chapters: [{
        id: "ch_1",
        title: "제1장",
        collapsed: false,
        with_spaces: 5,
        scenes: [{ id: "sc_1", title: "씬 1", status: "draft", metrics: { with_spaces: 5, without_spaces: 4, lines: 1, paragraphs: 1 } }],
      }],
    }],
    hold_scenes: [],
    totals: { with_spaces: 5, without_spaces: 4 },
  },
  app_state: { theme: "light", palette: "pink", recent_books: [], tsa_enabled: true, github_repo: "", auto_check_updates: true },
  editor_prefs: {
    source: "book",
    global: {},
    book_override: {},
    effective: { font_family: "serif", font_size: 19, line_height: 2.0, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true },
  },
  text_transforms: { source: "global", global: [], book_override: [], effective: [] },
  notes_cuts: { free_memos: [], drawer: [] },
};

let mockUpdateAvailable = false;
const apiObj = {};
for (const name of config.apiMethods) {
  apiObj[name] = async (...args) => {
    apiCalls.push(name);
    if (name === "get_bootstrap") return JSON.parse(JSON.stringify(mockBoot));
    if (name === "open_scene") {
      return {
        ok: true,
        document: { scene_id: "sc_1", content: "첫 문장입니다.", revision: 1, disk_revision: 1, dirty: false },
        meta: { location: "tree", part_title: "1부", chapter_title: "제1장", scene: { id: "sc_1", title: "씬 1", status: "draft" } },
        indents: [0],
      };
    }
    if (name === "create_scene") {
      const book2 = JSON.parse(JSON.stringify(mockBoot.book));
      book2.parts[0].chapters[0].scenes.push({ id: "sc_2", title: "씬 2", status: "draft", metrics: { with_spaces: 0, without_spaces: 0, lines: 0, paragraphs: 0 } });
      return { ok: true, scene: { id: "sc_2", title: "씬 2", status: "draft" }, book: book2 };
    }
    if (name === "list_exports") return { ok: true, items: [] };
    if (name === "list_proofs") return { ok: true, proofs: [] };
    if (name === "get_backup_status") return { ok: true, status: { oauth_configured: false, signed_in: false, available: false, history: [] }, settings: {} };
    if (name === "list_trash") return { ok: true, items: [] };
    if (name === "get_scene_timeline") return { ok: true, stats: { total_ops: 1 }, sessions: [], milestones: [], large_inserts: [] };
    if (name === "reconstruct_scene_at") return { ok: true, content: "첫 문장입니다.", revision: 1, event_type: "open", created_at: "2026-12-07T19:00:00", total_steps: 1, metrics: { with_spaces: 8, without_spaces: 7 }, diff: { identical: true } };
    if (name === "flush_scene") return { ok: true, document: { disk_revision: 1 } };
    if (name === "check_remote_sync") return { ok: true, available: false, has_newer: false };
    if (name === "check_app_update") {
      if (mockUpdateAvailable) {
        return {
          ok: true,
          configured: true,
          has_update: true,
          current_version: "1.0.0",
          latest_version: "1.0.1",
          update_type: "bundle",
          asset_name: "app_bundle.zip",
          asset_size: 153600,
          release_notes: "우클릭 현재 씬 전문 복사 및 자동 업데이트 개선",
        };
      }
      return { ok: true, configured: false, has_update: false };
    }
    if (name === "install_app_update") {
      return { ok: true, dev_mode: true, update_type: "bundle", message: "모의 번들 설치 완료" };
    }
    if (name === "list_remote_books") return { ok: true, available: false, books: [] };
    return { ok: true, book: JSON.parse(JSON.stringify(mockBoot.book)) };
  };
}

const sandbox = {
  console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(" ")) },
  window: null,
  document: mockDocument,
  Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
  NodeFilter: { SHOW_TEXT: 4 },
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (fn) => { try { fn(); } catch (e) { errors.push(String(e)); } return 0; },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  getSelection: () => null,
  pywebview: { api: apiObj },
  Event: class { constructor(t) { this.type = t; } },
};
sandbox.window = sandbox;
sandbox.window.addEventListener = (t, fn) => { (winListeners[t] = winListeners[t] || []).push(fn); };
sandbox.window.matchMedia = sandbox.matchMedia;
sandbox.window.getSelection = sandbox.getSelection;
sandbox.window.innerWidth = 1400;
sandbox.window.innerHeight = 900;

const ctx = vm.createContext(sandbox);
for (const rel of config.scripts) {
  const code = fs.readFileSync(path.join(webDir, rel), "utf8");
  vm.runInContext(code, ctx, { filename: rel });
}

(async () => {
  mockDocument.readyState = "interactive";
  for (const fn of docListeners["DOMContentLoaded"] || []) {
    await fn({ type: "DOMContentLoaded" });
  }
  await new Promise((r) => setTimeout(r, 80));

  const util$Type = typeof sandbox.BW?.util?.$;
  await railBtns[1].dispatchEvent({ type: "click" }); // publish
  const publishShown = !byId.viewPublish.classList.contains("hidden") && byId.viewWrite.classList.contains("hidden");
  await railBtns[2].dispatchEvent({ type: "click" }); // backup
  await new Promise((r) => setTimeout(r, 30));
  const backupShown = !byId.viewBackup.classList.contains("hidden");
  const serverControlsShownOnDesktop = !byId.serverConnControlsWrap.classList.contains("hidden");
  await railBtns[0].dispatchEvent({ type: "click" }); // write
  const writeShown = !byId.viewWrite.classList.contains("hidden");

  await byId.themeToggleRailBtn.dispatchEvent({ type: "click" });
  const themePopOpen = !byId.themePopover.classList.contains("hidden");

  await byId.bookSwitchRailBtn.dispatchEvent({ type: "click" });
  const bookModalOpen = !byId.bookModal.classList.contains("hidden");

  await byId.moreBtn.dispatchEvent({ type: "click" });
  const moreOpen = byId.moreMenu.classList.contains("open");

  await byId.findBtn.dispatchEvent({ type: "click" });
  const searchOpen = !byId.searchBar.classList.contains("hidden");
  await byId.findBtn.dispatchEvent({ type: "click" });
  const searchToggleClosed = byId.searchBar.classList.contains("hidden");

  await byId.focusModeBtn.dispatchEvent({ type: "click" });
  const focusOn = bodyNode.classList.contains("focus-mode");

  const lockStartOn = byId.lockModeBtn.classList.contains("locked-active") && byId.manuscriptEditor.contentEditable === "false";
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  const lockOff = !byId.lockModeBtn.classList.contains("locked-active") && byId.manuscriptEditor.contentEditable === "true";
  await byId.lockModeBtn.dispatchEvent({ type: "click" });
  const lockOn = lockStartOn && byId.lockModeBtn.classList.contains("locked-active") && byId.manuscriptEditor.contentEditable === "false";
  const autoIndentOn = documentElement.style.props["--auto-indent"] === "1";

  byId.addPartBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 20));
  const partDialogOpen = !byId.dialogModal.classList.contains("hidden");
  await byId.dialogCancelBtn.dispatchEvent({ type: "click" });
  const partDialogClosed = byId.dialogModal.classList.contains("hidden");

  await byId.addSceneBtn.dispatchEvent({ type: "click" });
  await byId.openTrashBtn.dispatchEvent({ type: "click" });
  const trashOpen = !byId.trashModal.classList.contains("hidden");
  await byId.replayBtn.dispatchEvent({ type: "click" });
  const replayOpen = !byId.replayModal.classList.contains("hidden");

  mockUpdateAvailable = true;
  await sandbox.BW.backup.checkForUpdates(true);
  const updateModalOpenedOnStartup = !byId.updatePromptModal.classList.contains("hidden");
  await byId.updateLaterBtn.dispatchEvent({ type: "click" });
  const updateModalClosedOnLater = byId.updatePromptModal.classList.contains("hidden");
  await sandbox.BW.backup.checkForUpdates(false);
  await byId.updateNowBtn.dispatchEvent({ type: "click" });
  const installCalledFromUpdateModal = apiCalls.includes("install_app_update");

  console.log = process.stdout.write.bind(process.stdout);
  process.stdout.write(JSON.stringify({
    errors,
    utilDollarType: util$Type,
    apiCalls,
    checks: {
      publishShown, backupShown, serverControlsShownOnDesktop, writeShown, themePopOpen, bookModalOpen,
      moreOpen, searchOpen, searchToggleClosed, focusOn, lockOn, lockOff, autoIndentOn,
      partDialogOpen, partDialogClosed, trashOpen, replayOpen,
      updateModalOpenedOnStartup, updateModalClosedOnLater, installCalledFromUpdateModal,
    },
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "smoke.js"
            cfg_path.write_text(
                json.dumps(
                    {
                        "webDir": str(WEB_DIR),
                        "htmlIds": html_ids,
                        "hasHidden": has_hidden,
                        "scripts": scripts,
                        "apiMethods": api_methods,
                    }
                ),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            res = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Node smoke runner failed:\n{res.stderr}\n{res.stdout}")
            data = json.loads(res.stdout)
            self.assertEqual(data["errors"], [], f"Runtime JS errors: {data['errors']}")
            self.assertEqual(data["utilDollarType"], "function")
            self.assertIn("get_bootstrap", data["apiCalls"])
            self.assertIn("create_scene", data["apiCalls"])
            self.assertIn("list_trash", data["apiCalls"])
            self.assertIn("get_scene_timeline", data["apiCalls"])
            for k, v in data["checks"].items():
                self.assertTrue(v, f"Button wiring check '{k}' failed")

    def test_js_api_proxy_exposes_only_public_methods(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api = WorkshopAPI(global_dir=tmp_dir / "global", books_dir=tmp_dir / "books")
            try:
                proxy = JsApiProxy(api)
                functions: dict[str, list[str]] = {}
                leaked_objects: list[str] = []

                for name in dir(proxy):
                    if name.startswith("_"):
                        continue
                    attr = getattr(proxy, name)
                    if inspect.ismethod(attr) or inspect.isfunction(attr):
                        argspec = inspect.getfullargspec(attr)
                        functions[name] = list(argspec.args)[1:]
                    elif inspect.isclass(attr) or (
                        isinstance(attr, object) and not callable(attr) and hasattr(attr, "__module__")
                    ):
                        leaked_objects.append(name)

                self.assertEqual(leaked_objects, [], f"Proxy leaked non-callable objects: {leaked_objects}")
                self.assertIn("get_bootstrap", functions)
                self.assertNotIn("attach_window", functions)
                self.assertNotIn("shutdown", functions)
                self.assertLess(len(functions), 100)

                called_methods: set[str] = set()
                for js_path in (WEB_DIR / "js").glob("*.js"):
                    src = js_path.read_text(encoding="utf-8")
                    for match in re.finditer(r'callApi\(\s*["\']([A-Za-z0-9_]+)["\']', src):
                        called_methods.add(match.group(1))
                self.assertTrue(called_methods.issubset(functions.keys()))

                res = proxy.get_bootstrap()
                self.assertTrue(res.get("ok"))
            finally:
                api.shutdown()

    def test_bridge_waits_for_two_stage_pywebview_injection(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            return
        bridge_src = (WEB_DIR / "js" / "bridge.js").read_text(encoding="utf-8")
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const bridgeCode = fs.readFileSync(process.argv[2], "utf8");
const winListeners = {};
const toasts = [];
const sandbox = {
  console: { log() {}, warn() {}, error() {} },
  document: {
    getElementById: (id) => id === "toastContainer" ? { appendChild(el) { toasts.push(el.textContent); } } : null,
    createElement: () => ({ className: "", textContent: "", remove() {} }),
  },
  pywebview: { api: {} },
  setTimeout, clearTimeout, setInterval, clearInterval,
};
sandbox.window = sandbox;
sandbox.window.addEventListener = (t, fn) => { (winListeners[t] = winListeners[t] || []).push(fn); };
sandbox.window.removeEventListener = (t, fn) => {
  winListeners[t] = (winListeners[t] || []).filter((f) => f !== fn);
};
vm.runInContext(bridgeCode, vm.createContext(sandbox), { filename: "bridge.js" });

(async () => {
  const bootPromise = sandbox.BW.api.callApi("get_bootstrap");
  setTimeout(() => {
    sandbox.pywebview.api.get_bootstrap = async () => ({ ok: true, fromStage2: true });
    for (const fn of [...(winListeners["pywebviewready"] || [])]) {
      fn({ type: "pywebviewready" });
    }
  }, 50);
  const res = await bootPromise;
  process.stdout.write(JSON.stringify({ res, toasts }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            js_runner = Path(tmp) / "bridge_race.js"
            js_runner.write_text(node_script, encoding="utf-8")
            bridge_copy = Path(tmp) / "bridge.js"
            bridge_copy.write_text(bridge_src, encoding="utf-8")
            res = subprocess.run([node_bin, str(js_runner), str(bridge_copy)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Bridge race runner failed:\n{res.stderr}\n{res.stdout}")
            data = json.loads(res.stdout)
            self.assertTrue(data["res"].get("ok"), f"callApi failed during 2-stage injection: {data}")
            self.assertTrue(data["res"].get("fromStage2"))
            self.assertEqual(data["toasts"], [])

    def test_mobile_side_menu_overlay_stacking_css(self) -> None:
        css = (WEB_DIR / "styles" / "layout.css").read_text(encoding="utf-8")

        # 1. Medium-desktop overlay rules must never leak into narrow mobile (<=720px) or Android
        self.assertNotIn("@media (max-width: 1120px)", css)
        self.assertNotIn("@media (max-width: 860px)", css)
        self.assertIn("@media (min-width: 721px) and (max-width: 1120px)", css)
        self.assertIn("@media (min-width: 721px) and (max-width: 860px)", css)
        self.assertIn("body:not(.platform-android) .workspace.overlay-right .inspector", css)
        self.assertIn("body:not(.platform-android) .workspace.overlay-left .tree-sidebar", css)

        narrow_start = css.index("@media (max-width: 720px)")
        before_narrow_css = css[:narrow_start]
        narrow_css = css[narrow_start:]

        # Ensure no unscoped .workspace.overlay-* rule exists outside @media (max-width: 720px)
        self.assertIsNone(
            re.search(r"(?m)^\s*\.workspace\.overlay-(?:left|right)\s+\.(?:tree-sidebar|inspector)\s*\{", before_narrow_css),
            "Found unscoped .workspace.overlay-* rule that can override mobile/Android fixed drawer z-index",
        )

        # 2. Extract mobile-dim z-index and verify Android & <=720px open overlays sit strictly above it
        dim_match = re.search(r"\.mobile-dim\s*\{[^}]*z-index\s*:\s*(\d+)\s*;", css)
        self.assertIsNotNone(dim_match, "Expected .mobile-dim z-index rule")
        dim_z = int(dim_match.group(1))

        def check_overlay_rule(pattern: str, label: str) -> None:
            m = re.search(pattern, css, re.S)
            self.assertIsNotNone(m, f"Missing overlay rule for {label}")
            body = m.group(1)
            zm = re.search(r"z-index\s*:\s*(\d+)\s*;", body)
            self.assertIsNotNone(zm, f"Missing z-index for {label}")
            self.assertGreater(int(zm.group(1)), dim_z, f"{label} z-index must exceed .mobile-dim ({dim_z})")
            self.assertRegex(body, r"pointer-events\s*:\s*auto\s*;", f"{label} must enable pointer-events: auto")

        check_overlay_rule(
            r"body\.platform-android\s+\.workspace\.overlay-left\s+\.tree-sidebar\s*\{([^}]*)\}",
            "Android left drawer open",
        )
        check_overlay_rule(
            r"body\.platform-android\s+\.workspace\.overlay-right\s+\.inspector\s*\{([^}]*)\}",
            "Android right sheet open",
        )
        for sel, label in (
            (r"(?m)^\s*\.workspace\.overlay-left\s+\.tree-sidebar\s*\{([^}]*)\}", "Narrow mobile left drawer open"),
            (r"(?m)^\s*\.workspace\.overlay-right\s+\.inspector\s*\{([^}]*)\}", "Narrow mobile right sheet open"),
        ):
            m = re.search(sel, narrow_css, re.S)
            self.assertIsNotNone(m, f"Missing overlay rule for {label}")
            body = m.group(1)
            zm = re.search(r"z-index\s*:\s*(\d+)\s*;", body)
            self.assertIsNotNone(zm, f"Missing z-index for {label}")
            self.assertGreater(int(zm.group(1)), dim_z, f"{label} z-index must exceed .mobile-dim ({dim_z})")
            self.assertRegex(body, r"pointer-events\s*:\s*auto\s*;", f"{label} must enable pointer-events: auto")

    def test_js_search_focus_substring_and_instant_scene_switch(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            return

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        # Default #searchJosaChk must NOT be checked so partial substring search works out of the box
        josa_tag = re.search(r'<input[^>]*id="searchJosaChk"[^>]*>', html)
        self.assertIsNotNone(josa_tag, "Expected #searchJosaChk in index.html")
        self.assertNotIn("checked", josa_tag.group(0), "#searchJosaChk must default to unchecked")
        self.assertIn('id="searchToggleReplaceBtn"', html)
        self.assertIn('id="searchReplaceRow"', html)
        # Viewport meta must not force interactive-widget=resizes-content (conflicts with adjustResize + setPadding)
        vp_tag = re.search(r'<meta[^>]*name="viewport"[^>]*>', html)
        self.assertIsNotNone(vp_tag, "Expected viewport meta tag in index.html")
        self.assertNotIn("interactive-widget=resizes-content", vp_tag.group(0))

        # All 4 search/replace fields must be single-line <textarea rows="1"> (bypass Samsung Keyboard <input> IME bug)
        for field_id in ("searchQueryInput", "replaceQueryInput", "bookSearchInput", "bookReplaceInput"):
            ta_tag = re.search(rf'<textarea[^>]*id="{field_id}"[^>]*>', html)
            self.assertIsNotNone(ta_tag, f"Expected <textarea id=\"{field_id}\"> in index.html")
            self.assertIn('rows="1"', ta_tag.group(0), f"#{field_id} must set rows=\"1\"")
            self.assertIn("single-line-input", ta_tag.group(0), f"#{field_id} must have class single-line-input")
            self.assertIsNone(re.search(rf'<input[^>]*id="{field_id}"', html), f"#{field_id} must not be <input>")

        # Android search bar must stay permanently mounted in the render tree (no display: none)
        css = (WEB_DIR / "styles" / "layout.css").read_text(encoding="utf-8")
        m_bar = re.search(r"body\.platform-android\s+\.search-bar\s*\{([^}]*)\}", css, re.S)
        self.assertIsNotNone(m_bar, "Missing body.platform-android .search-bar rule")
        self.assertRegex(m_bar.group(1), r"position\s*:\s*absolute\s*;")
        self.assertRegex(m_bar.group(1), r"z-index\s*:\s*30\s*;")
        m_hidden = re.search(r"body\.platform-android\s+\.search-bar\.hidden\s*\{([^}]*)\}", css, re.S)
        self.assertIsNotNone(m_hidden, "Missing body.platform-android .search-bar.hidden rule")
        self.assertRegex(m_hidden.group(1), r"display\s*:\s*flex\s*!important\s*;")
        self.assertRegex(m_hidden.group(1), r"visibility\s*:\s*hidden\s*;")
        self.assertRegex(m_hidden.group(1), r"pointer-events\s*:\s*none\s*;")
        self.assertNotIn("display: none", m_hidden.group(1))
        m_focus_hide = re.search(r"body\.platform-android\.focus-mode\s+#searchBar\s*\{([^}]*)\}", css, re.S)
        self.assertIsNotNone(m_focus_hide, "Missing body.platform-android.focus-mode #searchBar rule")
        self.assertNotIn("display: none", m_focus_hide.group(1))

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
    this.scrollTop = 0;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] || null; }
  get textContent() {
    if (this.nodeType === 3) return this.nodeValue;
    if (this.childNodes.length) return this.childNodes.map((c) => c.textContent).join("");
    return this._text;
  }
  set textContent(v) {
    const s = String(v ?? "");
    if (this.nodeType === 3) {
      this.nodeValue = s;
    } else {
      this._text = s;
      if (s) {
        const tn = new MockNode("#text");
        tn.nodeValue = s;
        this.childNodes = [tn];
      } else {
        this.childNodes = [];
      }
    }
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
  scrollIntoView() {}
  contains(n) { return n === this || this.childNodes.some((c) => c.contains && c.contains(n)); }
  querySelector(sel) {
    const all = this.querySelectorAll(sel);
    return all.length ? all[0] : null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.childNodes || []) {
        if (sel === "mark.search-hit.is-current" && ch.tagName === "MARK" && ch.className === "search-hit is-current") {
          out.push(ch);
        } else if (sel === "mark.search-hit" && ch.tagName === "MARK" && String(ch.className || "").includes("search-hit")) {
          out.push(ch);
        }
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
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

let editorFocusCount = 0;
let editorRenderCount = 0;
let addRangeCount = 0;
let searchInputFocusCount = 0;
let searchInputBlurCount = 0;
let replaceInputFocusCount = 0;
let bookSearchInputFocusCount = 0;
byId.manuscriptEditor.focus = () => { editorFocusCount += 1; };
byId.searchQueryInput.focus = () => { searchInputFocusCount += 1; };
byId.searchQueryInput.blur = () => { searchInputBlurCount += 1; };
byId.replaceQueryInput.focus = () => { replaceInputFocusCount += 1; };
byId.bookSearchInput.focus = () => { bookSearchInputFocusCount += 1; };
const origReplaceChildren = byId.manuscriptEditor.replaceChildren.bind(byId.manuscriptEditor);
byId.manuscriptEditor.replaceChildren = (...ns) => { editorRenderCount += 1; return origReplaceChildren(...ns); };

const scenes = {
  sc_1: { content: "안녕하세요 하늘에서 빛이 내립니다.\n하늘빛이 고운 날 안녕을 말했다.", rev: 1, title: "1화" },
  sc_2: { content: "두 번째 씬 캐시 본문입니다.", rev: 2, title: "2화" },
  sc_3: { content: "세 번째 씬 최신 본문입니다.", rev: 3, title: "3화" },
};
let cachePutCalls = 0;
const pendingOpenResolvers = {};
let deferOpenScene = false;

const api = {
  async get_bootstrap() {
    return {
      ok: true, app_version: "1.0.23", app_mode: "android", remote_mode: true,
      server_url: "http://192.168.45.130:8090", server_version: "1.0.23",
      has_book: true, book_dir: "/srv/books/demo", last_scene_id: "sc_1",
      gdrive_status: { oauth_configured: false, signed_in: false, available: false },
      edit_lock: { ok: true, enabled: true, has_holder: false, locked_by_other: false },
      book: {
        title: "테스트", author: "작가", subtitle: "", front_matter: {}, back_matter: {},
        parts: [{ id: "pt_1", title: "1부", collapsed: false, with_spaces: 10, chapters: [{ id: "ch_1", title: "1장", collapsed: false, with_spaces: 10, scenes: [
          { id: "sc_1", title: "1화", metrics: { with_spaces: 10, without_spaces: 8, lines: 2, paragraphs: 2 } },
          { id: "sc_2", title: "2화", metrics: { with_spaces: 10, without_spaces: 8, lines: 1, paragraphs: 1 } },
          { id: "sc_3", title: "3화", metrics: { with_spaces: 10, without_spaces: 8, lines: 1, paragraphs: 1 } },
        ] }] }],
        hold_scenes: [], totals: { with_spaces: 30, without_spaces: 24 },
      },
      app_state: { theme: "light", palette: "pink", recent_books: [], tsa_enabled: true, github_repo: "", auto_check_updates: false, client_mode: "server", server_url: "http://192.168.45.130:8090" },
      editor_prefs: { source: "global", global: {}, book_override: {}, effective: { font_family: "serif", font_size: 18, line_height: 1.9, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true } },
      text_transforms: { source: "global", global: [], book_override: [], effective: [] },
      notes_cuts: { free_memos: [], drawer: [] },
    };
  },
  open_scene(sid) {
    const payload = () => ({
      ok: true,
      document: { scene_id: sid, content: scenes[sid].content, revision: scenes[sid].rev, disk_revision: scenes[sid].rev, dirty: false },
      meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: sid, title: scenes[sid].title } },
      indents: [0],
    });
    if (!deferOpenScene) return Promise.resolve(payload());
    return new Promise((resolve) => {
      pendingOpenResolvers[sid] = () => resolve(payload());
    });
  },
  async get_backup_status() { return { ok: true, status: { oauth_configured: false, signed_in: false, history: [] }, settings: {} }; },
  async get_installer_downloads() { return { ok: true, configured: false }; },
  async check_remote_sync() { return { ok: true, has_newer: false }; },
  async get_edit_lock_status() { return { ok: true, enabled: true, has_holder: false, locked_by_other: false }; },
  async export_offline_cache_bundle() { return { ok: true, total_scenes: 3, updated_count: 0, scenes: [] }; },
  async remote_cache_put() { cachePutCalls += 1; return { ok: true }; },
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
  pywebview: { api },
  Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
  NodeFilter: { SHOW_TEXT: 4 },
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (fn) => { fn(); return 0; },
  matchMedia: () => ({ matches: true, addEventListener() {} }),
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
  for (const fn of docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 40));

  // --- Search & Korean IME verification (Android: delayed 50ms focus, never display:none) ---
  const josaDefaultOff = byId.searchJosaChk.checked === false;
  editorRenderCount = 0;
  searchInputFocusCount = 0;
  searchInputBlurCount = 0;
  replaceInputFocusCount = 0;
  await byId.findBtn.dispatchEvent({ type: "click" });
  const androidOpenNoSyncFocus = searchInputFocusCount === 0;
  await new Promise((r) => setTimeout(r, 75));
  const androidOpenDelayedFocus = searchInputFocusCount === 1;
  const noRenderOnEmptyOpen = editorRenderCount === 0;
  const replaceHiddenInitially = byId.searchReplaceRow.classList.contains("hidden");
  byId.editorScroll.scrollTop = 250;
  editorFocusCount = 0;
  addRangeCount = 0;

  // Simulate Korean IME compositionstart -> composing input ("ㅎ\n"): zero DOM mutations and no value mutation
  await byId.searchQueryInput.dispatchEvent({ type: "compositionstart" });
  byId.searchQueryInput.value = "ㅎ\n";
  await byId.searchQueryInput.dispatchEvent({ type: "input", isComposing: true, inputType: "insertCompositionText" });
  const noRenderDuringComposition = editorRenderCount === 0;
  const noNewlineStripDuringComposition = byId.searchQueryInput.value === "ㅎ\n";

  // Commit Korean syllable ("하\n") -> newline stripped after compositionend, matches 3 hits
  byId.searchQueryInput.value = "하\n";
  await byId.searchQueryInput.dispatchEvent({ type: "compositionend" });
  await new Promise((r) => setTimeout(r, 20));
  const newlineStrippedOnCommit = byId.searchQueryInput.value === "하";
  const partialMatchCount1 = byId.searchCountText.textContent === "1 / 3";
  const allMarks1 = byId.manuscriptEditor.querySelectorAll("mark.search-hit");
  const curMarks1 = byId.manuscriptEditor.querySelectorAll("mark.search-hit.is-current");
  const currentHighlight1 = allMarks1.length === 3 && curMarks1.length === 1 && curMarks1[0].dataset.searchIdx === "0";

  await byId.searchNextBtn.dispatchEvent({ type: "click" });
  const partialMatchCount2 = byId.searchCountText.textContent === "2 / 3";
  const curMarks2 = byId.manuscriptEditor.querySelectorAll("mark.search-hit.is-current");
  const currentHighlight2 = curMarks2.length === 1 && curMarks2[0].dataset.searchIdx === "1";

  // Clicking Next right after typing a fresh Korean query ("안녕\n") strips newline on input and lands on match 1, then match 2
  byId.searchQueryInput.value = "안녕\n";
  await byId.searchQueryInput.dispatchEvent({ type: "input", isComposing: false, inputType: "insertText" });
  const newlineStrippedOnInput = byId.searchQueryInput.value === "안녕";
  const substringAnnyeongOk = byId.searchCountText.textContent === "1 / 2";
  await byId.searchNextBtn.dispatchEvent({ type: "click" });
  const nextAfterFreshQueryOk = byId.searchCountText.textContent === "2 / 2";
  const noFocusStealOrSelection = editorFocusCount === 0 && addRangeCount === 0;

  // openBookReplaceModal delays focus on #bookSearchInput by 50ms on Android
  bookSearchInputFocusCount = 0;
  await sandbox.BW.editor.openBookReplaceModal();
  const androidBookReplaceNoSyncFocus = bookSearchInputFocusCount === 0;
  await new Promise((r) => setTimeout(r, 75));
  const androidBookReplaceDelayedFocus = bookSearchInputFocusCount === 1;
  byId.bookReplaceModal.classList.add("hidden");

  // Replace toggle expands #searchReplaceRow with 50ms-delayed focus on Android
  replaceInputFocusCount = 0;
  await byId.searchToggleReplaceBtn.dispatchEvent({ type: "click" });
  const replaceExpanded = !byId.searchReplaceRow.classList.contains("hidden") && byId.searchToggleReplaceBtn.getAttribute("aria-expanded") === "true";
  const androidReplaceNoSyncFocus = replaceInputFocusCount === 0;
  await new Promise((r) => setTimeout(r, 75));
  const androidReplaceDelayedFocus = replaceInputFocusCount === 1;

  // Close search blurs inputs, preserves scrollTop, clears marks, collapses replace row, never focuses editor
  const scrollBeforeClose = byId.editorScroll.scrollTop;
  editorFocusCount = 0;
  addRangeCount = 0;
  await byId.searchCloseBtn.dispatchEvent({ type: "click" });
  const closeClean =
    byId.searchBar.classList.contains("hidden") &&
    byId.searchReplaceRow.classList.contains("hidden") &&
    byId.manuscriptEditor.querySelectorAll("mark.search-hit").length === 0 &&
    byId.editorScroll.scrollTop === scrollBeforeClose &&
    editorFocusCount === 0 &&
    addRangeCount === 0 &&
    searchInputBlurCount > 0;

  // Closing within 50ms cancels the pending delayed focus cleanly
  searchInputFocusCount = 0;
  await byId.findBtn.dispatchEvent({ type: "click" });
  await byId.searchCloseBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 75));
  const androidCloseCancelsPendingFocus = searchInputFocusCount === 0;

  // Desktop mode (without platform-android) still auto-focuses #searchQueryInput on open
  mockDoc.body.classList.remove("platform-android");
  searchInputFocusCount = 0;
  await byId.findBtn.dispatchEvent({ type: "click" });
  const desktopOpenAutoFocus = searchInputFocusCount > 0;
  await byId.searchCloseBtn.dispatchEvent({ type: "click" });
  mockDoc.body.classList.add("platform-android");

  // --- Instant scene switch & cache skip & stale-response guard ---
  const putsBeforeDup = cachePutCalls;
  await sandbox.BW.offline.saveSnapshot("scene:sc_1", {
    document: { scene_id: "sc_1", content: scenes.sc_1.content, revision: 1, disk_revision: 1, dirty: false },
    indents: [0],
    meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: "sc_1", title: "1화" } },
  });
  const skippedDupCachePut = cachePutCalls === putsBeforeDup;

  await sandbox.BW.offline.saveSnapshot("scene:sc_2", {
    document: { scene_id: "sc_2", content: scenes.sc_2.content, revision: 2, disk_revision: 2, dirty: false },
    indents: [0],
    meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: "sc_2", title: "2화" } },
  });
  await sandbox.BW.offline.saveSnapshot("scene:sc_3", {
    document: { scene_id: "sc_3", content: scenes.sc_3.content, revision: 3, disk_revision: 3, dirty: false },
    indents: [0],
    meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: "sc_3", title: "3화" } },
  });

  // Open sidebar overlay and trigger sc_2 while open_scene RPC is deferred
  deferOpenScene = true;
  byId.workspace.classList.add("overlay-left");
  const p2 = sandbox.BW.editor.openScene("sc_2");
  const overlayClosedImmediately = !byId.workspace.classList.contains("overlay-left");
  const cachedRenderedAt0ms = byId.manuscriptEditor.textContent === scenes.sc_2.content;

  // Rapidly tap sc_3 BEFORE sc_2 RPC resolves; resolve sc_3 then stale sc_2
  const p3 = sandbox.BW.editor.openScene("sc_3");
  pendingOpenResolvers.sc_3();
  await p3;
  pendingOpenResolvers.sc_2();
  await p2;
  const staleIgnored = sandbox.BW.editor.getCurrentSceneId() === "sc_3" && byId.manuscriptEditor.textContent === scenes.sc_3.content;

  sandbox.BW.app.stopServerConnectRetry();
  sandbox.BW.app.stopServerAvailabilityWatch();
  sandbox.BW.editor.stopOfflineWatch();
  sandbox.BW.editor.stopEditLockTimers();

  process.stdout.write(JSON.stringify({
    errors,
    josaDefaultOff,
    androidOpenNoSyncFocus,
    androidOpenDelayedFocus,
    noRenderOnEmptyOpen,
    noRenderDuringComposition,
    noNewlineStripDuringComposition,
    newlineStrippedOnCommit,
    newlineStrippedOnInput,
    androidBookReplaceNoSyncFocus,
    androidBookReplaceDelayedFocus,
    replaceHiddenInitially,
    partialMatchCount1,
    currentHighlight1,
    partialMatchCount2,
    currentHighlight2,
    substringAnnyeongOk,
    nextAfterFreshQueryOk,
    noFocusStealOrSelection,
    replaceExpanded,
    androidReplaceNoSyncFocus,
    androidReplaceDelayedFocus,
    closeClean,
    androidCloseCancelsPendingFocus,
    desktopOpenAutoFocus,
    skippedDupCachePut,
    overlayClosedImmediately,
    cachedRenderedAt0ms,
    staleIgnored,
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "search_and_switch.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Search/switch JS test failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["errors"], [], f"Console errors: {data['errors']}")
            for k, v in data.items():
                if k == "errors":
                    continue
                self.assertTrue(v, f"Assertion '{k}' failed: {data}")


if __name__ == "__main__":
    unittest.main()
