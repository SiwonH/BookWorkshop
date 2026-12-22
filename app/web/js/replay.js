/* BookWorkshop Lite — Non-Destructive Replay, Diff, Partial Recovery & Proof Export */
"use strict";

(function () {
  const BW = window.BW;
  const { $, escapeHtml, formatNumber, formatRelativeTime, showToast } = BW.util;

  const state = {
    sceneId: null,
    timeline: null,
    currentStep: 0,
    reconstructed: null,
    viewMode: "text", // "text" | "diff"
    sideTab: "sessions", // "sessions" | "milestones" | "large"
    playing: false,
    playTimer: null,
    seekTimer: null,
    openSeq: 0,
  };

  function stopPlayback() {
    state.playing = false;
    clearTimeout(state.playTimer);
    state.playTimer = null;
    const btn = $("replayPlayBtn");
    if (btn) btn.textContent = "▶ 재생";
  }

  function renderSideList() {
    const box = $("replaySideList");
    if (!box || !state.timeline) return;
    document.querySelectorAll("[data-replay-tab]").forEach((btn) => {
      btn.classList.toggle("accent", btn.dataset.replayTab === state.sideTab);
    });

    if (state.sideTab === "sessions") {
      const items = state.timeline.sessions || [];
      box.innerHTML = items.length
        ? items
            .map(
              (s) => `
                <button class="replay-list-item" type="button" data-jump-step="${s.start_step}">
                  <strong>세션 #${s.index}</strong> (${s.active_min}분 · ${s.op_count}회)<br>
                  <span style="color:var(--muted);">${escapeHtml(s.start_at.slice(5, 16).replace("T", " "))} · ${s.net_chars >= 0 ? "+" : ""}${formatNumber(s.net_chars)}자</span>
                </button>
              `
            )
            .join("")
        : '<div style="font-size:12px; color:var(--muted);">세션 기록이 없습니다.</div>';
    } else if (state.sideTab === "milestones") {
      const items = state.timeline.milestones || [];
      box.innerHTML = items.length
        ? items
            .map(
              (m) => `
                <button class="replay-list-item" type="button" data-jump-step="${m.step}">
                  <strong>${escapeHtml(m.trigger)}${m.label ? ` · ${escapeHtml(m.label)}` : ""}</strong><br>
                  <span style="color:var(--muted);">r${m.revision} · ${formatNumber(m.metrics?.with_spaces || 0)}자 · ${escapeHtml(formatRelativeTime(m.created_at))}</span>
                </button>
              `
            )
            .join("")
        : '<div style="font-size:12px; color:var(--muted);">저장된 마일스톤이 없습니다.</div>';
    } else {
      const items = state.timeline.large_inserts || [];
      box.innerHTML = items.length
        ? items
            .map(
              (li) => `
                <button class="replay-list-item" type="button" data-jump-step="${li.step}">
                  <strong>+${formatNumber(li.len)}자 일괄 삽입</strong> (r${li.revision})<br>
                  <span style="color:var(--muted);">${escapeHtml(li.preview || "")}</span>
                </button>
              `
            )
            .join("")
        : '<div style="font-size:12px; color:var(--muted);">50자 초과 일괄 삽입이 없습니다.</div>';
    }
  }

  function renderViewContent() {
    const rec = state.reconstructed;
    const textBox = $("replayContentBox");
    const diffBox = $("replayDiffBox");
    if (!rec || !textBox || !diffBox) return;

    $("replayViewTextBtn")?.classList.toggle("accent", state.viewMode === "text");
    $("replayViewDiffBtn")?.classList.toggle("accent", state.viewMode === "diff");
    textBox.classList.toggle("hidden", state.viewMode !== "text");
    diffBox.classList.toggle("hidden", state.viewMode !== "diff");

    textBox.textContent = rec.content || "(빈 원고)";

    const diff = rec.diff;
    if (!diff || diff.identical) {
      diffBox.innerHTML = '<div style="color:var(--muted); padding:8px;">현재 원고와 내용이 완전히 동일합니다.</div>';
    } else {
      diffBox.innerHTML = diff.lines
        .map((ln) => {
          const cls = ln.kind === "insert" ? "add" : ln.kind === "delete" ? "del" : "eq";
          const prefix = ln.kind === "insert" ? "+ " : ln.kind === "delete" ? "- " : "  ";
          return `<div class="diff-line ${cls}">${escapeHtml(prefix + ln.text)}</div>`;
        })
        .join("");
    }
  }

  async function loadStep(step) {
    if (!state.sceneId || !state.timeline) return;
    const maxStep = Math.max(0, (state.timeline.stats?.total_ops || 1) - 1);
    const clamped = Math.max(0, Math.min(Number(step), maxStep));
    state.currentStep = clamped;
    $("replayScrubber").value = String(clamped);

    const res = await BW.api.callApi("reconstruct_scene_at", state.sceneId, clamped, true);
    if (!res.ok) return showToast(res.error || "시점 재구성 실패", "error");
    state.reconstructed = res;

    const m = res.metrics || { with_spaces: 0, without_spaces: 0 };
    const diffSummary = res.diff && !res.diff.identical
      ? ` · 현재와 차이(+${res.diff.added_lines} / -${res.diff.removed_lines}줄)`
      : " · 현재와 동일";
    $("replayStepInfo").textContent =
      `단계 ${clamped + 1} / ${res.total_steps} · r${res.revision} (${res.event_type}) · ${res.created_at} · ${formatNumber(m.with_spaces)}자${diffSummary}`;

    renderViewContent();
  }

  function startPlayback() {
    if (!state.timeline) return;
    const maxStep = Math.max(0, (state.timeline.stats?.total_ops || 1) - 1);
    if (state.currentStep >= maxStep) state.currentStep = 0;
    state.playing = true;
    clearTimeout(state.playTimer);
    $("replayPlayBtn").textContent = "⏸ 일시정지";
    const stepJump = Math.max(1, Math.ceil(maxStep / 120));

    const tick = async () => {
      if (!state.playing) return;
      const next = Math.min(maxStep, state.currentStep + stepJump);
      await loadStep(next);
      if (!state.playing) return;
      if (next >= maxStep) {
        stopPlayback();
        return;
      }
      state.playTimer = setTimeout(tick, 80);
    };

    state.playTimer = setTimeout(tick, 80);
  }

  function getSelectedReplayText() {
    if (state.viewMode !== "text") {
      showToast("부분 문단을 건져오려면 '과거 본문' 보기에서 문단을 드래그하세요.");
      return "";
    }
    const box = $("replayContentBox");
    const sel = window.getSelection();
    if (!box || !sel || sel.isCollapsed || !box.contains(sel.anchorNode)) {
      showToast("과거 본문에서 건져올 문단을 먼저 드래그하여 선택하세요.");
      return "";
    }
    const text = sel.toString().trim();
    if (!text) showToast("선택된 문단이 비어 있습니다.");
    return text;
  }

  async function openModal(sceneId = BW.editor.getCurrentSceneId()) {
    if (!sceneId) return showToast("먼저 씬을 선택하세요.", "error");
    stopPlayback();
    const seq = ++state.openSeq;
    state.sceneId = sceneId;
    state.timeline = null;
    state.reconstructed = null;
    state.viewMode = "text";

    $("replayModalTitle").textContent = `🕒 되돌리기 · 타임랩스 (${$("crumbTitle")?.textContent || sceneId})`;
    $("replaySummaryLine").textContent = "작업 기록을 불러오는 중…";
    $("replayStepInfo").textContent = "최근 시점을 준비하고 있습니다…";
    if ($("replayContentBox")) $("replayContentBox").textContent = "불러오는 중…";
    if ($("replaySideList")) $("replaySideList").innerHTML = '<div style="font-size:12px; color:var(--muted);">불러오는 중…</div>';
    $("replayViewTextBtn")?.classList.add("accent");
    $("replayViewDiffBtn")?.classList.remove("accent");
    $("replayContentBox")?.classList.remove("hidden");
    $("replayDiffBox")?.classList.add("hidden");
    $("replayModal")?.classList.remove("hidden");

    await BW.editor.flushCurrent();
    if (seq !== state.openSeq || $("replayModal")?.classList.contains("hidden")) return;

    const res = await BW.api.callApi("get_scene_timeline", sceneId, true);
    if (seq !== state.openSeq || $("replayModal")?.classList.contains("hidden")) return;
    if (!res.ok) return showToast(res.error || "타임라인 불러오기 실패", "error");

    state.sceneId = sceneId;
    state.timeline = res;
    const st = res.stats || {};
    $("replaySummaryLine").textContent =
      `총 연산 ${formatNumber(st.total_ops)}회 · 세션 ${st.sessions_count || 0}회 (${st.total_active_min || 0}분) · 50자 초과 삽입 ${st.large_inserts_count || 0}건`;

    const maxStep = Math.max(0, (st.total_ops || 1) - 1);
    const scrubber = $("replayScrubber");
    scrubber.max = String(maxStep);
    scrubber.value = String(maxStep);

    state.viewMode = "text";
    renderSideList();
    await loadStep(maxStep);
  }

  async function exportBookProof() {
    await BW.editor.flushCurrent();
    const res = await BW.api.callApi("export_book_proof_bundle", true);
    if (!res.ok) return showToast(res.error || "증명 묶음 내보내기 실패", "error");
    const outPath = res.zip_path || res.html_path;
    const resultEl = $("exportProofResult");
    if (resultEl) {
      resultEl.innerHTML = `
        <div>✓ 생성 완료: <code>${escapeHtml(outPath)}</code></div>
        <div style="margin-top:6px; display:flex; gap:8px; align-items:center;">
          <span>총 ${res.total_scenes}개 씬 · ${formatNumber(res.total_ops)}건 연산 · 시간 도장 ${res.stamped_days}일분 포함</span>
          <button class="mini-btn accent" id="openExportFolderBtn" type="button">폴더 열기</button>
        </div>
      `;
      $("openExportFolderBtn")?.addEventListener("click", () => {
        BW.api.callApi("open_path_in_explorer", outPath);
      });
    }
    showToast("AI 미사용 증명 묶음(HTML + .tsr)을 내보냈습니다.", "success");
    return res;
  }

  function bindReplayEvents() {
    $("replayPlayBtn")?.addEventListener("click", () => (state.playing ? stopPlayback() : startPlayback()));
    $("replayStartBtn")?.addEventListener("click", () => { stopPlayback(); loadStep(0); });
    $("replayPrevBtn")?.addEventListener("click", () => { stopPlayback(); loadStep(state.currentStep - 1); });
    $("replayNextBtn")?.addEventListener("click", () => { stopPlayback(); loadStep(state.currentStep + 1); });
    $("replayEndBtn")?.addEventListener("click", () => {
      stopPlayback();
      loadStep(Math.max(0, (state.timeline?.stats?.total_ops || 1) - 1));
    });
    $("replayScrubber")?.addEventListener("input", (e) => {
      stopPlayback();
      const target = Number(e.target.value);
      clearTimeout(state.seekTimer);
      state.seekTimer = setTimeout(() => loadStep(target), 35);
    });

    $("replayViewTextBtn")?.addEventListener("click", () => { state.viewMode = "text"; renderViewContent(); });
    $("replayViewDiffBtn")?.addEventListener("click", () => { state.viewMode = "diff"; renderViewContent(); });

    document.querySelectorAll("[data-replay-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.sideTab = btn.dataset.replayTab;
        renderSideList();
      });
    });

    $("replaySideList")?.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-jump-step]");
      if (!btn) return;
      stopPlayback();
      loadStep(Number(btn.dataset.jumpStep));
    });

    $("replayInsertCursorBtn")?.addEventListener("click", () => {
      const selected = getSelectedReplayText();
      if (!selected) return;
      $("replayModal")?.classList.add("hidden");
      BW.editor.insertTextAtCursor(selected);
      showToast("선택한 과거 문단을 커서 위치에 삽입했습니다.", "success");
    });

    $("replaySaveDrawerBtn")?.addEventListener("click", async () => {
      const selected = getSelectedReplayText();
      if (!selected) return;
      const rev = state.reconstructed?.revision ?? 0;
      await BW.inspector.addToDrawer(selected, state.sceneId, `타임랩스 r${rev}`);
      BW.inspector.switchTab("drawer");
      showToast("선택한 과거 문단을 서랍에 보관했습니다.", "success");
    });

    $("replayRestoreFullBtn")?.addEventListener("click", async () => {
      if (!state.sceneId || !state.reconstructed) return;
      const rev = state.reconstructed.revision;
      const ok = await BW.ui.confirmDialog({
        title: "시점 전체 복구",
        message: `r${rev} 시점으로 원고를 복구하시겠습니까?\n(현재 원고는 before_restore 스냅샷으로 보존되며 기존 타자 로그는 지워지지 않습니다)`,
        confirmText: "이 시점으로 복구",
      });
      if (!ok) return;
      stopPlayback();
      const res = await BW.api.callApi("restore_content", state.sceneId, state.reconstructed.content, `타임랩스 r${rev} 복구`);
      if (!res.ok) return showToast(res.error || "복구 실패", "error");
      BW.tree.renderTree(res.book);
      $("replayModal")?.classList.add("hidden");
      await BW.editor.openScene(state.sceneId);
      showToast(`비파괴 복구 완료 (현재 본문은 스냅샷으로 보존됨)`, "success");
    });

    $("replayExportHtmlBtn")?.addEventListener("click", async () => {
      if (!state.sceneId) return;
      const res = await BW.api.callApi("export_scene_proof_html", state.sceneId);
      if (!res.ok) return showToast(res.error || "HTML 내보내기 실패", "error");
      await BW.api.callApi("open_path_in_explorer", res.html_path);
      showToast(`HTML 증명서를 저장했습니다: ${res.filename}`, "success");
    });

    $("replayExportZipBtn")?.addEventListener("click", async () => {
      const res = await exportBookProof();
      if (res?.ok && (res.zip_path || res.html_path)) {
        await BW.api.callApi("open_path_in_explorer", res.zip_path || res.html_path);
      }
    });

    document.querySelectorAll("[data-close-modal='replayModal']").forEach((btn) => {
      btn.addEventListener("click", stopPlayback);
    });
  }

  BW.replay = {
    openModal,
    exportBookProof,
    bindReplayEvents,
    stopPlayback,
  };
})();
