/* BookWorkshop Lite — Korean Paper-Sheet Editor, Track Review, Indents, Search & Chapter Continuous View */
"use strict";

(function () {
  const BW = window.BW;
  const { $, countMetrics, diffStrings, escapeHtml, formatNumber, showToast } = BW.util;

  const editorState = {
    sceneId: null,
    serverRevision: 0,
    diskRevision: 0,
    lastQueuedContent: "",
    lineIndents: [],
    queue: [],
    processing: false,
    retryTimer: null,
    indentSaveTimer: null,
    indentDirty: false,
    fileCheckTimer: null,
    isComposing: false,
    activeMacro: null,
    manuscriptLocked: true,
    undoStack: [],
    redoStack: [],
    searchMatches: [],
    searchIdx: -1,
    searchComposing: false,
    searchCommitTimer: null,
    searchFocusTimer: null,
    bookSearchFocusTimer: null,
    lastSearchQuery: "",
    openSceneGen: 0,
    activeChapterEditor: null, // used when cursor is inside continuous chapter view
    continuousEditors: [],
    continuousChapterTitle: "",
    pendingConflict: null,
    offlineRetryMs: 2500,
    lockInitialized: false,
    lockEpoch: 0,
    offlineUnlocked: false,
    handoverWaiting: false,
    lockHeartbeatTimer: null,
    lockPollTimer: null,
    lockInfo: null,
    offlineAlertThresholdMs: 60000,
    offlineSinceMs: 0,
    offlineAlertShown: false,
    offlineAlertDismissed: false,
    offlineWatchTimer: null,
    offlineWatchBusy: false,
  };

  function isWebMode() {
    return Boolean(BW.state.remoteMode);
  }

  function formatOfflineElapsed(ms) {
    const totalSec = Math.max(0, Math.floor(Number(ms || 0) / 1000));
    if (totalSec < 60) return `${totalSec}초`;
    const mins = Math.floor(totalSec / 60);
    const secs = totalSec % 60;
    return secs > 0 ? `${mins}분 ${secs}초` : `${mins}분`;
  }

  function stopOfflineWatch() {
    if (editorState.offlineWatchTimer !== null) {
      clearInterval(editorState.offlineWatchTimer);
      editorState.offlineWatchTimer = null;
    }
    editorState.offlineWatchBusy = false;
  }

  function renderOfflineAlertBanner() {
    const banner = $("offlineAlertBanner");
    if (!banner) return;
    const shouldShow = isWebMode() && editorState.offlineAlertShown && !editorState.offlineAlertDismissed;
    banner.classList.toggle("hidden", !shouldShow);
    if (!shouldShow) return;
    const elapsed = formatOfflineElapsed(Date.now() - (editorState.offlineSinceMs || Date.now()));
    const pending = editorState.queue.length;
    const textEl = $("offlineAlertText");
    if (textEl) {
      const pendingTxt = pending > 0 ? ` · 미전송 ${pending}건 기기 보관 중` : "";
      textEl.textContent = `서버와 ${elapsed}째 연결되지 않았습니다${pendingTxt}. 백그라운드에서 계속 재시도 중입니다.`;
    }
    const localBtn = $("offlineAlertLocalBtn");
    localBtn?.classList.toggle("hidden", !isWebMode());
  }

  function markOnlineRecovered() {
    if (!editorState.offlineSinceMs && editorState.offlineWatchTimer === null) return;
    const wasAlerted = Boolean(editorState.offlineAlertShown);
    editorState.offlineSinceMs = 0;
    editorState.offlineAlertShown = false;
    editorState.offlineAlertDismissed = false;
    stopOfflineWatch();
    renderOfflineAlertBanner();
    if (wasAlerted) {
      showToast("✓ 서버 연결이 복구되었습니다.", "success");
    }
  }

  function markOfflineDetected() {
    if (!isWebMode()) return;
    if (!editorState.offlineSinceMs) {
      editorState.offlineSinceMs = Date.now();
      editorState.offlineAlertShown = false;
      editorState.offlineAlertDismissed = false;
    }
    if (editorState.offlineWatchTimer !== null) {
      renderOfflineAlertBanner();
      return;
    }
    const tickMs = Math.max(40, Math.min(5000, Math.floor(editorState.offlineAlertThresholdMs / 2)));
    editorState.offlineWatchTimer = setInterval(async () => {
      if (!isWebMode() || !editorState.offlineSinceMs) {
        stopOfflineWatch();
        return;
      }
      if (!editorState.queue.length && !editorState.processing && !editorState.offlineWatchBusy) {
        editorState.offlineWatchBusy = true;
        try {
          const cid = BW.device?.getId?.() || "";
          const probe = await BW.api.callApi("get_edit_lock_status", cid);
          if (probe && probe.ok) {
            markOnlineRecovered();
            return;
          }
        } finally {
          editorState.offlineWatchBusy = false;
        }
      }
      const elapsed = Date.now() - editorState.offlineSinceMs;
      if (elapsed >= editorState.offlineAlertThresholdMs) {
        if (!editorState.offlineAlertShown) {
          editorState.offlineAlertShown = true;
          showToast("서버와 오래 연결되지 않고 있습니다. 백그라운드에서 계속 재시도 중입니다.", "error");
        }
        renderOfflineAlertBanner();
      }
    }, tickMs);
  }

  function ensureDefaultLock() {
    if (!editorState.lockInitialized) {
      editorState.manuscriptLocked = true;
      editorState.lockInitialized = true;
    }
  }

  function resetLockForBootstrap() {
    stopEditLockHeartbeat();
    stopHandoverPoll();
    editorState.handoverWaiting = false;
    editorState.offlineUnlocked = false;
    editorState.lockEpoch = 0;
    editorState.lockInfo = null;
    editorState.manuscriptLocked = true;
    editorState.lockInitialized = true;
    syncManuscriptLockDom();
    renderEditLockUi();
  }

  function stopEditLockHeartbeat() {
    if (editorState.lockHeartbeatTimer !== null) {
      clearInterval(editorState.lockHeartbeatTimer);
      editorState.lockHeartbeatTimer = null;
    }
  }

  function stopHandoverPoll() {
    if (editorState.lockPollTimer !== null) {
      clearTimeout(editorState.lockPollTimer);
      editorState.lockPollTimer = null;
    }
  }

  function formatLastSeen(sec) {
    const n = Math.max(0, Math.round(Number(sec || 0)));
    if (n < 60) return `${n}초 전`;
    if (n < 3600) return `${Math.floor(n / 60)}분 전`;
    return `${Math.floor(n / 3600)}시간 전`;
  }

  function renderEditLockUi() {
    const locked = Boolean(editorState.manuscriptLocked);
    const btn = $("lockModeBtn");
    if (btn) {
      btn.textContent = locked ? "🔒" : "🔓";
      btn.title = locked ? "읽기 전용 (클릭하여 잠금 해제 · Alt+L)" : "원고 잠금 (Alt+L)";
      btn.classList.toggle("locked-active", locked);
    }
    const kbdLockBtn = $("kbdLockBtn");
    if (kbdLockBtn) {
      kbdLockBtn.textContent = locked ? "🔒 잠김" : "🔓 잠금";
      kbdLockBtn.classList.toggle("active", locked);
    }
    const menuLockBtn = $("menuMobileLockBtn");
    if (menuLockBtn) {
      menuLockBtn.textContent = locked ? "🔒 잠금 해제" : "🔓 원고 잠금";
    }

    const banner = $("editLockBanner");
    const iconEl = $("editLockBannerIcon");
    const textEl = $("editLockBannerText");
    const actionBtn = $("editLockActionBtn");

    const info = editorState.lockInfo || {};
    const showRemoteNotice = Boolean(
      isWebMode() && locked && (editorState.handoverWaiting || info.locked_by_other)
    );
    if (!showRemoteNotice) {
      banner?.classList.add("hidden");
      return;
    }

    if (banner) {
      banner.classList.remove("hidden", "is-warning", "is-waiting", "is-offline");
    }
    if (editorState.handoverWaiting) {
      banner?.classList.add("is-waiting");
      if (iconEl) iconEl.textContent = "⏳";
      if (textEl) textEl.textContent = `${info.holder_label || "이전 장치"}의 마지막 작업본을 가져오는 중…`;
      if (actionBtn) {
        actionBtn.disabled = true;
        actionBtn.textContent = "가져오는 중…";
      }
      return;
    }

    banner?.classList.add("is-warning");
    if (iconEl) iconEl.textContent = "⚠️";
    if (textEl) textEl.textContent = `${info.holder_label || "다른 기기"}에서 집필 중입니다.`;
    if (actionBtn) {
      actionBtn.disabled = false;
      actionBtn.textContent = "이어 쓰기";
    }
  }

  async function refreshEditLockStatus(prefetched = null) {
    if (!isWebMode()) {
      renderEditLockUi();
      return null;
    }
    ensureDefaultLock();
    const cid = BW.device?.getId?.() || "";
    let info = prefetched && typeof prefetched === "object" ? prefetched : null;
    if (!info) {
      const res = await BW.api.callApi("get_edit_lock_status", cid);
      if (res && res.ok) {
        info = res;
        markOnlineRecovered();
      } else if (res && res.network_error) {
        info = { offline: true, locked_by_other: false };
        markOfflineDetected();
      }
    }
    if (info) {
      editorState.lockInfo = {
        ...info,
        locked_by_other: Boolean(info.has_holder && info.holder_id && info.holder_id !== cid),
        held_by_me: Boolean(info.has_holder && cid && info.holder_id === cid),
      };
    }
    syncManuscriptLockDom();
    renderEditLockUi();
    return editorState.lockInfo;
  }

  function startEditLockHeartbeat() {
    stopEditLockHeartbeat();
    if (!isWebMode() || editorState.manuscriptLocked || editorState.offlineUnlocked) return;
    editorState.lockHeartbeatTimer = setInterval(async () => {
      if (!isWebMode() || editorState.manuscriptLocked || editorState.offlineUnlocked) {
        stopEditLockHeartbeat();
        return;
      }
      const cid = BW.device?.getId?.() || "";
      const res = await BW.api.callApi("heartbeat_edit_lock", cid, editorState.lockEpoch || 0);
      if (!res || !res.ok) {
        if (res && res.network_error) {
          editorState.offlineUnlocked = true;
          stopEditLockHeartbeat();
          markOfflineDetected();
          setSaveStatus("offline", "오프라인 집필 중 · 연결 시 자동 동기화");
        }
        return;
      }
      markOnlineRecovered();
      if (res.handover_requested) {
        editorState.manuscriptLocked = true;
        editorState.lockEpoch = 0;
        stopEditLockHeartbeat();
        syncManuscriptLockDom();
        renderEditLockUi();
        await flushCurrent();
        await BW.api.callApi("release_edit_lock", cid);
        await refreshEditLockStatus();
        showToast(`${res.handover_requester_label || "다른 장치"}에서 편집권을 요청해 마지막 원고를 저장하고 잠갔습니다.`, "info");
      } else if (res.revoked) {
        editorState.manuscriptLocked = true;
        editorState.lockEpoch = 0;
        editorState.lockInfo = res;
        stopEditLockHeartbeat();
        syncManuscriptLockDom();
        renderEditLockUi();
        showToast(`${res.holder_label || "다른 장치"}에서 강제로 편집권을 가져가 화면을 잠갔습니다.`, "info");
      }
    }, 3000);
  }

  async function lockAndReleaseEditLock() {
    stopEditLockHeartbeat();
    stopHandoverPoll();
    editorState.handoverWaiting = false;
    editorState.manuscriptLocked = true;
    editorState.offlineUnlocked = false;
    editorState.lockEpoch = 0;
    syncManuscriptLockDom();
    renderEditLockUi();
    if (isWebMode()) {
      await flushCurrent();
      const cid = BW.device?.getId?.() || "";
      await BW.api.callApi("release_edit_lock", cid);
      await refreshEditLockStatus();
      showToast("원고를 잠그고 편집권을 반납했습니다.");
    } else {
      showToast("원고가 잠겼습니다 (Alt+L)");
    }
  }

  async function finishServerUnlock(epoch, { reloadScene = true, toastMsg = "" } = {}) {
    editorState.handoverWaiting = false;
    stopHandoverPoll();
    editorState.lockEpoch = Number(epoch || 0);
    editorState.offlineUnlocked = false;
    editorState.manuscriptLocked = false;
    editorState.lockInitialized = true;
    if (reloadScene && editorState.sceneId && !editorState.queue.length && !editorState.pendingConflict) {
      await openScene(editorState.sceneId, {
        keepUnlocked: true,
        focus: false,
        restoreSelection: false,
        keepScroll: true,
        closeOverlays: false,
      });
    }
    syncManuscriptLockDom();
    renderEditLockUi();
    startEditLockHeartbeat();
    if (toastMsg) showToast(toastMsg, "success");
  }

  async function requestUnlockWithHandover() {
    if (editorState.handoverWaiting) return;
    ensureDefaultLock();
    if (!isWebMode()) {
      editorState.manuscriptLocked = false;
      syncManuscriptLockDom();
      renderEditLockUi();
      showToast("원고 잠금이 해제되었습니다");
      return;
    }

    if (typeof navigator !== "undefined" && navigator.onLine === false) {
      editorState.offlineUnlocked = true;
      editorState.manuscriptLocked = false;
      editorState.lockInfo = { offline: true, locked_by_other: false };
      syncManuscriptLockDom();
      renderEditLockUi();
      setSaveStatus("offline", "오프라인 집필 중 · 연결 시 자동 동기화");
      showToast("오프라인 모드로 잠금을 해제했습니다 (연결 시 자동 동기화).", "info");
      return;
    }

    const cid = BW.device?.getId?.() || "";
    const label = BW.device?.getLabel?.() || "다른 기기";
    const res = await BW.api.callApi("request_edit_lock", cid, label, false);
    if (!res || !res.ok) {
      if (res && res.network_error) {
        editorState.offlineUnlocked = true;
        editorState.manuscriptLocked = false;
        editorState.lockInfo = { offline: true, locked_by_other: false };
        syncManuscriptLockDom();
        renderEditLockUi();
        setSaveStatus("offline", "오프라인 집필 중 · 연결 시 자동 동기화");
        showToast("오프라인 모드로 잠금을 해제했습니다 (연결 시 자동 동기화).", "info");
        return;
      }
      showToast(res?.error || "잠금 해제 요청에 실패했습니다.", "error");
      return;
    }

    editorState.lockInfo = res;
    if (res.status === "granted") {
      await finishServerUnlock(res.epoch, { reloadScene: true, toastMsg: "잠금을 해제하고 집필을 시작합니다." });
      return;
    }

    // Wait for active holder to flush & hand over
    editorState.handoverWaiting = true;
    renderEditLockUi();
    const waitMs = res.holder_stale ? 1800 : 6000;
    const deadline = Date.now() + waitMs;
    const pollStep = () =>
      new Promise((resolve) => {
        editorState.lockPollTimer = setTimeout(async () => {
          editorState.lockPollTimer = null;
          const st = await BW.api.callApi("get_edit_lock_status", cid);
          resolve(st);
        }, 350);
      });

    while (editorState.handoverWaiting && Date.now() < deadline) {
      const st = await pollStep();
      if (st && st.ok) {
        editorState.lockInfo = st;
        if (st.held_by_me) {
          await finishServerUnlock(st.epoch, {
            reloadScene: true,
            toastMsg: "이전 장치의 원고를 받아 집필을 시작합니다.",
          });
          return;
        }
        if (!st.has_holder) {
          const retry = await BW.api.callApi("request_edit_lock", cid, label, false);
          if (retry && retry.ok && retry.status === "granted") {
            editorState.lockInfo = retry;
            await finishServerUnlock(retry.epoch, {
              reloadScene: true,
              toastMsg: "이전 장치의 원고를 받아 집필을 시작합니다.",
            });
            return;
          }
        }
      }
    }

    editorState.handoverWaiting = false;
    stopHandoverPoll();
    const latest = editorState.lockInfo || res;
    renderEditLockUi();
    const confirmForce = await BW.ui.confirmDialog({
      title: "이전 장치와 연락이 닿지 않습니다",
      message:
        `${latest.holder_label || "이전 장치"}(마지막 활동: ${formatLastSeen(latest.holder_last_seen_sec)})가 응답하지 않습니다.\n` +
        `강제로 잠금을 풀고 서버 최신본으로 이어 쓰시겠습니까?`,
      confirmText: "강제 잠금 해제",
      cancelText: "계속 대기/취소",
      danger: true,
    });
    if (!confirmForce) {
      await BW.api.callApi("release_edit_lock", cid);
      await refreshEditLockStatus();
      return;
    }
    const forced = await BW.api.callApi("request_edit_lock", cid, label, true);
    if (forced && forced.ok && forced.status === "granted") {
      editorState.lockInfo = forced;
      await finishServerUnlock(forced.epoch, {
        reloadScene: true,
        toastMsg: "강제로 잠금을 해제하고 최신 본문을 불러왔습니다.",
      });
    } else {
      showToast(forced?.error || "강제 잠금 해제 실패", "error");
      await refreshEditLockStatus();
    }
  }

  async function prefetchAllScenesForOffline() {
    if (!isWebMode() || !BW.state.hasBook) return false;
    if (typeof navigator !== "undefined" && navigator.onLine === false) return false;
    const known = (await BW.offline?.getSnapshot?.("scene_revisions")) || {};
    const res = await BW.api.callApi("export_offline_cache_bundle", known);
    if (!res || !res.ok) return false;
    const nextMap = { ...known };
    for (const item of res.scenes || []) {
      if (item && item.scene_id) {
        await BW.offline?.saveSnapshot?.(`scene:${item.scene_id}`, item);
        nextMap[item.scene_id] = Number(item.document?.revision || 0);
      }
    }
    await BW.offline?.saveSnapshot?.("scene_revisions", nextMap);
    BW.offline?.requestPersistentStorage?.();
    return true;
  }

  function updateOfflineUiState(pendingCount = 0) {
    const btn = $("offlineEmergencyExportBtn");
    if (!btn) return;
    btn.classList.toggle("hidden", !(isWebMode() && pendingCount > 0));
  }

  function buildEmergencyFilename() {
    const rawTitle = ($("crumbTitle")?.textContent || editorState.sceneId || "원고").trim();
    const safeTitle = rawTitle.replace(/[\\/:*?"<>|]+/g, "_").slice(0, 40) || "원고";
    const d = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const stamp = `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}`;
    return `${safeTitle}_오프라인백업_${stamp}.md`;
  }

  function downloadEmergencyDraft(textOverride = null) {
    const text = textOverride !== null ? String(textOverride) : editorPlainText();
    const ok = BW.offline?.downloadTextFile?.(buildEmergencyFilename(), text);
    if (ok) showToast("현재 편집본을 .md 파일로 내려받았습니다.", "success");
    else showToast("파일 저장에 실패했습니다.", "error");
    return Boolean(ok);
  }

  async function persistCurrentOutbox() {
    if (!isWebMode() || !editorState.sceneId || !editorState.queue.length) return;
    await BW.offline?.saveOutbox?.({
      scene_id: editorState.sceneId,
      base_revision: editorState.serverRevision,
      ops: editorState.queue.slice(),
      draft_content: editorState.lastQueuedContent,
      line_indents: editorState.lineIndents.slice(),
    });
    BW.offline?.requestPersistentStorage?.();
  }

  async function clearSceneOutbox(sceneId = editorState.sceneId) {
    if (!sceneId) return;
    await BW.offline?.deleteOutbox?.(sceneId);
  }

  async function resolveSceneConflict(sceneId, localContent, localIndents) {
    const serverRes = await BW.api.callApi("open_scene", sceneId);
    if (!serverRes || !serverRes.ok || !serverRes.document) {
      setSaveStatus("offline", "충돌 확인 대기 중 (서버 연결 필요)");
      updateOfflineUiState(editorState.queue.length || 1);
      return;
    }
    const serverDoc = serverRes.document;
    const serverIndents = normalizedLineIndents(serverDoc.content, serverRes.indents || []);
    const localMetrics = countMetrics(localContent);
    const serverMetrics = countMetrics(serverDoc.content);

    editorState.pendingConflict = {
      sceneId,
      localContent: String(localContent ?? ""),
      localIndents: normalizedLineIndents(localContent, localIndents),
      serverDoc,
      serverMeta: serverRes.meta,
      serverIndents,
    };

    const metaEl = $("conflictMetaText");
    if (metaEl) {
      metaEl.textContent =
        `서버 최신본(r${serverDoc.revision}, ${formatNumber(serverMetrics.with_spaces)}자)과 ` +
        `내 편집본(${formatNumber(localMetrics.with_spaces)}자)이 서로 다릅니다. 덮어쓰지 않고 보존했습니다. 원하시는 버전을 선택해 주세요.`;
    }
    if ($("conflictLocalPreview")) $("conflictLocalPreview").textContent = String(localContent ?? "");
    if ($("conflictServerPreview")) $("conflictServerPreview").textContent = String(serverDoc.content ?? "");
    $("conflictResolveModal")?.classList.remove("hidden");
    setSaveStatus("error", "원고 버전 충돌 · 선택 필요");
    updateOfflineUiState(1);
  }

  // ---------------- DOM <-> Plain Text & Caret Math ----------------
  function directEditorLines(root) {
    return [...(root ? root.childNodes : [])];
  }

  function lineText(node) {
    if (!node) return "";
    if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || "";
    if (node.nodeType === Node.ELEMENT_NODE) {
      if (node.tagName === "BR") return "";
      let text = "";
      for (const child of node.childNodes) text += lineText(child);
      return text;
    }
    return "";
  }

  function readEditorModel(root = $("manuscriptEditor")) {
    const nodes = directEditorLines(root);
    if (!nodes.length) return { lines: [""], indents: [0] };
    const lines = [];
    const indents = [];
    for (const node of nodes) {
      const parts = lineText(node).replace(/\r/g, "").split("\n");
      const level = node.nodeType === Node.ELEMENT_NODE ? Number(node.dataset.indentLevel || 0) : 0;
      for (const part of parts) {
        lines.push(part);
        indents.push(Number.isInteger(level) ? Math.max(0, Math.min(8, level)) : 0);
      }
    }
    return { lines, indents };
  }

  function editorPlainText(root = $("manuscriptEditor")) {
    return readEditorModel(root).lines.join("\n");
  }

  function normalizedLineIndents(content, indents) {
    const count = String(content || "").split("\n").length;
    const src = Array.isArray(indents) ? indents : [];
    return Array.from({ length: count }, (_, idx) => Math.max(0, Math.min(8, Number(src[idx] || 0))));
  }

  function trimmedLineIndents(indents = editorState.lineIndents) {
    const out = (indents || []).slice();
    while (out.length && out[out.length - 1] === 0) out.pop();
    return out;
  }

  function topLevelLine(root, node) {
    let cur = node;
    while (cur && cur.parentNode !== root) cur = cur.parentNode;
    return cur && cur.parentNode === root ? cur : null;
  }

  function offsetWithinLine(line, targetNode, targetOffset) {
    if (!line || !targetNode) return 0;
    if (targetNode === line) {
      let acc = 0;
      const children = line.childNodes;
      const limit = Math.max(0, Math.min(children.length, targetOffset));
      for (let i = 0; i < limit; i += 1) acc += lineText(children[i]).length;
      return acc;
    }

    let acc = 0;
    const walker = document.createTreeWalker(line, NodeFilter.SHOW_TEXT);
    let node = walker.nextNode();
    while (node) {
      if (node === targetNode) {
        return acc + Math.max(0, Math.min((node.nodeValue || "").length, targetOffset));
      }
      acc += (node.nodeValue || "").length;
      node = walker.nextNode();
    }
    return acc;
  }

  function offsetFromDomPosition(root, node, offset) {
    const lines = directEditorLines(root);
    if (node === root) {
      const before = lines.slice(0, Math.max(0, Math.min(lines.length, offset)));
      return before.reduce((sum, ln) => sum + lineText(ln).length, 0) + Math.max(0, before.length - 1);
    }
    const line = topLevelLine(root, node);
    const idx = lines.indexOf(line);
    if (idx < 0) return 0;
    const base = lines.slice(0, idx).reduce((sum, item) => sum + lineText(item).length + 1, 0);
    return base + offsetWithinLine(line, node, offset);
  }

  function selectionOffsets(root = $("manuscriptEditor")) {
    const sel = window.getSelection();
    if (!sel || !sel.rangeCount || !root || !root.contains(sel.anchorNode)) {
      return { start: 0, end: 0 };
    }
    const range = sel.getRangeAt(0);
    return {
      start: offsetFromDomPosition(root, range.startContainer, range.startOffset),
      end: offsetFromDomPosition(root, range.endContainer, range.endOffset),
    };
  }

  function domPositionForOffset(root, offset) {
    const lines = directEditorLines(root);
    let remaining = Math.max(0, offset);
    for (const line of lines) {
      const len = lineText(line).length;
      if (remaining <= len) {
        const walker = document.createTreeWalker(line, NodeFilter.SHOW_TEXT);
        let node = walker.nextNode();
        let local = remaining;
        while (node) {
          const size = node.nodeValue ? node.nodeValue.length : 0;
          if (local <= size) return { node, offset: local };
          local -= size;
          node = walker.nextNode();
        }
        return { node: line, offset: 0 };
      }
      remaining -= len + 1;
    }
    const last = lines[lines.length - 1] || root;
    return { node: last, offset: last.childNodes.length };
  }

  function setSelection(root, start, end = start) {
    const sel = window.getSelection();
    if (!sel || !root) return;
    const begin = domPositionForOffset(root, start);
    const finish = domPositionForOffset(root, end);
    const range = document.createRange();
    try {
      range.setStart(begin.node, begin.offset);
      range.setEnd(finish.node, finish.offset);
      sel.removeAllRanges();
      sel.addRange(range);
    } catch (_err) {
      // Ignore transient selection range errors during DOM rebuild
    }
  }

  function ensureCaretVisible(root) {
    const scrollBox = $("editorScroll");
    const sel = window.getSelection();
    if (!scrollBox || !sel || !sel.rangeCount || !root.contains(sel.anchorNode)) return;
    const range = sel.getRangeAt(0).cloneRange();
    range.collapse(false);
    let rect = range.getBoundingClientRect();
    if (!rect || (!rect.height && !rect.width)) {
      const line = topLevelLine(root, sel.anchorNode);
      if (line) rect = line.getBoundingClientRect();
    }
    if (!rect) return;
    const boxRect = scrollBox.getBoundingClientRect();
    const isMobile = Boolean(
      document.body?.classList?.contains("platform-android") ||
      (typeof window.innerWidth === "number" && window.innerWidth <= 720)
    );
    const topMargin = isMobile ? 20 : 48;
    const bottomMargin = isMobile ? 28 : Math.max(160, Math.round(boxRect.height * 0.28));
    if (rect.bottom > boxRect.bottom - bottomMargin) {
      scrollBox.scrollTop += rect.bottom - (boxRect.bottom - bottomMargin);
    } else if (rect.top < boxRect.top + topMargin) {
      scrollBox.scrollTop -= boxRect.top + topMargin - rect.top;
    }
  }

  // ---------------- Line Rendering (Scene Break & Search Hits) ----------------
  function appendTextWithSearchHits(parent, text, lineStart, searchRanges, activeSearchIdx = -1) {
    if (!text) return;
    if (!searchRanges || !searchRanges.length) {
      parent.append(document.createTextNode(text));
      return;
    }
    const lineEnd = lineStart + text.length;
    const active = searchRanges.filter((m) => m.start < lineEnd && m.end > lineStart);
    if (!active.length) {
      parent.append(document.createTextNode(text));
      return;
    }
    let cursor = 0;
    for (const m of active) {
      const s = Math.max(0, m.start - lineStart);
      const e = Math.min(text.length, m.end - lineStart);
      if (s > cursor) parent.append(document.createTextNode(text.slice(cursor, s)));
      if (e > s) {
        const mark = document.createElement("mark");
        const isCurrent = m.idx === activeSearchIdx;
        mark.className = isCurrent ? "search-hit is-current" : "search-hit";
        if (mark.dataset && m.idx !== undefined) mark.dataset.searchIdx = String(m.idx);
        mark.textContent = text.slice(s, e);
        parent.append(mark);
        cursor = e;
      }
    }
    if (cursor < text.length) parent.append(document.createTextNode(text.slice(cursor)));
  }

  function appendLineContent(lineEl, text, lineStart, searchRanges, activeSearchIdx = -1) {
    if (!text) {
      lineEl.append(document.createElement("br"));
    } else {
      appendTextWithSearchHits(lineEl, text, lineStart, searchRanges, activeSearchIdx);
    }
  }

  function renderLinesInto(root, content, indents, selStart = 0, selEnd = selStart, options = {}) {
    const scrollBox = $("editorScroll");
    const scrollTop = scrollBox ? scrollBox.scrollTop : 0;
    const norm = String(content || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    const lines = norm.split("\n");
    const levels = normalizedLineIndents(norm, indents);
    const searchRanges = options.searchRanges || [];
    const activeSearchIdx = typeof options.activeSearchIdx === "number" ? options.activeSearchIdx : -1;

    const fragment = document.createDocumentFragment();
    let lineStart = 0;
    lines.forEach((text, index) => {
      const lineEl = document.createElement("div");
      lineEl.className = "editor-line";
      if (text.trim() === "* * *" || text.trim() === "***") {
        lineEl.classList.add("is-scene-break");
      }
      lineEl.dataset.indentLevel = String(levels[index]);
      lineEl.style.setProperty("--indent-level", String(levels[index]));
      appendLineContent(lineEl, text, lineStart, searchRanges, activeSearchIdx);
      fragment.append(lineEl);
      lineStart += text.length + 1;
    });

    root.replaceChildren(fragment);
    if (options.restoreSelection !== false) {
      setSelection(root, Math.min(selStart, norm.length), Math.min(selEnd, norm.length));
    }
    if (scrollBox && options.keepScroll !== false) scrollBox.scrollTop = scrollTop;
    if (options.revealCaret) requestAnimationFrame(() => ensureCaretVisible(root));
    return levels;
  }

  function renderSingleEditor(content, indents = editorState.lineIndents, selStart = 0, selEnd = selStart, options = {}) {
    const editor = $("manuscriptEditor");
    if (!editor) return;
    editorState.lineIndents = renderLinesInto(editor, content, indents, selStart, selEnd, {
      ...options,
      searchRanges: editorState.searchMatches,
      activeSearchIdx: editorState.searchIdx,
    });
  }

  // ---------------- Save Status & Operation Queue ----------------
  function setSaveStatus(kind, text) {
    const pill = $("saveStatusPill");
    const label = $("saveStatusText");
    if (pill) pill.className = `status-pill ${kind}`;
    if (label) label.textContent = text;
  }

  function updateFooterAndInspector(content = editorPlainText()) {
    const m = countMetrics(content);
    const footer = $("footerMetricsText");
    if (footer) {
      footer.textContent = `현재 ${formatNumber(m.with_spaces)}자 · 공백 제외 ${formatNumber(m.without_spaces)}자 · r${editorState.serverRevision}`;
    }
    if (editorState.sceneId) {
      BW.tree?.updateSceneMetricsInBook(
        editorState.sceneId,
        m,
        editorState.serverRevision,
        editorState.serverRevision > editorState.diskRevision
      );
    }
    BW.inspector?.updateStats(m, editorState.serverRevision);
  }

  function scheduleFileStatusCheck() {
    clearTimeout(editorState.fileCheckTimer);
    editorState.fileCheckTimer = setTimeout(async () => {
      if (!editorState.sceneId || editorState.queue.length || editorState.processing) return;
      if (isWebMode()) {
        const revRes = await BW.api.callApi("get_scene_revision", editorState.sceneId);
        if (revRes && revRes.ok) {
          editorState.diskRevision = revRes.disk_revision;
          if (!revRes.dirty) {
            setSaveStatus("saved", `서버 저장됨 r${revRes.disk_revision}`);
          }
        }
        return;
      }
      const res = await BW.api.callApi("open_scene", editorState.sceneId);
      if (res.ok && res.document) {
        editorState.diskRevision = res.document.disk_revision;
        if (!res.document.dirty) {
          setSaveStatus("saved", `SQLite 저널 · MD 저장됨 r${res.document.disk_revision}`);
        }
      }
    }, 850);
  }

  function enqueueContentChange(nextContent) {
    if (!editorState.sceneId || nextContent === editorState.lastQueuedContent) return;
    const op = diffStrings(editorState.lastQueuedContent, nextContent);
    editorState.lastQueuedContent = nextContent;
    editorState.queue.push(op);
    setSaveStatus("saving", isWebMode() ? `서버 저장 중 (${editorState.queue.length})…` : `SQLite 저널 기록 중 (${editorState.queue.length})…`);
    updateFooterAndInspector(nextContent);
    processQueue();
  }

  async function processQueue() {
    if (editorState.processing || !editorState.sceneId || editorState.pendingConflict) return;
    editorState.processing = true;
    clearTimeout(editorState.retryTimer);
    try {
      while (editorState.queue.length) {
        const op = editorState.queue[0];
        const callArgs = [
          editorState.sceneId,
          editorState.serverRevision,
          op.start_offset,
          op.delete_count,
          op.insert_text,
        ];
        if (isWebMode()) {
          callArgs.push(BW.device?.getId?.() || "", editorState.lockEpoch || 0);
        }
        const res = await BW.api.callApi("apply_operation", ...callArgs);
        if (!res.ok) {
          if (isWebMode() && res.lock_lost) {
            await persistCurrentOutbox();
            editorState.manuscriptLocked = true;
            editorState.lockEpoch = 0;
            stopEditLockHeartbeat();
            syncManuscriptLockDom();
            await refreshEditLockStatus();
            updateOfflineUiState(editorState.queue.length);
            showToast(`${res.holder_label || "다른 장치"}가 집필 중입니다. 미전송 원고는 기기에 안전하게 보관했습니다.`, "error");
            return;
          }
          const isNetErr = isWebMode() && (res.network_error || (typeof navigator !== "undefined" && navigator.onLine === false));
          if (isNetErr) {
            await persistCurrentOutbox();
            markOfflineDetected();
            setSaveStatus("offline", `오프라인 보관 ${editorState.queue.length}건 · 연결 시 자동 전송`);
            updateOfflineUiState(editorState.queue.length);
            const waitMs = editorState.offlineRetryMs;
            editorState.offlineRetryMs = Math.min(8000, Math.round(waitMs * 1.4));
            editorState.retryTimer = setTimeout(processQueue, waitMs);
            return;
          }
          setSaveStatus("error", `저장 재시도 중: ${res.error}`);
          editorState.retryTimer = setTimeout(processQueue, 1200);
          return;
        }
        markOnlineRecovered();
        editorState.offlineRetryMs = 2500;
        if (res.conflict) {
          if (isWebMode()) {
            await persistCurrentOutbox();
            await resolveSceneConflict(editorState.sceneId, editorState.lastQueuedContent, editorState.lineIndents.slice());
            return;
          }
          showToast("문서 리비전 충돌이 감지되어 최신 본문으로 동기화합니다.", "error");
          editorState.queue = [];
          await openScene(editorState.sceneId);
          return;
        }
        editorState.serverRevision = res.state.revision;
        editorState.diskRevision = res.state.disk_revision;
        editorState.queue.shift();
        if (!isWebMode()) {
          BW.state.localHasUnbackedChanges = true;
          BW.app?.updateServerAvailableBannerText?.();
        }
        if (isWebMode() && editorState.queue.length) {
          await persistCurrentOutbox();
        }
        setSaveStatus(
          editorState.queue.length ? "saving" : "saved",
          editorState.queue.length
            ? (isWebMode() ? `서버 전송 대기 ${editorState.queue.length}건` : `SQLite 대기 ${editorState.queue.length}건`)
            : (isWebMode() ? `서버 저장됨 r${editorState.serverRevision}` : `SQLite 저널 저장됨 · MD 반영 대기`)
        );
        updateFooterAndInspector();
      }
      if (isWebMode() && !editorState.queue.length) {
        await clearSceneOutbox(editorState.sceneId);
        updateOfflineUiState(0);
        await BW.offline?.saveSnapshot?.(`scene:${editorState.sceneId}`, {
          document: {
            scene_id: editorState.sceneId,
            content: editorState.lastQueuedContent,
            revision: editorState.serverRevision,
            disk_revision: editorState.diskRevision,
            dirty: editorState.serverRevision > editorState.diskRevision,
          },
          indents: editorState.lineIndents.slice(),
          meta: {
            location: $("crumbPath")?.textContent?.includes("보류함") ? "hold" : "tree",
            part_title: ($("crumbPath")?.textContent || "").split("›")[0]?.trim() || "",
            chapter_title: ($("crumbPath")?.textContent || "").split("›")[1]?.trim() || "",
            scene: { id: editorState.sceneId, title: $("crumbTitle")?.textContent || "" },
          },
        });
      }
    } finally {
      editorState.processing = false;
    }
    if (!editorState.queue.length) scheduleFileStatusCheck();
  }

  async function waitForQueue(timeoutMs = 8000) {
    const start = Date.now();
    processQueue();
    while ((editorState.processing || editorState.queue.length) && Date.now() - start < timeoutMs) {
      await new Promise((r) => setTimeout(r, 40));
    }
    return !editorState.processing && !editorState.queue.length;
  }

  function scheduleLineIndentSave() {
    editorState.indentDirty = true;
    clearTimeout(editorState.indentSaveTimer);
    const sid = editorState.sceneId;
    const trimmed = trimmedLineIndents(editorState.lineIndents);
    editorState.indentSaveTimer = setTimeout(async () => {
      editorState.indentSaveTimer = null;
      if (!sid) return;
      const res = await BW.api.callApi("set_line_indents", sid, trimmed);
      if (res && res.ok && editorState.sceneId === sid && !editorState.indentSaveTimer) {
        editorState.indentDirty = false;
      }
    }, 350);
  }

  async function flushCurrent() {
    if (BW.state.activeChapterContinuousId) {
      let ok = true;
      let anyFlushed = false;
      for (const local of editorState.continuousEditors) {
        const hadPending = local.queue.length > 0 || local.processing;
        const drained = await local.waitLocal();
        if (!drained) ok = false;
        await local.flushIndentNow();
        if (hadPending || local.diskRevision !== local.serverRevision) {
          const res = await BW.api.callApi("flush_scene", local.sceneId);
          if (res.ok && res.document) {
            local.diskRevision = res.document.disk_revision;
          }
          if (!res.ok) ok = false;
          anyFlushed = true;
        }
      }
      if (ok && anyFlushed && editorState.continuousEditors.length) {
        setSaveStatus("saved", "이어 보기 · MD 저장 완료");
      }
      return ok;
    }

    if (!editorState.sceneId) return true;
    const hadPending = editorState.queue.length > 0 || editorState.processing;
    const drained = await waitForQueue();
    if (editorState.indentDirty || editorState.indentSaveTimer) {
      clearTimeout(editorState.indentSaveTimer);
      editorState.indentSaveTimer = null;
      const indRes = await BW.api.callApi(
        "set_line_indents",
        editorState.sceneId,
        trimmedLineIndents(editorState.lineIndents)
      );
      if (indRes && indRes.ok) {
        editorState.indentDirty = false;
      }
    }
    if (!hadPending && editorState.diskRevision === editorState.serverRevision) {
      return drained;
    }
    const res = await BW.api.callApi("flush_scene", editorState.sceneId);
    if (res.ok && res.document) {
      editorState.diskRevision = res.document.disk_revision;
      setSaveStatus("saved", `SQLite 저널 · MD 저장됨 r${res.document.disk_revision}`);
      updateFooterAndInspector();
    }
    return Boolean(res.ok);
  }

  function flushPendingSyncKickoff() {
    if (BW.state.activeChapterContinuousId) {
      for (const local of editorState.continuousEditors) {
        local.drainLocal();
        if (local.indentSaveTimer) local.flushIndentNow();
      }
      return;
    }
    if (!editorState.sceneId) return;
    if (editorState.queue.length && !editorState.processing) processQueue();
    if (editorState.indentSaveTimer) {
      clearTimeout(editorState.indentSaveTimer);
      editorState.indentSaveTimer = null;
      BW.api.callApi("set_line_indents", editorState.sceneId, trimmedLineIndents(editorState.lineIndents));
    }
  }

  // ---------------- Undo / Redo & Commit ----------------
  function currentSnapshot() {
    const sel = selectionOffsets();
    return {
      content: editorPlainText(),
      indents: editorState.lineIndents.slice(),
      selectionStart: sel.start,
      selectionEnd: sel.end,
    };
  }

  function pushUndoSnapshot(snap = currentSnapshot()) {
    const prev = editorState.undoStack[editorState.undoStack.length - 1];
    if (
      prev &&
      prev.content === snap.content &&
      prev.selectionStart === snap.selectionStart &&
      prev.selectionEnd === snap.selectionEnd &&
      JSON.stringify(prev.indents) === JSON.stringify(snap.indents)
    ) {
      return;
    }
    editorState.undoStack.push(snap);
    if (editorState.undoStack.length > 300) editorState.undoStack.shift();
    editorState.redoStack = [];
  }

  function applySnapshot(snap) {
    editorState.activeMacro = null;
    const before = editorPlainText();
    renderSingleEditor(snap.content, snap.indents, snap.selectionStart, snap.selectionEnd);
    if (snap.content !== before) enqueueContentChange(snap.content);
    scheduleLineIndentSave();
    updateFooterAndInspector(snap.content);
    $("manuscriptEditor")?.focus();
  }

  function commitEditorEdit(nextValue, selStart, selEnd = selStart, nextIndents = editorState.lineIndents, recordHistory = true, options = {}) {
    const before = editorPlainText();
    if (recordHistory) pushUndoSnapshot();
    renderSingleEditor(nextValue, nextIndents, selStart, selEnd, options);
    if (nextValue !== before) enqueueContentChange(nextValue);
    scheduleLineIndentSave();
    updateFooterAndInspector(nextValue);
    if (options.keepFocus !== false) $("manuscriptEditor")?.focus();
  }

  function macroContext() {
    return {
      activeSceneId: editorState.sceneId,
      isComposing: editorState.isComposing,
      activeMacro: editorState.activeMacro,
      setActiveMacro: (v) => { editorState.activeMacro = v; },
      getSelection: () => selectionOffsets(),
      getValue: () => editorPlainText(),
      getIndents: () => editorState.lineIndents,
      commitEdit: (next, s, e, indents, hist, opts) => commitEditorEdit(next, s, e, indents, hist, opts),
    };
  }

  // ---------------- Manuscript Lock, Selection Metrics & Move to Drawer ----------------
  function syncManuscriptLockDom() {
    const locked = Boolean(editorState.manuscriptLocked);
    const editor = $("manuscriptEditor");
    if (editor) {
      editor.contentEditable = locked ? "false" : "true";
      editor.dataset.locked = locked ? "true" : "false";
    }
    $("singleSceneSheet")?.classList.toggle("is-locked", locked);
    for (const local of editorState.continuousEditors) {
      if (local.editorEl) {
        local.editorEl.contentEditable = locked ? "false" : "true";
      }
    }
  }

  function hideSelectionMetrics() {
    $("selectionMetricsPanel")?.classList.add("hidden");
    $("footerSelectionBadge")?.classList.add("hidden");
  }

  function updateSelectionMetrics() {
    const sel = typeof window.getSelection === "function" ? window.getSelection() : null;
    if (!sel || sel.isCollapsed || !sel.rangeCount) {
      hideSelectionMetrics();
      return;
    }
    let targetRoot = $("manuscriptEditor");
    if (BW.state.activeChapterContinuousId) {
      const matched = editorState.continuousEditors.find(
        (item) => item.editorEl && item.editorEl.contains(sel.anchorNode) && item.editorEl.contains(sel.focusNode)
      );
      targetRoot = matched ? matched.editorEl : null;
    }
    if (!targetRoot || !targetRoot.contains(sel.anchorNode) || !targetRoot.contains(sel.focusNode)) {
      hideSelectionMetrics();
      return;
    }
    const { start, end } = selectionOffsets(targetRoot);
    if (end <= start) {
      hideSelectionMetrics();
      return;
    }
    const fullText = editorPlainText(targetRoot);
    const selectedText = fullText.slice(start, end);
    if (!selectedText) {
      hideSelectionMetrics();
      return;
    }
    const m = countMetrics(selectedText);
    const totalWith = countMetrics(fullText).with_spaces;
    const pct = totalWith > 0 ? ((m.with_spaces / totalWith) * 100).toFixed(1) : "0.0";

    if ($("statSelWithSpace")) $("statSelWithSpace").textContent = `${formatNumber(m.with_spaces)}자`;
    if ($("statSelNoSpace")) $("statSelNoSpace").textContent = `${formatNumber(m.without_spaces)}자`;
    if ($("statSelLines")) $("statSelLines").textContent = `${formatNumber(m.lines)}줄`;
    if ($("selectionPercentBadge")) $("selectionPercentBadge").textContent = `${pct}%`;
    $("selectionMetricsPanel")?.classList.remove("hidden");

    const badge = $("footerSelectionBadge");
    if (badge) {
      badge.textContent = `선택 ${formatNumber(m.with_spaces)}자 · 공백 제외 ${formatNumber(m.without_spaces)}자`;
      badge.classList.remove("hidden");
    }
  }

  function undoLastEdit(showEmptyToast = false) {
    if (editorState.manuscriptLocked) {
      showToast("원고가 잠겨 있습니다 (Alt+L)", "error");
      return false;
    }
    if (!editorState.undoStack.length) {
      if (showEmptyToast) showToast("실행 취소할 내역이 없습니다.");
      return false;
    }
    const cur = currentSnapshot();
    const snap = editorState.undoStack.pop();
    editorState.redoStack.push(cur);
    applySnapshot(snap);
    return true;
  }

  function adjustIndent(delta = 1) {
    if (!editorState.sceneId) return false;
    if (editorState.manuscriptLocked) {
      showToast("원고가 잠겨 있습니다 (Alt+L)", "error");
      return false;
    }
    if (editorState.isComposing) return false;
    const val = editorPlainText();
    const { start, end } = selectionOffsets();
    const startLine = val.slice(0, start).split("\n").length - 1;
    let endLine = val.slice(0, end).split("\n").length - 1;
    if (end > start && val[end - 1] === "\n") endLine = Math.max(startLine, endLine - 1);
    const levels = normalizedLineIndents(val, editorState.lineIndents);
    const step = delta < 0 ? -1 : 1;
    const changed = levels.slice(startLine, endLine + 1).some((lv) => (step < 0 ? lv > 0 : lv < 8));
    if (!changed) return false;
    pushUndoSnapshot();
    for (let i = startLine; i <= endLine; i += 1) {
      levels[i] = Math.max(0, Math.min(8, levels[i] + step));
    }
    renderSingleEditor(val, levels, start, end);
    scheduleLineIndentSave();
    return true;
  }

  function insertPairAtCursor(openStr, closeStr) {
    if (editorState.manuscriptLocked) {
      showToast("원고가 잠겨 있습니다.", "error");
      return;
    }
    const open = String(openStr || "");
    const close = String(closeStr || "");
    if (!open && !close) return;
    if (BW.state.activeChapterContinuousId && editorState.activeChapterEditor) {
      const local = editorState.activeChapterEditor;
      const el = local.editorEl;
      const { start, end } = selectionOffsets(el);
      const val = editorPlainText(el);
      const selected = val.slice(start, end);
      const next = val.slice(0, start) + open + selected + close + val.slice(end);
      const caret = selected ? start + open.length + selected.length + close.length : start + open.length;
      renderLinesInto(el, next, local.lineIndents, caret, caret);
      el.dispatchEvent(new Event("input"));
      el.focus();
      return;
    }
    if (!editorState.sceneId) return;
    const val = editorPlainText();
    const { start, end } = selectionOffsets();
    const selected = val.slice(start, end);
    const inserted = open + selected + close;
    const levels = normalizedLineIndents(val, editorState.lineIndents);
    const startLine = val.slice(0, start).split("\n").length - 1;
    const endLine = val.slice(0, end).split("\n").length - 1;
    const addedLines = inserted.split("\n").length - 1;
    const inherit = BW.state.editorPrefs?.effective?.indent_on_enter ? (levels[startLine] || 0) : 0;
    levels.splice(startLine + 1, Math.max(0, endLine - startLine), ...Array.from({ length: addedLines }, () => inherit));
    const next = val.slice(0, start) + inserted + val.slice(end);
    const caret = selected ? start + inserted.length : start + open.length;
    commitEditorEdit(next, caret, caret, levels, true, { revealCaret: true });
  }

  function toggleManuscriptLock() {
    ensureDefaultLock();
    if (isWebMode()) {
      if (editorState.manuscriptLocked) {
        requestUnlockWithHandover();
      } else {
        lockAndReleaseEditLock();
      }
      return;
    }
    editorState.manuscriptLocked = !editorState.manuscriptLocked;
    syncManuscriptLockDom();
    renderEditLockUi();
    showToast(editorState.manuscriptLocked ? "원고가 잠겼습니다 (Alt+L)" : "원고 잠금이 해제되었습니다");
  }

  async function copyTextToClipboard(text) {
    const val = String(text ?? "");
    if (!val) return false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(val);
        return true;
      }
    } catch (_err) {
      // Fallback to execCommand below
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

  function openEditorContextMenu(e) {
    e.preventDefault();
    const menu = $("editorContextMenu");
    if (!menu) return;
    menu.classList.remove("hidden");
    menu.style.left = `${Math.min(e.clientX, window.innerWidth - 220)}px`;
    menu.style.top = `${Math.min(e.clientY, window.innerHeight - 170)}px`;
  }

  async function moveSelectionToDrawer() {
    if (!editorState.sceneId || editorState.manuscriptLocked) return;
    const editor = $("manuscriptEditor");
    const content = editorPlainText();
    let { start, end } = selectionOffsets();
    if (start === end) {
      // Grab entire line at caret
      const lineStart = content.lastIndexOf("\n", Math.max(0, start - 1)) + 1;
      const nextNl = content.indexOf("\n", start);
      const lineEnd = nextNl === -1 ? content.length : nextNl;
      start = lineStart;
      end = lineEnd;
    }
    const selected = content.slice(start, end).trim();
    if (!selected) return showToast("서랍에 보관할 문단을 선택하세요.");

    const crumb = `${$("crumbPath")?.textContent || ""} ${$("crumbTitle")?.textContent || ""}`.trim();
    await BW.inspector.addToDrawer(selected, editorState.sceneId, crumb);

    let cutEnd = end;
    if (content[cutEnd] === "\n") cutEnd += 1;
    const next = content.slice(0, start) + content.slice(cutEnd);
    commitEditorEdit(next, start, start, normalizedLineIndents(next, editorState.lineIndents), true);
    if (editor) editor.focus();
    showToast("문단을 서랍에 보관하고 본문에서 비웠습니다.", "success");
  }

  // ---------------- Search & Replace (Single Scene + Book-Wide) ----------------
  function setSearchReplaceExpanded(open) {
    const show = Boolean(open);
    $("searchReplaceRow")?.classList?.toggle("hidden", !show);
    const toggleBtn = $("searchToggleReplaceBtn");
    if (toggleBtn) {
      toggleBtn.classList?.toggle("active", show);
      toggleBtn.setAttribute?.("aria-expanded", show ? "true" : "false");
    }
  }

  function scrollActiveSearchHitIntoView() {
    const editor = $("manuscriptEditor");
    const cur = editor?.querySelector?.("mark.search-hit.is-current");
    if (!cur) return;
    const scrollBox = $("editorScroll");
    if (scrollBox && typeof cur.getBoundingClientRect === "function" && typeof scrollBox.getBoundingClientRect === "function") {
      const rect = cur.getBoundingClientRect();
      const boxRect = scrollBox.getBoundingClientRect();
      if (rect && boxRect && (rect.height > 0 || rect.width > 0) && boxRect.height > 0) {
        const targetTop = boxRect.top + Math.round(boxRect.height * 0.38);
        scrollBox.scrollTop += rect.top - targetTop;
        return;
      }
    }
    if (typeof cur.scrollIntoView === "function") {
      cur.scrollIntoView({ block: "center" });
    }
  }

  function runSingleSearch(jumpIdx = null) {
    const query = $("searchQueryInput")?.value || "";
    const enableJosa = Boolean($("searchJosaChk")?.checked);
    const caseSensitive = Boolean($("searchCaseChk")?.checked);
    const hadMatches = editorState.searchMatches.length > 0;
    editorState.lastSearchQuery = query;
    const content = editorPlainText();
    const matches = [];
    if (query) {
      const re = BW.josa.buildKoreanSearchRegex(query, enableJosa, caseSensitive);
      let m;
      while (re && (m = re.exec(content)) !== null) {
        matches.push({ idx: matches.length, start: m.index, end: m.index + m[0].length, matched: m[0], josa: m[1] || "" });
        if (m[0].length === 0) re.lastIndex += 1;
      }
    }
    editorState.searchMatches = matches;
    const countEl = $("searchCountText");
    if (!matches.length) {
      editorState.searchIdx = -1;
      if (countEl) countEl.textContent = "0 / 0";
      if (hadMatches) {
        renderSingleEditor(content, editorState.lineIndents, 0, 0, { restoreSelection: false, keepScroll: true });
      }
      return;
    }
    if (jumpIdx !== null) {
      editorState.searchIdx = (jumpIdx + matches.length) % matches.length;
    } else if (editorState.searchIdx < 0 || editorState.searchIdx >= matches.length) {
      editorState.searchIdx = 0;
    }
    if (countEl) countEl.textContent = `${editorState.searchIdx + 1} / ${matches.length}`;
    renderSingleEditor(content, editorState.lineIndents, 0, 0, { restoreSelection: false, keepScroll: true });
    requestAnimationFrame(() => scrollActiveSearchHitIntoView());
  }

  function openSearchBar(focusReplace = false) {
    if (BW.state.activeChapterContinuousId) {
      showToast("장 이어 보기에서는 책 전체 찾기·바꾸기를 사용합니다.");
      return openBookReplaceModal();
    }
    editorState.searchComposing = false;
    clearTimeout(editorState.searchCommitTimer);
    editorState.searchCommitTimer = null;
    clearTimeout(editorState.searchFocusTimer);
    editorState.searchFocusTimer = null;
    $("searchBar")?.classList.remove("hidden");
    $("findBtn")?.classList.add("active");
    setSearchReplaceExpanded(Boolean(focusReplace));
    const target = focusReplace ? $("replaceQueryInput") : $("searchQueryInput");
    const isAndroid = Boolean(document.body?.classList?.contains("platform-android"));
    if (isAndroid) {
      editorState.searchFocusTimer = setTimeout(() => {
        editorState.searchFocusTimer = null;
        if (!$("searchBar")?.classList?.contains("hidden")) {
          target?.focus?.();
        }
      }, 50);
    } else {
      target?.focus?.();
    }
    if (($("searchQueryInput")?.value || "") || editorState.searchMatches.length > 0) {
      runSingleSearch();
    }
  }

  function closeSearchBar() {
    const bar = $("searchBar");
    const wasOpen = Boolean(bar && !bar.classList.contains("hidden"));
    const hadMatches = editorState.searchMatches.length > 0;
    editorState.searchComposing = false;
    clearTimeout(editorState.searchCommitTimer);
    editorState.searchCommitTimer = null;
    clearTimeout(editorState.searchFocusTimer);
    editorState.searchFocusTimer = null;
    editorState.lastSearchQuery = "";
    $("searchQueryInput")?.blur?.();
    $("replaceQueryInput")?.blur?.();
    bar?.classList.add("hidden");
    setSearchReplaceExpanded(false);
    $("findBtn")?.classList.remove("active");
    editorState.searchMatches = [];
    editorState.searchIdx = -1;
    if (wasOpen || hadMatches) {
      renderSingleEditor(editorPlainText(), editorState.lineIndents, 0, 0, { restoreSelection: false, keepScroll: true });
    }
  }

  function replaceCurrentSingle() {
    if (editorState.manuscriptLocked) return showToast("원고가 잠겨 있습니다.", "error");
    if (!editorState.searchMatches.length || editorState.searchIdx < 0) return;
    const hit = editorState.searchMatches[editorState.searchIdx];
    const replacement = $("replaceQueryInput")?.value ?? "";
    const enableJosa = Boolean($("searchJosaChk")?.checked);
    const content = editorPlainText();
    const adjJosa = enableJosa && hit.josa ? BW.josa.adjustKoreanJosa(replacement, hit.josa) : hit.josa;
    const finalText = replacement + (adjJosa || "");
    const next = content.slice(0, hit.start) + finalText + content.slice(hit.end);
    commitEditorEdit(next, hit.start + finalText.length, hit.start + finalText.length, editorState.lineIndents, true, {
      keepFocus: false,
      restoreSelection: false,
      keepScroll: true,
    });
    runSingleSearch(editorState.searchIdx);
  }

  async function replaceAllInSceneBackend() {
    if (editorState.manuscriptLocked) return showToast("원고가 잠겨 있습니다.", "error");
    const query = $("searchQueryInput")?.value || "";
    const replacement = $("replaceQueryInput")?.value ?? "";
    if (!query) return showToast("찾을 단어를 입력하세요.", "error");
    await flushCurrent();
    const res = await BW.api.callApi(
      "replace_in_scene",
      editorState.sceneId,
      query,
      replacement,
      Boolean($("searchJosaChk")?.checked),
      Boolean($("searchCaseChk")?.checked),
      false
    );
    if (!res.ok) return showToast(res.error, "error");
    await openScene(editorState.sceneId);
    showToast(`현재 씬에서 ${res.count}건 치환 (조사 자동 보정 ${res.adjusted_count}건)`, "success");
  }

  function stripSingleLineNewlines(el) {
    if (!el || typeof el.value !== "string") return;
    if (/[\r\n]/.test(el.value)) {
      el.value = el.value.replace(/[\r\n]+/g, "");
    }
  }

  function bindSingleLineNewlineGuard(el) {
    if (!el) return;
    let composing = false;
    el.addEventListener("compositionstart", () => {
      composing = true;
    });
    el.addEventListener("compositionend", () => {
      composing = false;
      setTimeout(() => {
        if (!composing) stripSingleLineNewlines(el);
      }, 0);
    });
    el.addEventListener("input", (e) => {
      if (
        composing ||
        e?.isComposing ||
        String(e?.inputType || "").toLowerCase().includes("composition")
      ) {
        return;
      }
      stripSingleLineNewlines(el);
    });
  }

  async function openBookReplaceModal(prefillQuery = "", prefillReplace = "") {
    clearTimeout(editorState.bookSearchFocusTimer);
    editorState.bookSearchFocusTimer = null;
    $("bookSearchInput").value = prefillQuery || $("searchQueryInput")?.value || "";
    $("bookReplaceInput").value = prefillReplace || $("replaceQueryInput")?.value || "";
    $("bookReplacePreviewList").innerHTML = '<div style="font-size:13px; color:var(--muted);">미리보기 버튼을 눌러 책 전체에서 검색하세요.</div>';
    $("bookReplaceModal")?.classList.remove("hidden");
    const target = $("bookSearchInput");
    if (document.body?.classList?.contains("platform-android")) {
      editorState.bookSearchFocusTimer = setTimeout(() => {
        editorState.bookSearchFocusTimer = null;
        if (!$("bookReplaceModal")?.classList?.contains("hidden")) {
          target?.focus?.();
        }
      }, 50);
    } else {
      target?.focus?.();
    }
  }

  function clearScene(message = "열린 씬이 없습니다.") {
    exitChapterContinuousUI();
    closeSearchBar();
    editorState.sceneId = null;
    editorState.serverRevision = 0;
    editorState.diskRevision = 0;
    editorState.lastQueuedContent = "";
    editorState.lineIndents = [0];
    editorState.queue = [];
    editorState.indentDirty = false;
    clearTimeout(editorState.indentSaveTimer);
    editorState.indentSaveTimer = null;
    editorState.undoStack = [];
    editorState.redoStack = [];
    editorState.activeMacro = null;
    editorState.searchMatches = [];
    editorState.searchIdx = -1;
    BW.state.activeSceneId = null;

    $("crumbPath").textContent = "목차";
    const titleEl = $("crumbTitle");
    titleEl.textContent = "씬을 선택하세요";
    titleEl.title = "클릭하여 씬 이름 변경";

    renderSingleEditor("", [0], 0, 0, { restoreSelection: false, keepScroll: false });
    syncManuscriptLockDom();
    hideSelectionMetrics();
    setSaveStatus("saved", message);
    updateFooterAndInspector("");
  }

  // ---------------- Open Single Scene ----------------
  async function openScene(sceneId, options = {}) {
    if (!sceneId) return;
    ensureDefaultLock();
    const reqGen = ++editorState.openSceneGen;
    const willBeUnlocked = !editorState.manuscriptLocked || Boolean(options.keepUnlocked);
    const shouldRestoreSelection = options.restoreSelection !== false && willBeUnlocked;
    const shouldKeepScroll = Boolean(options.keepScroll);
    const shouldFocus = options.focus !== false && willBeUnlocked;
    const prevSceneId = editorState.sceneId;
    const switchingScene = Boolean(prevSceneId && prevSceneId !== sceneId);
    const needsFlush = Boolean(
      BW.state.activeChapterContinuousId ||
      (switchingScene && (
        editorState.queue.length ||
        editorState.processing ||
        editorState.indentDirty ||
        editorState.indentSaveTimer ||
        editorState.diskRevision !== editorState.serverRevision
      ))
    );

    // Immediate 0ms visual feedback before any async flush / RPC
    if (options.closeOverlays !== false) {
      BW.app?.closeMobileOverlays?.();
    }
    BW.tree?.setActiveScene?.(sceneId);

    let cachedSnap = null;
    let renderedCache = null;
    if (isWebMode() && switchingScene && !needsFlush) {
      cachedSnap = BW.offline?.getCachedSnapshotSync?.(`scene:${sceneId}`) || null;
      if (cachedSnap && cachedSnap.document) {
        const cDoc = cachedSnap.document;
        const cMeta = cachedSnap.meta || { location: "tree", part_title: "", chapter_title: "", scene: { id: sceneId, title: sceneId } };
        const cContent = String(cDoc.content ?? "");
        exitChapterContinuousUI();
        editorState.sceneId = sceneId;
        editorState.serverRevision = Number(cDoc.revision || 0);
        editorState.diskRevision = Number(cDoc.disk_revision || 0);
        editorState.lastQueuedContent = cContent;
        editorState.lineIndents = normalizedLineIndents(cContent, cachedSnap.indents || []);
        editorState.queue = [];
        editorState.pendingConflict = null;
        editorState.indentDirty = false;
        clearTimeout(editorState.indentSaveTimer);
        editorState.indentSaveTimer = null;
        editorState.undoStack = [];
        editorState.redoStack = [];
        editorState.activeMacro = null;
        editorState.searchMatches = [];
        editorState.searchIdx = -1;
        BW.state.activeSceneId = sceneId;
        BW.state.activeChapterContinuousId = null;
        $("crumbPath").textContent = cMeta.location === "hold" ? "보류함 ›" : `${cMeta.part_title} › ${cMeta.chapter_title} ›`;
        const cTitleEl = $("crumbTitle");
        cTitleEl.textContent = cMeta.scene?.title || sceneId;
        cTitleEl.title = "클릭하여 씬 이름 변경";
        renderSingleEditor(cContent, editorState.lineIndents, 0, 0, {
          restoreSelection: shouldRestoreSelection,
          keepScroll: shouldKeepScroll,
        });
        if (options.keepUnlocked) {
          editorState.manuscriptLocked = false;
        }
        syncManuscriptLockDom();
        renderEditLockUi();
        hideSelectionMetrics();
        updateOfflineUiState(0);
        updateFooterAndInspector(cContent);
        renderedCache = {
          content: cContent,
          revision: Number(cDoc.revision || 0),
          indentsJson: JSON.stringify(editorState.lineIndents),
        };
      }
    }

    if (needsFlush) {
      if (isWebMode() && editorState.queue.length) {
        await persistCurrentOutbox();
      }
      await flushCurrent();
      if (reqGen !== editorState.openSceneGen) return;
    }
    exitChapterContinuousUI();

    const res = await BW.api.callApi("open_scene", sceneId);
    if (reqGen !== editorState.openSceneGen) return;
    if (!res.ok) {
      if (res.network_error && isWebMode()) {
        const snap = renderedCache ? cachedSnap : await BW.offline?.getSnapshot?.(`scene:${sceneId}`);
        if (reqGen !== editorState.openSceneGen) return;
        const outbox = await BW.offline?.getOutbox?.(sceneId);
        if (reqGen !== editorState.openSceneGen) return;
        if (snap && snap.document) {
          const doc = snap.document;
          const meta = snap.meta || { location: "tree", part_title: "", chapter_title: "", scene: { id: sceneId, title: sceneId } };
          const useDraft = outbox && typeof outbox.draft_content === "string";
          const content = useDraft ? outbox.draft_content : doc.content;
          const indents = useDraft && Array.isArray(outbox.line_indents) ? outbox.line_indents : (snap.indents || []);
          editorState.sceneId = sceneId;
          editorState.serverRevision = outbox ? Number(outbox.base_revision) : Number(doc.revision || 0);
          editorState.diskRevision = Number(doc.disk_revision || 0);
          editorState.lastQueuedContent = content;
          editorState.lineIndents = normalizedLineIndents(content, indents);
          editorState.queue = outbox && Array.isArray(outbox.ops) ? outbox.ops.slice() : [];
          editorState.undoStack = [];
          editorState.redoStack = [];
          editorState.searchMatches = [];
          editorState.searchIdx = -1;
          BW.state.activeSceneId = sceneId;
          BW.state.activeChapterContinuousId = null;
          $("crumbPath").textContent = meta.location === "hold" ? "보류함 ›" : `${meta.part_title} › ${meta.chapter_title} ›`;
          $("crumbTitle").textContent = meta.scene?.title || sceneId;
          if (!renderedCache || useDraft) {
            renderSingleEditor(content, editorState.lineIndents, 0, 0, {
              restoreSelection: shouldRestoreSelection,
              keepScroll: shouldKeepScroll || Boolean(renderedCache),
            });
          }
          if (options.keepUnlocked) {
            editorState.manuscriptLocked = false;
          }
          syncManuscriptLockDom();
          renderEditLockUi();
          hideSelectionMetrics();
          setSaveStatus("offline", editorState.queue.length ? `오프라인 보관 ${editorState.queue.length}건 · 연결 시 자동 전송` : "오프라인 모드 · 로컬 보관본");
          updateOfflineUiState(editorState.queue.length || 0);
          updateFooterAndInspector(content);
          return;
        }
      }
      return showToast(res.error || "씬을 열 수 없습니다.", "error");
    }

    // Do not clobber edits already typed onto the instantly rendered cached scene
    if (renderedCache && editorState.sceneId === sceneId && editorState.queue.length > 0) {
      return;
    }

    const doc = res.document;
    const meta = res.meta;
    const nextIndents = normalizedLineIndents(doc.content, res.indents || []);
    const sameAsCache = Boolean(
      renderedCache &&
      String(doc.content ?? "") === renderedCache.content &&
      Number(doc.revision || 0) === renderedCache.revision &&
      JSON.stringify(nextIndents) === renderedCache.indentsJson
    );

    editorState.sceneId = sceneId;
    editorState.serverRevision = doc.revision;
    editorState.diskRevision = doc.disk_revision;
    editorState.lastQueuedContent = doc.content;
    editorState.lineIndents = nextIndents;
    editorState.queue = [];
    editorState.pendingConflict = null;
    editorState.indentDirty = false;
    clearTimeout(editorState.indentSaveTimer);
    editorState.indentSaveTimer = null;
    editorState.undoStack = [];
    editorState.redoStack = [];
    editorState.activeMacro = null;
    editorState.searchMatches = [];
    editorState.searchIdx = -1;
    BW.state.activeSceneId = sceneId;
    BW.state.activeChapterContinuousId = null;

    if (!sameAsCache) {
      const crumbPath = meta.location === "hold"
        ? "보류함 ›"
        : `${meta.part_title} › ${meta.chapter_title} ›`;
      $("crumbPath").textContent = crumbPath;
      const titleEl = $("crumbTitle");
      titleEl.textContent = meta.scene.title;
      titleEl.title = "클릭하여 씬 이름 변경";

      renderSingleEditor(doc.content, editorState.lineIndents, 0, 0, {
        restoreSelection: shouldRestoreSelection,
        keepScroll: shouldKeepScroll || Boolean(renderedCache),
      });
      if (options.keepUnlocked) {
        editorState.manuscriptLocked = false;
      }
      syncManuscriptLockDom();
      renderEditLockUi();
      hideSelectionMetrics();
      updateFooterAndInspector(doc.content);
    }

    setSaveStatus(
      "saved",
      doc.recovered_from_journal
        ? `저널에서 복구됨 r${doc.revision}`
        : (isWebMode() ? `서버 저장됨 r${doc.disk_revision}` : `SQLite 저널 · MD 저장됨 r${doc.disk_revision}`)
    );
    updateOfflineUiState(0);
    BW.tree?.setActiveScene?.(sceneId);
    if (shouldFocus) {
      $("manuscriptEditor")?.focus();
    }

    if (isWebMode()) {
      Promise.resolve(
        BW.offline?.saveSnapshot?.(`scene:${sceneId}`, {
          document: doc,
          indents: res.indents || [],
          meta,
        })
      ).catch(() => {});

      const outbox = await BW.offline?.getOutbox?.(sceneId);
      if (reqGen !== editorState.openSceneGen) return;
      if (outbox && Array.isArray(outbox.ops) && outbox.ops.length) {
        if (Number(outbox.base_revision) === Number(doc.revision)) {
          editorState.lastQueuedContent = String(outbox.draft_content ?? doc.content);
          editorState.lineIndents = normalizedLineIndents(editorState.lastQueuedContent, outbox.line_indents || res.indents || []);
          editorState.queue = outbox.ops.slice();
          renderSingleEditor(editorState.lastQueuedContent, editorState.lineIndents, 0, 0, {
            restoreSelection: shouldRestoreSelection,
            keepScroll: shouldKeepScroll || Boolean(renderedCache),
          });
          updateFooterAndInspector(editorState.lastQueuedContent);
          updateOfflineUiState(editorState.queue.length);
          processQueue();
        } else {
          await resolveSceneConflict(sceneId, String(outbox.draft_content ?? ""), outbox.line_indents || []);
        }
      }
    }
  }

  async function checkServerRevisionOnResume() {
    if (!isWebMode() || !editorState.sceneId || editorState.queue.length || editorState.processing || editorState.pendingConflict) {
      return false;
    }
    const res = await BW.api.callApi("get_scene_revision", editorState.sceneId);
    if (res && res.ok && Number(res.revision) > Number(editorState.serverRevision)) {
      await openScene(editorState.sceneId);
      showToast("다른 기기에서 수정된 최신 본문을 불러왔습니다.", "info");
      return true;
    }
    return false;
  }

  // ---------------- Chapter Continuous View (Independent per-scene editors) ----------------
  function exitChapterContinuousUI() {
    BW.state.activeChapterContinuousId = null;
    editorState.activeChapterEditor = null;
    editorState.continuousEditors = [];
    editorState.continuousChapterTitle = "";
    $("chapterContinuousSheet")?.classList.add("hidden");
    $("singleSceneSheet")?.classList.remove("hidden");
    const titleEl = $("crumbTitle");
    if (titleEl) titleEl.title = "클릭하여 씬 이름 변경";
  }

  async function openChapterContinuous(chapterId) {
    await flushCurrent();
    const res = await BW.api.callApi("open_chapter_scenes", chapterId);
    if (!res.ok) return showToast(res.error || "장 이어 보기 실패", "error");

    BW.state.activeChapterContinuousId = chapterId;
    editorState.activeChapterEditor = null;
    editorState.continuousEditors = [];
    editorState.continuousChapterTitle = res.chapter_title;

    $("singleSceneSheet")?.classList.add("hidden");
    $("chapterContinuousSheet")?.classList.remove("hidden");
    $("chapterContTitle").textContent = `${res.part_title} › ${res.chapter_title} (${res.scenes.length}개 씬)`;
    $("crumbPath").textContent = `${res.part_title} ›`;
    const titleEl = $("crumbTitle");
    titleEl.textContent = `${res.chapter_title} (이어 보기)`;
    titleEl.title = "클릭하여 장 이름 변경";

    const list = $("chapterContList");
    list.innerHTML = "";
    if (!res.scenes.length) {
      list.innerHTML = '<div class="panel-card">이 장에 씬이 없습니다.</div>';
      BW.tree.renderTree(BW.state.book);
      return;
    }

    for (const item of res.scenes) {
      const sc = item.scene;
      const doc = item.document;
      const block = document.createElement("div");
      block.className = "chapter-scene-block";

      const divider = document.createElement("div");
      divider.className = "chapter-scene-divider";
      divider.innerHTML = `
        <span>── <strong>${escapeHtml(sc.title)}</strong> ──</span>
        <button class="mini-btn" type="button">이 씬 단독 편집</button>
      `;
      divider.querySelector("button").addEventListener("click", () => openScene(sc.id));

      const ed = document.createElement("div");
      ed.className = "chapter-scene-editor";
      ed.contentEditable = editorState.manuscriptLocked ? "false" : "true";
      ed.spellcheck = false;

      const localState = {
        sceneId: sc.id,
        editorEl: ed,
        serverRevision: doc.revision,
        diskRevision: doc.disk_revision,
        lastQueuedContent: doc.content,
        lineIndents: normalizedLineIndents(doc.content, item.indents || []),
        queue: [],
        processing: false,
        indentSaveTimer: null,
        indentDirty: false,
        isComposing: false,
        drainLocal: null,
        waitLocal: null,
        flushIndentNow: null,
      };
      renderLinesInto(ed, doc.content, localState.lineIndents, 0, 0, { restoreSelection: false });

      const scheduleIndentSave = () => {
        localState.indentDirty = true;
        clearTimeout(localState.indentSaveTimer);
        const trimmed = trimmedLineIndents(localState.lineIndents);
        localState.indentSaveTimer = setTimeout(async () => {
          localState.indentSaveTimer = null;
          const r = await BW.api.callApi("set_line_indents", localState.sceneId, trimmed);
          if (r && r.ok && !localState.indentSaveTimer) {
            localState.indentDirty = false;
          }
        }, 350);
      };

      const flushIndentNow = async () => {
        if (!localState.indentDirty && !localState.indentSaveTimer) return;
        if (localState.indentSaveTimer) {
          clearTimeout(localState.indentSaveTimer);
          localState.indentSaveTimer = null;
        }
        const r = await BW.api.callApi("set_line_indents", localState.sceneId, trimmedLineIndents(localState.lineIndents));
        if (r && r.ok) localState.indentDirty = false;
      };

      const drainLocal = async () => {
        if (localState.processing) return;
        localState.processing = true;
        try {
          while (localState.queue.length) {
            const op = localState.queue[0];
            const r = await BW.api.callApi(
              "apply_operation",
              localState.sceneId,
              localState.serverRevision,
              op.start_offset,
              op.delete_count,
              op.insert_text
            );
            if (!r.ok) {
              setSaveStatus("error", `이어 보기 저장 오류: ${r.error}`);
              showToast(`이어 보기 저장 실패: ${r.error}`, "error");
              break;
            }
            if (r.conflict) {
              localState.queue = [];
              showToast("이어 보기 리비전 충돌이 감지되어 장을 다시 불러옵니다.", "error");
              await openChapterContinuous(chapterId);
              return;
            }
            localState.serverRevision = r.state.revision;
            localState.diskRevision = r.state.disk_revision;
            localState.queue.shift();
            if (!isWebMode()) {
              BW.state.localHasUnbackedChanges = true;
              BW.app?.updateServerAvailableBannerText?.();
            }
            BW.tree.updateSceneMetricsInBook(localState.sceneId, r.state.metrics, r.state.revision, r.state.dirty);
            BW.inspector?.updateStats(r.state.metrics, r.state.revision);
            setSaveStatus("saved", `이어 보기 저장됨 (${sc.title} r${r.state.revision})`);
          }
        } finally {
          localState.processing = false;
        }
      };

      const waitLocal = async (timeoutMs = 8000) => {
        const start = Date.now();
        drainLocal();
        while ((localState.processing || localState.queue.length) && Date.now() - start < timeoutMs) {
          await new Promise((r) => setTimeout(r, 40));
        }
        return !localState.processing && !localState.queue.length;
      };

      localState.drainLocal = drainLocal;
      localState.waitLocal = waitLocal;
      localState.flushIndentNow = flushIndentNow;
      editorState.continuousEditors.push(localState);

      const enqueueLocal = (nextText) => {
        if (nextText === localState.lastQueuedContent) return;
        const op = diffStrings(localState.lastQueuedContent, nextText);
        localState.lastQueuedContent = nextText;
        localState.queue.push(op);
        setSaveStatus("saving", "이어 보기 기록 중…");
        drainLocal();
      };

      ed.addEventListener("focus", () => {
        editorState.activeChapterEditor = localState;
      });
      ed.addEventListener("compositionstart", () => {
        if (editorState.manuscriptLocked) { localState.isComposing = false; return; }
        localState.isComposing = true;
      });
      ed.addEventListener("compositionend", () => {
        localState.isComposing = false;
        if (editorState.manuscriptLocked) {
          renderLinesInto(ed, localState.lastQueuedContent, localState.lineIndents, 0, 0, { restoreSelection: false });
          return;
        }
        const sel = selectionOffsets(ed);
        const model = readEditorModel(ed);
        const text = model.lines.join("\n");
        localState.lineIndents = normalizedLineIndents(text, model.indents);
        renderLinesInto(ed, text, localState.lineIndents, sel.start, sel.end, { revealCaret: true });
        enqueueLocal(text);
        scheduleIndentSave();
      });
      ed.addEventListener("contextmenu", (e) => {
        editorState.activeChapterEditor = localState;
        openEditorContextMenu(e);
      });
      ed.addEventListener("beforeinput", (e) => {
        if (editorState.manuscriptLocked) {
          e.preventDefault();
          showToast("원고가 잠겨 있습니다 (Alt+L)", "error");
        }
      });
      ed.addEventListener("keydown", (e) => {
        if (editorState.manuscriptLocked) {
          if (!e.ctrlKey && !e.metaKey && !e.altKey && (e.key.length === 1 || ["Backspace", "Delete", "Enter", "Tab"].includes(e.key))) {
            e.preventDefault();
            showToast("원고가 잠겨 있습니다 (Alt+L)", "error");
          }
          return;
        }
        if (e.key === "Tab") {
          e.preventDefault();
          if (e.isComposing || localState.isComposing) return;
          const val = editorPlainText(ed);
          const { start, end } = selectionOffsets(ed);
          const startLine = val.slice(0, start).split("\n").length - 1;
          let endLine = val.slice(0, end).split("\n").length - 1;
          if (end > start && val[end - 1] === "\n") endLine = Math.max(startLine, endLine - 1);
          const levels = normalizedLineIndents(val, localState.lineIndents);
          const changed = levels.slice(startLine, endLine + 1).some((lv) => (e.shiftKey ? lv > 0 : lv < 8));
          if (!changed) return;
          for (let i = startLine; i <= endLine; i += 1) {
            levels[i] = Math.max(0, Math.min(8, levels[i] + (e.shiftKey ? -1 : 1)));
          }
          localState.lineIndents = renderLinesInto(ed, val, levels, start, end);
          scheduleIndentSave();
          return;
        }
        if (e.isComposing || localState.isComposing) return;
        if (e.key === "Enter") {
          e.preventDefault();
          const val = editorPlainText(ed);
          const { start, end } = selectionOffsets(ed);
          const startLine = val.slice(0, start).split("\n").length - 1;
          const endLine = val.slice(0, end).split("\n").length - 1;
          const levels = normalizedLineIndents(val, localState.lineIndents);
          const nextLevel = BW.state.editorPrefs?.effective?.indent_on_enter ? (levels[startLine] || 0) : 0;
          levels.splice(startLine + 1, Math.max(0, endLine - startLine), nextLevel);
          const next = val.slice(0, start) + "\n" + val.slice(end);
          localState.lineIndents = renderLinesInto(ed, next, levels, start + 1, start + 1, { revealCaret: true });
          enqueueLocal(next);
          scheduleIndentSave();
        }
      });
      ed.addEventListener("input", () => {
        if (editorState.manuscriptLocked) {
          renderLinesInto(ed, localState.lastQueuedContent, localState.lineIndents, 0, 0, { restoreSelection: false });
          return;
        }
        if (localState.isComposing) {
          requestAnimationFrame(() => ensureCaretVisible(ed));
          return;
        }
        const sel = selectionOffsets(ed);
        const model = readEditorModel(ed);
        const text = model.lines.join("\n");
        localState.lineIndents = normalizedLineIndents(text, model.indents);
        renderLinesInto(ed, text, localState.lineIndents, sel.start, sel.end, { revealCaret: true });
        enqueueLocal(text);
        scheduleIndentSave();
      });
      ed.addEventListener("contextmenu", (e) => {
        editorState.activeChapterEditor = localState;
        openEditorContextMenu(e);
      });

      block.append(divider, ed);
      list.append(block);
    }
    BW.tree.renderTree(BW.state.book);
  }

  // ---------------- Bind Single-Scene Editor & Search Events ----------------
  function bindEditorEvents() {
    const editor = $("manuscriptEditor");
    if (!editor) return;

    editor.addEventListener("compositionstart", () => {
      if (editorState.manuscriptLocked) {
        editorState.isComposing = false;
        return;
      }
      editorState.isComposing = true;
    });

    editor.addEventListener("compositionend", () => {
      editorState.isComposing = false;
      if (editorState.manuscriptLocked) {
        renderSingleEditor(editorState.lastQueuedContent, editorState.lineIndents, 0, 0, { restoreSelection: false });
        return;
      }
      const sel = selectionOffsets();
      const model = readEditorModel();
      const content = model.lines.join("\n");
      editorState.lineIndents = normalizedLineIndents(content, model.indents);
      renderSingleEditor(content, editorState.lineIndents, sel.start, sel.end, { revealCaret: true });
      enqueueContentChange(content);
      BW.macros.handleInstantTextTransform(selectionOffsets(), content, macroContext());
    });

    editor.addEventListener("beforeinput", (e) => {
      if (editorState.manuscriptLocked) {
        e.preventDefault();
        showToast("원고가 잠겨 있습니다. (Alt+L로 해제)", "error");
        return;
      }
      if (editorState.isComposing || String(e.inputType || "").toLowerCase().includes("composition")) return;
      pushUndoSnapshot();
    });

    editor.addEventListener("keydown", (e) => {
      // Undo / Redo
      if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        const k = e.key.toLowerCase();
        if ((k === "z" && !e.shiftKey) || (k === "z" && e.shiftKey) || k === "y") {
          const isRedo = (k === "z" && e.shiftKey) || k === "y";
          const stack = isRedo ? editorState.redoStack : editorState.undoStack;
          if (stack.length) {
            e.preventDefault();
            const cur = currentSnapshot();
            const snap = stack.pop();
            (isRedo ? editorState.undoStack : editorState.redoStack).push(cur);
            applySnapshot(snap);
            return;
          }
        }
      }

      if (editorState.manuscriptLocked) {
        if (!e.ctrlKey && !e.metaKey && !e.altKey && (e.key.length === 1 || ["Backspace", "Delete", "Enter", "Tab"].includes(e.key))) {
          e.preventDefault();
          showToast("원고가 잠겨 있습니다 (Alt+L)", "error");
        }
        return;
      }

      if (e.key === "Tab" && editorState.sceneId) {
        e.preventDefault();
        if (e.isComposing || editorState.isComposing) return;
        adjustIndent(e.shiftKey ? -1 : 1);
        return;
      }

      if (e.isComposing || editorState.isComposing) return;

      const ctx = macroContext();
      if (BW.macros.handleStatefulMacroEnd(e, ctx)) return;
      if (BW.macros.activateStatefulMacro(e, ctx)) return;
      if (BW.macros.handleTextTransformBoundary(e, ctx)) return;

      // Enter key inheriting line indent
      if (e.key === "Enter" && editorState.sceneId) {
        e.preventDefault();
        const val = editorPlainText();
        const { start, end } = selectionOffsets();
        const startLine = val.slice(0, start).split("\n").length - 1;
        const endLine = val.slice(0, end).split("\n").length - 1;
        const levels = normalizedLineIndents(val, editorState.lineIndents);
        const nextLevel = BW.state.editorPrefs?.effective?.indent_on_enter ? (levels[startLine] || 0) : 0;
        levels.splice(startLine + 1, Math.max(0, endLine - startLine), nextLevel);
        const next = val.slice(0, start) + "\n" + val.slice(end);
        commitEditorEdit(next, start + 1, start + 1, levels, true, { revealCaret: true });
      }
    });

    editor.addEventListener("input", () => {
      if (editorState.manuscriptLocked) {
        renderSingleEditor(editorState.lastQueuedContent, editorState.lineIndents, 0, 0, { restoreSelection: false });
        return;
      }
      const sel = selectionOffsets();
      const model = readEditorModel();
      const content = model.lines.join("\n");
      editorState.lineIndents = normalizedLineIndents(content, model.indents);

      if (!editorState.isComposing) {
        renderSingleEditor(content, editorState.lineIndents, sel.start, sel.end, { revealCaret: true });
      } else {
        requestAnimationFrame(() => ensureCaretVisible(editor));
      }
      enqueueContentChange(content);
      scheduleLineIndentSave();
      if (!editorState.isComposing) {
        BW.macros.handleInstantTextTransform(selectionOffsets(), content, macroContext());
      }
    });

    editor.addEventListener("paste", (e) => {
      if (editorState.manuscriptLocked) {
        e.preventDefault();
        return showToast("원고가 잠겨 있습니다 (Alt+L)", "error");
      }
      const text = String(e.clipboardData?.getData("text/plain") || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
      if (!text) return;
      e.preventDefault();
      const val = editorPlainText();
      const { start, end } = selectionOffsets();
      const levels = normalizedLineIndents(val, editorState.lineIndents);
      const startLine = val.slice(0, start).split("\n").length - 1;
      const endLine = val.slice(0, end).split("\n").length - 1;
      const addedLines = text.split("\n").length - 1;
      const inherit = BW.state.editorPrefs?.effective?.indent_on_enter ? (levels[startLine] || 0) : 0;
      levels.splice(startLine + 1, Math.max(0, endLine - startLine), ...Array.from({ length: addedLines }, () => inherit));
      const next = val.slice(0, start) + text + val.slice(end);
      commitEditorEdit(next, start + text.length, start + text.length, levels, true, { revealCaret: true });
    });

    editor.addEventListener("copy", (e) => {
      const { start, end } = selectionOffsets();
      if (start === end || !e.clipboardData) return;
      e.preventDefault();
      e.clipboardData.setData("text/plain", editorPlainText().slice(start, end));
    });

    editor.addEventListener("cut", (e) => {
      if (editorState.manuscriptLocked) {
        e.preventDefault();
        return showToast("원고가 잠겨 있습니다 (Alt+L)", "error");
      }
      const { start, end } = selectionOffsets();
      if (start === end || !e.clipboardData) return;
      e.preventDefault();
      const val = editorPlainText();
      const selected = val.slice(start, end);
      e.clipboardData.setData("text/plain", selected);
      const levels = normalizedLineIndents(val, editorState.lineIndents);
      const startLine = val.slice(0, start).split("\n").length - 1;
      const endLine = val.slice(0, end).split("\n").length - 1;
      levels.splice(startLine + 1, Math.max(0, endLine - startLine));
      const next = val.slice(0, start) + val.slice(end);
      commitEditorEdit(next, start, start, levels, true);
    });

    // Context menu inside editor
    editor.addEventListener("contextmenu", openEditorContextMenu);

    $("lockModeBtn")?.addEventListener("click", toggleManuscriptLock);
    $("editLockActionBtn")?.addEventListener("click", toggleManuscriptLock);

    // Search bar buttons
    $("findBtn")?.addEventListener("click", () => {
      const bar = $("searchBar");
      if (bar && !bar.classList.contains("hidden") && !BW.state.activeChapterContinuousId) {
        closeSearchBar();
      } else {
        openSearchBar(false);
      }
    });
    $("searchToggleReplaceBtn")?.addEventListener("click", () => {
      const row = $("searchReplaceRow");
      const willOpen = Boolean(row && row.classList.contains("hidden"));
      clearTimeout(editorState.searchFocusTimer);
      editorState.searchFocusTimer = null;
      setSearchReplaceExpanded(willOpen);
      if (willOpen) {
        if (document.body?.classList?.contains("platform-android")) {
          editorState.searchFocusTimer = setTimeout(() => {
            editorState.searchFocusTimer = null;
            if (!$("searchReplaceRow")?.classList?.contains("hidden")) {
              $("replaceQueryInput")?.focus?.();
            }
          }, 50);
        } else {
          $("replaceQueryInput")?.focus?.();
        }
      }
    });
    document.addEventListener("selectionchange", updateSelectionMetrics);
    $("searchCloseBtn")?.addEventListener("click", closeSearchBar);
    const searchInput = $("searchQueryInput");
    searchInput?.addEventListener("compositionstart", () => {
      editorState.searchComposing = true;
      clearTimeout(editorState.searchCommitTimer);
      editorState.searchCommitTimer = null;
    });
    searchInput?.addEventListener("compositionend", () => {
      editorState.searchComposing = false;
      clearTimeout(editorState.searchCommitTimer);
      editorState.searchCommitTimer = setTimeout(() => {
        editorState.searchCommitTimer = null;
        if (!editorState.searchComposing) {
          stripSingleLineNewlines(searchInput);
          runSingleSearch(0);
        }
      }, 0);
    });
    searchInput?.addEventListener("input", (e) => {
      if (
        editorState.searchComposing ||
        e?.isComposing ||
        String(e?.inputType || "").toLowerCase().includes("composition")
      ) {
        return;
      }
      stripSingleLineNewlines(searchInput);
      runSingleSearch(0);
    });
    searchInput?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        if (e.isComposing || editorState.searchComposing) {
          clearTimeout(editorState.searchCommitTimer);
          editorState.searchCommitTimer = setTimeout(() => {
            editorState.searchCommitTimer = null;
            editorState.searchComposing = false;
            stripSingleLineNewlines(searchInput);
            runSingleSearch(0);
          }, 30);
          return;
        }
        if (($("searchQueryInput")?.value || "") !== editorState.lastSearchQuery) {
          runSingleSearch(0);
        } else {
          runSingleSearch(editorState.searchIdx + (e.shiftKey ? -1 : 1));
        }
      } else if (e.key === "Escape") {
        e.preventDefault();
        closeSearchBar();
      }
    });
    const replaceInput = $("replaceQueryInput");
    bindSingleLineNewlineGuard(replaceInput);
    replaceInput?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        if (!e.isComposing) replaceCurrentSingle();
      } else if (e.key === "Escape") {
        e.preventDefault();
        closeSearchBar();
      }
    });
    const bookSearchInput = $("bookSearchInput");
    const bookReplaceInput = $("bookReplaceInput");
    bindSingleLineNewlineGuard(bookSearchInput);
    bindSingleLineNewlineGuard(bookReplaceInput);
    bookSearchInput?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") e.preventDefault();
    });
    bookReplaceInput?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") e.preventDefault();
    });
    $("searchJosaChk")?.addEventListener("change", () => runSingleSearch(0));
    $("searchCaseChk")?.addEventListener("change", () => runSingleSearch(0));
    const stepSearchFromBtn = (delta) => {
      editorState.searchComposing = false;
      clearTimeout(editorState.searchCommitTimer);
      editorState.searchCommitTimer = null;
      if (($("searchQueryInput")?.value || "") !== editorState.lastSearchQuery) {
        runSingleSearch(0);
      } else {
        runSingleSearch(editorState.searchIdx + delta);
      }
    };
    $("searchPrevBtn")?.addEventListener("click", () => stepSearchFromBtn(-1));
    $("searchNextBtn")?.addEventListener("click", () => stepSearchFromBtn(1));
    $("replaceOneBtn")?.addEventListener("click", replaceCurrentSingle);
    $("replaceSceneBtn")?.addEventListener("click", replaceAllInSceneBackend);
    $("openBookReplaceFromBarBtn")?.addEventListener("click", () => openBookReplaceModal());

    // Book-wide Search & Replace modal
    $("bookSearchPreviewBtn")?.addEventListener("click", async () => {
      const q = $("bookSearchInput").value.trim();
      if (!q) return showToast("찾을 단어를 입력하세요.", "error");
      const res = await BW.api.callApi(
        "search_book",
        q,
        $("bookOptJosaChk").checked,
        $("bookOptCaseChk").checked,
        false
      );
      if (!res.ok) return showToast(res.error, "error");
      const box = $("bookReplacePreviewList");
      if (!res.scenes.length) {
        box.innerHTML = '<div style="font-size:13px; color:var(--muted);">일치하는 문구가 없습니다.</div>';
        return;
      }
      box.innerHTML = res.scenes
        .map((sc) => `
          <div class="drawer-item book-search-jump" data-jump-scene-id="${escapeHtml(sc.scene_id)}" style="cursor:pointer;" title="클릭하여 이 씬으로 이동">
            <div class="memo-meta"><strong>${escapeHtml(sc.chapter_title)} · ${escapeHtml(sc.scene_title)}</strong><span>${sc.matches.length}건 · 이동 ›</span></div>
            ${sc.matches.slice(0, 5).map((m) => `<div style="font-size:12.5px; color:var(--muted);">${escapeHtml(m.preview)}</div>`).join("")}
          </div>
        `)
        .join("");
    });

    $("bookReplacePreviewList")?.addEventListener("click", async (e) => {
      const card = e.target.closest(".book-search-jump[data-jump-scene-id]");
      if (!card) return;
      const q = $("bookSearchInput").value.trim();
      $("bookReplaceModal")?.classList.add("hidden");
      await openScene(card.dataset.jumpSceneId);
      if (q) {
        if ($("searchQueryInput")) $("searchQueryInput").value = q;
        if ($("searchJosaChk") && $("bookOptJosaChk")) $("searchJosaChk").checked = Boolean($("bookOptJosaChk").checked);
        if ($("searchCaseChk") && $("bookOptCaseChk")) $("searchCaseChk").checked = Boolean($("bookOptCaseChk").checked);
        openSearchBar(false);
      }
    });

    $("bookReplaceApplyBtn")?.addEventListener("click", async () => {
      const q = $("bookSearchInput").value.trim();
      const rep = $("bookReplaceInput").value;
      if (!q) return showToast("찾을 단어를 입력하세요.", "error");
      const ok = await BW.ui.confirmDialog({
        title: "책 전체 일괄 바꾸기",
        message: `책 전체에서 "${q}" → "${rep}" 일괄 치환을 실행하시겠습니까?\n(모든 변경 씬에 before_replace 스냅샷이 자동 보존됩니다)`,
        confirmText: "일괄 치환 실행",
      });
      if (!ok) {
        return;
      }
      await flushCurrent();
      const res = await BW.api.callApi(
        "replace_in_book",
        q,
        rep,
        $("bookOptJosaChk").checked,
        $("bookOptCaseChk").checked,
        false
      );
      if (!res.ok) return showToast(res.error, "error");
      BW.tree.renderTree(res.book);
      if (BW.state.activeChapterContinuousId) {
        await openChapterContinuous(BW.state.activeChapterContinuousId);
      } else if (editorState.sceneId) {
        await openScene(editorState.sceneId);
      }
      const warnMsg = res.warnings?.length ? ` (확인 필요 어미 잔여 ${res.warnings.length}건)` : "";
      showToast(`전체 ${res.total_count}건 치환 · 조사 보정 ${res.total_adjusted}건${warnMsg}`, "success");
      $("bookReplaceModal")?.classList.add("hidden");
    });

    // Exit Chapter Continuous view
    $("exitChapterContBtn")?.addEventListener("click", async () => {
      await flushCurrent();
      if (editorState.sceneId) {
        await openScene(editorState.sceneId);
      } else {
        exitChapterContinuousUI();
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (document.hidden) flushPendingSyncKickoff();
    });
    window.addEventListener("pagehide", () => {
      flushPendingSyncKickoff();
      if (
        isWebMode() &&
        !editorState.manuscriptLocked &&
        !editorState.offlineUnlocked &&
        !editorState.queue.length
      ) {
        try {
          BW.api.callApi("release_edit_lock", BW.device?.getId?.() || "");
        } catch (_err) {
          // Ignore errors during unload
        }
      }
    });
    window.addEventListener("beforeunload", (e) => {
      if (isWebMode() && (editorState.queue.length > 0 || editorState.processing)) {
        persistCurrentOutbox();
        e.preventDefault();
        e.returnValue = "";
      }
    });
    $("offlineEmergencyExportBtn")?.addEventListener("click", () => downloadEmergencyDraft());
    $("offlineAlertExportBtn")?.addEventListener("click", () => downloadEmergencyDraft());
    $("offlineAlertDismissBtn")?.addEventListener("click", () => {
      editorState.offlineAlertDismissed = true;
      renderOfflineAlertBanner();
    });
    $("offlineAlertRetryBtn")?.addEventListener("click", async () => {
      if (editorState.queue.length) await processQueue();
      await refreshEditLockStatus();
    });
    $("offlineAlertLocalBtn")?.addEventListener("click", async () => {
      const pendingWarn = editorState.queue.length > 0
        ? `\n\n주의: 미전송 편집본 ${editorState.queue.length}건이 있습니다. 먼저 [💾 .md 임시 저장]으로 백업해 두세요.`
        : "";
      const ok = await BW.ui.confirmDialog({
        title: "로컬 모드로 전환",
        message: `로컬 모드로 전환하고 Google Drive 최신본 받기를 준비할까요?${pendingWarn}`,
        confirmText: "로컬 전환 + Drive 확인",
        cancelText: "계속 재시도",
      });
      if (!ok) return;
      stopOfflineWatch();
      stopEditLockHeartbeat();
      stopHandoverPoll();
      let res = null;
      try {
        res = await BW.api.callApi("switch_to_local_mode", true);
      } catch (err) {
        res = { ok: false, error: err && err.message ? err.message : String(err) };
      }
      if (!res || !res.ok) return showToast(res?.error || "로컬 모드 전환 실패", "error");
      editorState.offlineSinceMs = 0;
      editorState.offlineAlertShown = false;
      editorState.offlineAlertDismissed = false;
      renderOfflineAlertBanner();
      await BW.app?.applyBootstrapPayload?.(res);
      if (res.auto_pull_gdrive && BW.app?.runBackgroundStartupChecks) {
        BW.app.runBackgroundStartupChecks(res);
      }
      showToast("로컬 모드로 전환했습니다.", "success");
    });
    window.addEventListener("offline", () => {
      markOfflineDetected();
    });
    $("conflictDownloadMdBtn")?.addEventListener("click", () => {
      const c = editorState.pendingConflict;
      downloadEmergencyDraft(c ? c.localContent : editorPlainText());
    });
    $("conflictKeepServerBtn")?.addEventListener("click", async () => {
      const c = editorState.pendingConflict;
      if (!c) return;
      await BW.inspector?.addToDrawer?.(c.localContent, c.sceneId, "충돌 시 로컬 임시 보관본");
      await clearSceneOutbox(c.sceneId);
      editorState.pendingConflict = null;
      editorState.queue = [];
      $("conflictResolveModal")?.classList.add("hidden");
      updateOfflineUiState(0);
      await openScene(c.sceneId);
      showToast("서버 최신본을 유지하고, 내 편집본은 서랍에 안전하게 보관했습니다.", "success");
    });
    $("conflictUseLocalBtn")?.addEventListener("click", async () => {
      const c = editorState.pendingConflict;
      if (!c) return;
      const res = await BW.api.callApi("force_overwrite_scene", c.sceneId, c.localContent, "충돌 전 자동 백업");
      if (!res || !res.ok) {
        return showToast(res?.error || "덮어쓰기 실패", "error");
      }
      await clearSceneOutbox(c.sceneId);
      editorState.pendingConflict = null;
      editorState.queue = [];
      editorState.serverRevision = res.state.revision;
      editorState.diskRevision = res.state.disk_revision;
      editorState.lastQueuedContent = res.document.content;
      editorState.lineIndents = normalizedLineIndents(res.document.content, c.localIndents);
      $("conflictResolveModal")?.classList.add("hidden");
      renderSingleEditor(res.document.content, editorState.lineIndents, 0, 0, { keepScroll: false });
      updateOfflineUiState(0);
      setSaveStatus("saved", `서버 저장됨 r${res.state.revision}`);
      updateFooterAndInspector(res.document.content);
      showToast("서버본을 마일스톤 백업한 뒤 내 편집본으로 반영했습니다.", "success");
    });

    // Context menu actions
    const getActiveRoot = () => (
      BW.state.activeChapterContinuousId && editorState.activeChapterEditor?.editorEl
        ? editorState.activeChapterEditor.editorEl
        : $("manuscriptEditor")
    );
    $("ctxMoveToDrawerBtn")?.addEventListener("click", () => {
      $("editorContextMenu")?.classList.add("hidden");
      moveSelectionToDrawer();
    });
    $("ctxCopyBtn")?.addEventListener("click", async () => {
      $("editorContextMenu")?.classList.add("hidden");
      const root = getActiveRoot();
      const { start, end } = selectionOffsets(root);
      if (start !== end) {
        await copyTextToClipboard(editorPlainText(root).slice(start, end));
      }
    });
    $("ctxCopyAllBtn")?.addEventListener("click", async () => {
      $("editorContextMenu")?.classList.add("hidden");
      await copyCurrentSceneAll();
    });
    $("ctxCutBtn")?.addEventListener("click", async () => {
      $("editorContextMenu")?.classList.add("hidden");
      const val = editorPlainText();
      const { start, end } = selectionOffsets();
      if (start === end || editorState.manuscriptLocked) return;
      await copyTextToClipboard(val.slice(start, end));
      commitEditorEdit(val.slice(0, start) + val.slice(end), start, start, editorState.lineIndents, true);
    });
  }

  async function copyCurrentSceneAll() {
    if (!editorState.sceneId && !BW.state.activeChapterContinuousId) {
      showToast("먼저 복사할 씬을 선택하세요.");
      return false;
    }
    const root = BW.state.activeChapterContinuousId && editorState.activeChapterEditor?.editorEl
      ? editorState.activeChapterEditor.editorEl
      : $("manuscriptEditor");
    const text = editorPlainText(root);
    if (!text) {
      showToast("복사할 원고가 없습니다.");
      return false;
    }
    const ok = await copyTextToClipboard(text);
    if (!ok) {
      showToast("클립보드 복사에 실패했습니다.", "error");
      return false;
    }
    showToast(`현재 씬 전문을 복사했습니다 (${formatNumber(countMetrics(text).with_spaces)}자)`, "success");
    return true;
  }

  function insertTextAtCursor(text) {
    if (!text) return;
    if (editorState.manuscriptLocked) return showToast("원고가 잠겨 있습니다.", "error");
    if (BW.state.activeChapterContinuousId && editorState.activeChapterEditor) {
      const local = editorState.activeChapterEditor;
      const el = local.editorEl;
      const { start, end } = selectionOffsets(el);
      const val = editorPlainText(el);
      const next = val.slice(0, start) + text + val.slice(end);
      renderLinesInto(el, next, local.lineIndents, start + text.length, start + text.length);
      el.dispatchEvent(new Event("input"));
      el.focus();
      return;
    }
    if (!editorState.sceneId) return;
    const val = editorPlainText();
    const { start, end } = selectionOffsets();
    const levels = normalizedLineIndents(val, editorState.lineIndents);
    const startLine = val.slice(0, start).split("\n").length - 1;
    const endLine = val.slice(0, end).split("\n").length - 1;
    const addedLines = text.split("\n").length - 1;
    const inherit = BW.state.editorPrefs?.effective?.indent_on_enter ? (levels[startLine] || 0) : 0;
    levels.splice(startLine + 1, Math.max(0, endLine - startLine), ...Array.from({ length: addedLines }, () => inherit));
    const next = val.slice(0, start) + text + val.slice(end);
    commitEditorEdit(next, start + text.length, start + text.length, levels, true, { revealCaret: true });
  }

  BW.editor = {
    openScene,
    clearScene,
    openChapterContinuous,
    exitChapterContinuousUI,
    flushCurrent,
    isContinuousMode: () => Boolean(BW.state.activeChapterContinuousId),
    getActiveContinuousSceneId: () => editorState.activeChapterEditor?.sceneId || null,
    toggleManuscriptLock,
    resetLockForBootstrap,
    isManuscriptLocked: () => Boolean(editorState.manuscriptLocked),
    undo: () => undoLastEdit(true),
    adjustIndent,
    insertPair: insertPairAtCursor,
    copyCurrentSceneAll,
    revealCaret: () => ensureCaretVisible($("manuscriptEditor")),
    moveSelectionToDrawer,
    openSearchBar,
    closeSearchBar,
    openBookReplaceModal,
    insertTextAtCursor,
    bindEditorEvents,
    getCurrentSceneId: () => editorState.sceneId,
    getCurrentMetrics: () => countMetrics(editorPlainText()),
    getCurrentRevision: () => editorState.serverRevision,
    hasUnsentChanges: () => Boolean(editorState.queue.length > 0 || editorState.processing),
    kickOfflineSync: () => processQueue(),
    checkServerRevisionOnResume,
    downloadEmergencyDraft,
    refreshEditLockStatus,
    prefetchAllScenesForOffline,
    lockAndReleaseEditLock,
    requestUnlockWithHandover,
    setOfflineAlertThresholdMs: (ms) => {
      editorState.offlineAlertThresholdMs = Math.max(50, Number(ms) || 60000);
    },
    markOfflineDetected,
    markOnlineRecovered,
    stopOfflineWatch,
    stopEditLockTimers: () => {
      stopEditLockHeartbeat();
      stopHandoverPoll();
    },
  };
})();
