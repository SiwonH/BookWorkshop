/* BookWorkshop Lite — App Coordinator, Theme Switching, Modals & Global Shortcuts */
"use strict";

(function () {
  const BW = window.BW;
  const { $, escapeHtml, formatNumber, formatRelativeTime, showToast } = BW.util;

  function isMobileUi() {
    if (document.body?.classList?.contains("platform-android") || document.body?.classList?.contains("platform-android-shell")) {
      return true;
    }
    return Boolean(typeof window.matchMedia === "function" && window.matchMedia("(max-width: 720px)")?.matches);
  }

  function syncAndroidSystemBars() {
    if (!BW.android || typeof BW.android.setSystemBarColor !== "function") return;
    if (typeof window.getComputedStyle !== "function") return;
    try {
      const styles = window.getComputedStyle(document.documentElement);
      const isFocus = document.body.classList.contains("focus-mode") && isMobileUi();
      const rawColor = (isFocus ? styles.getPropertyValue("--paper") : styles.getPropertyValue("--surface")) || "";
      const color = rawColor.trim();
      const isDark = (document.documentElement.getAttribute("data-theme") || "light") === "dark";
      if (color) BW.android.setSystemBarColor(color, isDark);
      const bg = (styles.getPropertyValue("--bg") || "").trim();
      const accent = (styles.getPropertyValue("--accent") || "").trim();
      const text = (styles.getPropertyValue("--text") || "").trim();
      const muted = (styles.getPropertyValue("--muted") || "").trim();
      if (bg && typeof BW.android.saveLaunchTheme === "function") {
        BW.android.saveLaunchTheme(bg, accent, text, muted, isDark);
      }
    } catch (_err) {
      // Ignore on unsupported hosts
    }
  }

  function applyTheme(theme, palette) {
    const html = document.documentElement;
    if (theme) html.setAttribute("data-theme", theme);
    if (palette) html.setAttribute("data-palette", palette);
    const curTheme = html.getAttribute("data-theme") || "light";
    const curPalette = html.getAttribute("data-palette") || "pink";
    const modeBtn = $("themeModeSwitchBtn");
    if (modeBtn) modeBtn.textContent = curTheme === "dark" ? "☀️ 라이트 전환" : "🌙 다크 전환";
    document.querySelectorAll("#themePaletteGrid .palette-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.palette === curPalette);
    });
    BW.bootHint?.save?.({ theme: curTheme, palette: curPalette });
    syncAndroidSystemBars();
  }

  function applyEditorPrefsToCss(prefs) {
    if (!prefs) return;
    const root = document.documentElement.style;
    if (prefs.font_family) root.setProperty("--editor-font-family", prefs.font_family);
    if (prefs.font_size) root.setProperty("--editor-font-size", `${prefs.font_size}px`);
    if (prefs.line_height) root.setProperty("--editor-line-height", String(prefs.line_height));
    const indentMap = { none: "0em", fullwidth: "1em", spaces2: "1.5em", spaces4: "2em", tab: "3em" };
    root.setProperty("--indent-step", indentMap[prefs.indent_mode] || "1em");
    const autoIndent = prefs.indent_on_enter !== false && prefs.indent_mode !== "none";
    root.setProperty("--auto-indent", autoIndent ? "1" : "0");
  }

  function switchView(viewName) {
    if (viewName !== "write" && document.body.classList.contains("focus-mode")) {
      toggleFocusMode();
    }
    closeMobileOverlays();
    BW.state.activeView = viewName;
    document.querySelectorAll(".rail-btn[data-view]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    document.querySelectorAll("#mobileBottomNav .mobile-nav-btn[data-mobile-nav]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mobileNav === viewName);
    });
    $("viewWrite")?.classList.toggle("hidden", viewName !== "write");
    $("viewPublish")?.classList.toggle("hidden", viewName !== "publish");
    $("viewBackup")?.classList.toggle("hidden", viewName !== "backup");

    if (viewName === "publish") {
      BW.publish?.refresh();
    } else if (viewName === "backup") {
      refreshProofList();
      BW.backup?.refresh();
    }
  }

  async function refreshProofList() {
    if (!BW.state.hasBook) return;
    const res = await BW.api.callApi("list_proofs");
    const listEl = $("proofList");
    if (!listEl) return;
    if (!res.ok) {
      listEl.innerHTML = `<div style="font-size:13px; color:var(--danger);">${escapeHtml(res.error)}</div>`;
      return;
    }
    const proofs = res.proofs || [];
    if (!proofs.length) {
      listEl.innerHTML = '<div style="font-size:13px; color:var(--muted);">아직 발급된 일별 시간 도장이 없습니다. 위 버튼으로 오늘의 증명 봉인을 생성해 보세요.</div>';
      return;
    }
    listEl.innerHTML = proofs
      .map((p) => {
        const badge = p.tsa_status === "stamped"
          ? `<span style="color:var(--green); font-weight:700;">✓ RFC 3161 발급됨 (${escapeHtml(p.tsa_url || "TSA")})</span>`
          : p.tsa_status === "disabled"
          ? `<span style="color:var(--muted);">TSA 비활성</span>`
          : `<span style="color:var(--warn);">⏳ 오프라인 보류 (.tsq 저장됨)</span>`;
        return `
          <div class="proof-row">
            <div>
              <strong>${escapeHtml(p.date)}</strong> · 저널 ${formatNumber(p.total_journal_rows)}건
              <div style="font-size:11.5px; color:var(--faint);">체크섬: ${escapeHtml((p.manifest_sha256 || "").slice(0, 18))}…</div>
            </div>
            <div>${badge}</div>
          </div>
        `;
      })
      .join("");
  }

  function renderRecentBooks(recent) {
    const box = $("recentBooksList");
    if (!box) return;
    if (!recent || !recent.length) {
      box.innerHTML = '<div style="font-size:12.5px; color:var(--muted);">최근 연 책이 없습니다.</div>';
      return;
    }
    box.innerHTML = recent
      .map(
        (item) => `
          <div class="hold-row">
            <button class="hold-open-btn open-recent-book-btn" type="button" data-book-path="${escapeHtml(item.path)}">
              <strong>${escapeHtml(item.title || "책")}</strong> · <span style="font-size:11.5px; color:var(--faint);">${escapeHtml(item.path)}</span>
            </button>
          </div>
        `
      )
      .join("");
  }

  async function applyBootstrapPayload(data) {
    if (!data || !data.ok) {
      clearBootModeAttr();
      signalStartupUiReady();
      showToast(data?.error || "초기화 실패", "error");
      return;
    }
    BW.state.hasBook = Boolean(data.has_book);
    BW.state.bookDir = data.book_dir || "";
    BW.state.appVersion = data.app_version || "1.0.0";
    BW.state.appMode = data.app_mode || "normal";
    BW.state.androidVersionCode = Number(data.android_version_code || 0);
    BW.state.remoteMode = Boolean(data.remote_mode);
    BW.state.serverUrl = String(data.server_url || "");
    BW.state.serverVersion = String(data.server_version || "");
    stopServerConnectRetry();
    $("serverConnectingModal")?.classList.add("hidden");
    $("serverPasswordModal")?.classList.add("hidden");
    if (BW.state.appMode === "android") {
      document.body.classList.add("platform-android");
      document.querySelectorAll('.pub-fmt-chk[value="docx"]').forEach((chk) => {
        chk.checked = false;
        chk.disabled = true;
      });
    }
    BW.state.appState = data.app_state || BW.state.appState;
    BW.state.localHasUnbackedChanges = Boolean(!data.remote_mode && data.has_pending_local_backup);
    BW.state.gdriveSignedIn = Boolean(data.gdrive_status?.signed_in && !data.gdrive_status?.auth_expired);
    if (BW.state.remoteMode) {
      serverWatch.dismissedSessionUrl = "";
      stopServerAvailabilityWatch({ clearAvailable: true });
    } else {
      refreshServerAvailabilityWatch();
    }
    applyTheme(BW.state.appState.theme, BW.state.appState.palette);
    BW.bootHint?.save?.({
      client_mode: BW.state.remoteMode ? "server" : "local",
      server_url: String(BW.state.appState?.server_url || BW.state.serverUrl || ""),
    });
    if ($("tsaEnabledToggle")) {
      $("tsaEnabledToggle").checked = Boolean(BW.state.appState.tsa_enabled);
    }
    if ($("appVersionBadge")) {
      $("appVersionBadge").textContent = `v${BW.state.appVersion}`;
    }
    if ($("appModeBadge")) {
      const remoteTag = BW.state.remoteMode ? " · 내 서버 연결" : "";
      $("appModeBadge").textContent =
        BW.state.appMode === "test"
          ? "· [TEST 격리 모드]"
          : (BW.state.appMode === "guest"
            ? "· [공용 PC 임시 모드]"
            : (BW.state.appMode === "android"
              ? `· [안드로이드${BW.state.androidVersionCode ? ` APK #${BW.state.androidVersionCode}` : ""}${remoteTag}]`
              : (BW.state.remoteMode ? "· [내 서버 연결]" : "")));
    }
    if ($("githubRepoInput")) {
      $("githubRepoInput").value = BW.state.appState.github_repo || "";
    }
    if ($("autoUpdateCheckChk")) {
      $("autoUpdateCheckChk").checked = BW.state.appState.auto_check_updates !== false;
    }
    renderRecentBooks(BW.state.appState.recent_books || []);

    if (!BW.state.hasBook) {
      BW.state.book = null;
      BW.state.activeSceneId = null;
      document.title = BW.state.appMode === "test" ? "[TEST] BookWorkshop" : (BW.state.appMode === "guest" ? "[공용 PC 임시 모드] BookWorkshop" : "BookWorkshop");
      BW.tree.renderTree(null);
      BW.editor.clearScene("먼저 책 공방을 열어 주세요.");
      BW.backup?.refreshServerConnectionUi?.();
      clearBootModeAttr();
      signalStartupUiReady();
      $("bookModal")?.classList.remove("hidden");
      return;
    }

    document.title = data.book?.title
      ? `${BW.state.appMode === "test" ? "[TEST] " : (BW.state.appMode === "guest" ? "[공용 PC] " : "")}BookWorkshop — ${data.book.title}`
      : "BookWorkshop";
    BW.state.editorPrefs = data.editor_prefs;
    BW.state.textTransforms = data.text_transforms;
    applyEditorPrefsToCss(data.editor_prefs?.effective);
    BW.inspector.renderNotesCuts(data.notes_cuts);
    BW.tree.renderTree(data.book);

    const lastId = data.last_scene_id || "";
    const allIds = new Set();
    let firstSceneId = null;
    for (const part of data.book?.parts || []) {
      for (const ch of part.chapters || []) {
        for (const sc of ch.scenes || []) {
          allIds.add(sc.id);
          if (!firstSceneId) firstSceneId = sc.id;
        }
      }
    }
    for (const sc of data.book?.hold_scenes || []) {
      allIds.add(sc.id);
    }
    BW.editor?.resetLockForBootstrap?.();
    const initialSceneId = lastId && allIds.has(lastId) ? lastId : firstSceneId;
    if (initialSceneId) {
      await BW.editor.openScene(initialSceneId);
    } else {
      BW.editor.clearScene("활성 씬이 없습니다. 목차에서 새 씬을 추가하세요.");
    }
    if (BW.state.remoteMode) {
      Promise.resolve(BW.offline?.saveSnapshot?.("bootstrap", data)).catch(() => {});
      await BW.editor?.refreshEditLockStatus?.(data.edit_lock || null);
      setTimeout(() => BW.editor?.prefetchAllScenesForOffline?.(), 300);
    }
    BW.publish?.refresh();
    BW.backup?.refresh();
    BW.backup?.refreshServerConnectionUi?.();
    clearBootModeAttr();
    signalStartupUiReady();
  }

  let serverConnectRetryTimer = null;
  let serverConnectAttempts = 0;
  let serverConnectBusy = false;
  let serverConnectSwitching = false;
  let serverConnectGen = 0;

  let startupUiReadySent = false;

  function clearBootPendingAttr() {
    const html = document.documentElement;
    if (!html) return;
    if (typeof html.removeAttribute === "function") {
      html.removeAttribute("data-boot-pending");
    } else {
      html.setAttribute?.("data-boot-pending", "");
    }
  }

  function signalStartupUiReady() {
    clearBootPendingAttr();
    if (startupUiReadySent) return;
    startupUiReadySent = true;
    const notify = () => BW.android?.notifyUiReady?.();
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(() => requestAnimationFrame(notify));
    } else {
      notify();
    }
  }

  function setBootModeAttr(mode) {
    const html = document.documentElement;
    if (!html) return;
    const clean = String(mode || "").trim();
    if (clean) {
      html.setAttribute?.("data-boot-mode", clean);
    } else if (typeof html.removeAttribute === "function") {
      html.removeAttribute("data-boot-mode");
    } else {
      html.setAttribute?.("data-boot-mode", "");
    }
  }

  function clearBootModeAttr() {
    setBootModeAttr("");
  }

  const serverWatch = {
    timer: null,
    busy: false,
    switching: false,
    lastProbeAt: 0,
    consecutiveFailures: 0,
    available: false,
    availableUrl: "",
    availableVersion: "",
    availableAuthRequired: false,
    dismissedSessionUrl: "",
    baseIntervalMs: 30000,
    maxIntervalMs: 60000,
    initialDelayMs: 1500,
    minEventGapMs: 3000,
  };

  function getSavedServerUrl() {
    const raw = String(BW.state.appState?.server_url || BW.state.serverUrl || "").trim().replace(/\/+$/, "");
    return /^https?:\/\//i.test(raw) ? raw : "";
  }

  function shouldWatchServerAvailability() {
    if (BW.state.remoteMode) return false;
    if (BW.state.appMode === "guest") return false;
    if (BW.state.appState?.suppress_server_available_banner) return false;
    const url = getSavedServerUrl();
    if (!url) return false;
    if (serverWatch.dismissedSessionUrl && serverWatch.dismissedSessionUrl === url) return false;
    return true;
  }

  function renderServerAvailableBanner() {
    const banner = $("serverAvailableBanner");
    if (!banner) return;
    const url = getSavedServerUrl();
    const shouldShow = shouldWatchServerAvailability() && serverWatch.available && (!serverWatch.availableUrl || serverWatch.availableUrl === url);
    banner.classList.toggle("hidden", !shouldShow);
    if (!shouldShow) return;

    const hostTxt = url.replace(/^https?:\/\//i, "");
    const verTxt = serverWatch.availableVersion ? ` v${serverWatch.availableVersion}` : "";
    const hasDirty = Boolean(BW.state.hasBook && BW.state.localHasUnbackedChanges);
    const canBackup = Boolean(hasDirty && BW.state.gdriveSignedIn);
    const textEl = $("serverAvailableText");
    if (textEl) {
      if (canBackup) {
        textEl.textContent = `내 서버(${hostTxt}${verTxt})에 연결할 수 있습니다 · 로컬에 미백업 변경분이 있습니다.`;
      } else if (hasDirty) {
        textEl.textContent = `내 서버(${hostTxt}${verTxt})에 연결할 수 있습니다 · 로컬 변경분은 이 기기에 남아 있습니다.`;
      } else {
        textEl.textContent = `내 서버(${hostTxt}${verTxt})에 연결할 수 있습니다.`;
      }
    }
    const backupBtn = $("serverAvailableBackupSwitchBtn");
    const switchBtn = $("serverAvailableSwitchBtn");
    const dismissBtn = $("serverAvailableDismissBtn");
    const suppressBtn = $("serverAvailableSuppressBtn");
    if (backupBtn) {
      backupBtn.classList.toggle("hidden", !canBackup);
      backupBtn.disabled = serverWatch.switching;
      backupBtn.textContent = serverWatch.switching ? "백업 · 전환 중…" : "☁️ 로컬 백업 후 서버 전환";
    }
    if (switchBtn) {
      switchBtn.disabled = serverWatch.switching;
      switchBtn.classList.toggle("accent", !canBackup);
      switchBtn.textContent = canBackup ? "🌐 바로 전환" : "🌐 서버로 전환";
    }
    if (dismissBtn) dismissBtn.disabled = serverWatch.switching;
    if (suppressBtn) suppressBtn.disabled = serverWatch.switching;
  }

  function clearServerWatchTimer() {
    if (serverWatch.timer !== null) {
      clearTimeout(serverWatch.timer);
      serverWatch.timer = null;
    }
  }

  function stopServerAvailabilityWatch({ clearAvailable = true } = {}) {
    clearServerWatchTimer();
    if (clearAvailable) {
      serverWatch.available = false;
      serverWatch.availableUrl = "";
      serverWatch.availableVersion = "";
      serverWatch.availableAuthRequired = false;
      serverWatch.consecutiveFailures = 0;
    }
    renderServerAvailableBanner();
  }

  function scheduleNextServerProbe(delayOverrideMs = null) {
    clearServerWatchTimer();
    if (!shouldWatchServerAvailability()) return;
    if (document.hidden || document.visibilityState === "hidden") return;
    const delay = delayOverrideMs !== null
      ? Math.max(0, Number(delayOverrideMs))
      : ((serverWatch.available || serverWatch.consecutiveFailures >= 2)
        ? serverWatch.maxIntervalMs
        : serverWatch.baseIntervalMs);
    serverWatch.timer = setTimeout(() => {
      serverWatch.timer = null;
      probeSavedServerOnce({ force: true });
    }, delay);
  }

  async function probeSavedServerOnce({ force = false } = {}) {
    if (!shouldWatchServerAvailability()) {
      stopServerAvailabilityWatch({ clearAvailable: true });
      return false;
    }
    if (document.hidden || document.visibilityState === "hidden") {
      clearServerWatchTimer();
      return false;
    }
    if (serverWatch.busy || serverWatch.switching) return false;
    if (typeof navigator !== "undefined" && navigator.onLine === false) {
      if (serverWatch.available) {
        serverWatch.available = false;
        renderServerAvailableBanner();
      }
      scheduleNextServerProbe();
      return false;
    }
    const now = Date.now();
    if (!force && serverWatch.lastProbeAt > 0 && (now - serverWatch.lastProbeAt) < serverWatch.minEventGapMs) {
      return false;
    }

    const targetUrl = getSavedServerUrl();
    serverWatch.busy = true;
    serverWatch.lastProbeAt = now;
    try {
      const res = await BW.api.callApi("test_server_connection", targetUrl, 1.5);
      if (!shouldWatchServerAvailability() || getSavedServerUrl() !== targetUrl) {
        stopServerAvailabilityWatch({ clearAvailable: true });
        return false;
      }
      const wasAvailable = serverWatch.available;
      if (res && res.ok) {
        serverWatch.consecutiveFailures = 0;
        serverWatch.available = true;
        serverWatch.availableUrl = targetUrl;
        serverWatch.availableVersion = String(res.version || "");
        serverWatch.availableAuthRequired = Boolean(res.auth_required);
        renderServerAvailableBanner();
        if (!wasAvailable && BW.state.activeView !== "write") {
          showToast("🟢 내 서버에 연결할 수 있습니다.", "info");
        }
        scheduleNextServerProbe();
        return true;
      }
      serverWatch.consecutiveFailures += 1;
      if (serverWatch.available) {
        serverWatch.available = false;
        renderServerAvailableBanner();
      }
      scheduleNextServerProbe();
      return false;
    } catch (_err) {
      serverWatch.consecutiveFailures += 1;
      if (serverWatch.available) {
        serverWatch.available = false;
        renderServerAvailableBanner();
      }
      scheduleNextServerProbe();
      return false;
    } finally {
      serverWatch.busy = false;
    }
  }

  function refreshServerAvailabilityWatch({ immediate = false, clearDismiss = false } = {}) {
    if (clearDismiss) {
      serverWatch.dismissedSessionUrl = "";
    }
    if (!shouldWatchServerAvailability()) {
      stopServerAvailabilityWatch({ clearAvailable: true });
      return;
    }
    if (immediate) {
      clearServerWatchTimer();
      probeSavedServerOnce({ force: true });
    } else {
      scheduleNextServerProbe(serverWatch.initialDelayMs);
    }
  }

  async function switchToSavedServerFromBanner({ backupFirst = false } = {}) {
    if (serverWatch.switching) return;
    const targetUrl = getSavedServerUrl();
    if (!targetUrl) return;
    if (!backupFirst && BW.state.hasBook && BW.state.localHasUnbackedChanges) {
      const ok = await BW.ui.confirmDialog({
        title: "백업 없이 서버로 전환할까요?",
        message: "로컬에 아직 Google Drive로 백업되지 않은 변경분이 있습니다.\n그대로 전환해도 로컬 파일은 이 기기에 남지만, 서버 journal.db에는 자동으로 합쳐지지 않습니다.",
        confirmText: "바로 서버로 전환",
        cancelText: "취소",
      });
      if (!ok) return;
    }

    serverWatch.switching = true;
    clearServerWatchTimer();
    renderServerAvailableBanner();
    try {
      try {
        if (BW.editor?.flushCurrent) await BW.editor.flushCurrent();
      } catch (_err) {
        // Ignore transient flush failure
      }
      if (backupFirst) {
        const backupRes = await BW.api.callApi("run_gdrive_backup", "manual");
        if (!backupRes || !backupRes.ok) {
          showToast(backupRes?.error || "로컬 백업에 실패해 전환을 취소했습니다.", "error");
          return;
        }
        BW.state.localHasUnbackedChanges = false;
      }
      stopServerAvailabilityWatch({ clearAvailable: true });
      BW.editor?.stopOfflineWatch?.();
      BW.editor?.stopEditLockTimers?.();
      const swRes = await BW.api.callApi("set_server_connection", "server", targetUrl);
      if (!swRes || !swRes.ok) {
        showToast(swRes?.error || "서버 연결 전환 실패", "error");
        return;
      }
      showToast("내 서버 모드로 전환했습니다.", "success");
      await BW.app?.reloadFromBackend?.();
    } finally {
      serverWatch.switching = false;
      renderServerAvailableBanner();
    }
  }

  function formatConnectError(raw) {
    const msg = String(raw || "").trim();
    if (!msg) return "";
    const low = msg.toLowerCase();
    if (low.includes("timed out") || low.includes("timeout")) {
      return "응답 시간 초과";
    }
    if (low.includes("refused")) {
      return "서버 꺼짐 또는 포트 닫힘";
    }
    if (low.includes("unreachable") || low.includes("failed") || low.includes("no route")) {
      return "네트워크 연결 불가";
    }
    return msg;
  }

  function setServerConnectingModalBusy(busy, msg = "") {
    serverConnectSwitching = Boolean(busy);
    [
      "serverConnSwitchLocalPullBtn",
      "serverConnSwitchLocalBtn",
      "serverConnOpenCacheBtn",
      "serverConnChangeUrlBtn",
      "serverPasswordLocalBtn",
    ].forEach((id) => {
      const btn = $(id);
      if (btn) btn.disabled = serverConnectSwitching;
    });
    if (msg && $("serverConnectingStatusText")) {
      $("serverConnectingStatusText").textContent = msg;
    }
  }

  function clearServerConnectRetryTimer() {
    if (serverConnectRetryTimer !== null) {
      clearTimeout(serverConnectRetryTimer);
      serverConnectRetryTimer = null;
    }
  }

  function stopServerConnectRetry() {
    serverConnectGen += 1;
    clearServerConnectRetryTimer();
    serverConnectAttempts = 0;
    serverConnectBusy = false;
  }

  function isServerConnectingModalVisible() {
    const modal = $("serverConnectingModal");
    return Boolean(modal && !modal.classList.contains("hidden"));
  }

  function scheduleNextServerConnectRetry(delayMs = 3000) {
    clearServerConnectRetryTimer();
    if (!isServerConnectingModalVisible() || serverConnectSwitching) return;
    if (document.hidden || document.visibilityState === "hidden") return;
    const gen = serverConnectGen;
    serverConnectRetryTimer = setTimeout(() => {
      serverConnectRetryTimer = null;
      runServerConnectRetryOnce(gen);
    }, Math.max(200, Number(delayMs) || 3000));
  }

  async function runServerConnectRetryOnce(gen = serverConnectGen) {
    if (gen !== serverConnectGen || serverConnectBusy || serverConnectSwitching) return;
    if (!isServerConnectingModalVisible()) {
      stopServerConnectRetry();
      return;
    }
    if (document.hidden || document.visibilityState === "hidden") {
      clearServerConnectRetryTimer();
      return;
    }
    serverConnectBusy = true;
    serverConnectAttempts += 1;
    if ($("serverConnectingStatusText")) {
      $("serverConnectingStatusText").textContent = `자동 재연결 중 (${serverConnectAttempts}회)…`;
    }
    let retryBoot = null;
    try {
      retryBoot = await BW.api.callApi("get_bootstrap");
    } catch (err) {
      retryBoot = { ok: false, network_error: true, error: err && err.message ? err.message : String(err) };
    } finally {
      serverConnectBusy = false;
    }
    if (gen !== serverConnectGen || serverConnectSwitching || !isServerConnectingModalVisible()) {
      return;
    }
    if (retryBoot && retryBoot.ok) {
      stopServerConnectRetry();
      $("serverConnectingModal")?.classList.add("hidden");
      await applyBootstrapPayload(retryBoot);
      setTimeout(() => runBackgroundStartupChecks(retryBoot), 400);
      showToast("서버에 연결되었습니다.", "success");
    } else if (retryBoot && retryBoot.auth_required) {
      stopServerConnectRetry();
      showServerPasswordModal(retryBoot);
    } else {
      const reason = formatConnectError(retryBoot?.error);
      if ($("serverConnectingStatusText")) {
        $("serverConnectingStatusText").textContent = reason
          ? `자동 재연결 중 (${serverConnectAttempts}회) · ${reason}`
          : `자동 재연결 중 (${serverConnectAttempts}회)…`;
      }
      scheduleNextServerConnectRetry(3000);
    }
  }

  function showServerConnectingModal(boot) {
    stopServerConnectRetry();
    setServerConnectingModalBusy(false);
    const gen = serverConnectGen;
    const url = String(boot?.server_url || BW.state.serverUrl || "").trim();
    if (boot?.app_state) {
      BW.state.appState = boot.app_state;
      applyTheme(boot.app_state.theme, boot.app_state.palette);
    }
    BW.state.remoteMode = true;
    BW.state.serverUrl = url;
    if ($("serverConnectingUrlText")) $("serverConnectingUrlText").textContent = url;
    if ($("serverConnChangeUrlInput")) $("serverConnChangeUrlInput").value = url;
    const reason = formatConnectError(boot?.error);
    if ($("serverConnectingStatusText")) {
      $("serverConnectingStatusText").textContent = reason
        ? `${reason} · 자동 재연결 중`
        : "자동으로 다시 연결을 시도하고 있습니다";
    }
    const cacheBtn = $("serverConnOpenCacheBtn");
    if (cacheBtn) {
      if (typeof boot?.has_offline_cache === "boolean") {
        cacheBtn.classList.toggle("hidden", !boot.has_offline_cache);
      } else {
        cacheBtn.classList.add("hidden");
        Promise.resolve(BW.offline?.getSnapshot?.("bootstrap"))
          .then((cached) => {
            if (gen === serverConnectGen && isServerConnectingModalVisible() && cached && cached.ok) {
              cacheBtn.classList.remove("hidden");
            }
          })
          .catch(() => {});
      }
    }
    $("bookTitleHeading") && ($("bookTitleHeading").textContent = "서버 연결 중...");
    if (!BW.state.hasBook) setBootModeAttr("server");
    $("serverPasswordModal")?.classList.add("hidden");
    $("serverConnectingModal")?.classList.remove("hidden");
    signalStartupUiReady();
    scheduleNextServerConnectRetry(3000);
  }

  function showServerPasswordModal(boot) {
    stopServerConnectRetry();
    const url = String(boot?.server_url || BW.state.serverUrl || "").trim();
    if (boot?.app_state) {
      BW.state.appState = boot.app_state;
      applyTheme(boot.app_state.theme, boot.app_state.palette);
    }
    BW.state.remoteMode = true;
    BW.state.serverUrl = url;
    if ($("serverPasswordUrlText")) $("serverPasswordUrlText").textContent = url;
    if ($("serverPasswordErrorBox")) {
      const msg = String(boot?.error || "").trim();
      $("serverPasswordErrorBox").textContent = msg;
      $("serverPasswordErrorBox").classList.toggle("hidden", !msg || msg === "서버 비밀번호가 필요합니다.");
    }
    if ($("serverPasswordInput")) $("serverPasswordInput").value = "";
    if (!BW.state.hasBook) setBootModeAttr("auth");
    $("serverConnectingModal")?.classList.add("hidden");
    $("serverPasswordModal")?.classList.remove("hidden");
    signalStartupUiReady();
    requestAnimationFrame(() => $("serverPasswordInput")?.focus());
  }

  async function handleBootstrapResult(boot) {
    if (boot && boot.cancelled) {
      return;
    }
    if (boot && boot.ok) {
      stopServerConnectRetry();
      await applyBootstrapPayload(boot);
      setTimeout(() => runBackgroundStartupChecks(boot), 400);
      return;
    }
    if (boot && boot.remote_mode && boot.auth_required) {
      showServerPasswordModal(boot);
      return;
    }
    if (boot && boot.remote_mode && boot.network_error) {
      showServerConnectingModal(boot);
      return;
    }
    const heading = $("bookTitleHeading");
    if (heading) heading.textContent = "연결 오류";
    await applyBootstrapPayload(boot);
  }

  let _syncSidebarArrows = () => {};
  let _loadRemoteBooks = async () => {};

  function syncMobileDim() {
    const dim = $("mobileDim");
    if (!dim) return;
    const workspace = $("workspace");
    const moreMenu = $("moreMenu");
    const themePop = $("themePopover");
    const hasOverlay = isMobileUi() && Boolean(
      workspace?.classList?.contains("overlay-left") ||
      workspace?.classList?.contains("overlay-right") ||
      moreMenu?.classList?.contains("open") ||
      (themePop && !themePop.classList.contains("hidden"))
    );
    dim.classList.toggle("hidden", !hasOverlay);
  }

  function closeMobileOverlays() {
    const workspace = $("workspace");
    const moreMenu = $("moreMenu");
    const themePop = $("themePopover");
    const hadWorkspace = Boolean(
      workspace && (workspace.classList.contains("overlay-left") || workspace.classList.contains("overlay-right"))
    );
    const hadMore = Boolean(moreMenu && moreMenu.classList.contains("open"));
    const hadTheme = Boolean(themePop && !themePop.classList.contains("hidden"));
    workspace?.classList?.remove("overlay-left", "overlay-right");
    moreMenu?.classList?.remove("open");
    themePop?.classList?.add("hidden");
    _syncSidebarArrows();
    syncMobileDim();
    return hadWorkspace || hadMore || hadTheme;
  }

  function handleAndroidBack() {
    if (BW.ui?.closeActiveDialog?.()) return true;
    if ($("conflictResolveModal") && !$("conflictResolveModal").classList.contains("hidden")) {
      return true;
    }
    if (!$("serverConnectingModal")?.classList.contains("hidden") && !BW.state.hasBook) {
      return true;
    }
    if (!$("serverPasswordModal")?.classList.contains("hidden") && !BW.state.hasBook) {
      return true;
    }
    const modalIds = [
      "serverGdriveLoginModal",
      "updatePromptModal",
      "qrDownloadModal",
      "googleLoginModal",
      "replayModal",
      "trashModal",
      "milestoneModal",
      "bookReplaceModal",
      "macrosModal",
      "prefsModal",
      "bookModal",
    ];
    for (const id of modalIds) {
      const el = $(id);
      if (el && !el.classList.contains("hidden")) {
        el.classList.add("hidden");
        if (id === "replayModal") BW.replay?.stopPlayback?.();
        return true;
      }
    }
    const themePop = $("themePopover");
    if (themePop && !themePop.classList.contains("hidden")) {
      themePop.classList.add("hidden");
      syncMobileDim();
      return true;
    }
    const moreMenu = $("moreMenu");
    if (moreMenu && moreMenu.classList.contains("open")) {
      moreMenu.classList.remove("open");
      syncMobileDim();
      return true;
    }
    const ctxMenu = $("editorContextMenu");
    if (ctxMenu && !ctxMenu.classList.contains("hidden")) {
      ctxMenu.classList.add("hidden");
      return true;
    }
    if (closeMobileOverlays()) return true;
    const searchBar = $("searchBar");
    if (searchBar && !searchBar.classList.contains("hidden")) {
      BW.editor?.closeSearchBar?.();
      return true;
    }
    if (document.body.classList.contains("focus-mode")) {
      toggleFocusMode();
      return true;
    }
    if (BW.state.activeView && BW.state.activeView !== "write") {
      switchView("write");
      return true;
    }
    return false;
  }

  function setupResponsiveSidebars() {
    const workspace = $("workspace");
    const toggleLeftBtn = $("toggleLeftBtn");
    const toggleRightBtn = $("toggleRightBtn");
    const mqMid = window.matchMedia("(max-width: 1120px)");
    const mqNarrow = window.matchMedia("(max-width: 860px)");

    function syncArrows() {
      const leftCollapsed = mqNarrow.matches
        ? !workspace.classList.contains("overlay-left")
        : workspace.classList.contains("hide-left");
      const rightCollapsed = mqMid.matches
        ? !workspace.classList.contains("overlay-right")
        : workspace.classList.contains("hide-right");
      toggleLeftBtn.textContent = leftCollapsed ? "›" : "‹";
      toggleRightBtn.textContent = rightCollapsed ? "‹" : "›";
    }
    _syncSidebarArrows = syncArrows;

    toggleLeftBtn?.addEventListener("click", () => {
      if (mqNarrow.matches) {
        workspace.classList.toggle("overlay-left");
        workspace.classList.remove("overlay-right");
      } else {
        workspace.classList.toggle("hide-left");
      }
      syncArrows();
    });

    toggleRightBtn?.addEventListener("click", () => {
      if (mqMid.matches) {
        workspace.classList.toggle("overlay-right");
        workspace.classList.remove("overlay-left");
      } else {
        workspace.classList.toggle("hide-right");
      }
      syncArrows();
    });

    function onBp() {
      if (!mqMid.matches) workspace.classList.remove("overlay-right");
      if (!mqNarrow.matches) workspace.classList.remove("overlay-left");
      syncArrows();
    }
    mqMid.addEventListener("change", onBp);
    mqNarrow.addEventListener("change", onBp);
    syncArrows();
  }

  function isRestartableTextInput(el) {
    if (!el || !el.tagName) return false;
    const tag = String(el.tagName).toUpperCase();
    if (tag === "TEXTAREA") return true;
    if (tag !== "INPUT") return false;
    const type = String(el.type || "text").toLowerCase();
    return !["checkbox", "radio", "range", "button", "submit", "reset", "file", "hidden", "color", "date", "time"].includes(type);
  }

  function isManuscriptFocusTarget(el) {
    if (!el) return false;
    if (el.id === "manuscriptEditor") return true;
    return Boolean(typeof el.closest === "function" && el.closest("#manuscriptEditor, .chapter-scene-editor"));
  }

  function setMobileKeyboardOpen(isOpen) {
    const open = Boolean(isOpen);
    const active = typeof document !== "undefined" ? document.activeElement : null;
    const forManuscript = open && isManuscriptFocusTarget(active);
    document.body.classList.toggle("kbd-open", forManuscript);
    const kbdBar = $("mobileKbdBar");
    if (kbdBar) {
      kbdBar.classList.toggle("hidden", !forManuscript || document.body.classList.contains("focus-mode"));
    }
    if (forManuscript) {
      closeMobileOverlays();
      requestAnimationFrame(() => BW.editor?.revealCaret?.());
      setTimeout(() => BW.editor?.revealCaret?.(), 140);
    }
  }

  function toggleFocusMode() {
    const turningOn = !document.body.classList.contains("focus-mode");
    const mobile = isMobileUi();
    if (turningOn) {
      if (mobile) {
        closeMobileOverlays();
        BW.editor?.closeSearchBar?.();
      } else {
        const header = document.querySelector(".editor-header");
        const rightGap = header ? Math.max(0, Math.round(window.innerWidth - header.getBoundingClientRect().right)) : 0;
        document.documentElement.style.setProperty("--focus-header-right-offset", `${rightGap}px`);
      }
    } else {
      document.documentElement.style.setProperty("--focus-header-right-offset", "0px");
    }
    const on = document.body.classList.toggle("focus-mode");
    $("focusModeBtn")?.classList.toggle("active", on);
    $("mobileFocusExitBtn")?.classList.toggle("hidden", !(on && mobile));
    $("mobileKbdBar")?.classList.toggle("hidden", !document.body.classList.contains("kbd-open") || on);
    syncAndroidSystemBars();
    if (on) {
      showToast(
        mobile
          ? "집중 모드 켜짐 (우측 상단 ⛶ 또는 뒤로가기로 해제)"
          : "집중 모드 켜짐 (Esc 또는 Ctrl+Shift+F로 해제)"
      );
    }
  }

  function openPrefsModal() {
    const ep = BW.state.editorPrefs || {};
    const scope = ep.source === "global" ? "global" : "book";
    $("prefsScopeSelect").value = scope;
    const target = ep.effective || {};
    $("prefsFontSelect").value = target.font_family || '"Noto Serif KR","Nanum Myeongjo","Batang",serif';
    $("prefsFontSizeInput").value = target.font_size || 19;
    $("prefsLineHeightInput").value = target.line_height || 2.0;
    $("prefsIndentModeSelect").value = target.indent_mode || "fullwidth";
    $("prefsIndentOnEnterChk").checked = target.indent_on_enter !== false;
    $("prefsExportIndentChk").checked = target.export_first_line_indent !== false;
    $("prefsModal")?.classList.remove("hidden");
  }

  async function openMilestoneModal() {
    let sid = BW.editor.getCurrentSceneId();
    if (BW.editor.isContinuousMode()) {
      sid = BW.editor.getActiveContinuousSceneId();
      if (!sid) return showToast("이어 보기에서 먼저 대상 씬 본문을 클릭하거나 목차에서 씬을 선택하세요.", "error");
    }
    if (!sid) return showToast("먼저 씬을 선택하세요.", "error");
    $("milestoneLabelInput").value = "";
    const res = await BW.api.callApi("list_snapshots", sid);
    const list = $("milestoneList");
    if (res.ok) {
      const snaps = res.snapshots || [];
      list.innerHTML = snaps.length
        ? snaps
            .map(
              (s) => `
                <div class="drawer-item">
                  <div class="memo-meta">
                    <strong>${escapeHtml(s.trigger)} ${s.label ? `· ${escapeHtml(s.label)}` : ""}</strong>
                    <span>r${s.revision} · ${escapeHtml(formatRelativeTime(s.created_at))}</span>
                  </div>
                  <div style="font-size:12px; color:var(--muted);">${formatNumber(s.metrics?.with_spaces || 0)}자</div>
                </div>
              `
            )
            .join("")
        : '<div style="font-size:13px; color:var(--muted);">저장된 스냅샷이 없습니다.</div>';
    }
    $("milestoneModal")?.classList.remove("hidden");
  }

  async function openTrashModal() {
    const res = await BW.api.callApi("list_trash");
    if (!res.ok) return showToast(res.error, "error");
    const list = $("trashList");
    const items = res.items || [];
    list.innerHTML = items.length
      ? items
          .map(
            (it) => `
              <div class="drawer-item">
                <div class="memo-meta">
                  <strong>${escapeHtml(it.title)}</strong>
                  <span>${formatNumber(it.metrics?.with_spaces || 0)}자 · ${escapeHtml(formatRelativeTime(it.deleted_at))}</span>
                </div>
                <div style="display:flex; justify-content:flex-end;">
                  <button class="mini-btn accent restore-trash-btn" type="button" data-trash-id="${escapeHtml(it.id)}">목차로 복구</button>
                </div>
              </div>
            `
          )
          .join("")
      : '<div style="font-size:13px; color:var(--muted);">휴지통이 비어 있습니다.</div>';
    $("trashModal")?.classList.remove("hidden");
  }

  function findFirstActiveSceneId(book) {
    for (const p of book?.parts || []) {
      for (const ch of p.chapters || []) {
        if (ch.scenes && ch.scenes.length) return ch.scenes[0].id;
      }
    }
    return null;
  }

  function bindGlobalUi() {
    // Rail view switch
    document.querySelectorAll(".rail-btn[data-view]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    // Theme popover
    const themePop = $("themePopover");
    $("themeToggleRailBtn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      themePop?.classList.toggle("hidden");
    });
    $("themeModeSwitchBtn")?.addEventListener("click", async () => {
      const cur = document.documentElement.getAttribute("data-theme") || "light";
      const next = cur === "dark" ? "light" : "dark";
      applyTheme(next, null);
      await BW.api.callApi("set_ui_prefs", next, null, null);
    });
    $("themePaletteGrid")?.addEventListener("click", async (e) => {
      const btn = e.target.closest(".palette-btn[data-palette]");
      if (!btn) return;
      const palette = btn.dataset.palette;
      applyTheme(null, palette);
      await BW.api.callApi("set_ui_prefs", null, palette, null);
    });

    // More menu
    const moreMenu = $("moreMenu");
    $("moreBtn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      const willOpen = !moreMenu?.classList?.contains("open");
      if (isMobileUi() && willOpen) {
        $("workspace")?.classList?.remove("overlay-left", "overlay-right");
        themePop?.classList?.add("hidden");
      }
      moreMenu?.classList.toggle("open");
      syncMobileDim();
    });

    // Mobile drawer / sheet / bottom nav / focus exit / keyboard toolbar
    $("mobileTreeBtn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      const ws = $("workspace");
      if (!ws) return;
      moreMenu?.classList?.remove("open");
      themePop?.classList?.add("hidden");
      ws.classList.toggle("overlay-left");
      ws.classList.remove("overlay-right");
      _syncSidebarArrows();
      syncMobileDim();
    });
    $("mobileInspBtn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      const ws = $("workspace");
      if (!ws) return;
      moreMenu?.classList?.remove("open");
      themePop?.classList?.add("hidden");
      ws.classList.toggle("overlay-right");
      ws.classList.remove("overlay-left");
      _syncSidebarArrows();
      syncMobileDim();
    });
    $("mobileInspCloseBtn")?.addEventListener("click", closeMobileOverlays);
    $("mobileDim")?.addEventListener("click", closeMobileOverlays);
    $("mobileFocusExitBtn")?.addEventListener("click", () => {
      if (document.body.classList.contains("focus-mode")) toggleFocusMode();
    });
    $("menuMobileFocusBtn")?.addEventListener("click", () => {
      closeMobileOverlays();
      toggleFocusMode();
    });
    $("menuMobileLockBtn")?.addEventListener("click", () => {
      closeMobileOverlays();
      BW.editor?.toggleManuscriptLock?.();
    });
    $("menuMobileReplayBtn")?.addEventListener("click", () => {
      closeMobileOverlays();
      $("replayBtn")?.click?.();
    });
    $("menuMobileCopyAllBtn")?.addEventListener("click", async () => {
      closeMobileOverlays();
      await BW.editor?.copyCurrentSceneAll?.();
    });
    $("menuMobilePublishBtn")?.addEventListener("click", () => {
      closeMobileOverlays();
      switchView("publish");
    });

    document.querySelectorAll("#mobileBottomNav .mobile-nav-btn[data-mobile-nav]").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const nav = btn.dataset.mobileNav;
        if (nav === "theme") {
          const willOpen = Boolean(themePop?.classList?.contains("hidden"));
          $("workspace")?.classList?.remove("overlay-left", "overlay-right");
          moreMenu?.classList?.remove("open");
          themePop?.classList?.toggle("hidden", !willOpen);
          syncMobileDim();
          return;
        }
        if (nav === "books") {
          closeMobileOverlays();
          $("bookModal")?.classList.remove("hidden");
          const st = await BW.api.callApi("get_backup_status");
          if (st?.ok && st.status?.signed_in) {
            await loadRemoteBooks();
          }
          return;
        }
        switchView(nav);
      });
    });

    // Keep soft keyboard focused when tapping quick toolbar actions
    ["kbdIndentBtn", "kbdUndoBtn", "kbdQuoteBtn", "kbdDashBtn", "kbdLockBtn"].forEach((id) => {
      const btn = $(id);
      if (!btn) return;
      btn.addEventListener("pointerdown", (e) => e.preventDefault());
      btn.addEventListener("mousedown", (e) => e.preventDefault());
    });
    $("kbdIndentBtn")?.addEventListener("click", () => BW.editor?.adjustIndent?.(1));
    $("kbdUndoBtn")?.addEventListener("click", () => BW.editor?.undo?.());
    $("kbdQuoteBtn")?.addEventListener("click", () => BW.editor?.insertPair?.("“", "”"));
    $("kbdDashBtn")?.addEventListener("click", () => BW.editor?.insertTextAtCursor?.("—"));
    $("kbdLockBtn")?.addEventListener("click", () => BW.editor?.toggleManuscriptLock?.());
    $("kbdHideBtn")?.addEventListener("click", () => {
      $("manuscriptEditor")?.blur?.();
      BW.android?.hideKeyboard?.();
    });

    if (!window.BookWorkshopAndroid && window.visualViewport && typeof window.visualViewport.addEventListener === "function") {
      window.visualViewport.addEventListener("resize", () => {
        if (!isMobileUi()) return;
        const delta = (window.innerHeight || 0) - (window.visualViewport.height || 0);
        setMobileKeyboardOpen(delta > 140);
      });
    }

    document.addEventListener("click", (e) => {
      if (!e.target.closest("#moreBtn, #moreMenu")) moreMenu?.classList.remove("open");
      if (!e.target.closest("#themeToggleRailBtn, #themePopover, [data-mobile-nav='theme']")) themePop?.classList.add("hidden");
      if (!e.target.closest("#editorContextMenu")) $("editorContextMenu")?.classList.add("hidden");
      syncMobileDim();
    });

    // Modal close buttons & backdrop click-to-close
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $(btn.dataset.closeModal)?.classList.add("hidden");
      });
    });
    document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
      if (
        backdrop.id === "dialogModal" ||
        backdrop.id === "googleLoginModal" ||
        backdrop.id === "shutdownModal" ||
        backdrop.id === "conflictResolveModal" ||
        backdrop.id === "serverConnectingModal" ||
        backdrop.id === "serverPasswordModal"
      ) return;
      backdrop.addEventListener("click", (e) => {
        if (e.target !== backdrop) return;
        backdrop.classList.add("hidden");
        if (backdrop.id === "replayModal") BW.replay?.stopPlayback?.();
      });
    });

    // Crumb rename & status cycle
    $("crumbTitle")?.addEventListener("click", async () => {
      if (BW.editor.isContinuousMode()) {
        const chId = BW.state.activeChapterContinuousId;
        if (!chId) return;
        let curChTitle = "";
        for (const p of BW.state.book?.parts || []) {
          const found = (p.chapters || []).find((c) => c.id === chId);
          if (found) { curChTitle = found.title; break; }
        }
        const next = await BW.ui.promptDialog({
          title: "장(Chapter) 이름 변경",
          defaultValue: curChTitle,
          confirmText: "변경",
        });
        if (!next || !next.trim()) return;
        const res = await BW.api.callApi("rename_chapter", chId, next.trim());
        if (!res.ok) return showToast(res.error, "error");
        $("crumbTitle").textContent = `${next.trim()} (이어 보기)`;
        const partTitle = $("crumbPath").textContent.replace(/\s*›\s*$/, "");
        const count = res.book?.parts?.flatMap((p) => p.chapters || []).find((c) => c.id === chId)?.scenes?.length ?? "";
        $("chapterContTitle").textContent = `${partTitle} › ${next.trim()}${count !== "" ? ` (${count}개 씬)` : ""}`;
        BW.tree.renderTree(res.book);
        BW.inspector?.updateStats();
        return;
      }

      const sid = BW.editor.getCurrentSceneId();
      if (!sid) return;
      const next = await BW.ui.promptDialog({
        title: "씬 이름 변경",
        defaultValue: $("crumbTitle").textContent || "",
        confirmText: "변경",
      });
      if (!next || !next.trim()) return;
      const res = await BW.api.callApi("rename_scene", sid, next.trim());
      if (!res.ok) return showToast(res.error, "error");
      $("crumbTitle").textContent = next.trim();
      BW.tree.renderTree(res.book);
    });

    $("focusModeBtn")?.addEventListener("click", toggleFocusMode);
    $("replayBtn")?.addEventListener("click", () => {
      if (BW.editor.isContinuousMode()) {
        const sid = BW.editor.getActiveContinuousSceneId();
        if (!sid) return showToast("이어 보기에서 먼저 대상 씬 본문을 클릭하거나 목차에서 씬을 선택하세요.", "error");
        return BW.replay.openModal(sid);
      }
      return BW.replay.openModal();
    });

    // More menu actions
    $("menuPrefsBtn")?.addEventListener("click", () => { moreMenu?.classList.remove("open"); openPrefsModal(); });
    $("menuMacrosBtn")?.addEventListener("click", () => { moreMenu?.classList.remove("open"); BW.macros.openMacrosModal(); });
    $("menuBookReplaceBtn")?.addEventListener("click", () => { moreMenu?.classList.remove("open"); BW.editor.openBookReplaceModal(); });
    $("menuMilestoneBtn")?.addEventListener("click", () => { moreMenu?.classList.remove("open"); openMilestoneModal(); });
    $("menuChapterViewBtn")?.addEventListener("click", async () => {
      moreMenu?.classList.remove("open");
      const sid = BW.editor.getCurrentSceneId();
      let targetChId = null;
      for (const p of BW.state.book?.parts || []) {
        for (const ch of p.chapters || []) {
          if ((ch.scenes || []).some((s) => s.id === sid)) { targetChId = ch.id; break; }
        }
        if (targetChId) break;
      }
      if (!targetChId) targetChId = BW.state.book?.parts?.[0]?.chapters?.[0]?.id;
      if (!targetChId) return showToast("열 장(Chapter)이 없습니다.", "error");
      await BW.editor.openChapterContinuous(targetChId);
    });

    $("menuMoveHoldBtn")?.addEventListener("click", async () => {
      moreMenu?.classList.remove("open");
      if (BW.editor.isContinuousMode()) {
        return showToast("보류/휴지통 이동은 목차에서 개별 씬을 선택해 실행하세요.", "error");
      }
      const sid = BW.editor.getCurrentSceneId();
      if (!sid) return;
      await BW.editor.flushCurrent();
      const res = await BW.api.callApi("move_scene_to_hold", sid);
      if (!res.ok) return showToast(res.error, "error");
      BW.tree.renderTree(res.book);
      const nextId = findFirstActiveSceneId(res.book);
      if (nextId) await BW.editor.openScene(nextId);
      else BW.editor.clearScene("활성 씬이 없습니다. 목차에서 새 씬을 추가하세요.");
      showToast("현재 씬을 보류함으로 이동했습니다.");
    });

    $("menuTrashSceneBtn")?.addEventListener("click", async () => {
      moreMenu?.classList.remove("open");
      if (BW.editor.isContinuousMode()) {
        return showToast("보류/휴지통 이동은 목차에서 개별 씬을 선택해 실행하세요.", "error");
      }
      const sid = BW.editor.getCurrentSceneId();
      if (!sid) return;
      const ok = await BW.ui.confirmDialog({
        title: "휴지통으로 이동",
        message: "이 씬을 휴지통으로 보내시겠습니까?\n(휴지통에서 언제든 복구 가능하며 타자 이력은 보존됩니다)",
        confirmText: "휴지통으로 이동",
        danger: true,
      });
      if (!ok) return;
      await BW.editor.flushCurrent();
      const res = await BW.api.callApi("trash_scene", sid);
      if (!res.ok) return showToast(res.error, "error");
      BW.tree.renderTree(res.book);
      const nextId = findFirstActiveSceneId(res.book);
      if (nextId) await BW.editor.openScene(nextId);
      else BW.editor.clearScene("활성 씬이 없습니다. 목차에서 새 씬을 추가하세요.");
      showToast("휴지통으로 이동했습니다.");
    });

    // Prefs modal save
    $("savePrefsBtn")?.addEventListener("click", async () => {
      const scope = $("prefsScopeSelect").value;
      const prefs = {
        font_family: $("prefsFontSelect").value,
        font_size: Number($("prefsFontSizeInput").value),
        line_height: Number($("prefsLineHeightInput").value),
        indent_mode: $("prefsIndentModeSelect").value,
        indent_on_enter: $("prefsIndentOnEnterChk").checked,
        export_first_line_indent: $("prefsExportIndentChk").checked,
      };
      const res = await BW.api.callApi("set_editor_prefs", scope, prefs);
      if (!res.ok) return showToast(res.error, "error");
      BW.state.editorPrefs = { global: res.global, book_override: res.book_override, effective: res.effective, source: res.source };
      applyEditorPrefsToCss(res.effective);
      $("prefsModal")?.classList.add("hidden");
      showToast("글꼴 · 들여쓰기 설정이 저장되었습니다.", "success");
    });

    // Milestone save
    $("milestoneSaveBtn")?.addEventListener("click", async () => {
      let sid = BW.editor.getCurrentSceneId();
      if (BW.editor.isContinuousMode()) {
        sid = BW.editor.getActiveContinuousSceneId();
      }
      if (!sid) return;
      await BW.editor.flushCurrent();
      const label = $("milestoneLabelInput").value.trim() || "마일스톤";
      const res = await BW.api.callApi("create_milestone", sid, label);
      if (!res.ok) return showToast(res.error, "error");
      showToast("마일스톤 스냅샷을 남겼습니다.", "success");
      await openMilestoneModal();
    });

    // Trash modal
    $("openTrashBtn")?.addEventListener("click", openTrashModal);
    $("trashList")?.addEventListener("click", async (e) => {
      const btn = e.target.closest(".restore-trash-btn");
      if (!btn) return;
      const res = await BW.api.callApi("restore_trash", btn.dataset.trashId);
      if (!res.ok) return showToast(res.error, "error");
      BW.tree.renderTree(res.book);
      $("trashModal")?.classList.add("hidden");
      await BW.editor.openScene(res.document.scene_id);
      showToast("휴지통에서 씬을 복구했습니다.", "success");
    });

    // Book create / open modal
    $("bookSwitchRailBtn")?.addEventListener("click", () => $("bookModal")?.classList.remove("hidden"));
    $("pickNewBookFolderBtn")?.addEventListener("click", async () => {
      const res = await BW.api.callApi("pick_book_folder");
      if (res.ok && res.path) $("newBookFolderInput").value = res.path;
    });
    $("pickOpenBookFolderBtn")?.addEventListener("click", async () => {
      const res = await BW.api.callApi("pick_book_folder");
      if (res.ok && res.path) $("openBookFolderInput").value = res.path;
    });
    $("createBookConfirmBtn")?.addEventListener("click", async () => {
      const title = $("newBookTitleInput").value.trim();
      const author = $("newBookAuthorInput").value.trim();
      const folder = $("newBookFolderInput").value.trim();
      const res = await BW.api.callApi("create_book", folder, title, author);
      if (!res.ok) return showToast(res.error, "error");
      $("bookModal")?.classList.add("hidden");
      await applyBootstrapPayload(res);
      showToast("새 책 공방이 생성되었습니다.", "success");
    });
    $("openBookConfirmBtn")?.addEventListener("click", async () => {
      const folder = $("openBookFolderInput").value.trim();
      const res = await BW.api.callApi("open_book", folder);
      if (!res.ok) return showToast(res.error, "error");
      $("bookModal")?.classList.add("hidden");
      await applyBootstrapPayload(res);
      showToast("책 공방을 열었습니다.", "success");
    });
    $("recentBooksList")?.addEventListener("click", async (e) => {
      const btn = e.target.closest(".open-recent-book-btn");
      if (!btn) return;
      const res = await BW.api.callApi("open_book", btn.dataset.bookPath);
      if (!res.ok) return showToast(res.error, "error");
      $("bookModal")?.classList.add("hidden");
      await applyBootstrapPayload(res);
    });

    // Remote Google Drive book list helper & portable .zip import/export
    async function loadRemoteBooks() {
      const box = $("remoteBooksList");
      const btn = $("loadRemoteBooksBtn");
      if (btn) btn.disabled = true;
      if (box) box.innerHTML = '<div style="font-size:12.5px; color:var(--muted);">Google Drive 책 목록을 조회하는 중…</div>';
      try {
        const res = await BW.api.callApi("list_remote_books");
        if (!res.ok) {
          if (box) box.innerHTML = `<div style="font-size:12.5px; color:var(--danger);">${escapeHtml(res.error || "조회 실패")}</div>`;
          return;
        }
        const books = res.books || [];
        if (!books.length) {
          if (box) box.innerHTML = '<div style="font-size:12.5px; color:var(--muted);">Google Drive에 백업된 책이 없습니다.</div>';
          return;
        }
        if (box) {
          box.innerHTML = books
            .map(
              (b) => `
                <div class="hold-row">
                  <button class="hold-open-btn restore-remote-slug-btn" type="button" data-slug="${escapeHtml(b.slug)}">
                    <strong>☁️ ${escapeHtml(b.slug)}</strong> · <span style="font-size:11.5px; color:var(--faint);">${escapeHtml((b.mod_time || b.latest_db || "").slice(0, 19).replace("T", " "))}</span>
                  </button>
                </div>
              `
            )
            .join("");
        }
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    $("loadRemoteBooksBtn")?.addEventListener("click", loadRemoteBooks);
    _loadRemoteBooks = loadRemoteBooks;

    // Enter shortcuts in modal form inputs
    const bindEnterClick = (inputId, btnId) => {
      $(inputId)?.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.isComposing) {
          e.preventDefault();
          $(btnId)?.click();
        }
      });
    };
    bindEnterClick("newBookTitleInput", "createBookConfirmBtn");
    bindEnterClick("newBookAuthorInput", "createBookConfirmBtn");
    bindEnterClick("openBookFolderInput", "openBookConfirmBtn");
    bindEnterClick("milestoneLabelInput", "milestoneSaveBtn");
    bindEnterClick("bookSearchInput", "bookSearchPreviewBtn");

    // Server connecting & password modal handlers
    const switchLocalFromModal = async (pullGdrive) => {
      if (serverConnectSwitching) return;
      stopServerConnectRetry();
      setServerConnectingModalBusy(true, "로컬 모드로 전환하는 중…");
      try {
        const res = await BW.api.callApi("switch_to_local_mode", Boolean(pullGdrive));
        if (!res || !res.ok) {
          setServerConnectingModalBusy(false, res?.error || "로컬 모드 전환 실패");
          return showToast(res?.error || "로컬 모드 전환 실패", "error");
        }
        $("serverConnectingModal")?.classList.add("hidden");
        $("serverPasswordModal")?.classList.add("hidden");
        await applyBootstrapPayload(res);
        if (res.auto_pull_gdrive) {
          await runBackgroundStartupChecks(res);
        }
        showToast("로컬 모드로 전환했습니다.", "success");
      } finally {
        setServerConnectingModalBusy(false);
      }
    };
    $("serverConnSwitchLocalPullBtn")?.addEventListener("click", () => switchLocalFromModal(true));
    $("serverConnSwitchLocalBtn")?.addEventListener("click", () => switchLocalFromModal(false));
    $("serverPasswordLocalBtn")?.addEventListener("click", () => switchLocalFromModal(false));
    $("serverConnOpenCacheBtn")?.addEventListener("click", async () => {
      if (serverConnectSwitching) return;
      stopServerConnectRetry();
      setServerConnectingModalBusy(true, "오프라인 캐시를 불러오는 중…");
      try {
        const cachedBoot = await BW.offline?.getSnapshot?.("bootstrap");
        if (!cachedBoot || !cachedBoot.ok) {
          setServerConnectingModalBusy(false, "저장된 오프라인 캐시가 없습니다. 로컬 모드로 전환해 주세요.");
          showToast("저장된 오프라인 캐시가 없습니다. 로컬 모드로 전환해 주세요.", "info");
          scheduleNextServerConnectRetry(3000);
          return;
        }
        $("serverConnectingModal")?.classList.add("hidden");
        await applyBootstrapPayload({ ...cachedBoot, remote_mode: true });
        BW.editor?.markOfflineDetected?.();
        showToast("오프라인 캐시로 열었습니다 (연결 복구 시 자동 동기화).", "info");
      } finally {
        setServerConnectingModalBusy(false);
      }
    });
    $("serverConnChangeUrlBtn")?.addEventListener("click", async () => {
      if (serverConnectSwitching) return;
      const val = $("serverConnChangeUrlInput")?.value.trim() || "";
      if (!val) return showToast("서버 주소를 입력하세요.", "error");
      stopServerConnectRetry();
      setServerConnectingModalBusy(true, "새 서버 주소로 연결하는 중…");
      try {
        const r = await BW.api.callApi("set_server_connection", "server", val);
        if (!r || !r.ok) {
          setServerConnectingModalBusy(false, r?.error || "주소 변경 실패");
          scheduleNextServerConnectRetry(3000);
          return showToast(r?.error || "주소 변경 실패", "error");
        }
        if ($("serverConnectingUrlText")) $("serverConnectingUrlText").textContent = r.server_url || val;
        const boot = await BW.api.callApi("get_bootstrap");
        setServerConnectingModalBusy(false);
        await handleBootstrapResult(boot);
      } finally {
        setServerConnectingModalBusy(false);
      }
    });
    const submitServerPassword = async () => {
      const pw = $("serverPasswordInput")?.value || "";
      const errBox = $("serverPasswordErrorBox");
      const btn = $("serverPasswordSubmitBtn");
      if (!pw) return showToast("비밀번호를 입력하세요.", "error");
      if (btn) btn.disabled = true;
      if (errBox) errBox.classList.add("hidden");
      try {
        const loginRes = await BW.api.callApi("server_auth_login", pw);
        if (!loginRes || !loginRes.ok) {
          if (errBox) {
            errBox.textContent = loginRes?.error || "비밀번호가 올바르지 않습니다.";
            errBox.classList.remove("hidden");
          }
          return;
        }
        $("serverPasswordModal")?.classList.add("hidden");
        const boot = await BW.api.callApi("get_bootstrap");
        await handleBootstrapResult(boot);
      } finally {
        if (btn) btn.disabled = false;
      }
    };
    $("serverPasswordSubmitBtn")?.addEventListener("click", submitServerPassword);
    $("serverPasswordInput")?.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        submitServerPassword();
      }
    });

    // Local-mode server availability banner handlers
    $("serverAvailableBackupSwitchBtn")?.addEventListener("click", () => {
      switchToSavedServerFromBanner({ backupFirst: true });
    });
    $("serverAvailableSwitchBtn")?.addEventListener("click", () => {
      switchToSavedServerFromBanner({ backupFirst: false });
    });
    $("serverAvailableDismissBtn")?.addEventListener("click", () => {
      serverWatch.dismissedSessionUrl = getSavedServerUrl();
      stopServerAvailabilityWatch({ clearAvailable: true });
    });
    $("serverAvailableSuppressBtn")?.addEventListener("click", async () => {
      const res = await BW.api.callApi("set_server_banner_suppressed", true);
      if (!res || !res.ok) {
        return showToast(res?.error || "알림 숨김 설정 저장 실패", "error");
      }
      if (BW.state.appState) {
        BW.state.appState.suppress_server_available_banner = true;
      }
      const notifyChk = $("serverAvailableNotifyChk");
      if (notifyChk) notifyChk.checked = false;
      stopServerAvailabilityWatch({ clearAvailable: true });
      showToast("서버 연결 알림을 더 이상 띄우지 않습니다. 설정(6. 내 서버 연결 모드)에서 다시 켤 수 있습니다.", "info");
    });

    // Startup Google Login modal handlers
    const dismissStartupLoginModal = () => {
      $("googleLoginModal")?.classList.add("hidden");
      if (!BW.state.hasBook) $("bookModal")?.classList.remove("hidden");
    };
    $("startupSkipLoginBtn")?.addEventListener("click", dismissStartupLoginModal);
    $("closeGoogleLoginModalBtn")?.addEventListener("click", dismissStartupLoginModal);
    $("startupGoogleLoginBtn")?.addEventListener("click", async () => {
      if (BW.state.remoteMode) {
        await BW.backup?.openServerGdriveLoginModal?.();
        return;
      }
      const btn = $("startupGoogleLoginBtn");
      const publicPc = BW.state.appMode === "android" ? false : Boolean($("startupPublicPcChk")?.checked);
      BW.backup?.setLoginError?.("");
      BW.state.gdriveLoginInProgress = true;
      if (btn) {
        btn.disabled = true;
        btn.textContent = "브라우저 로그인 대기 중…";
      }
      try {
        const res = await BW.api.callApi("login_gdrive", publicPc);
        if (!res.ok) {
          const errMsg = res.error || "Google 로그인 실패";
          BW.backup?.setLoginError?.(errMsg);
          return showToast(errMsg, "error");
        }
        if (res.pending_foreground) {
          BW.state.gdrivePendingForeground = true;
          if (document.visibilityState === "visible") {
            await syncGdriveAuthOnResume();
          } else {
            showToast("인증 코드를 받았습니다. 앱으로 돌아오면 자동으로 마무리됩니다.", "info");
          }
          return;
        }
        BW.state.gdrivePendingForeground = false;
        BW.backup?.setLoginError?.("");
        $("googleLoginModal")?.classList.add("hidden");
        await BW.backup?.refresh?.();
        showToast(
          publicPc ? "공용 PC 모드로 로그인되었습니다." : "Google Drive 계정이 연결되었습니다.",
          "success"
        );
        if (!BW.state.hasBook) {
          $("bookModal")?.classList.remove("hidden");
          await loadRemoteBooks();
        } else {
          await checkRemoteSyncAndPrompt();
        }
      } finally {
        BW.state.gdriveLoginInProgress = false;
        if (btn) {
          btn.disabled = false;
          btn.textContent = "🔑 Google로 로그인";
        }
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (document.hidden || document.visibilityState === "hidden") {
        clearServerWatchTimer();
        clearServerConnectRetryTimer();
        return;
      }
      if (document.visibilityState === "visible") {
        syncGdriveAuthOnResume();
        if (isServerConnectingModalVisible()) {
          if (!serverConnectBusy && !serverConnectSwitching) {
            runServerConnectRetryOnce(serverConnectGen);
          }
          return;
        }
        if (BW.state.remoteMode) {
          BW.editor?.refreshEditLockStatus?.();
          if (BW.editor?.hasUnsentChanges?.()) BW.editor?.kickOfflineSync?.();
          else BW.editor?.checkServerRevisionOnResume?.();
        } else {
          probeSavedServerOnce();
        }
      }
    });
    if (typeof window.addEventListener === "function") {
      window.addEventListener("online", () => {
        if (isServerConnectingModalVisible()) {
          if (!serverConnectBusy && !serverConnectSwitching) {
            runServerConnectRetryOnce(serverConnectGen);
          }
          return;
        }
        if (BW.state.remoteMode) {
          BW.editor?.refreshEditLockStatus?.();
          if (BW.editor?.hasUnsentChanges?.()) {
            showToast("네트워크가 복구되어 오프라인 편집본을 동기화합니다.", "info");
          }
          BW.editor?.kickOfflineSync?.();
        } else {
          probeSavedServerOnce({ force: true });
        }
      });
      window.addEventListener("focus", () => {
        syncGdriveAuthOnResume();
        if (BW.state.remoteMode) {
          BW.editor?.refreshEditLockStatus?.();
        } else {
          probeSavedServerOnce();
        }
      });
    }

    $("remoteBooksList")?.addEventListener("click", async (e) => {
      const btn = e.target.closest(".restore-remote-slug-btn");
      if (!btn) return;
      const slug = btn.dataset.slug;
      const ok = await BW.ui.confirmDialog({
        title: "Google Drive에서 책 내려받기",
        message: `"${slug}" 책을 이 PC의 books 폴더에 내려받아 열까요?`,
        confirmText: "내려받아 열기",
      });
      if (!ok) return;
      const res = await BW.api.callApi("restore_remote_book", slug, "");
      if (!res.ok) return showToast(res.error || "원격 책 복원 실패", "error");
      $("bookModal")?.classList.add("hidden");
      await applyBootstrapPayload(res);
      showToast(`"${slug}" 책을 내려받아 열었습니다.`, "success");
    });

    $("importBookZipBtn")?.addEventListener("click", async () => {
      const res = await BW.api.callApi("import_book_zip", "", "");
      if (res.cancelled) return;
      if (!res.ok) return showToast(res.error || ".zip 가져오기 실패", "error");
      $("bookModal")?.classList.add("hidden");
      await applyBootstrapPayload(res);
      showToast("휴대용 책 묶음(.zip)을 열었습니다.", "success");
    });

    $("exportBookZipBtn")?.addEventListener("click", async () => {
      if (!BW.state.hasBook) return showToast("먼저 열려 있는 책이 있어야 합니다.", "error");
      await BW.editor.flushCurrent();
      const res = await BW.api.callApi("export_book_zip", "");
      if (res.cancelled) return;
      if (!res.ok) return showToast(res.error || ".zip 내보내기 실패", "error");
      showToast(`휴대용 .zip 저장 완료: ${res.zip_path}`, "success");
    });

    // Backup & Proof view controls
    $("verifyIntegrityBtn")?.addEventListener("click", async () => {
      const res = await BW.api.callApi("verify_integrity");
      const badge = $("integrityStatusBadge");
      const detail = $("integrityDetailBox");
      if (!res.integrity) return showToast(res.error || "검증 실패", "error");
      const info = res.integrity;
      badge.textContent = info.ok ? "✓ 해시 체인 및 재연 무결성 통과" : "✗ 무결성 이상 감지";
      badge.style.color = info.ok ? "var(--green)" : "var(--danger)";
      detail.textContent = `저널 총 ${formatNumber(info.total_journal_rows)}건 · SQLite=${info.sqlite_integrity} · 최신 체인 해시: ${(info.latest_chain_hash || "").slice(0, 20)}…`;
    });

    $("createProofBtn")?.addEventListener("click", async () => {
      const res = await BW.api.callApi("create_daily_proof");
      if (!res.ok) return showToast(res.error, "error");
      await refreshProofList();
      showToast(
        res.proof.tsa_status === "stamped" ? "RFC 3161 시간 도장을 발급받았습니다." : "오프라인 상태로 .tsq 요청서를 저장했습니다.",
        res.proof.tsa_status === "stamped" ? "success" : "info"
      );
    });

    $("tsaEnabledToggle")?.addEventListener("change", async (e) => {
      await BW.api.callApi("set_ui_prefs", null, null, Boolean(e.target.checked));
    });

    $("exportBookProofBtn")?.addEventListener("click", () => BW.replay.exportBookProof());

    $("skipShutdownBackupBtn")?.addEventListener("click", async () => {
      const btn = $("skipShutdownBackupBtn");
      if (btn) {
        btn.disabled = true;
        btn.textContent = "종료 중…";
      }
      await BW.api.callApi("skip_close_backup");
    });

    // Sync Android InputMethodManager on non-contenteditable text input focus
    // (works around Chromium WebView keeping stale inputType=0x0 after initial/programmatic focus)
    let androidImeRestartTimer = null;
    document.addEventListener("focusin", (e) => {
      if (BW.platform !== "android" || !isRestartableTextInput(e?.target)) return;
      const target = e.target;
      clearTimeout(androidImeRestartTimer);
      androidImeRestartTimer = null;
      requestAnimationFrame(() => {
        clearTimeout(androidImeRestartTimer);
        androidImeRestartTimer = setTimeout(() => {
          androidImeRestartTimer = null;
          if (document.activeElement === target && isRestartableTextInput(target)) {
            BW.android?.restartInput?.();
          }
        }, 50);
      });
    });
    document.addEventListener("focusout", () => {
      clearTimeout(androidImeRestartTimer);
      androidImeRestartTimer = null;
    });

    // Global keyboard shortcuts
    document.addEventListener("keydown", async (e) => {
      if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        const k = e.key.toLowerCase();
        if (k === "s") {
          e.preventDefault();
          await BW.editor.flushCurrent();
          showToast("원고를 안전하게 저장했습니다.", "success");
          return;
        }
        if (k === "f" && e.shiftKey) {
          e.preventDefault();
          toggleFocusMode();
          return;
        }
        if (k === "f" && !e.shiftKey) {
          e.preventDefault();
          BW.editor.openSearchBar(false);
          return;
        }
        if (k === "h" && !e.shiftKey) {
          e.preventDefault();
          BW.editor.openSearchBar(true);
          return;
        }
      }
      if (e.altKey && !e.ctrlKey && !e.metaKey) {
        const k = e.key.toLowerCase();
        if (k === "l") { e.preventDefault(); BW.editor.toggleManuscriptLock(); return; }
        if (k === "x") { e.preventDefault(); BW.editor.moveSelectionToDrawer(); return; }
      }
      if (e.key === "Escape") {
        if (!$("shutdownModal")?.classList.contains("hidden")) return;
        if (!$("conflictResolveModal")?.classList.contains("hidden")) return;
        if (!$("serverConnectingModal")?.classList.contains("hidden") && !BW.state.hasBook) return;
        if (!$("serverPasswordModal")?.classList.contains("hidden") && !BW.state.hasBook) return;
        if (BW.ui?.closeActiveDialog?.()) return;
        if (!$("googleLoginModal")?.classList.contains("hidden")) {
          $("googleLoginModal")?.classList.add("hidden");
          if (!BW.state.hasBook) $("bookModal")?.classList.remove("hidden");
          return;
        }
        moreMenu?.classList.remove("open");
        themePop?.classList.add("hidden");
        $("editorContextMenu")?.classList.add("hidden");
        const openModals = document.querySelectorAll(".modal-backdrop:not(.hidden)");
        if (openModals.length) {
          openModals.forEach((m) => m.classList.add("hidden"));
          BW.replay?.stopPlayback?.();
          return;
        }
        if (!$("searchBar")?.classList.contains("hidden")) {
          BW.editor?.closeSearchBar?.();
          return;
        }
        if (document.body.classList.contains("focus-mode")) {
          toggleFocusMode();
        }
      }
    });
  }

  async function checkRemoteSyncAndPrompt() {
    if (!BW.state.hasBook || BW.state.appMode === "guest") return;
    const syncRes = await BW.api.callApi("check_remote_sync");
    if (syncRes.ok && syncRes.has_newer) {
      const ok = await BW.ui.confirmDialog({
        title: "Google Drive 최신 작업본 감지",
        message: `Google Drive에 이 PC보다 더 최신 백업(${syncRes.remote_latest_db})이 있습니다.\n최신본으로 바로 동기화해 이어서 집필할까요?\n(현재 로컬 원고는 자동 백업본으로 먼저 보관됩니다)`,
        confirmText: "최신본 이어받기",
        cancelText: "지금은 건너뛰기",
      });
      if (ok) {
        const pulled = await BW.api.callApi("pull_remote_into_current");
        if (!pulled.ok) {
          showToast(pulled.error || "동기화 실패", "error");
        } else {
          await applyBootstrapPayload(pulled);
          showToast("Google Drive 최신 작업본을 반영했습니다.", "success");
        }
      }
    }
  }

  let resumeSyncBusy = false;

  async function syncGdriveAuthOnResume() {
    if (resumeSyncBusy) return;
    const modalOpen = Boolean($("googleLoginModal") && !$("googleLoginModal").classList.contains("hidden"));
    if (!modalOpen && !BW.state.gdriveLoginInProgress && !BW.state.gdrivePendingForeground) {
      return;
    }
    resumeSyncBusy = true;
    try {
      const res = await BW.api.callApi("complete_pending_gdrive_login");
      if (res && res.status && res.status.signed_in) {
        BW.state.gdrivePendingForeground = false;
        BW.backup?.setLoginError?.("");
        const wasStartupModalOpen = Boolean($("googleLoginModal") && !$("googleLoginModal").classList.contains("hidden"));
        $("googleLoginModal")?.classList.add("hidden");
        await BW.backup?.refresh?.();
        if (wasStartupModalOpen || res.completed) {
          showToast("Google Drive 계정이 연결되었습니다.", "success");
        }
        if (wasStartupModalOpen) {
          if (!BW.state.hasBook) {
            $("bookModal")?.classList.remove("hidden");
            await _loadRemoteBooks();
          } else {
            await checkRemoteSyncAndPrompt();
          }
        }
      } else if (res && !res.ok && res.error) {
        BW.state.gdrivePendingForeground = Boolean(res.pending_foreground);
        BW.backup?.setLoginError?.(res.error);
        showToast(res.error, "error");
      } else if (res && res.status && res.status.last_login_error) {
        BW.backup?.setLoginError?.(res.status.last_login_error);
      }
    } finally {
      resumeSyncBusy = false;
    }
  }

  async function runBackgroundStartupChecks(boot) {
    try {
      if (boot.bg_backup_notice) {
        showToast(boot.bg_backup_notice, "error");
      }
      const gstat = boot.gdrive_status || {};
      let signedIn = Boolean(gstat.signed_in);
      let loginErr = String(gstat.last_login_error || "");
      if (gstat.oauth_configured && !signedIn && gstat.pending_login) {
        const doneRes = await BW.api.callApi("complete_pending_gdrive_login");
        if (doneRes && doneRes.status && doneRes.status.signed_in) {
          signedIn = true;
          loginErr = "";
          BW.backup?.setLoginError?.("");
          await BW.backup?.refresh?.();
          showToast("Google Drive 계정이 연결되었습니다.", "success");
          if (!BW.state.hasBook) {
            $("bookModal")?.classList.remove("hidden");
            await _loadRemoteBooks();
          }
        } else if (doneRes && !doneRes.ok && doneRes.error) {
          loginErr = String(doneRes.error);
        }
      }
      const needLogin = Boolean(gstat.oauth_configured && !signedIn);
      if (needLogin) {
        if ($("startupPublicPcChk")) {
          $("startupPublicPcChk").checked = boot.app_mode === "guest";
        }
        if (loginErr) {
          BW.backup?.setLoginError?.(loginErr);
        }
        $("bookModal")?.classList.add("hidden");
        $("googleLoginModal")?.classList.remove("hidden");
        if (boot.auto_pull_gdrive) {
          showToast("로컬 모드로 전환했습니다. Google 로그인 후 백업을 받아 이어 쓸 수 있습니다.", "info");
        }
      } else if (boot.auto_pull_gdrive && signedIn) {
        if (!BW.state.hasBook) {
          $("bookModal")?.classList.remove("hidden");
          await _loadRemoteBooks();
          showToast("로컬 모드로 전환했습니다. Google Drive에서 기존 책을 내려받아 이어 쓰세요.", "info");
        } else {
          await checkRemoteSyncAndPrompt();
          showToast("로컬 모드로 전환했습니다. Google Drive 백업 상태를 확인했습니다.", "info");
        }
      } else {
        await checkRemoteSyncAndPrompt();
      }
      if (boot.app_state?.auto_check_updates && boot.app_state?.github_repo) {
        await BW.backup?.checkForUpdates?.(true);
      }
    } catch (_err) {
      // Background checks must never block the editor
    }
  }

  async function init() {
    try {
      const missingMods = ["tree", "editor", "inspector", "macros", "replay", "publish", "backup"].filter(
        (name) => !BW[name]
      );
      if (missingMods.length > 0) {
        clearBootModeAttr();
        signalStartupUiReady();
        const heading = $("bookTitleHeading");
        if (heading) heading.textContent = "로딩 실패 (재실행 필요)";
        showToast(`일부 스크립트를 불러오지 못했습니다 (${missingMods.join(", ")}). 앱을 다시 실행해 주세요.`, "error");
        return;
      }

      setupResponsiveSidebars();
      BW.tree.bindTreeEvents();
      BW.editor.bindEditorEvents();
      BW.inspector.bindInspectorEvents();
      BW.macros.initMacrosModal();
      BW.replay.bindReplayEvents();
      BW.publish.bindPublishEvents();
      BW.backup.bindBackupEvents();
      bindGlobalUi();

      await BW.api.waitForBridge();
      const boot = await BW.api.callApi("get_bootstrap");
      await handleBootstrapResult(boot);
    } catch (err) {
      clearBootModeAttr();
      signalStartupUiReady();
      console.error("BookWorkshop init failed:", err);
      const heading = $("bookTitleHeading");
      if (heading) heading.textContent = "초기화 오류";
      showToast(`초기화 오류: ${err && err.message ? err.message : err}`, "error");
    }
  }

  function renderShutdownProgress(payload) {
    const info = payload || {};
    const modal = $("shutdownModal");
    if (!modal) return;
    if (modal.classList.contains("hidden")) {
      const skipResetBtn = $("skipShutdownBackupBtn");
      if (skipResetBtn) {
        skipResetBtn.disabled = false;
        skipResetBtn.textContent = "백업 건너뛰고 바로 종료";
      }
      modal.classList.remove("hidden");
    }
    const statusEl = $("shutdownStatusText");
    if (statusEl && info.detail) {
      statusEl.textContent = info.detail;
    }
    const fill = $("shutdownProgressFill");
    if (fill && typeof info.percent === "number") {
      const pct = Math.max(0, Math.min(100, info.percent));
      fill.style.width = `${pct}%`;
    }
    const skipBtn = $("skipShutdownBackupBtn");
    if (skipBtn) {
      skipBtn.classList.toggle("hidden", !info.can_skip);
    }
    const stepOrder = ["flush", "snapshot", "proof", "upload"];
    const step = String(info.step || "flush");
    const activeIdx = stepOrder.indexOf(step);
    document.querySelectorAll("#shutdownStepsList li").forEach((li) => {
      const name = li.dataset.step;
      const idx = stepOrder.indexOf(name);
      li.classList.remove("active", "done", "error");
      if (step === "done") {
        li.classList.add("done");
      } else if (step === "error") {
        li.classList.add(name === "upload" ? "error" : "done");
      } else if (activeIdx >= 0) {
        if (idx < activeIdx) li.classList.add("done");
        else if (idx === activeIdx) li.classList.add("active");
      }
    });
  }

  BW.onShutdownProgress = renderShutdownProgress;

  BW.app = {
    applyBootstrapPayload,
    runBackgroundStartupChecks,
    switchView,
    closeMobileOverlays,
    setMobileKeyboardOpen,
    handleAndroidBack,
    syncGdriveAuthOnResume,
    stopServerConnectRetry,
    refreshServerAvailabilityWatch,
    stopServerAvailabilityWatch,
    probeSavedServerOnce,
    updateServerAvailableBannerText: renderServerAvailableBanner,
    setServerProbeConfig: (cfg) => {
      if (!cfg || typeof cfg !== "object") return;
      if (Number.isFinite(cfg.baseIntervalMs)) serverWatch.baseIntervalMs = Math.max(10, Number(cfg.baseIntervalMs));
      if (Number.isFinite(cfg.maxIntervalMs)) serverWatch.maxIntervalMs = Math.max(10, Number(cfg.maxIntervalMs));
      if (Number.isFinite(cfg.initialDelayMs)) serverWatch.initialDelayMs = Math.max(0, Number(cfg.initialDelayMs));
      if (Number.isFinite(cfg.minEventGapMs)) serverWatch.minEventGapMs = Math.max(0, Number(cfg.minEventGapMs));
    },
    loadRemoteBooks: () => _loadRemoteBooks(),
    reloadFromBackend: async () => {
      const boot = await BW.api.callApi("get_bootstrap");
      await handleBootstrapResult(boot);
    },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
