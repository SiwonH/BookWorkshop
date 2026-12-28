/* BookWorkshop Lite — Native IPC Bridge & Shared Utilities (PC PyWebView / Android Chaquopy) */
"use strict";

(function () {
  const BW = (window.BW = window.BW || {});

  BW.state = {
    hasBook: false,
    bookDir: "",
    book: null,
    remoteMode: false,
    serverUrl: "",
    serverVersion: "",
    localHasUnbackedChanges: false,
    gdriveSignedIn: false,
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

  function isAndroidHost() {
    return Boolean(
      window.BookWorkshopAndroid &&
      typeof window.BookWorkshopAndroid.invoke === "function"
    );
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
    return isAndroidHost() ? "Android 앱" : "PC 앱 (Windows)";
  }

  function loadBootHint() {
    try {
      if (typeof localStorage === "undefined" || !localStorage) return null;
      const raw = localStorage.getItem("bw_boot_hint");
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_err) {
      return null;
    }
  }

  function saveBootHint(patch) {
    try {
      if (typeof localStorage === "undefined" || !localStorage || !patch || typeof patch !== "object") return;
      const prev = loadBootHint() || {};
      const next = { ...prev, ...patch };
      localStorage.setItem("bw_boot_hint", JSON.stringify(next));
    } catch (_err) {
      // Ignore storage quota/privacy mode errors
    }
  }

  BW.bootHint = {
    load: loadBootHint,
    save: saveBootHint,
  };

  (function applyInitialBootHint() {
    const hint = loadBootHint();
    if (!hint) return;
    if (typeof document !== "undefined" && document.documentElement) {
      if (hint.theme === "light" || hint.theme === "dark") {
        document.documentElement.setAttribute("data-theme", hint.theme);
      }
      if (hint.palette) {
        document.documentElement.setAttribute("data-palette", String(hint.palette));
      }
    }
    // Restore theme only at first paint; never force serverConnectingModal open before health check completes.
  })();

  BW.device = {
    getId: getDeviceId,
    getLabel: getDeviceLabel,
  };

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

  BW.platform = isAndroidHost() ? "android" : "desktop";
  if (isAndroidHost() && typeof document !== "undefined" && document.body && document.body.classList) {
    document.body.classList.add("platform-android");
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
        window.BookWorkshopAndroid?.hideKeyboard?.();
      } catch (_err) {
        // Ignore on desktop or older WebViews
      }
    },
    restartInput() {
      try {
        window.BookWorkshopAndroid?.restartInput?.();
      } catch (_err) {
        // Ignore on desktop or older APKs
      }
    },
    setSystemBarColor(hex, isDark) {
      try {
        window.BookWorkshopAndroid?.setSystemBarColor?.(String(hex || ""), Boolean(isDark));
      } catch (_err) {
        // Ignore on desktop or older WebViews
      }
    },
    saveLaunchTheme(bgHex, accentHex, textHex, mutedHex, isDark) {
      try {
        window.BookWorkshopAndroid?.saveLaunchTheme?.(
          String(bgHex || ""),
          String(accentHex || ""),
          String(textHex || ""),
          String(mutedHex || ""),
          Boolean(isDark)
        );
      } catch (_err) {
        // Ignore on desktop or older APKs
      }
    },
    notifyUiReady() {
      try {
        window.BookWorkshopAndroid?.notifyUiReady?.();
      } catch (_err) {
        // Ignore on desktop or older APKs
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

  function isBridgeReady() {
    if (isAndroidHost()) {
      BW.platform = "android";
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
      const api = isBridgeReady() ? window.pywebview.api : await waitForBridge();
      if (api && api.__android) {
        return await invokeAndroidApi(method, args);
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
      msgEl.classList.toggle("hidden", !opts.message);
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
