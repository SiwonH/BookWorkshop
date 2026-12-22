/* BookWorkshop Lite — Right 3-Tab Inspector (Stats, Free Memos, Paragraph Drawer) */
"use strict";

(function () {
  const BW = window.BW;
  const { $, escapeHtml, formatNumber, formatRelativeTime, showToast } = BW.util;

  let memoSaveTimer = null;

  function switchTab(name) {
    document.querySelectorAll(".insp-tab").forEach((t) => {
      t.classList.toggle("active", t.dataset.insp === name);
    });
    document.querySelectorAll(".insp-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `panel-${name}`);
    });
  }

  function updateStats(sceneMetrics = null, revision = null) {
    const m = sceneMetrics || BW.editor?.getCurrentMetrics?.() || {
      with_spaces: 0,
      without_spaces: 0,
      lines: 0,
      paragraphs: 0,
    };
    const rev = revision !== null ? revision : (BW.editor?.getCurrentRevision?.() || 0);

    $("statSceneWithSpace").textContent = `${formatNumber(m.with_spaces)}자`;
    $("statSceneNoSpace").textContent = `${formatNumber(m.without_spaces)}자`;
    $("statSceneLines").textContent = `${formatNumber(m.lines)}줄`;
    $("statSceneParagraphs").textContent = `${formatNumber(m.paragraphs)}문단`;
    $("statSceneRevision").textContent = `r${rev}`;

    const book = BW.state.book;
    const totals = book?.totals || { with_spaces: 0, without_spaces: 0 };
    $("statBookWithSpace").textContent = `${formatNumber(totals.with_spaces)}자`;
    $("statBookNoSpace").textContent = `${formatNumber(totals.without_spaces)}자`;

    const chList = $("chapterStatsList");
    if (!chList) return;
    if (!book || !book.parts) {
      chList.innerHTML = "";
      return;
    }
    const rows = [];
    for (const part of book.parts) {
      for (const ch of part.chapters || []) {
        rows.push(
          `<div class="metric-row"><span>${escapeHtml(ch.title)}</span><strong>${formatNumber(ch.with_spaces || 0)}자</strong></div>`
        );
      }
    }
    chList.innerHTML = rows.join("");
  }

  function renderMemos(memos) {
    const list = $("freeMemoList");
    if (!list) return;
    if (!memos.length) {
      list.innerHTML = '<div style="font-size:12.5px; color:var(--muted);">아직 자유 메모가 없습니다. 위 버튼으로 아이디어를 바로 적어보세요.</div>';
      return;
    }
    list.innerHTML = memos
      .map(
        (memo) => `
          <div class="free-memo-card" data-memo-id="${escapeHtml(memo.id)}">
            <div class="memo-meta">
              <span>${escapeHtml(formatRelativeTime(memo.updated_at || memo.created_at))}</span>
              <button class="memo-del" type="button" title="메모 삭제">×</button>
            </div>
            <textarea placeholder="제목·분류 없이 바로 적어두세요...">${escapeHtml(memo.body || "")}</textarea>
          </div>
        `
      )
      .join("");
  }

  function scheduleMemoSave() {
    clearTimeout(memoSaveTimer);
    memoSaveTimer = setTimeout(async () => {
      const res = await BW.api.callApi("save_free_memos", BW.state.notesCuts.free_memos || []);
      if (res.ok) {
        BW.state.notesCuts.free_memos = res.free_memos || [];
      } else {
        showToast(res.error || "메모 저장 실패", "error");
      }
    }, 350);
  }

  function renderDrawer(items) {
    const list = $("drawerList");
    if (!list) return;
    if (!items.length) {
      list.innerHTML = '<div style="font-size:12.5px; color:var(--muted);">보관 중인 문단이 없습니다.</div>';
      return;
    }
    list.innerHTML = items
      .map(
        (item) => `
          <div class="drawer-item" data-drawer-id="${escapeHtml(item.id)}">
            <div class="memo-meta">
              <span>${escapeHtml(item.source_label || "원고")}</span>
              <span>${escapeHtml(formatRelativeTime(item.created_at))}</span>
            </div>
            <div class="drawer-quote">${escapeHtml(item.text || "")}</div>
            <div style="display:flex; justify-content:flex-end; gap:5px;">
              <button class="mini-btn accent insert-drawer-btn" type="button">커서에 삽입</button>
              <button class="mini-btn danger del-drawer-btn" type="button">삭제</button>
            </div>
          </div>
        `
      )
      .join("");
  }

  function renderNotesCuts(data) {
    BW.state.notesCuts = {
      free_memos: Array.isArray(data?.free_memos) ? data.free_memos : [],
      drawer: Array.isArray(data?.drawer) ? data.drawer : [],
    };
    renderMemos(BW.state.notesCuts.free_memos);
    renderDrawer(BW.state.notesCuts.drawer);
  }

  async function addToDrawer(text, sourceSceneId, sourceLabel) {
    const items = (BW.state.notesCuts.drawer || []).slice();
    items.unshift({
      id: `cut_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      source_scene_id: sourceSceneId || "",
      source_label: sourceLabel || "집필실",
      text: String(text || ""),
      created_at: new Date().toISOString(),
    });
    const res = await BW.api.callApi("save_drawer_items", items);
    if (!res.ok) return showToast(res.error || "서랍 저장 실패", "error");
    BW.state.notesCuts.drawer = res.drawer || items;
    renderDrawer(BW.state.notesCuts.drawer);
  }

  function bindInspectorEvents() {
    document.querySelectorAll(".insp-tab").forEach((tab) => {
      tab.addEventListener("click", () => switchTab(tab.dataset.insp));
    });

    $("addFreeMemoBtn")?.addEventListener("click", async () => {
      if (!BW.state.hasBook) {
        return showToast("먼저 책 공방을 열어 주세요.", "error");
      }
      const now = new Date().toISOString();
      const memos = (BW.state.notesCuts.free_memos || []).slice();
      memos.unshift({
        id: `memo_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
        body: "",
        created_at: now,
        updated_at: now,
      });
      BW.state.notesCuts.free_memos = memos;
      renderMemos(memos);
      const firstTa = $("freeMemoList")?.querySelector("textarea");
      if (firstTa) firstTa.focus();
      scheduleMemoSave();
    });

    $("freeMemoList")?.addEventListener("input", (e) => {
      const card = e.target.closest(".free-memo-card");
      if (!card) return;
      const id = card.dataset.memoId;
      const memo = (BW.state.notesCuts.free_memos || []).find((m) => m.id === id);
      if (memo) {
        memo.body = e.target.value;
        memo.updated_at = new Date().toISOString();
        scheduleMemoSave();
      }
    });

    $("freeMemoList")?.addEventListener("click", async (e) => {
      const del = e.target.closest(".memo-del");
      if (!del) return;
      const card = del.closest(".free-memo-card");
      const id = card.dataset.memoId;
      BW.state.notesCuts.free_memos = (BW.state.notesCuts.free_memos || []).filter((m) => m.id !== id);
      renderMemos(BW.state.notesCuts.free_memos);
      const res = await BW.api.callApi("save_free_memos", BW.state.notesCuts.free_memos);
      if (!res.ok) showToast(res.error, "error");
    });

    $("drawerList")?.addEventListener("click", async (e) => {
      const card = e.target.closest(".drawer-item");
      if (!card) return;
      const id = card.dataset.drawerId;
      const items = BW.state.notesCuts.drawer || [];
      if (e.target.closest(".insert-drawer-btn")) {
        const found = items.find((it) => it.id === id);
        if (found) {
          BW.editor.insertTextAtCursor(found.text);
          showToast("커서 위치에 문단을 삽입했습니다.");
        }
        return;
      }
      if (e.target.closest(".del-drawer-btn")) {
        const next = items.filter((it) => it.id !== id);
        const res = await BW.api.callApi("save_drawer_items", next);
        if (!res.ok) return showToast(res.error, "error");
        BW.state.notesCuts.drawer = res.drawer || next;
        renderDrawer(BW.state.notesCuts.drawer);
      }
    });
  }

  BW.inspector = {
    switchTab,
    updateStats,
    renderNotesCuts,
    addToDrawer,
    bindInspectorEvents,
  };
})();
