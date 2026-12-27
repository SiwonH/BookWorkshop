/* BookWorkshop Lite — PyWebView js_api Bridge & Shared Utilities */
"use strict";

(function () {
  const BW = (window.BW = window.BW || {});

  BW.state = {
    hasBook: false,
    bookDir: "",
    book: null,
    appState: { theme: "light", palette: "pink", recent_books: [], tsa_enabled: true },
    editorPrefs: null,
    textTransforms: null,
    notesCuts: { free_memos: [], drawer: [] },
    activeSceneId: null,
    activeChapterContinuousId: null,
    activeView: "write",
  };

  function $(id) {
    return document.getElementById(id);
  }

  function codePoints(text) {
    return Array.from(String(text || ""));
  }

  function diffStrings(previous, next) {
    const before = codePoints(previous);
    const after = codePoints(next);
    let prefix = 0;
    const maxPrefix = Math.min(before.length, after.length);
    while (prefix < maxPrefix && before[prefix] === after[prefix]) prefix += 1;
    let suffix = 0;
    while (
      suffix < before.length - prefix &&
      suffix < after.length - prefix &&
      before[before.length - 1 - suffix] === after[after.length - 1 - suffix]
    ) {
      suffix += 1;
    }
    return {
      start_offset: prefix,
      delete_count: before.length - prefix - suffix,
      insert_text: after.slice(prefix, after.length - suffix).join(""),
    };
  }

  function countMetrics(text) {
    const norm = String(text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    if (!norm) {
      return { with_spaces: 0, without_spaces: 0, lines: 0, paragraphs: 0 };
    }
    const withoutSpaces = codePoints(norm.replace(/[ \t\r\n\u00a0\u3000]/g, "")).length;
    const rawLines = norm.split("\n");
    let paragraphs = 0;
    for (const ln of rawLines) {
      if (ln.trim()) paragraphs += 1;
    }
    return {
      with_spaces: codePoints(norm).length,
      without_spaces: withoutSpaces,
      lines: rawLines.length,
      paragraphs,
    };
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  function formatNumber(n) {
    return Number(n || 0).toLocaleString("ko-KR");
  }

  function formatRelativeTime(iso) {
    if (!iso) return "";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return String(iso);
    const diffSec = Math.floor((Date.now() - dt.getTime()) / 1000);
    if (diffSec < 60) return "방금 전";
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)}분 전`;
    if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}시간 전`;
    return dt.toLocaleDateString("ko-KR");
  }

  function showToast(message, kind = "info") {
    const container = $("toastContainer");
    if (!container) return;
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = String(message || "");
    container.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 3200);
  }

  const androidPending = new Map();
  let androidSeq = 0;
  const androidShellPending = new Map();
  let androidShellSeq = 0;

  function isAndroidHost() {
    return Boolean(
      window.BookWorkshopAndroid &&
      typeof window.BookWorkshopAndroid.invoke === "function"
    );
  }

  function isAndroidShell() {
    return Boolean(
      window.BookWorkshopAndroidShell &&
      typeof window.BookWorkshopAndroidShell.setServerConfig === "function"
    );
  }

  function isDesktopShell() {
    return Boolean(
      window.pywebview &&
      window.pywebview.api &&
      typeof window.pywebview.api.switch_to_local_mode === "function"
    );
  }

  function isWebServerHost() {
    if (isAndroidHost()) return false;
    const loc = typeof window.location === "object" ? window.location : null;
    if (!loc || (loc.protocol !== "http:" && loc.protocol !== "https:")) return false;
    if (loc.hostname === "appassets.androidplatform.net") return false;
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.get_bootstrap === "function") {
      return false;
    }
    return true;
  }

  let memClientId = "";
  function getDeviceId() {
    try {
      if (typeof localStorage !== "undefined" && localStorage) {
        let existing = localStorage.getItem("bw_client_id");
        if (!existing) {
          const rand = (typeof crypto !== "undefined" && crypto.randomUUID)
            ? crypto.randomUUID()
            : `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
          existing = `bw_${rand}`;
          localStorage.setItem("bw_client_id", existing);
        }
        return existing;
      }
    } catch (_err) {
      // Fallback to in-memory ID below
    }
    if (!memClientId) {
      memClientId = `bw_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
    }
    return memClientId;
  }

  function getDeviceLabel() {
    if (isAndroidHost() || isAndroidShell()) return "Android 앱";
    if (isDesktopShell()) return "PC 앱 (Windows)";
    const ua = String((typeof navigator !== "undefined" && navigator.userAgent) || "").toLowerCase();
    if (ua.includes("android")) return "Android 브라우저";
    if (ua.includes("iphone") || ua.includes("ipad") || ua.includes("ipod")) return "iOS 브라우저";
    if (ua.includes("windows")) return "Windows 브라우저";
    if (ua.includes("macintosh") || ua.includes("mac os")) return "macOS 브라우저";
    return "웹 브라우저";
  }

  BW.device = {
    getId: getDeviceId,
    getLabel: getDeviceLabel,
  };

  BW.shell = {
    isAndroidShell,
    isDesktopShell,
    async getInfo() {
      if (isAndroidShell()) {
        try {
          const raw = window.BookWorkshopAndroidShell.getShellInfo();
          const parsed = JSON.parse(String(raw || "{}"));
          return { ok: true, kind: "android", ...parsed };
        } catch (_err) {
          return { ok: true, kind: "android", client_mode: isWebServerHost() ? "server" : "local", server_url: "" };
        }
      }
      if (isDesktopShell()) {
        try {
          const info = await window.pywebview.api.get_shell_info();
          return { ok: true, kind: "desktop", ...(info || {}) };
        } catch (_err) {
          return { ok: true, kind: "desktop", client_mode: "server", server_url: "" };
        }
      }
      if (isAndroidHost()) {
        return {
          ok: true,
          kind: "android",
          client_mode: "local",
          server_url: BW.state.appState?.server_url || "",
        };
      }
      if (!isWebServerHost()) {
        return {
          ok: true,
          kind: "desktop",
          client_mode: "local",
          server_url: BW.state.appState?.server_url || "",
        };
      }
      return {
        ok: true,
        kind: "browser",
        client_mode: isWebServerHost() ? "server" : "local",
        server_url: "",
      };
    },
    async setServerConfig(mode, url = "") {
      if (isAndroidShell()) {
        try {
          return { ok: Boolean(window.BookWorkshopAndroidShell.setServerConfig(String(mode || "local"), String(url || ""))) };
        } catch (err) {
          return { ok: false, error: err && err.message ? err.message : String(err) };
        }
      }
      if (isDesktopShell()) {
        try {
          if (String(mode) === "local") {
            return await window.pywebview.api.switch_to_local_mode();
          }
          return await window.pywebview.api.set_server_url(String(url || ""));
        } catch (err) {
          return { ok: false, error: err && err.message ? err.message : String(err) };
        }
      }
      return { ok: false, error: "네이티브 앱 환경에서만 전환할 수 있습니다." };
    },
    async switchToLocalMode(pullGdrive = false) {
      const wantPull = Boolean(pullGdrive);
      if (isAndroidShell()) {
        try {
          if (wantPull && typeof window.BookWorkshopAndroidShell.switchToLocalModeWithGdrivePull === "function") {
            return { ok: Boolean(window.BookWorkshopAndroidShell.switchToLocalModeWithGdrivePull()) };
          }
          return { ok: Boolean(window.BookWorkshopAndroidShell.switchToLocalMode()) };
        } catch (err) {
          return { ok: false, error: err && err.message ? err.message : String(err) };
        }
      }
      if (isDesktopShell()) {
        if (wantPull) {
          try {
            return await window.pywebview.api.switch_to_local_mode(true);
          } catch (_err) {
            try {
              return await window.pywebview.api.switch_to_local_mode();
            } catch (err2) {
              return { ok: false, error: err2 && err2.message ? err2.message : String(err2) };
            }
          }
        }
        try {
          return await window.pywebview.api.switch_to_local_mode();
        } catch (err) {
          return { ok: false, error: err && err.message ? err.message : String(err) };
        }
      }
      return { ok: false, error: "네이티브 앱 환경에서만 전환할 수 있습니다." };
    },
    async openExternalUrl(url) {
      const target = String(url || "").trim();
      if (!target) return { ok: false, error: "열 수 있는 URL이 없습니다." };
      if (isDesktopShell() && typeof window.pywebview.api.open_external_url === "function") {
        try {
          return await window.pywebview.api.open_external_url(target);
        } catch (_err) {
          // Fall through to window.open below
        }
      }
      if (typeof window.open === "function") {
        window.open(target, "_blank", "noopener");
        return { ok: true };
      }
      return { ok: false, error: "외부 브라우저를 열 수 없습니다. 링크를 복사해 직접 열어 주세요." };
    },
    hasShellUpdater() {
      return Boolean(
        (isDesktopShell() &&
          typeof window.pywebview.api.check_shell_update === "function" &&
          typeof window.pywebview.api.install_shell_update === "function") ||
        (isAndroidShell() &&
          typeof window.BookWorkshopAndroidShell.checkShellUpdateAsync === "function" &&
          typeof window.BookWorkshopAndroidShell.installShellUpdateAsync === "function")
      );
    },
    async checkShellUpdate(repo = "") {
      if (isDesktopShell() && typeof window.pywebview.api.check_shell_update === "function") {
        try {
          return await window.pywebview.api.check_shell_update(String(repo || ""));
        } catch (err) {
          return { ok: false, error: err && err.message ? err.message : String(err) };
        }
      }
      if (isAndroidShell() && typeof window.BookWorkshopAndroidShell.checkShellUpdateAsync === "function") {
        return invokeAndroidShellAsync("checkShellUpdateAsync", String(repo || ""), 60000);
      }
      return { ok: false, error: "네이티브 셸 업데이터를 지원하지 않습니다." };
    },
    async installShellUpdate(repo = "", apkUrl = "") {
      if (isDesktopShell() && typeof window.pywebview.api.install_shell_update === "function") {
        try {
          return await window.pywebview.api.install_shell_update(String(repo || ""));
        } catch (err) {
          return { ok: false, error: err && err.message ? err.message : String(err) };
        }
      }
      if (isAndroidShell() && typeof window.BookWorkshopAndroidShell.installShellUpdateAsync === "function") {
        return invokeAndroidShellAsync("installShellUpdateAsync", String(apkUrl || ""), 210000);
      }
      return { ok: false, error: "네이티브 셸 업데이터를 지원하지 않습니다." };
    },
  };

  function triggerBrowserDownload(url, filename = "") {
    try {
      if (typeof document === "undefined" || !url) return false;
      const a = document.createElement("a");
      a.href = String(url);
      if (filename) a.download = String(filename);
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      setTimeout(() => {
        try { a.remove(); } catch (_err) {}
      }, 200);
      return true;
    } catch (_err) {
      return false;
    }
  }

  async function invokeWebServerApi(method, args) {
    if (typeof fetch !== "function") {
      return { ok: false, network_error: true, error: "fetch API를 사용할 수 없는 환경입니다." };
    }
    try {
      const resp = await fetch("/api/call", {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ method: String(method), args: Array.isArray(args) ? args : [] }),
      });
      if (resp.status === 401) {
        try {
          if (window.location && typeof window.location.replace === "function") {
            window.location.replace("/login");
          }
        } catch (_err) {}
        return { ok: false, auth_required: true, error: "로그인이 필요합니다." };
      }
      const parsed = await resp.json().catch(() => null);
      if (!parsed || typeof parsed !== "object") {
        return { ok: false, error: `서버 응답 오류 (HTTP ${resp.status})` };
      }
      if (method === "open_path_in_explorer" && parsed.ok && parsed.download_url) {
        triggerBrowserDownload(parsed.download_url, parsed.filename || "");
      }
      return parsed;
    } catch (_err) {
      return {
        ok: false,
        network_error: true,
        error: "서버에 연결할 수 없습니다 (오프라인 상태).",
      };
    }
  }

  function decodeBase64Utf8(b64) {
    const bin = atob(String(b64 || ""));
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) {
      bytes[i] = bin.charCodeAt(i);
    }
    if (typeof TextDecoder === "function") {
      return new TextDecoder("utf-8").decode(bytes);
    }
    let esc = "";
    for (let i = 0; i < bytes.length; i += 1) {
      esc += `%${bytes[i].toString(16).padStart(2, "0")}`;
    }
    return decodeURIComponent(esc);
  }

  function resolveAndroidRequest(reqId, rawJson) {
    const entry = androidPending.get(reqId);
    if (!entry) return;
    androidPending.delete(reqId);
    clearTimeout(entry.timer);
    try {
      const parsed = JSON.parse(String(rawJson || "{}"));
      entry.resolve(parsed && typeof parsed === "object" ? parsed : { ok: true, value: parsed });
    } catch (err) {
      entry.resolve({ ok: false, error: `응답 파싱 오류: ${err && err.message ? err.message : err}` });
    }
  }

  const LONG_ANDROID_METHODS = new Set([
    "login_gdrive",
    "run_gdrive_backup",
    "pull_remote_into_current",
    "restore_remote_book",
    "export_book",
    "export_book_proof_bundle",
    "export_book_zip",
    "install_app_update",
  ]);

  function invokeAndroidShellAsync(fnName, arg, timeoutMs) {
    return new Promise((resolve) => {
      const reqId = `shell_${++androidShellSeq}`;
      const timer = setTimeout(() => {
        if (!androidShellPending.has(reqId)) return;
        androidShellPending.delete(reqId);
        resolve({ ok: false, error: `셸 요청 시간이 초과되었습니다: ${fnName}` });
      }, timeoutMs || 60000);
      androidShellPending.set(reqId, { resolve, timer });
      try {
        window.BookWorkshopAndroidShell[fnName](reqId, String(arg || ""));
      } catch (err) {
        androidShellPending.delete(reqId);
        clearTimeout(timer);
        resolve({ ok: false, error: err && err.message ? err.message : String(err) });
      }
    });
  }

  function resolveAndroidShellRequest(reqId, rawJson) {
    const entry = androidShellPending.get(reqId);
    if (!entry) return;
    androidShellPending.delete(reqId);
    clearTimeout(entry.timer);
    try {
      const parsed = JSON.parse(String(rawJson || "{}"));
      entry.resolve(parsed && typeof parsed === "object" ? parsed : { ok: true, value: parsed });
    } catch (err) {
      entry.resolve({ ok: false, error: `응답 파싱 오류: ${err && err.message ? err.message : err}` });
    }
  }

  function invokeAndroidApi(method, args) {
    return new Promise((resolve) => {
      const reqId = `req_${++androidSeq}`;
      const timeoutMs = LONG_ANDROID_METHODS.has(String(method)) ? 210000 : 60000;
      const timer = setTimeout(() => {
        if (!androidPending.has(reqId)) return;
        androidPending.delete(reqId);
        resolve({ ok: false, error: `요청 시간이 초과되었습니다: ${method}` });
      }, timeoutMs);
      androidPending.set(reqId, { resolve, timer });
      try {
        window.BookWorkshopAndroid.invoke(reqId, String(method), JSON.stringify(args));
      } catch (err) {
        androidPending.delete(reqId);
        clearTimeout(timer);
        resolve({ ok: false, error: err && err.message ? err.message : String(err) });
      }
    });
  }

  BW.platform = isAndroidHost() ? "android" : (isWebServerHost() ? "web" : "desktop");
  if (isAndroidHost() && typeof document !== "undefined" && document.body && document.body.classList) {
    document.body.classList.add("platform-android");
  } else if (BW.platform === "web" && typeof document !== "undefined" && document.body && document.body.classList) {
    document.body.classList.add("platform-web");
    if (isAndroidShell()) {
      document.body.classList.add("platform-android", "platform-android-shell");
    }
  }
  if (BW.platform === "web" && typeof window.addEventListener === "function" && typeof navigator !== "undefined" && navigator.serviceWorker && typeof navigator.serviceWorker.register === "function") {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register("sw.js").catch(() => {});
    });
  }
  if (typeof window.addEventListener === "function") {
    window.addEventListener("pywebviewready", () => {
      try {
        BW.backup?.refreshServerConnectionUi?.();
        if (
          BW.platform === "web" &&
          BW.state.appState?.auto_check_updates &&
          BW.state.appState?.github_repo &&
          BW.shell?.hasShellUpdater?.()
        ) {
          BW.backup?.checkForUpdates?.(true);
        }
      } catch (_err) {}
    });
  }
  BW._onAndroidResult = (reqId, jsonStr) => resolveAndroidRequest(reqId, jsonStr);
  BW._onAndroidImeChanged = (isOpen) => {
    try {
      BW.app?.setMobileKeyboardOpen?.(Boolean(isOpen));
    } catch (_err) {
      // Ignore transient IME events before app init
    }
  };
  BW.android = {
    hideKeyboard() {
      try {
        if (window.BookWorkshopAndroid?.hideKeyboard) {
          window.BookWorkshopAndroid.hideKeyboard();
        } else {
          window.BookWorkshopAndroidShell?.hideKeyboard?.();
        }
      } catch (_err) {
        // Ignore on desktop or older WebViews
      }
    },
    setSystemBarColor(hex, isDark) {
      try {
        if (window.BookWorkshopAndroid?.setSystemBarColor) {
          window.BookWorkshopAndroid.setSystemBarColor(String(hex || ""), Boolean(isDark));
        } else {
          window.BookWorkshopAndroidShell?.setSystemBarColor?.(String(hex || ""), Boolean(isDark));
        }
      } catch (_err) {
        // Ignore on desktop or older WebViews
      }
    },
  };
  BW._onAndroidResultBase64 = (reqId, b64) => {
    try {
      resolveAndroidRequest(reqId, decodeBase64Utf8(b64));
    } catch (err) {
      const entry = androidPending.get(reqId);
      if (entry) {
        androidPending.delete(reqId);
        clearTimeout(entry.timer);
        entry.resolve({ ok: false, error: `Base64 디코딩 오류: ${err && err.message ? err.message : err}` });
      }
    }
  };
  BW._onAndroidShellResultBase64 = (reqId, b64) => {
    try {
      resolveAndroidShellRequest(reqId, decodeBase64Utf8(b64));
    } catch (err) {
      const entry = androidShellPending.get(reqId);
      if (entry) {
        androidShellPending.delete(reqId);
        clearTimeout(entry.timer);
        entry.resolve({ ok: false, error: `Base64 디코딩 오류: ${err && err.message ? err.message : err}` });
      }
    }
  };

  function isBridgeReady() {
    if (isAndroidHost()) {
      BW.platform = "android";
      return true;
    }
    if (isWebServerHost()) {
      BW.platform = "web";
      return true;
    }
    return Boolean(
      window.pywebview &&
      window.pywebview.api &&
      typeof window.pywebview.api.get_bootstrap === "function"
    );
  }

  function waitForBridge() {
    if (isAndroidHost()) {
      BW.platform = "android";
      if (typeof document !== "undefined" && document.body && document.body.classList) {
        document.body.classList.add("platform-android");
      }
      return Promise.resolve({ __android: true });
    }
    if (isWebServerHost()) {
      BW.platform = "web";
      if (typeof document !== "undefined" && document.body && document.body.classList) {
        document.body.classList.add("platform-web");
      }
      return Promise.resolve({ __web: true });
    }
    if (isBridgeReady()) {
      return Promise.resolve(window.pywebview.api);
    }
    return new Promise((resolve) => {
      let resolved = false;
      let pollId = null;
      let timeoutId = null;
      const onReady = () => {
        if (isBridgeReady()) {
          done(window.pywebview.api);
        }
      };
      const cleanup = () => {
        if (pollId !== null) {
          clearInterval(pollId);
          pollId = null;
        }
        if (timeoutId !== null) {
          clearTimeout(timeoutId);
          timeoutId = null;
        }
        if (typeof window.removeEventListener === "function") {
          window.removeEventListener("pywebviewready", onReady);
        }
      };
      const done = (api) => {
        if (resolved) return;
        resolved = true;
        cleanup();
        resolve(api);
      };
      window.addEventListener("pywebviewready", onReady);
      pollId = setInterval(() => {
        if (isBridgeReady()) {
          done(window.pywebview.api);
        }
      }, 40);
      timeoutId = setTimeout(() => {
        done(window.pywebview ? window.pywebview.api : null);
      }, 15000);
    });
  }

  async function callApi(method, ...args) {
    try {
      if (isAndroidHost()) {
        BW.platform = "android";
        return await invokeAndroidApi(method, args);
      }
      if (isWebServerHost()) {
        BW.platform = "web";
        return await invokeWebServerApi(method, args);
      }
      const api = isBridgeReady() ? window.pywebview.api : await waitForBridge();
      if (api && api.__android) {
        return await invokeAndroidApi(method, args);
      }
      if (api && api.__web) {
        return await invokeWebServerApi(method, args);
      }
      if (!api || typeof api[method] !== "function") {
        return { ok: false, error: `백엔드 메서드를 찾을 수 없습니다: ${method}` };
      }
      const res = await api[method](...args);
      return res && typeof res === "object" ? res : { ok: true, value: res };
    } catch (err) {
      return { ok: false, error: err && err.message ? err.message : String(err) };
    }
  }

  // ---------------- In-App Themed Dialogs (replaces native prompt / confirm) ----------------
  let activeDialogResolve = null;
  let activeDialogCancelValue = null;
  let dialogBound = false;

  function finishDialog(value) {
    const modal = $("dialogModal");
    if (modal) modal.classList.add("hidden");
    const resolve = activeDialogResolve;
    activeDialogResolve = null;
    activeDialogCancelValue = null;
    if (resolve) resolve(value);
  }

  function closeActiveDialog() {
    if (!activeDialogResolve) return false;
    finishDialog(activeDialogCancelValue);
    return true;
  }

  function ensureDialogBound() {
    if (dialogBound) return;
    const modal = $("dialogModal");
    if (!modal) return;
    dialogBound = true;

    const submit = () => {
      const input = $("dialogInput");
      const isPrompt = input && !input.classList.contains("hidden");
      finishDialog(isPrompt ? input.value : true);
    };

    $("dialogCloseBtn")?.addEventListener("click", () => closeActiveDialog());
    $("dialogCancelBtn")?.addEventListener("click", () => closeActiveDialog());
    $("dialogConfirmBtn")?.addEventListener("click", submit);
    modal.addEventListener("click", (e) => {
      if (e.target === modal) closeActiveDialog();
    });
    $("dialogInput")?.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        submit();
      } else if (e.key === "Escape") {
        e.preventDefault();
        closeActiveDialog();
      }
    });
  }

  function promptDialog(optionsOrTitle, defaultValue = "") {
    const opts = typeof optionsOrTitle === "string"
      ? { title: optionsOrTitle, defaultValue }
      : (optionsOrTitle || {});
    ensureDialogBound();
    closeActiveDialog();

    const modal = $("dialogModal");
    const titleEl = $("dialogTitle");
    const msgEl = $("dialogMessage");
    const input = $("dialogInput");
    const confirmBtn = $("dialogConfirmBtn");
    const cancelBtn = $("dialogCancelBtn");

    if (titleEl) titleEl.textContent = opts.title || "입력";
    if (msgEl) {
      msgEl.textContent = opts.message || "";
      msgEl.classList.toggle("hidden", !opts.message);
    }
    if (input) {
      input.classList.remove("hidden");
      input.value = opts.defaultValue != null ? String(opts.defaultValue) : "";
      input.placeholder = opts.placeholder || "";
    }
    if (confirmBtn) {
      confirmBtn.className = opts.danger ? "btn-danger" : "btn-primary";
      confirmBtn.textContent = opts.confirmText || "확인";
    }
    if (cancelBtn) cancelBtn.textContent = opts.cancelText || "취소";
    if (modal) modal.classList.remove("hidden");

    requestAnimationFrame(() => {
      input?.focus();
      input?.select();
    });

    return new Promise((resolve) => {
      activeDialogResolve = resolve;
      activeDialogCancelValue = null;
    });
  }

  function confirmDialog(optionsOrMessage) {
    const opts = typeof optionsOrMessage === "string"
      ? { title: "확인", message: optionsOrMessage }
      : (optionsOrMessage || {});
    ensureDialogBound();
    closeActiveDialog();

    const modal = $("dialogModal");
    const titleEl = $("dialogTitle");
    const msgEl = $("dialogMessage");
    const input = $("dialogInput");
    const confirmBtn = $("dialogConfirmBtn");
    const cancelBtn = $("dialogCancelBtn");

    if (titleEl) titleEl.textContent = opts.title || "확인";
    if (msgEl) {
      msgEl.textContent = opts.message || "";
      msgEl.classList.remove("hidden");
    }
    if (input) input.classList.add("hidden");
    if (confirmBtn) {
      confirmBtn.className = opts.danger ? "btn-danger" : "btn-primary";
      confirmBtn.textContent = opts.confirmText || "확인";
    }
    if (cancelBtn) cancelBtn.textContent = opts.cancelText || "취소";
    if (modal) modal.classList.remove("hidden");

    requestAnimationFrame(() => {
      confirmBtn?.focus();
    });

    return new Promise((resolve) => {
      activeDialogResolve = resolve;
      activeDialogCancelValue = false;
    });
  }

  BW.$ = $;
  BW.util = {
    $,
    codePoints,
    diffStrings,
    countMetrics,
    escapeHtml,
    formatNumber,
    formatRelativeTime,
    showToast,
  };
  BW.ui = {
    promptDialog,
    confirmDialog,
    closeActiveDialog,
  };
  BW.api = {
    waitForBridge,
    callApi,
  };
})();
