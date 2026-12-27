/* BookWorkshop Lite — Backup, Recovery Drill, Restore & AI-Free Proof View */
"use strict";

(function () {
  const BW = window.BW;
  const { $, escapeHtml, formatNumber, formatRelativeTime, showToast } = BW.util;

  let latestUpdateInfo = null;
  let promptedVersion = "";
  let updateInProgress = false;
  let cachedInstallers = null;
  let cachedInstallersRepo = null;
  let activeQrUrl = "";
  let activeServerAuthUrl = "";

  function isServerModeUi() {
    return BW.platform === "web" || BW.state.appMode === "server";
  }

  function setServerLoginError(msg) {
    const box = $("serverGdriveErrorBox");
    const clean = String(msg || "").trim();
    if (!box) return;
    box.textContent = clean;
    box.classList.toggle("hidden", !clean);
  }

  async function openServerGdriveLoginModal() {
    setLoginError("");
    setServerLoginError("");
    const res = await BW.api.callApi("start_server_gdrive_login");
    if (!res || !res.ok || !res.auth_url) {
      const errMsg = res?.error || "Google 로그인 링크를 만들지 못했습니다.";
      setLoginError(errMsg);
      showToast(errMsg, "error");
      return false;
    }
    activeServerAuthUrl = String(res.auth_url);
    if ($("serverGdriveCallbackInput")) $("serverGdriveCallbackInput").value = "";
    $("serverGdriveLoginModal")?.classList.remove("hidden");
    return true;
  }

  async function submitServerGdriveCallback() {
    const val = $("serverGdriveCallbackInput")?.value.trim() || "";
    const btn = $("serverGdriveCompleteBtn");
    if (!val) {
      setServerLoginError("주소창 전체 URL 또는 인증 코드를 붙여넣어 주세요.");
      return;
    }
    setServerLoginError("");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "확인 중…";
    }
    try {
      const res = await BW.api.callApi("complete_server_gdrive_login", val);
      if (!res || !res.ok) {
        const errMsg = res?.error || "Google 로그인 완료 실패";
        setServerLoginError(errMsg);
        showToast(errMsg, "error");
        return;
      }
      activeServerAuthUrl = "";
      $("serverGdriveLoginModal")?.classList.add("hidden");
      $("googleLoginModal")?.classList.add("hidden");
      setLoginError("");
      renderStatus(res);
      showToast("Google Drive 계정이 서버에 연결되었습니다.", "success");
      if (!BW.state.hasBook) {
        $("bookModal")?.classList.remove("hidden");
        await BW.app?.loadRemoteBooks?.();
      }
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "✓ 로그인 완료";
      }
    }
  }

  async function copyUrlToClipboard(url) {
    const val = String(url || "").trim();
    if (!val) return false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(val);
        return true;
      }
    } catch (_err) {
      // Fallback below
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = val;
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      ta.style.top = "0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      const copied = typeof document.execCommand === "function" ? document.execCommand("copy") : false;
      ta.remove();
      return Boolean(copied);
    } catch (_err) {
      return false;
    }
  }

  function openQrDownloadModal(kind, item) {
    if (!item || !item.download_url) return;
    activeQrUrl = String(item.download_url);
    const titleLabel = kind === "apk" ? "Android 설치 파일 (.apk)" : "Windows 설치 파일 (.exe)";
    const sizeTxt = formatBytes(item.asset_size);
    const metaParts = [item.tag || (item.version ? `v${item.version}` : ""), item.asset_name || ""];
    if (sizeTxt) metaParts.push(sizeTxt);
    if ($("qrModalTitle")) $("qrModalTitle").textContent = `📱 ${titleLabel}`;
    if ($("qrModalSubtitle")) $("qrModalSubtitle").textContent = metaParts.filter(Boolean).join(" · ");
    if ($("qrModalSvgBox")) {
      $("qrModalSvgBox").innerHTML = item.qr_svg || '<div style="font-size:12px; color:#555;">QR 생성 실패</div>';
    }
    if ($("qrModalUrlText")) $("qrModalUrlText").textContent = activeQrUrl;
    $("qrDownloadModal")?.classList.remove("hidden");
  }

  function renderInstallerDownloads(res) {
    const box = $("installerDownloadsList");
    if (!box) return;
    if (!res || !res.ok) {
      box.innerHTML = `<div style="font-size:12.5px; color:var(--danger);">${escapeHtml(res?.error || "설치 파일 목록을 불러오지 못했습니다.")}</div>`;
      return;
    }
    if (!res.configured) {
      box.innerHTML = '<div style="font-size:12.5px; color:var(--muted);">GitHub 저장소를 입력하고 저장하면 PC/Android 설치 링크와 QR 코드가 표시됩니다.</div>';
      return;
    }
    const items = [
      { kind: "exe", icon: "🪟", label: "Windows PC (.exe)", data: res.exe },
      { kind: "apk", icon: "🤖", label: "Android 모바일 (.apk)", data: res.apk },
    ];
    const rows = items.map(({ kind, icon, label, data }) => {
      if (!data || !data.download_url) {
        return `
          <div class="installer-row">
            <div class="installer-row-info">
              <strong>${icon} ${escapeHtml(label)}</strong>
              <span class="installer-row-meta">릴리스에 등록된 파일이 아직 없습니다.</span>
            </div>
          </div>
        `;
      }
      const sizeTxt = formatBytes(data.asset_size);
      const meta = [data.tag || (data.version ? `v${data.version}` : ""), data.asset_name || "", sizeTxt].filter(Boolean).join(" · ");
      return `
        <div class="installer-row">
          <div class="installer-row-info">
            <strong>${icon} ${escapeHtml(label)}</strong>
            <span class="installer-row-meta">${escapeHtml(meta)}</span>
          </div>
          <div class="installer-row-actions">
            <button class="mini-btn accent installer-open-btn" type="button" data-kind="${kind}">⬇️ 다운로드</button>
            <button class="mini-btn installer-copy-btn" type="button" data-kind="${kind}">🔗 링크 복사</button>
            <button class="mini-btn installer-qr-btn" type="button" data-kind="${kind}">📱 QR</button>
          </div>
        </div>
      `;
    });
    if (res.releases_url) {
      rows.push(
        `<div style="display:flex; justify-content:flex-end;">` +
        `<button class="mini-btn installer-releases-btn" type="button">GitHub Releases 전체 보기 ›</button>` +
        `</div>`
      );
    }
    box.innerHTML = rows.join("");
  }

  async function loadInstallerDownloads(force = false) {
    const repo = String(BW.state.appState?.github_repo || "").trim();
    if (!force && cachedInstallers && cachedInstallersRepo === repo) {
      renderInstallerDownloads(cachedInstallers);
      return cachedInstallers;
    }
    const btn = $("refreshInstallersBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await BW.api.callApi("get_installer_downloads");
      if (res && res.ok) {
        cachedInstallers = res;
        cachedInstallersRepo = repo;
      }
      renderInstallerDownloads(res);
      return res;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function formatBytes(bytes) {
    const num = Number(bytes || 0);
    if (!Number.isFinite(num) || num <= 0) return "";
    if (num < 1024) return `${num} B`;
    if (num < 1024 * 1024) return `${Math.max(1, Math.round(num / 1024))} KB`;
    return `${(num / (1024 * 1024)).toFixed(1)} MB`;
  }

  function setUpdateModalBusy(busy, progressText = "") {
    updateInProgress = Boolean(busy);
    const nowBtn = $("updateNowBtn");
    const laterBtn = $("updateLaterBtn");
    const closeBtn = $("closeUpdatePromptModalBtn");
    const installBtn = $("installUpdateBtn");
    const progEl = $("updateModalProgress");
    if (nowBtn) {
      nowBtn.disabled = updateInProgress;
      nowBtn.textContent = updateInProgress ? "업데이트 적용 중…" : "지금 업데이트";
    }
    if (laterBtn) laterBtn.disabled = updateInProgress;
    if (closeBtn) closeBtn.disabled = updateInProgress;
    if (installBtn) installBtn.disabled = updateInProgress;
    if (progEl) {
      progEl.textContent = progressText || "새 버전을 내려받아 적용하고 있습니다…";
      progEl.classList.toggle("hidden", !updateInProgress);
    }
  }

  function openUpdateModal(info) {
    if (!info || !info.has_update) return;
    latestUpdateInfo = info;
    const modal = $("updatePromptModal");
    if (!modal) return;
    const summaryEl = $("updateModalSummary");
    const notesEl = $("updateModalNotes");
    const sizeTxt = formatBytes(info.asset_size);
    const isDesktopShellTarget = info.update_target === "desktop_shell";
    const kindTxt = isDesktopShellTarget
      ? (info.update_type === "bundle" ? "PC 앱(서버 모드) 경량 코드 업데이트" : "PC 실행 파일 전체 업데이트")
      : (info.update_type === "bundle"
        ? "경량 코드 업데이트"
        : (info.update_type === "apk" ? "안드로이드 앱(APK) 업데이트" : "실행 파일 전체 업데이트"));
    const metaParts = [kindTxt];
    if (sizeTxt) metaParts.push(`약 ${sizeTxt}`);

    if (summaryEl) {
      const returnNote = isDesktopShellTarget
        ? `<br><span style="font-size:12px; color:var(--green);">업데이트 후 서버 모드로 자동 복귀합니다.</span>`
        : "";
      summaryEl.innerHTML =
        `<strong>새 버전 v${escapeHtml(info.latest_version)}</strong>이 있습니다. 지금 업데이트할까요?<br>` +
        `<span style="font-size:12.5px; color:var(--muted);">현재 v${escapeHtml(info.current_version)} · ${escapeHtml(metaParts.join(" · "))}</span>` +
        returnNote;
    }
    const notes = String(info.release_notes || "").trim();
    if (notesEl) {
      notesEl.textContent = notes;
      notesEl.classList.toggle("hidden", !notes);
    }
    setUpdateModalBusy(false);
    modal.classList.remove("hidden");
  }

  function closeUpdateModal() {
    if (updateInProgress) return;
    $("updatePromptModal")?.classList.add("hidden");
  }

  async function runInstallUpdate({ fromModal = false } = {}) {
    if (updateInProgress) return;
    const info = latestUpdateInfo;
    const isBundle = info?.update_type === "bundle";
    const isApk = info?.update_type === "apk";
    const prepMsg = isBundle
      ? "경량 코드 번들을 내려받아 검증·적용하고 있습니다…"
      : (isApk
        ? "안드로이드 새 APK를 내려받아 설치를 준비하고 있습니다…"
        : "새 실행 파일을 내려받아 준비하고 있습니다…");
    if (!fromModal && $("updatePromptModal")) {
      $("updatePromptModal").classList.remove("hidden");
    }
    setUpdateModalBusy(true, prepMsg);
    try {
      try {
        if (BW.editor?.flushCurrent) {
          await BW.editor.flushCurrent();
        }
      } catch (_err) {
        // Transient network error must not block native shell updates
      }
      let res;
      if (info?.update_target === "desktop_shell" || info?.update_target === "android_shell") {
        res = await BW.shell.installShellUpdate(
          BW.state.appState?.github_repo || "",
          info?.apk_download_url || info?.download_url || ""
        );
      } else if (isServerModeUi()) {
        setUpdateModalBusy(false);
        return showToast(
          "웹 브라우저에서는 서버를 직접 교체할 수 없습니다. UserLAnd 서버에서 update.sh를 실행하거나 아래 설치 파일을 이용하세요.",
          "info"
        );
      } else {
        res = await BW.api.callApi("install_app_update");
      }
      if (!res || !res.ok) {
        setUpdateModalBusy(false);
        return showToast(res?.error || "업데이트 설치 실패", "error");
      }
      if (res.needs_install_permission) {
        setUpdateModalBusy(false);
        showToast(res.message || "설정에서 '이 출처 허용'을 켠 뒤 다시 시도해 주세요.", "info");
      } else if (res.apk_installer_launched) {
        setUpdateModalBusy(false);
        closeUpdateModal();
        showToast(res.message || "안드로이드 설치 화면이 열렸습니다.", "success");
      } else if (res.dev_mode) {
        setUpdateModalBusy(false);
        closeUpdateModal();
        showToast(res.message || "개발 모드 스테이징 완료", "info");
      } else {
        setUpdateModalBusy(true, "업데이트 적용을 위해 잠시 후 앱을 다시 엽니다…");
        showToast("업데이트 적용을 위해 잠시 후 재실행됩니다.", "success");
      }
    } catch (err) {
      setUpdateModalBusy(false);
      showToast(`업데이트 설치 실패: ${err && err.message ? err.message : err}`, "error");
    }
  }

  function setLoginError(message) {
    const msg = String(message || "").trim();
    ["googleLoginErrorBox", "gdriveLoginErrorBox"].forEach((id) => {
      const box = $(id);
      if (!box) return;
      box.textContent = msg;
      box.classList.toggle("hidden", !msg);
    });
  }

  function renderStatus(res) {
    const statusBox = $("gdriveStatusLine");
    const loginBtn = $("gdriveLoginBtn");
    const logoutBtn = $("gdriveLogoutBtn");
    const reconnectBtn = $("reconnectGdriveBtn");
    const clientDetails = $("gdriveClientDetails");
    const historyBox = $("backupHistoryList");
    if (!res || !res.ok) {
      if (statusBox) statusBox.textContent = res?.error || "백업 상태를 읽을 수 없습니다.";
      return;
    }
    const st = res.status || {};
    const cfg = res.settings || {};

    if (statusBox) {
      if (!st.oauth_configured) {
        statusBox.innerHTML = '<span style="color:var(--warn);">Google OAuth 클라이언트 미설정</span> — 아래 <code>client_secret.json 불러오기</code>로 1회 등록하면 바로 Google 로그인을 쓸 수 있습니다.';
        if (clientDetails) clientDetails.open = true;
      } else if (!st.signed_in) {
        statusBox.innerHTML = '<span style="color:var(--warn);">Google 계정 로그인 필요</span> — 위 <strong>🔑 Google로 로그인</strong> 버튼을 눌러 Drive 권한을 연결하세요.';
      } else if (st.auth_expired) {
        statusBox.innerHTML = '<span style="color:var(--danger);">Google Drive 인증이 만료되었습니다.</span> 재로그인 버튼으로 1클릭 갱신하세요.';
      } else {
        const who = st.email ? ` (${escapeHtml(st.email)})` : "";
        const pubTag = st.public_pc_mode ? ' · <span style="color:var(--warn);">공용 PC 모드</span>' : "";
        const lastTxt = st.last_backup
          ? `마지막 백업: ${escapeHtml(formatRelativeTime(st.last_backup.timestamp))} (${escapeHtml(st.last_backup.db_filename)})`
          : "아직 클라우드 백업 기록 없음";
        statusBox.innerHTML = `<span style="color:var(--green); font-weight:700;">✓ Google Drive 연결됨${who}</span>${pubTag} · 폴더: <code>${escapeHtml(st.remote_target)}</code> · ${lastTxt}`;
      }
    }

    if (st.signed_in && !st.auth_expired) {
      setLoginError("");
    } else if (st.last_login_error) {
      setLoginError(st.last_login_error);
    }

    loginBtn?.classList.toggle("hidden", Boolean(st.signed_in) && !st.auth_expired);
    logoutBtn?.classList.toggle("hidden", !st.signed_in);
    reconnectBtn?.classList.toggle("hidden", !st.auth_expired);
    $("importGdriveClientWebBtn")?.classList.toggle("hidden", !isServerModeUi());
    if ($("gdrivePublicPcChk") && st.signed_in) {
      $("gdrivePublicPcChk").checked = Boolean(st.public_pc_mode);
    }

    if ($("backupRemoteInput")) $("backupRemoteInput").value = cfg.backup_remote || "BookWorkshop_Backup";
    if ($("backupAutoCloseChk")) $("backupAutoCloseChk").checked = cfg.auto_backup_on_close !== false;
    if ($("backupIntervalInput")) $("backupIntervalInput").value = cfg.auto_backup_interval_min ?? 15;
    if ($("backupLibrarySyncChk")) $("backupLibrarySyncChk").checked = Boolean(cfg.sync_library_enabled);
    if ($("tsaEnabledToggle")) $("tsaEnabledToggle").checked = cfg.tsa_enabled !== false;

    if (historyBox) {
      const hist = st.history || [];
      historyBox.innerHTML = hist.length
        ? hist
            .map((h) => {
              const receiptTxt = h.server_receipt?.db_mod_time
                ? `구글 서버 기록 시각: ${escapeHtml(h.server_receipt.db_mod_time.slice(0, 19).replace("T", " "))}`
                : "업로드 완료";
              return `
                <div class="proof-row">
                  <div>
                    <strong>${escapeHtml(h.date)}</strong> (${escapeHtml(h.reason)}) · ${escapeHtml(h.db_filename)}
                    <div style="font-size:11.5px; color:var(--faint);">${receiptTxt} · 저널 ${formatNumber(h.total_journal_rows)}건</div>
                  </div>
                  <span style="font-size:12px; color:var(--green); font-weight:700;">✓ 완료</span>
                </div>
              `;
            })
            .join("")
        : '<div style="font-size:13px; color:var(--muted);">아직 Google Drive 백업 기록이 없습니다.</div>';
    }
  }

  async function checkForUpdates(silent = false) {
    const line = $("updateStatusLine");
    const installBtn = $("installUpdateBtn");
    if (!silent && line) line.textContent = "GitHub Releases에서 최신 버전을 확인하는 중…";
    const useShell = isServerModeUi() && Boolean(BW.shell?.hasShellUpdater?.());
    const res = useShell
      ? await BW.shell.checkShellUpdate(BW.state.appState?.github_repo || "")
      : await BW.api.callApi("check_app_update");
    if (!res || !res.ok) {
      if (!silent && line) line.innerHTML = `<span style="color:var(--danger);">${escapeHtml(res?.error || "확인 실패")}</span>`;
      return res;
    }
    if (!res.configured) {
      if (line) line.textContent = "GitHub 저장소가 아직 입력되지 않았습니다.";
      installBtn?.classList.add("hidden");
      return res;
    }
    if (res.has_update) {
      latestUpdateInfo = res;
      installBtn?.classList.remove("hidden");
      const sizeTxt = formatBytes(res.asset_size);
      const sizeBadge = sizeTxt ? ` · ${escapeHtml(sizeTxt)}` : "";
      if (line) {
        const targetPrefix = res.update_target === "desktop_shell"
          ? "PC 앱 새 버전"
          : (res.update_target === "android_shell" ? "안드로이드 앱 새 버전" : "새 버전");
        line.innerHTML = `<span style="color:var(--green); font-weight:700;">${targetPrefix} v${escapeHtml(res.latest_version)} 출시됨</span> (현재 v${escapeHtml(res.current_version)}${sizeBadge})`;
      }
      if (!silent || promptedVersion !== res.latest_version) {
        promptedVersion = String(res.latest_version || "");
        openUpdateModal(res);
      }
    } else {
      latestUpdateInfo = null;
      installBtn?.classList.add("hidden");
      if (!silent && line) {
        if (res.update_target === "desktop_shell") {
          line.innerHTML = `<span style="color:var(--green);">최신 PC 앱(v${escapeHtml(res.current_version)})을 사용 중입니다.</span>`;
        } else if (res.update_target === "android_shell") {
          line.innerHTML = `<span style="color:var(--green);">최신 안드로이드 앱(v${escapeHtml(res.current_version)} · APK #${escapeHtml(String(res.android_version_code || ""))})을 사용 중입니다.</span>`;
        } else {
          line.innerHTML = `<span style="color:var(--green);">최신 버전(v${escapeHtml(res.current_version)})을 사용 중입니다.</span>`;
        }
      }
    }
    return res;
  }

  async function refreshServerConnectionUi() {
    const statusLine = $("serverConnStatusLine");
    const controlsWrap = $("serverConnControlsWrap");
    const browserNote = $("serverConnBrowserNote");
    const urlInput = $("serverUrlInput");
    const switchLocalBtn = $("switchLocalModeBtn");
    if (!statusLine) return;

    const shellInfo = BW.shell ? await BW.shell.getInfo() : { kind: "browser", client_mode: "local", server_url: "" };
    const isRemoteMode = BW.platform === "web" || BW.state.appMode === "server";

    if (shellInfo.kind === "browser") {
      statusLine.textContent = "현재 모드: 웹 브라우저 직접 접속 (단일 journal.db)";
      controlsWrap?.classList.add("hidden");
      browserNote?.classList.remove("hidden");
      return;
    }

    controlsWrap?.classList.remove("hidden");
    browserNote?.classList.add("hidden");
    const currentUrl = String(shellInfo.server_url || BW.state.appState?.server_url || "").trim();
    if (urlInput && currentUrl && !urlInput.value) {
      urlInput.value = currentUrl;
    }
    if (isRemoteMode) {
      let shellBadge = "";
      if (shellInfo.kind === "desktop" && shellInfo.app_version) {
        shellBadge = ` · PC 앱 v${escapeHtml(String(shellInfo.app_version))}`;
      } else if (shellInfo.kind === "android" && shellInfo.android_version_code) {
        shellBadge = ` · Android APK #${escapeHtml(String(shellInfo.android_version_code))}`;
      }
      statusLine.innerHTML = `<span style="color:var(--green); font-weight:700;">✓ 내 서버 모드 연결됨</span> · <code>${escapeHtml(currentUrl || (window.location?.origin || ""))}</code>${shellBadge}`;
      switchLocalBtn?.classList.remove("hidden");
    } else {
      statusLine.textContent = "현재 모드: 로컬 단독 모드 (기기 내부 journal.db)";
      switchLocalBtn?.classList.add("hidden");
    }
  }

  async function refresh() {
    if ($("appVersionBadge")) {
      $("appVersionBadge").textContent = `v${BW.state.appVersion || "1.0.0"}`;
    }
    if ($("githubRepoInput")) {
      $("githubRepoInput").value = BW.state.appState?.github_repo || "";
    }
    if ($("autoUpdateCheckChk")) {
      $("autoUpdateCheckChk").checked = BW.state.appState?.auto_check_updates !== false;
    }
    const res = await BW.api.callApi("get_backup_status");
    renderStatus(res);
    loadInstallerDownloads(false);
    refreshServerConnectionUi();
  }

  function bindBackupEvents() {
    $("importGdriveClientJsonBtn")?.addEventListener("click", async () => {
      const res = await BW.api.callApi("import_gdrive_client_json", "");
      if (res.cancelled) return;
      if (!res.ok) return showToast(res.error || "파일 불러오기 실패", "error");
      renderStatus(res);
      showToast("Google OAuth 클라이언트 JSON을 등록했습니다.", "success");
    });

    $("importGdriveClientWebBtn")?.addEventListener("click", () => {
      $("gdriveClientFileInput")?.click();
    });

    $("gdriveClientFileInput")?.addEventListener("change", async (e) => {
      const file = e.target?.files?.[0];
      if (!file) return;
      try {
        const text = await file.text();
        const parsed = JSON.parse(text);
        const section = parsed?.installed || parsed?.web || parsed || {};
        const cid = String(section.client_id || "").trim();
        const csec = String(section.client_secret || "").trim();
        if (!cid) throw new Error("client_id 값이 없습니다.");
        const res = await BW.api.callApi("save_gdrive_oauth_client", cid, csec);
        if (!res || !res.ok) throw new Error(res?.error || "저장 실패");
        renderStatus(res);
        showToast("Google OAuth 클라이언트 JSON을 서버에 등록했습니다.", "success");
      } catch (err) {
        showToast(`JSON 등록 실패: ${err && err.message ? err.message : err}`, "error");
      } finally {
        if (e.target) e.target.value = "";
      }
    });

    $("closeServerGdriveModalBtn")?.addEventListener("click", () => $("serverGdriveLoginModal")?.classList.add("hidden"));
    $("serverGdriveCancelBtn")?.addEventListener("click", () => $("serverGdriveLoginModal")?.classList.add("hidden"));
    $("serverGdriveOpenBtn")?.addEventListener("click", async () => {
      if (!activeServerAuthUrl) return;
      const r = await BW.shell?.openExternalUrl?.(activeServerAuthUrl);
      if (r && !r.ok) showToast(r.error || "링크를 복사해 브라우저에서 열어 주세요.", "info");
    });
    $("serverGdriveCopyUrlBtn")?.addEventListener("click", async () => {
      if (!activeServerAuthUrl) return;
      const ok = await copyUrlToClipboard(activeServerAuthUrl);
      showToast(ok ? "로그인 링크를 복사했습니다." : "링크 복사에 실패했습니다.", ok ? "success" : "error");
    });
    $("serverGdriveCompleteBtn")?.addEventListener("click", submitServerGdriveCallback);
    $("serverGdriveCallbackInput")?.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        submitServerGdriveCallback();
      }
    });

    $("saveGdriveClientBtn")?.addEventListener("click", async () => {
      const cid = $("gdriveClientIdInput")?.value.trim() || "";
      const csec = $("gdriveClientSecretInput")?.value.trim() || "";
      const res = await BW.api.callApi("save_gdrive_oauth_client", cid, csec);
      if (!res.ok) return showToast(res.error || "저장 실패", "error");
      renderStatus(res);
      showToast("Google OAuth 클라이언트 정보를 저장했습니다.", "success");
    });

    $("gdriveLoginBtn")?.addEventListener("click", async () => {
      if (isServerModeUi()) {
        await openServerGdriveLoginModal();
        return;
      }
      const btn = $("gdriveLoginBtn");
      const publicPc = BW.state.appMode === "android" ? false : Boolean($("gdrivePublicPcChk")?.checked);
      setLoginError("");
      BW.state.gdriveLoginInProgress = true;
      if (btn) {
        btn.disabled = true;
        btn.textContent = "브라우저 로그인 대기 중…";
      }
      try {
        const res = await BW.api.callApi("login_gdrive", publicPc);
        if (!res.ok) {
          const errMsg = res.error || "Google 로그인 실패";
          setLoginError(errMsg);
          return showToast(errMsg, "error");
        }
        if (res.pending_foreground) {
          BW.state.gdrivePendingForeground = true;
          if (document.visibilityState === "visible") {
            await BW.app?.syncGdriveAuthOnResume?.();
          } else {
            showToast("인증 코드를 받았습니다. 앱으로 돌아오면 자동으로 연결됩니다.", "info");
          }
          return;
        }
        BW.state.gdrivePendingForeground = false;
        setLoginError("");
        renderStatus(res);
        showToast(
          publicPc
            ? "공용 PC 모드로 로그인했습니다 (앱 종료 시 자동 로그아웃)."
            : "Google Drive 계정이 연결되었습니다.",
          "success"
        );
      } finally {
        BW.state.gdriveLoginInProgress = false;
        if (btn) {
          btn.disabled = false;
          btn.textContent = "🔑 Google로 로그인";
        }
      }
    });

    $("gdriveLogoutBtn")?.addEventListener("click", async () => {
      const res = await BW.api.callApi("logout_gdrive");
      if (!res.ok) return showToast(res.error || "로그아웃 실패", "error");
      renderStatus(res);
      showToast("Google 계정 로그아웃 완료", "info");
    });

    $("saveBackupSettingsBtn")?.addEventListener("click", async () => {
      const payload = {
        backup_remote: $("backupRemoteInput").value.trim(),
        auto_backup_on_close: $("backupAutoCloseChk").checked,
        auto_backup_interval_min: Number($("backupIntervalInput").value || 0),
        sync_library_enabled: $("backupLibrarySyncChk").checked,
        tsa_enabled: $("tsaEnabledToggle").checked,
      };
      const res = await BW.api.callApi("set_backup_settings", payload);
      if (!res.ok) return showToast(res.error, "error");
      renderStatus(res);
      showToast("백업 및 시간 도장 설정을 저장했습니다.", "success");
    });

    $("runGdriveBackupBtn")?.addEventListener("click", async () => {
      const btn = $("runGdriveBackupBtn");
      if (btn) {
        btn.disabled = true;
        btn.textContent = "Google Drive 백업 중…";
      }
      try {
        await BW.editor.flushCurrent();
        const res = await BW.api.callApi("run_gdrive_backup", "manual");
        if (!res.ok) {
          showToast(res.error || "백업 실패", "error");
        } else {
          showToast("Google Drive 이원화 백업이 완료되었습니다.", "success");
        }
        await refresh();
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = "☁️ 지금 Google Drive 백업";
        }
      }
    });

    $("reconnectGdriveBtn")?.addEventListener("click", async () => {
      if (isServerModeUi()) {
        await openServerGdriveLoginModal();
        return;
      }
      const res = await BW.api.callApi("reconnect_gdrive");
      if (!res.ok) return showToast(res.error, "error");
      renderStatus(res);
      showToast("Google Drive 계정을 다시 연결했습니다.", "success");
    });

    $("runRecoveryDrillBtn")?.addEventListener("click", async () => {
      const btn = $("runRecoveryDrillBtn");
      const out = $("drillResultLine");
      if (btn) btn.disabled = true;
      if (out) out.textContent = "클라우드 백업을 임시 폴더로 내려받아 무결성을 검증 중입니다…";
      try {
        const res = await BW.api.callApi("run_recovery_drill");
        if (!res.ok) {
          if (out) out.innerHTML = `<span style="color:var(--danger);">✗ 점검 실패: ${escapeHtml(res.error || (res.errors || []).join(", "))}</span>`;
          return showToast(res.error || "복구 점검 실패", "error");
        }
        if (out) {
          out.innerHTML = `<span style="color:var(--green); font-weight:700;">✓ 복구 점검 통과!</span> 최신 DB(${escapeHtml(res.latest_db)}) · 일별(${escapeHtml(res.latest_daily)}) · 씬 ${res.verified_scenes}개 해시 일치`;
        }
        showToast("Google Drive 백업 무결성 점검을 통과했습니다.", "success");
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    $("pullRemoteSyncBtn")?.addEventListener("click", async () => {
      if (!BW.state.hasBook) return showToast("먼저 책 공방을 여세요.", "error");
      const ok = await BW.ui.confirmDialog({
        title: "최신 백업 이어받기",
        message: "Google Drive의 최신 백업을 현재 책 폴더에 반영하시겠습니까?\n(현재 로컬 원고는 숨김 폴더에 안전 백업된 뒤 교체됩니다)",
        confirmText: "이어받기",
      });
      if (!ok) return;
      await BW.editor.flushCurrent();
      const res = await BW.api.callApi("pull_remote_into_current");
      if (!res.ok) return showToast(res.error || "이어받기 실패", "error");
      await BW.app?.applyBootstrapPayload?.(res);
      showToast("Google Drive 최신 작업본을 불러왔습니다.", "success");
    });

    $("saveUpdateSettingsBtn")?.addEventListener("click", async () => {
      const repo = $("githubRepoInput")?.value.trim() || "";
      const autoChk = Boolean($("autoUpdateCheckChk")?.checked);
      const res = await BW.api.callApi("set_update_settings", repo, autoChk);
      if (!res.ok) return showToast(res.error || "업데이트 설정 저장 실패", "error");
      if (BW.state.appState) {
        BW.state.appState.github_repo = res.github_repo;
        BW.state.appState.auto_check_updates = res.auto_check_updates;
      }
      if ($("githubRepoInput")) $("githubRepoInput").value = res.github_repo || "";
      cachedInstallers = null;
      cachedInstallersRepo = null;
      loadInstallerDownloads(true);
      showToast("업데이트 설정을 저장했습니다.", "success");
    });

    $("refreshInstallersBtn")?.addEventListener("click", () => loadInstallerDownloads(true));

    $("installerDownloadsList")?.addEventListener("click", async (e) => {
      const openBtn = e.target.closest(".installer-open-btn");
      if (openBtn) {
        const item = cachedInstallers?.[openBtn.dataset.kind];
        if (!item?.download_url) return;
        const r = await BW.api.callApi("open_external_url", item.download_url);
        if (!r?.ok) return showToast(r?.error || "링크 열기 실패", "error");
        showToast("브라우저에서 다운로드를 열었습니다.", "success");
        return;
      }
      const copyBtn = e.target.closest(".installer-copy-btn");
      if (copyBtn) {
        const item = cachedInstallers?.[copyBtn.dataset.kind];
        if (!item?.download_url) return;
        const ok = await copyUrlToClipboard(item.download_url);
        showToast(ok ? "다운로드 링크를 복사했습니다." : "링크 복사에 실패했습니다.", ok ? "success" : "error");
        return;
      }
      const qrBtn = e.target.closest(".installer-qr-btn");
      if (qrBtn) {
        const item = cachedInstallers?.[qrBtn.dataset.kind];
        if (item) openQrDownloadModal(qrBtn.dataset.kind, item);
        return;
      }
      const relBtn = e.target.closest(".installer-releases-btn");
      if (relBtn && cachedInstallers?.releases_url) {
        const r = await BW.api.callApi("open_external_url", cachedInstallers.releases_url);
        if (!r?.ok) showToast(r?.error || "페이지 열기 실패", "error");
      }
    });

    $("qrCopyLinkBtn")?.addEventListener("click", async () => {
      if (!activeQrUrl) return;
      const ok = await copyUrlToClipboard(activeQrUrl);
      showToast(ok ? "다운로드 링크를 복사했습니다." : "링크 복사에 실패했습니다.", ok ? "success" : "error");
    });

    $("qrOpenBrowserBtn")?.addEventListener("click", async () => {
      if (!activeQrUrl) return;
      const r = await BW.api.callApi("open_external_url", activeQrUrl);
      if (!r?.ok) return showToast(r?.error || "링크 열기 실패", "error");
      showToast("브라우저에서 다운로드를 열었습니다.", "success");
    });

    $("checkUpdateBtn")?.addEventListener("click", () => checkForUpdates(false));

    $("installUpdateBtn")?.addEventListener("click", () => {
      if (latestUpdateInfo && latestUpdateInfo.has_update) {
        openUpdateModal(latestUpdateInfo);
      } else {
        checkForUpdates(false);
      }
    });

    $("closeUpdatePromptModalBtn")?.addEventListener("click", closeUpdateModal);
    $("updateLaterBtn")?.addEventListener("click", closeUpdateModal);
    $("updateNowBtn")?.addEventListener("click", () => runInstallUpdate({ fromModal: true }));

    $("restoreFromGdriveBtn")?.addEventListener("click", async () => {
      const pick = await BW.api.callApi("pick_book_folder");
      if (!pick.ok || !pick.path) return;
      const ok = await BW.ui.confirmDialog({
        title: "Google Drive 백업 복원",
        message: `선택한 폴더에 Google Drive 최신 백업을 복원하시겠습니까?\n대상: ${pick.path}`,
        confirmText: "복원 시작",
      });
      if (!ok) return;
      const res = await BW.api.callApi("restore_backup_to_folder", pick.path);
      if (!res.ok) return showToast(res.error || "복원 실패", "error");
      showToast("복원이 완료되었습니다! 복원된 책 공방을 엽니다.", "success");
      const opened = await BW.api.callApi("open_book", res.target_dir);
      if (opened.ok && BW.app?.applyBootstrapPayload) {
        await BW.app.applyBootstrapPayload(opened);
        BW.app.switchView("write");
      }
    });

    $("testServerConnBtn")?.addEventListener("click", async () => {
      const rawUrl = $("serverUrlInput")?.value.trim() || "";
      const out = $("serverConnTestResult");
      if (!rawUrl) return showToast("서버 주소를 입력하세요.", "error");
      if (out) out.textContent = "연결 확인 중…";
      if (BW.platform === "web" || BW.state.appMode === "server") {
        try {
          const clean = rawUrl.replace(/\/+$/, "");
          const t0 = Date.now();
          const resp = await fetch(`${clean}/api/health`, { cache: "no-store" });
          const data = await resp.json();
          const ms = Date.now() - t0;
          if (!data || !data.ok || data.mode !== "server") {
            throw new Error("BookWorkshop 서버 응답이 올바르지 않습니다.");
          }
          if (out) out.innerHTML = `<span style="color:var(--green); font-weight:700;">✓ 연결 성공</span> (v${escapeHtml(data.version || "")}, ${ms}ms)`;
        } catch (err) {
          if (out) out.innerHTML = `<span style="color:var(--danger);">✗ 연결 실패: ${escapeHtml(err && err.message ? err.message : err)}</span>`;
        }
        return;
      }
      const res = await BW.api.callApi("test_server_connection", rawUrl);
      if (!res || !res.ok) {
        if (out) out.innerHTML = `<span style="color:var(--danger);">✗ ${escapeHtml(res?.error || "연결 실패")}</span>`;
        return showToast(res?.error || "서버 연결 실패", "error");
      }
      if ($("serverUrlInput")) $("serverUrlInput").value = res.normalized_url || rawUrl;
      if (out) {
        out.innerHTML = `<span style="color:var(--green); font-weight:700;">✓ 연결 성공</span> (v${escapeHtml(res.version || "")}, ${res.latency_ms}ms${res.auth_required ? ", 비밀번호 보호됨" : ""})`;
      }
    });

    $("connectServerModeBtn")?.addEventListener("click", async () => {
      const rawUrl = $("serverUrlInput")?.value.trim() || "";
      if (!rawUrl) return showToast("서버 주소를 입력하세요.", "error");
      if (BW.editor?.flushCurrent) await BW.editor.flushCurrent();
      const shellInfo = BW.shell ? await BW.shell.getInfo() : { kind: "browser" };
      if (shellInfo.kind === "android" || (shellInfo.kind === "desktop" && (BW.platform === "web" || BW.state.appMode === "server"))) {
        const sr = await BW.shell.setServerConfig("server", rawUrl);
        if (!sr || !sr.ok) return showToast(sr?.error || "서버 모드 전환 실패", "error");
        showToast(sr.message || "서버 모드로 전환합니다.", "success");
        return;
      }
      const res = await BW.api.callApi("set_server_connection", "server", rawUrl);
      if (!res || !res.ok) return showToast(res?.error || "설정 저장 실패", "error");
      const ok = await BW.ui.confirmDialog({
        title: "내 서버 모드로 전환",
        message: `설정을 저장했습니다.\n${res.server_url}\n지금 앱을 다시 실행해 서버에 연결할까요?`,
        confirmText: "지금 재실행",
        cancelText: "나중에",
      });
      if (ok) {
        const rl = await BW.api.callApi("relaunch_app");
        if (rl?.message) showToast(rl.message, "info");
      }
    });

    $("switchLocalModeBtn")?.addEventListener("click", async () => {
      const ok = await BW.ui.confirmDialog({
        title: "로컬 모드로 돌아가기",
        message: "앱을 다시 실행해 기기 내부 로컬 모드로 전환할까요?",
        confirmText: "로컬 모드로 전환",
        cancelText: "취소",
      });
      if (!ok) return;
      try {
        if (BW.editor?.flushCurrent) await BW.editor.flushCurrent();
      } catch (_err) {
        // Transient server error during flush must not block switching to local mode
      }
      let sr = null;
      try {
        sr = await BW.shell.switchToLocalMode();
      } catch (err) {
        sr = { ok: false, error: err && err.message ? err.message : String(err) };
      }
      if (!sr || !sr.ok) return showToast(sr?.error || "로컬 모드 전환 실패", "error");
      if (sr.message) showToast(sr.message, "info");
    });
  }

  BW.backup = {
    refresh,
    refreshServerConnectionUi,
    openServerGdriveLoginModal,
    checkForUpdates,
    bindBackupEvents,
    setLoginError,
  };
})();
