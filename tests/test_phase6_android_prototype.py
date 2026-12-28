"""Phase 6 tests: Android Chaquopy prototype bridge, headless isolation, JS transport, and project XML."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "app" / "web"
ANDROID_DIR = ROOT_DIR / "android"


class TestPhase6AndroidPrototype(unittest.TestCase):
    def test_android_bridge_runs_without_webview_or_docx(self) -> None:
        probe_code = r"""
import json, sys, tempfile
from pathlib import Path

# Simulate Android Chaquopy environment: neither pywebview nor python-docx installed
sys.modules["webview"] = None
sys.modules["docx"] = None
sys.path.insert(0, sys.argv[1])

from app import android_bridge

class FakeBrowserOpener:
    def __init__(self):
        self.urls = []
    def open(self, url):
        self.urls.append(url)
        return True

class FakeChaquopyBrowserOpener:
    def __init__(self):
        self.urls = []
    def __call__(self, *args, **kwargs):
        raise TypeError("MainActivity$AndroidBrowserOpener is not callable because it implements no functional interfaces")
    def open(self, url):
        self.urls.append(url)
        return True

opener = FakeBrowserOpener()
with tempfile.TemporaryDirectory() as tmp:
    init = json.loads(android_bridge.init_android_backend(tmp, opener))
    assert init["ok"] is True, init
    assert init["has_docx"] is False, init
    assert init["platform"] == "android", init

    # Blocked private/excluded methods must fail cleanly
    for bad in ("shutdown", "attach_window", "_lock", "handle_window_closing"):
        r = json.loads(android_bridge.dispatch_api(bad, "[]"))
        assert r["ok"] is False, f"{bad} should be blocked: {r}"

    boot = json.loads(android_bridge.dispatch_api("get_bootstrap", "[]"))
    assert boot["ok"] is True, boot
    assert boot["app_mode"] == "android", boot

    pick = json.loads(android_bridge.dispatch_api("pick_book_folder", "[]"))
    assert pick["ok"] is False, pick

    created = json.loads(android_bridge.dispatch_api("create_book", json.dumps(["", "모바일 테스트", "작가"])))
    assert created["ok"] is True, created
    sid = created["book"]["parts"][0]["chapters"][0]["scenes"][0]["id"]

    opened = json.loads(android_bridge.dispatch_api("open_scene", json.dumps([sid])))
    assert opened["ok"] is True, opened

    op = json.loads(android_bridge.dispatch_api("apply_operation", json.dumps([sid, 0, 0, 0, "안드로이드에서도 \"한글\" 저널이\n기록됩니다."])))
    assert op["ok"] is True, op

    tl = json.loads(android_bridge.dispatch_api("get_scene_timeline", json.dumps([sid, True])))
    assert tl["ok"] is True and tl["stats"]["total_ops"] == 2, tl

    integ = json.loads(android_bridge.dispatch_api("verify_integrity", "[]"))
    assert integ["ok"] is True, integ

    # txt / md / epub export work without python-docx
    exp_ok = json.loads(android_bridge.dispatch_api("export_book", json.dumps([{"formats": ["txt", "md", "epub"]}])))
    assert exp_ok["ok"] is True, exp_ok
    fmts = sorted(f["format"] for f in exp_ok["export"]["files"])
    assert fmts == ["epub", "md", "txt"], fmts

    # docx export reports a clear Korean error
    exp_docx = json.loads(android_bridge.dispatch_api("export_book", json.dumps([{"formats": ["docx"]}])))
    assert exp_docx["ok"] is False and "DOCX" in exp_docx["error"], exp_docx

    # explorer open is safe/non-crashing on non-Windows
    exp_path = exp_ok["export"]["files"][0]["path"]
    explor = json.loads(android_bridge.dispatch_api("open_path_in_explorer", json.dumps([exp_path])))
    assert explor["ok"] is True and explor.get("unsupported") is True, explor

    fl = json.loads(android_bridge.flush_android_backend())
    assert fl["ok"] is True, fl

    sh = json.loads(android_bridge.shutdown_android_backend())
    assert sh["ok"] is True, sh

# Test Method A bundled OAuth secret injection & Chaquopy-style callable proxy with .open()
chaq_opener = FakeChaquopyBrowserOpener()
fake_secret = json.dumps({"installed": {"client_id": "demo-client-id.apps.googleusercontent.com", "client_secret": "demo-secret"}})
with tempfile.TemporaryDirectory() as tmp2:
    init2 = json.loads(android_bridge.init_android_backend(tmp2, chaq_opener, fake_secret))
    assert init2["ok"] is True, init2
    assert init2["oauth_configured"] is True, init2
    assert android_bridge._API_INSTANCE.gdrive_client._browser_opener("https://example.com/auth") is True
    assert chaq_opener.urls == ["https://example.com/auth"], chaq_opener.urls
    boot2 = json.loads(android_bridge.dispatch_api("get_bootstrap", "[]"))
    assert boot2["gdrive_status"]["oauth_configured"] is True, boot2
    assert boot2["gdrive_status"]["signed_in"] is False, boot2
    sh2 = json.loads(android_bridge.shutdown_android_backend())
    assert sh2["ok"] is True, sh2

