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


if __name__ == "__main__":
    unittest.main()
