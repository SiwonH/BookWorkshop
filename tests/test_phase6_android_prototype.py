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
    assert explor["ok"] is True, explor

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
  BookWorkshopAndroid: {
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
      const b64 = Buffer.from(JSON.stringify(resp), "utf8").toString("base64");
      setTimeout(() => sandbox.BW._onAndroidResultBase64(reqId, b64), 5);
    },
  },
};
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
  const backClosedLoginModal = sandbox.BW.app.handleAndroidBack();
  const loginModalHiddenAfterBack = byId.googleLoginModal.classList.contains("hidden");

  byId.bookModal.classList.remove("hidden");
  const backClosedModal = sandbox.BW.app.handleAndroidBack();
  const modalHiddenAfterBack = byId.bookModal.classList.contains("hidden");

  await byId.focusModeBtn.dispatchEvent({ type: "click" });
  const focusOn = bodyNode.classList.contains("focus-mode") && !byId.mobileFocusExitBtn.classList.contains("hidden");
  const backExitedFocus = sandbox.BW.app.handleAndroidBack();
  const focusOff = !bodyNode.classList.contains("focus-mode") && byId.mobileFocusExitBtn.classList.contains("hidden");

  sandbox.BW._onAndroidImeChanged(true);
  const kbdOpenClassAdded = bodyNode.classList.contains("kbd-open") && !byId.mobileKbdBar.classList.contains("hidden");
  await byId.kbdQuoteBtn.dispatchEvent({ type: "click" });
  await byId.kbdDashBtn.dispatchEvent({ type: "click" });
  await byId.kbdIndentBtn.dispatchEvent({ type: "click" });
  await byId.kbdUndoBtn.dispatchEvent({ type: "click" });
  await byId.kbdLockBtn.dispatchEvent({ type: "click" });
  const kbdLockedOn = sandbox.BW.editor.isManuscriptLocked();
  await byId.kbdLockBtn.dispatchEvent({ type: "click" });
  const kbdLockedOff = !sandbox.BW.editor.isManuscriptLocked();
  sandbox.BW._onAndroidImeChanged(false);
  const kbdOpenClassRemoved = !bodyNode.classList.contains("kbd-open") && byId.mobileKbdBar.classList.contains("hidden");

  sandbox.BW.app.switchView("backup");
  const backReturnedFromBackup = sandbox.BW.app.handleAndroidBack();
  const backToWrite = sandbox.BW.state.activeView === "write";
  const backNothingLeft = sandbox.BW.app.handleAndroidBack();

  process.stdout.write(JSON.stringify({
    errors,
    platform: sandbox.BW.platform,
    hasAndroidBodyClass: bodyNode.classList.contains("platform-android"),
    invoked,
    startupLoginAutoOpened,
    backClosedLoginModal,
    loginModalHiddenAfterBack,
    backClosedModal,
    modalHiddenAfterBack,
    focusOn,
    backExitedFocus,
    focusOff,
    kbdOpenClassAdded,
    kbdLockedOn,
    kbdLockedOff,
    kbdOpenClassRemoved,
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
            self.assertTrue(data["backClosedLoginModal"])
            self.assertTrue(data["loginModalHiddenAfterBack"])
            self.assertTrue(data["backClosedModal"])
            self.assertTrue(data["modalHiddenAfterBack"])
            self.assertTrue(data["focusOn"])
            self.assertTrue(data["backExitedFocus"])
            self.assertTrue(data["focusOff"])
            self.assertTrue(data["kbdOpenClassAdded"])
            self.assertTrue(data["kbdLockedOn"])
            self.assertTrue(data["kbdLockedOff"])
            self.assertTrue(data["kbdOpenClassRemoved"])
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
            ANDROID_DIR / "app" / "src" / "main" / "res" / "xml" / "network_security_config.xml",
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
        self.assertIn('version = "3.10"', app_gradle)
        self.assertIn("client_secret.json", app_gradle)

        main_kt = (
            ANDROID_DIR / "app" / "src" / "main" / "java" / "com" / "bookworkshop" / "android" / "MainActivity.kt"
        ).read_text(encoding="utf-8")
        self.assertIn("WindowInsetsCompat.CONSUMED", main_kt)
        self.assertIn("_onAndroidImeChanged", main_kt)
        self.assertIn("hideKeyboard", main_kt)
        self.assertIn("setSystemBarColor", main_kt)
        self.assertIn("oauth_client_secret.json", main_kt)

        wf_yml = (ROOT_DIR / ".github" / "workflows" / "build-android.yml").read_text(encoding="utf-8")
        self.assertIn("CLIENT_SECRET_JSON", wf_yml)
        self.assertIn("OAUTH_ARG", wf_yml)

        nsc = (ANDROID_DIR / "app" / "src" / "main" / "res" / "xml" / "network_security_config.xml").read_text(encoding="utf-8")
        self.assertIn("timestamp.digicert.com", nsc)
        self.assertIn("127.0.0.1", nsc)


if __name__ == "__main__":
    unittest.main()