print(json.dumps({"ok": True, "exported": fmts, "docx_error": exp_docx["error"], "oauth_injected": True}, ensure_ascii=False))
"""
        proc = subprocess.run(
            [sys.executable, "-c", probe_code, str(ROOT_DIR)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, f"Headless Android probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(data["ok"])
        self.assertTrue(data["oauth_injected"])
        self.assertEqual(data["exported"], ["epub", "md", "txt"])

    def test_js_android_bridge_base64_and_back_button(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            return

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        html_ids = sorted(set(re.findall(r'\bid="([^"]+)"', html)))
        has_hidden = {
            m.group(2): ("hidden" in m.group(1).split())
            for m in re.finditer(r'class="([^"]*)"[^>]*id="([^"]+)"', html)
        }
        for m in re.finditer(r'id="([^"]+)"[^>]*class="([^"]*)"', html):
            has_hidden[m.group(1)] = "hidden" in m.group(2).split()
        scripts = re.findall(r'<script\s+(?:defer\s+)?src="([^"]+)"', html)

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
    this.nodeType = 1;
    this.classList = new MockClassList();
    this.dataset = {};
    this.style = { props: {}, setProperty(k, v) { this.props[k] = v; }, removeProperty(k) { delete this.props[k]; } };
    this.listeners = {};
    this.childNodes = [];
    this.textContent = "";
    this.innerHTML = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
  }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  removeEventListener() {}
  async dispatchEvent(e) {
    const fns = this.listeners[e.type] || [];
    for (const fn of fns) await fn({ preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...e });
  }
  appendChild(n) { this.childNodes.push(n); return n; }
  append(...ns) { ns.forEach((n) => this.appendChild(n)); }
  replaceChildren(...ns) { this.childNodes = []; this.append(...ns); }
  remove() {}
  focus() {}
  select() {}
  contains(n) { return n === this; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { top: 0, bottom: 100, left: 0, right: 100, width: 100, height: 100 }; }
}

const byId = {};
const hasHidden = config.hasHidden;
for (const id of config.htmlIds) {
  const el = new MockNode("div", id);
  if (hasHidden[id]) el.classList.add("hidden");
  byId[id] = el;
}

const bodyNode = new MockNode("body");
const documentElement = new MockNode("html");
documentElement.setAttribute = () => {};
documentElement.getAttribute = () => null;
const docListeners = {};
const mockDocument = {
  readyState: "loading",
  visibilityState: "visible",
  documentElement,
  body: bodyNode,
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => new MockNode(tag),
  createTextNode: (t) => ({ nodeType: 3, nodeValue: String(t || "") }),
  createDocumentFragment: () => new MockNode("#frag"),
  createTreeWalker: () => ({ nextNode: () => null }),
  createRange: () => ({ setStart() {}, setEnd() {}, cloneRange() { return this; }, getBoundingClientRect() { return { top: 0, bottom: 20, height: 20, width: 1 }; } }),
  addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
  querySelector: () => null,
  querySelectorAll: () => [],
};

const invoked = [];
let mockLoginShouldFail = false;
let mockPendingCompleteSignedIn = false;
const mockBoot = {
  ok: true,
  app_version: "1.0.2",
  app_mode: "android",
  has_book: true,
  book_dir: "/data/user/0/com.bookworkshop.android/files/books/테스트",
  last_scene_id: "sc_1",
  gdrive_status: { oauth_configured: true, signed_in: false, available: false },
  book: {
    title: "모바일 단행본",
    author: "작가",
    subtitle: "",
    front_matter: {},
    back_matter: {},
    parts: [{
      id: "pt_1", title: "1부", collapsed: false, with_spaces: 10,
      chapters: [{
        id: "ch_1", title: "1장", collapsed: false, with_spaces: 10,
        scenes: [{ id: "sc_1", title: "씬 1", status: "draft", metrics: { with_spaces: 10, without_spaces: 8, lines: 2, paragraphs: 2 } }],
      }],
    }],
    hold_scenes: [],
    totals: { with_spaces: 10, without_spaces: 8 },
  },
  app_state: { theme: "light", palette: "pink", recent_books: [], tsa_enabled: true, github_repo: "", auto_check_updates: false },
  editor_prefs: { source: "global", global: {}, book_override: {}, effective: { font_family: "serif", font_size: 18, line_height: 1.9, indent_mode: "fullwidth", indent_on_enter: true, export_first_line_indent: true } },
  text_transforms: { source: "global", global: [], book_override: [], effective: [] },
  notes_cuts: { free_memos: [], drawer: [] },
};

const errors = [];
let restartInputCount = 0;
function makeAndroidHost(targetBox) {
  return {
    restartInput() {
      restartInputCount += 1;
    },
    invoke(reqId, method, argsJson) {
      invoked.push(method);
      let resp = { ok: true };
      if (method === "get_bootstrap") resp = mockBoot;
      if (method === "open_scene") {
        resp = {
          ok: true,
          document: { scene_id: "sc_1", content: "안드로이드 \"한글\"\n두 번째 줄", revision: 1, disk_revision: 1, dirty: false },
          meta: { location: "tree", part_title: "1부", chapter_title: "1장", scene: { id: "sc_1", title: "씬 1", status: "draft" } },
          indents: [0, 0],
        };
      }
      if (method === "apply_operation") {
        resp = {
          ok: true,
          conflict: false,
          state: { revision: 2, disk_revision: 1, dirty: true, metrics: { with_spaces: 12, without_spaces: 10, lines: 2, paragraphs: 2 } },
        };
      }
      if (method === "login_gdrive") {
        resp = mockLoginShouldFail
          ? { ok: false, error: "OAuth 테스트 오류: invalid_grant" }
          : { ok: true, pending_foreground: true, status: { oauth_configured: true, signed_in: false, available: false } };
      }
      if (method === "complete_pending_gdrive_login") {
        resp = mockPendingCompleteSignedIn
          ? { ok: true, completed: true, pending_foreground: false, status: { oauth_configured: true, signed_in: true, available: true, email: "resume@example.com" } }
          : { ok: true, completed: false, pending_foreground: false, status: { oauth_configured: true, signed_in: false, available: false } };
      }
      if (method === "get_backup_status") {
        resp = {
          ok: true,
          status: {
            oauth_configured: true,
            signed_in: mockPendingCompleteSignedIn,
            available: mockPendingCompleteSignedIn,
            email: mockPendingCompleteSignedIn ? "resume@example.com" : "",
            remote_target: "BookWorkshop_Backup",
            history: [],
          },
          settings: {},
        };
      }
      const b64 = Buffer.from(JSON.stringify(resp), "utf8").toString("base64");
      setTimeout(() => targetBox.current?.BW?._onAndroidResultBase64?.(reqId, b64), 5);
    },
  };
}
const box1 = { current: null };
const sandbox = {
  console: { log() {}, warn() {}, error: (...a) => errors.push(a.join(" ")) },
  document: mockDocument,
  Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 },
  NodeFilter: { SHOW_TEXT: 4 },
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (fn) => { fn(); return 0; },
  matchMedia: () => ({ matches: true, addEventListener() {} }),
  getSelection: () => null,
  atob: globalThis.atob,
  TextDecoder: globalThis.TextDecoder,
  Uint8Array: globalThis.Uint8Array,
  Event: class { constructor(t) { this.type = t; } },
  // Android host ONLY — NO window.pywebview!
  BookWorkshopAndroid: makeAndroidHost(box1),
};
box1.current = sandbox;
sandbox.window = sandbox;
sandbox.window.addEventListener = () => {};
sandbox.window.removeEventListener = () => {};

const ctx = vm.createContext(sandbox);
for (const rel of config.scripts) {
  const code = fs.readFileSync(path.join(config.webDir, rel), "utf8");
  vm.runInContext(code, ctx, { filename: rel });
}

(async () => {
  for (const fn of docListeners["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 520));

  const startupLoginAutoOpened = !byId.googleLoginModal.classList.contains("hidden");

  // Failed login keeps modal open and displays persistent error message
  mockLoginShouldFail = true;
  await byId.startupGoogleLoginBtn.dispatchEvent({ type: "click" });
  const loginErrorShown = !byId.googleLoginErrorBox.classList.contains("hidden") && byId.googleLoginErrorBox.textContent.includes("invalid_grant");
  const loginModalStillOpenAfterFail = !byId.googleLoginModal.classList.contains("hidden");

  // Returning to foreground completes pending login and closes modal
  mockLoginShouldFail = false;
  mockPendingCompleteSignedIn = true;
  for (const fn of docListeners["visibilitychange"] || []) await fn();
  await new Promise((r) => setTimeout(r, 40));
  const resumeCompletedClosedModal = byId.googleLoginModal.classList.contains("hidden");
  const resumeInvoked = invoked.includes("complete_pending_gdrive_login");

  // Re-open login modal to verify Android Back dismissal
  byId.googleLoginModal.classList.remove("hidden");
  const backClosedLoginModal = sandbox.BW.app.handleAndroidBack();
  const loginModalHiddenAfterBack = byId.googleLoginModal.classList.contains("hidden");

  byId.bookModal.classList.remove("hidden");
  const backClosedModal = sandbox.BW.app.handleAndroidBack();
  const modalHiddenAfterBack = byId.bookModal.classList.contains("hidden");

  await byId.focusModeBtn.dispatchEvent({ type: "click" });
  const focusOn = bodyNode.classList.contains("focus-mode") && !byId.mobileFocusExitBtn.classList.contains("hidden");
  const backExitedFocus = sandbox.BW.app.handleAndroidBack();
  const focusOff = !bodyNode.classList.contains("focus-mode") && byId.mobileFocusExitBtn.classList.contains("hidden");

  // Non-manuscript inputs (search/modals/side-sheet inputs) must NOT trigger kbd-open or closeMobileOverlays
  mockDocument.activeElement = byId.searchQueryInput;
  byId.workspace.classList.add("overlay-right");
  sandbox.BW._onAndroidImeChanged(true);
  const nonManuscriptIgnoredKbd =
    !bodyNode.classList.contains("kbd-open") &&
    byId.mobileKbdBar.classList.contains("hidden") &&
    byId.workspace.classList.contains("overlay-right");
  byId.workspace.classList.remove("overlay-right");

  mockDocument.activeElement = byId.manuscriptEditor;
  sandbox.BW._onAndroidImeChanged(true);
  const kbdOpenClassAdded = bodyNode.classList.contains("kbd-open") && !byId.mobileKbdBar.classList.contains("hidden");
  await byId.kbdLockBtn.dispatchEvent({ type: "click" });
  const kbdLockedOff = !sandbox.BW.editor.isManuscriptLocked();
  await byId.kbdQuoteBtn.dispatchEvent({ type: "click" });
  await byId.kbdDashBtn.dispatchEvent({ type: "click" });
  await byId.kbdIndentBtn.dispatchEvent({ type: "click" });
  await byId.kbdUndoBtn.dispatchEvent({ type: "click" });
  await byId.kbdLockBtn.dispatchEvent({ type: "click" });
  const kbdLockedOn = sandbox.BW.editor.isManuscriptLocked();
  sandbox.BW._onAndroidImeChanged(false);
  const kbdOpenClassRemoved = !bodyNode.classList.contains("kbd-open") && byId.mobileKbdBar.classList.contains("hidden");

  // focusin on <input type="text"> triggers Android restartInput once; contenteditable does not
  restartInputCount = 0;
  byId.searchQueryInput.tagName = "INPUT";
  byId.searchQueryInput.type = "text";
  mockDocument.activeElement = byId.searchQueryInput;
  for (const fn of docListeners["focusin"] || []) {
    fn({ type: "focusin", target: byId.searchQueryInput });
  }
  await new Promise((r) => setTimeout(r, 80));
  const restartInputOnTextInput = restartInputCount === 1;

  byId.manuscriptEditor.tagName = "DIV";
  mockDocument.activeElement = byId.manuscriptEditor;
  for (const fn of docListeners["focusin"] || []) {
    fn({ type: "focusin", target: byId.manuscriptEditor });
  }
  await new Promise((r) => setTimeout(r, 80));
  const noRestartInputOnContentEditable = restartInputCount === 1;

  sandbox.BW.app.switchView("backup");
  const backReturnedFromBackup = sandbox.BW.app.handleAndroidBack();
  const backToWrite = sandbox.BW.state.activeView === "write";
  const backNothingLeft = sandbox.BW.app.handleAndroidBack();

  // Cold-start auto-completion test when disk-persisted pending_login exists
  const prevInvokedLen = invoked.length;
  mockBoot.gdrive_status.pending_login = true;
  byId.googleLoginModal.classList.add("hidden");
  const docListeners2 = {};
  const mockDocument2 = { ...mockDocument, addEventListener: (t, fn) => { (docListeners2[t] = docListeners2[t] || []).push(fn); } };
  const box2 = { current: null };
  const sandbox2 = { ...sandbox, document: mockDocument2, BookWorkshopAndroid: makeAndroidHost(box2) };
  delete sandbox2.BW;
  sandbox2.window = sandbox2;
  sandbox2.window.addEventListener = () => {};
  sandbox2.window.removeEventListener = () => {};
  box2.current = sandbox2;
  const ctx2 = vm.createContext(sandbox2);
  for (const rel of config.scripts) {
    const code = fs.readFileSync(path.join(config.webDir, rel), "utf8");
    vm.runInContext(code, ctx2, { filename: rel });
  }
  for (const fn of docListeners2["DOMContentLoaded"] || []) await fn();
  await new Promise((r) => setTimeout(r, 520));
  const startupPendingCompleted = invoked.slice(prevInvokedLen).includes("complete_pending_gdrive_login") && byId.googleLoginModal.classList.contains("hidden");
  mockBoot.gdrive_status.pending_login = false;

  process.stdout.write(JSON.stringify({
    errors,
    platform: sandbox.BW.platform,
    hasAndroidBodyClass: bodyNode.classList.contains("platform-android"),
    invoked,
    startupLoginAutoOpened,
    loginErrorShown,
    loginModalStillOpenAfterFail,
    resumeCompletedClosedModal,
    resumeInvoked,
    startupPendingCompleted,
    backClosedLoginModal,
    loginModalHiddenAfterBack,
    backClosedModal,
    modalHiddenAfterBack,
    focusOn,
    backExitedFocus,
    focusOff,
    nonManuscriptIgnoredKbd,
    kbdOpenClassAdded,
    kbdLockedOn,
    kbdLockedOff,
    kbdOpenClassRemoved,
    restartInputOnTextInput,
    noRestartInputOnContentEditable,
    backReturnedFromBackup,
    backToWrite,
    backNothingLeft,
    editorContent: sandbox.BW.editor.getCurrentSceneId(),
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            js_runner = Path(tmp) / "android_bridge_smoke.js"
            cfg_path.write_text(
                json.dumps({"webDir": str(WEB_DIR), "htmlIds": html_ids, "hasHidden": has_hidden, "scripts": scripts}),
                encoding="utf-8",
            )
            js_runner.write_text(node_script, encoding="utf-8")
            proc = subprocess.run([node_bin, str(js_runner), str(cfg_path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"Android JS bridge runner failed:\n{proc.stderr}\n{proc.stdout}")
            data = json.loads(proc.stdout)
            self.assertEqual(data["errors"], [], f"Console errors on Android bridge: {data['errors']}")
            self.assertEqual(data["platform"], "android")
            self.assertTrue(data["hasAndroidBodyClass"])
            self.assertIn("get_bootstrap", data["invoked"])
            self.assertIn("open_scene", data["invoked"])
            self.assertEqual(data["editorContent"], "sc_1")
            self.assertTrue(data["startupLoginAutoOpened"])
            self.assertTrue(data["loginErrorShown"])
            self.assertTrue(data["loginModalStillOpenAfterFail"])
            self.assertTrue(data["resumeCompletedClosedModal"])
            self.assertTrue(data["resumeInvoked"])
            self.assertTrue(data["startupPendingCompleted"])
            self.assertTrue(data["backClosedLoginModal"])
            self.assertTrue(data["loginModalHiddenAfterBack"])
            self.assertTrue(data["backClosedModal"])
            self.assertTrue(data["modalHiddenAfterBack"])
            self.assertTrue(data["focusOn"])
            self.assertTrue(data["backExitedFocus"])
            self.assertTrue(data["focusOff"])
            self.assertTrue(data["nonManuscriptIgnoredKbd"])
            self.assertTrue(data["kbdOpenClassAdded"])
            self.assertTrue(data["kbdLockedOn"])
            self.assertTrue(data["kbdLockedOff"])
            self.assertTrue(data["kbdOpenClassRemoved"])
            self.assertTrue(data["restartInputOnTextInput"])
            self.assertTrue(data["noRestartInputOnContentEditable"])
            self.assertTrue(data["backReturnedFromBackup"])
            self.assertTrue(data["backToWrite"])
            self.assertFalse(data["backNothingLeft"])

    def test_android_project_structure_and_xml_validity(self) -> None:
        required_files = [
            ANDROID_DIR / "settings.gradle.kts",
            ANDROID_DIR / "build.gradle.kts",
            ANDROID_DIR / "gradle.properties",
            ANDROID_DIR / "gradle" / "wrapper" / "gradle-wrapper.properties",
            ANDROID_DIR / "app" / "build.gradle.kts",
            ANDROID_DIR / "app" / "proguard-rules.pro",
            ANDROID_DIR / "app" / "src" / "main" / "AndroidManifest.xml",
            ANDROID_DIR / "app" / "src" / "main" / "java" / "com" / "bookworkshop" / "android" / "MainActivity.kt",
            ANDROID_DIR / "app" / "src" / "main" / "java" / "com" / "bookworkshop" / "android" / "OAuthReturnActivity.kt",
            ANDROID_DIR / "app" / "src" / "main" / "res" / "xml" / "network_security_config.xml",
            ANDROID_DIR / "app" / "src" / "main" / "res" / "xml" / "file_paths.xml",
            ANDROID_DIR / "app" / "src" / "main" / "res" / "values" / "strings.xml",
            ANDROID_DIR / "app" / "src" / "main" / "res" / "values" / "styles.xml",
            ANDROID_DIR / "app" / "src" / "main" / "res" / "drawable" / "ic_launcher_background.xml",
            ANDROID_DIR / "app" / "src" / "main" / "res" / "drawable" / "ic_launcher_foreground.xml",
            ANDROID_DIR / "app" / "src" / "main" / "res" / "mipmap-anydpi-v26" / "ic_launcher.xml",
            ANDROID_DIR / "README.md",
            ROOT_DIR / ".github" / "workflows" / "build-android.yml",
        ]
        for fpath in required_files:
            self.assertTrue(fpath.is_file(), f"Missing Android project file: {fpath}")

        # Parse every XML file cleanly
        xml_files = list(ANDROID_DIR.rglob("*.xml"))
        self.assertGreaterEqual(len(xml_files), 7)
        for xf in xml_files:
            ET.parse(xf)

        app_gradle = (ANDROID_DIR / "app" / "build.gradle.kts").read_text(encoding="utf-8")
        self.assertIn("syncBookWorkshopPython", app_gradle)
        self.assertIn("syncBookWorkshopWebAssets", app_gradle)
        self.assertIn("prepareAndroidOAuthAsset", app_gradle)
        self.assertIn("BUNDLED_APP_VERSION", app_gradle)
        self.assertIn("ANDROID_VERSION_CODE", app_gradle)
        self.assertIn("debugKeystoreFile", app_gradle)
        self.assertIn("val androidBuildVersionCode = 12", app_gradle)
        self.assertIn('version = "3.10"', app_gradle)
        self.assertIn("client_secret.json", app_gradle)

        manifest_xml = (ANDROID_DIR / "app" / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertIn("REQUEST_INSTALL_PACKAGES", manifest_xml)
        self.assertIn("androidx.core.content.FileProvider", manifest_xml)
        self.assertIn("OAuthReturnActivity", manifest_xml)
        self.assertIn("bookworkshop", manifest_xml)
        self.assertIn("oauth-return", manifest_xml)
        self.assertIn("singleTop", manifest_xml)
        self.assertIn("keyboard|keyboardHidden", manifest_xml)
        self.assertIn("smallestScreenSize", manifest_xml)

        oauth_kt = (
            ANDROID_DIR / "app" / "src" / "main" / "java" / "com" / "bookworkshop" / "android" / "OAuthReturnActivity.kt"
        ).read_text(encoding="utf-8")
        self.assertIn("FLAG_ACTIVITY_CLEAR_TOP", oauth_kt)
        self.assertIn("FLAG_ACTIVITY_SINGLE_TOP", oauth_kt)

        main_kt = (
            ANDROID_DIR / "app" / "src" / "main" / "java" / "com" / "bookworkshop" / "android" / "MainActivity.kt"
        ).read_text(encoding="utf-8")
        self.assertIn("WindowInsetsCompat.CONSUMED", main_kt)
        self.assertIn("_onAndroidImeChanged", main_kt)
        self.assertIn("hideKeyboard", main_kt)
        self.assertIn("setSystemBarColor", main_kt)
        self.assertIn("oauth_client_secret.json", main_kt)
        self.assertIn("InternalStoragePathHandler", main_kt)
        self.assertIn("AndroidAppUpdater", main_kt)
        self.assertIn("BuildConfig.BUNDLED_APP_VERSION", main_kt)
        self.assertIn("onNewIntent", main_kt)
        self.assertIn("onResume", main_kt)
        self.assertIn("ACTION_OAUTH_RETURN", main_kt)
        self.assertIn("syncGdriveAuthOnResume", main_kt)
        self.assertIn("fun restartInput()", main_kt)
        self.assertIn("imm?.restartInput", main_kt)
        self.assertIn("removeView(loadingView)", main_kt)
        self.assertIn("setSupportZoom(false)", main_kt)
        self.assertIn("requestFocus(View.FOCUS_DOWN)", main_kt)
        self.assertIn("setWebContentsDebuggingEnabled", main_kt)

        wf_yml = (ROOT_DIR / ".github" / "workflows" / "build-android.yml").read_text(encoding="utf-8")
        self.assertIn("CLIENT_SECRET_JSON", wf_yml)
        self.assertIn("ANDROID_KEYSTORE_BASE64", wf_yml)
        self.assertIn("OAUTH_ARG", wf_yml)
        self.assertIn("KEYSTORE_ARG", wf_yml)

        nsc = (ANDROID_DIR / "app" / "src" / "main" / "res" / "xml" / "network_security_config.xml").read_text(encoding="utf-8")
        self.assertIn("timestamp.digicert.com", nsc)
        self.assertIn("127.0.0.1", nsc)

        strings_xml = (ANDROID_DIR / "app" / "src" / "main" / "res" / "values" / "strings.xml").read_text(encoding="utf-8")
        self.assertIn(">Leonor<", strings_xml)
        launcher_xml = (ANDROID_DIR / "app" / "src" / "main" / "res" / "mipmap-anydpi-v26" / "ic_launcher.xml").read_text(encoding="utf-8")
        self.assertIn("@mipmap/ic_launcher_foreground", launcher_xml)
        self.assertTrue((ANDROID_DIR / "app" / "src" / "main" / "res" / "mipmap-xxxhdpi" / "ic_launcher_foreground.png").is_file())
        self.assertTrue((ANDROID_DIR / "app" / "src" / "main" / "res" / "mipmap-xxxhdpi" / "ic_launcher.png").is_file())
        self.assertTrue((WEB_DIR / "icon.ico").is_file())
        self.assertTrue((WEB_DIR / "icon.png").is_file())

    def test_android_hybrid_ab_updater_selection_and_apk_staging(self) -> None:
        if str(ROOT_DIR) not in sys.path:
            sys.path.insert(0, str(ROOT_DIR))
        import zipfile
        from unittest.mock import patch
        from app import android_bridge
        from app.updater import (
            build_app_bundle_zip,
            check_github_update,
            download_and_stage_apk,
        )

        def make_release(tag: str, body: str, *, with_bundle: bool = True, with_apk: bool = True) -> dict:
            assets = []
            if with_bundle:
                assets.append({
                    "name": "app_bundle.zip",
                    "size": 153600,
                    "browser_download_url": f"https://example.com/{tag}/app_bundle.zip",
                })
            if with_apk:
                assets.append({
                    "name": "BookWorkshop-android-debug.apk",
                    "size": 32000000,
                    "browser_download_url": f"https://example.com/{tag}/BookWorkshop-android-debug.apk",
                })
            return {"tag_name": tag, "body": body, "assets": assets}

        # Mode A: no android_min_code -> selects lightweight bundle
        res_a = check_github_update(
            "SiwonH/BookWorkshop",
            "1.0.3",
            platform="android",
            android_version_code=4,
            fetcher=lambda _u, _t: make_release("v1.0.4", "UI 개선"),
        )
        self.assertTrue(res_a["ok"] and res_a["has_update"])
        self.assertEqual(res_a["update_type"], "bundle")

        # Mode A when android_min_code <= current APK versionCode
        res_a2 = check_github_update(
            "SiwonH/BookWorkshop",
            "1.0.3",
            platform="android",
            android_version_code=4,
            fetcher=lambda _u, _t: make_release("v1.0.4", "android_min_code: 4"),
        )
        self.assertTrue(res_a2["has_update"])
        self.assertEqual(res_a2["update_type"], "bundle")

        # Mode B: android_min_code > current APK versionCode -> auto-switches to APK even on same version tag
        res_b = check_github_update(
            "SiwonH/BookWorkshop",
            "1.0.3",
            platform="android",
            android_version_code=4,
            fetcher=lambda _u, _t: make_release("v1.0.3", "네이티브 수정\nandroid_min_code: 5"),
        )
        self.assertTrue(res_b["has_update"])
        self.assertEqual(res_b["update_type"], "apk")
        self.assertEqual(res_b["required_android_code"], 5)

        # Incompatible bundle guard: required code higher, but APK asset missing -> refuse broken bundle
        res_guard = check_github_update(
            "SiwonH/BookWorkshop",
            "1.0.3",
            platform="android",
            android_version_code=4,
            fetcher=lambda _u, _t: make_release("v1.0.4", "android_min_code: 5", with_apk=False),
        )
        self.assertFalse(res_guard["has_update"])

        # APK-only release fallback
        res_apk_only = check_github_update(
            "SiwonH/BookWorkshop",
            "1.0.3",
            platform="android",
            android_version_code=4,
            fetcher=lambda _u, _t: make_release("v1.0.4", "", with_bundle=False, with_apk=True),
        )
        self.assertTrue(res_apk_only["has_update"])
        self.assertEqual(res_apk_only["update_type"], "apk")

        # download_and_stage_apk validation
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            valid_apk_src = tmp_dir / "src_valid.apk"
            with zipfile.ZipFile(valid_apk_src, "w") as zf:
                zf.writestr("AndroidManifest.xml", b"manifest")
                zf.writestr("classes.dex", b"0" * 4096)

            out_apk = tmp_dir / "updates" / "out.apk"
            staged = download_and_stage_apk(
                "https://example.com/app.apk",
                out_apk,
                min_size=100,
                downloader=lambda _u, dest, _t: dest.write_bytes(valid_apk_src.read_bytes()),
            )
            self.assertTrue(staged["ok"] and out_apk.is_file())

            with self.assertRaises(ValueError):
                download_and_stage_apk("http://example.com/app.apk", out_apk, min_size=10)

            bad_zip = tmp_dir / "bad.apk"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("not_manifest.txt", b"x" * 256)
            with self.assertRaises(RuntimeError):
                download_and_stage_apk(
                    "https://example.com/bad.apk",
                    tmp_dir / "updates" / "bad_out.apk",
                    min_size=10,
                    downloader=lambda _u, dest, _t: dest.write_bytes(bad_zip.read_bytes()),
                )

        # End-to-end Chaquopy-style callable updater proxy in android_bridge (Mode A & Mode B)
        class FakeChaquopyUpdater:
            def __init__(self, apk_status: str = "launched") -> None:
                self.restarted = 0
                self.installed_apks: list[str] = []
                self.apk_status = apk_status

            def __call__(self, *args, **kwargs):
                raise TypeError("AndroidAppUpdater is not callable because it implements no functional interfaces")

            def restartApp(self) -> bool:
                self.restarted += 1
                return True

            def installApk(self, path: str) -> str:
                self.installed_apks.append(path)
                return self.apk_status

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            bundle_zip = tmp_dir / "app_bundle.zip"
            build_app_bundle_zip(ROOT_DIR / "app", bundle_zip, version="1.0.4")
            fake_apk_file = tmp_dir / "fake.apk"
            with zipfile.ZipFile(fake_apk_file, "w") as zf:
                zf.writestr("AndroidManifest.xml", b"manifest")
                zf.writestr("classes.dex", b"1" * 2048)

            updater = FakeChaquopyUpdater(apk_status="needs_permission")
            try:
                init_res = json.loads(
                    android_bridge.init_android_backend(str(tmp_dir / "app_files"), None, None, updater, 4)
                )
                self.assertTrue(init_res["ok"])
                self.assertEqual(init_res["android_version_code"], 4)

                # Mode A: bundle install & restartApp()
                with patch(
                    "app.main.check_github_update",
                    return_value={
                        "ok": True,
                        "has_update": True,
                        "update_type": "bundle",
                        "latest_version": "1.0.4",
                        "download_url": "https://example.com/app_bundle.zip",
                        "bundle_download_url": "https://example.com/app_bundle.zip",
                    },
                ), patch(
                    "app.updater._default_binary_downloader",
                    side_effect=lambda _u, dest, _t: dest.write_bytes(bundle_zip.read_bytes()),
                ):
                    r_a = json.loads(android_bridge.dispatch_api("install_app_update", "[]"))
                self.assertTrue(r_a["ok"] and r_a["restarting"], r_a)
                self.assertEqual(updater.restarted, 1)
                self.assertTrue((tmp_dir / "app_files" / "global" / "bundles" / "active.json").is_file())

                # Mode B: needs_permission then launched
                with patch(
                    "app.main.check_github_update",
                    return_value={
                        "ok": True,
                        "has_update": True,
                        "update_type": "apk",
                        "latest_version": "1.0.4",
                        "download_url": "https://example.com/app.apk",
                        "apk_download_url": "https://example.com/app.apk",
                    },
                ), patch(
                    "app.main.download_and_stage_apk",
                    side_effect=lambda url, dest, **kw: download_and_stage_apk(
                        url,
                        dest,
                        min_size=100,
                        downloader=lambda _u, p, _t: p.write_bytes(fake_apk_file.read_bytes()),
                    ),
                ):
                    r_perm = json.loads(android_bridge.dispatch_api("install_app_update", "[]"))
                    self.assertTrue(r_perm["ok"] and r_perm["needs_install_permission"], r_perm)
                    updater.apk_status = "launched"
                    r_launch = json.loads(android_bridge.dispatch_api("install_app_update", "[]"))
                    self.assertTrue(r_launch["ok"] and r_launch["apk_installer_launched"], r_launch)
                    self.assertEqual(len(updater.installed_apks), 2)
            finally:
                android_bridge.shutdown_android_backend()


if __name__ == "__main__":
    unittest.main()
