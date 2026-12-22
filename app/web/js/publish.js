/* BookWorkshop Lite — Standalone Book Publishing & Typesetting View */
"use strict";

(function () {
  const BW = window.BW;
  const { $, escapeHtml, formatNumber, formatRelativeTime, showToast } = BW.util;

  function populateForm() {
    const book = BW.state.book;
    if (!book) {
      if ($("publishSummaryText")) $("publishSummaryText").textContent = "열려 있는 책 공방이 없습니다.";
      return;
    }
    const totalScenes = (book.parts || []).reduce(
      (acc, p) => acc + (p.chapters || []).reduce((ca, c) => ca + (c.scenes || []).length, 0),
      0
    );
    if ($("publishSummaryText")) {
      $("publishSummaryText").textContent =
        `제목: ${book.title} · 지은이: ${book.author || "미입력"} · 활성 씬 ${totalScenes}개 · 총 ${formatNumber(book.totals?.with_spaces || 0)}자 (보류함 자동 제외)`;
    }

    $("pubTitleInput").value = book.title || "";
    $("pubSubtitleInput").value = book.subtitle || "";
    $("pubAuthorInput").value = book.author || "";

    const fm = book.front_matter || {};
    const bm = book.back_matter || {};
    $("pubCoverInput").value = fm.cover_image || "";
    $("pubDedicationInput").value = fm.dedication || "";
    $("pubPrefaceInput").value = fm.preface || "";
    $("pubAfterwordInput").value = bm.afterword || "";
    $("pubColophonInput").value = bm.colophon || "";
  }

  async function renderExportHistory() {
    if (!BW.state.hasBook) return;
    const box = $("exportHistoryList");
    if (!box) return;
    const res = await BW.api.callApi("list_exports");
    if (!res.ok) {
      box.innerHTML = `<div style="font-size:13px; color:var(--danger);">${escapeHtml(res.error)}</div>`;
      return;
    }
    const list = res.exports || [];
    if (!list.length) {
      box.innerHTML = '<div style="font-size:13px; color:var(--muted);">아직 내보낸 단행본 파일이 없습니다.</div>';
      return;
    }
    box.innerHTML = list
      .map((item) => {
        const filesHtml = (item.files || [])
          .map(
            (f) => `<button class="mini-btn open-export-file-btn" type="button" data-path="${escapeHtml(f.path)}">📄 ${escapeHtml(f.name)} (${Math.max(1, Math.round((f.size || 0) / 1024))} KB)</button>`
          )
          .join(" ");
        return `
          <div class="drawer-item">
            <div class="memo-meta">
              <strong>${escapeHtml(item.title)} · ${item.chapter_count}개 장 (${formatNumber(item.total_chars || 0)}자)</strong>
              <span>${escapeHtml(formatRelativeTime(item.created_at))}</span>
            </div>
            <div style="display:flex; gap:6px; flex-wrap:wrap; margin-top:4px;">${filesHtml}</div>
          </div>
        `;
      })
      .join("");
  }

  async function saveBookMeta() {
    if (!BW.state.hasBook) return showToast("먼저 책을 여세요.", "error");
    const payload = {
      title: $("pubTitleInput").value.trim(),
      subtitle: $("pubSubtitleInput").value.trim(),
      author: $("pubAuthorInput").value.trim(),
      front_matter: {
        cover_image: $("pubCoverInput").value.trim(),
        dedication: $("pubDedicationInput").value,
        preface: $("pubPrefaceInput").value,
      },
      back_matter: {
        afterword: $("pubAfterwordInput").value,
        colophon: $("pubColophonInput").value,
      },
    };
    const res = await BW.api.callApi("update_book_meta", payload);
    if (!res.ok) return showToast(res.error, "error");
    BW.tree.renderTree(res.book);
    populateForm();
    showToast("도서 정보 및 앞·뒷부속을 저장했습니다.", "success");
    return true;
  }

  async function runExport() {
    if (!BW.state.hasBook) return showToast("먼저 책을 여세요.", "error");
    await BW.editor.flushCurrent();
    const saved = await saveBookMeta();
    if (!saved) return;

    const formats = [...document.querySelectorAll(".pub-fmt-chk:checked")].map((el) => el.value);
    if (!formats.length) return showToast("출력 형식을 하나 이상 선택하세요.", "error");

    const options = {
      formats,
      page_size: $("pubPageSizeSelect").value,
      margin: $("pubMarginSelect").value,
      font_family: $("pubFontSelect").value,
      font_size: Number($("pubFontSizeInput").value || 10.5),
      line_spacing: Number($("pubLineSpacingInput").value || 1.55),
      scene_divider: $("pubDividerSelect").value,
      first_line_indent: $("pubIndentChk").checked,
      include_cover: $("pubIncludeCoverChk").checked,
      include_toc: $("pubIncludeTocChk").checked,
      include_front_matter: $("pubIncludeFrontChk").checked,
      include_back_matter: $("pubIncludeBackChk").checked,
      page_numbers: $("pubPageNumChk").checked,
      cleanup: $("pubCleanupChk").checked,
    };

    const btn = $("runExportBtn");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "조판 · 내보내는 중…";
    }
    try {
      const res = await BW.api.callApi("export_book", options);
      if (!res.ok) return showToast(res.error || "내보내기 실패", "error");
      await renderExportHistory();
      const firstPath = res.export?.files?.[0]?.path;
      if (firstPath) await BW.api.callApi("open_path_in_explorer", firstPath);
      showToast("단행본 출판 파일 생성이 완료되었습니다.", "success");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "📖 단행본 내보내기";
      }
    }
  }

  async function refresh() {
    populateForm();
    await renderExportHistory();
  }

  function bindPublishEvents() {
    $("pubPickCoverBtn")?.addEventListener("click", async () => {
      const res = await BW.api.callApi("pick_cover_image");
      if (!res.ok) return showToast(res.error, "error");
      if (res.path) {
        $("pubCoverInput").value = res.path;
        await saveBookMeta();
      }
    });
    $("pubSaveMetaBtn")?.addEventListener("click", saveBookMeta);
    $("runExportBtn")?.addEventListener("click", runExport);
    $("exportHistoryList")?.addEventListener("click", (e) => {
      const btn = e.target.closest(".open-export-file-btn");
      if (!btn) return;
      BW.api.callApi("open_path_in_explorer", btn.dataset.path);
    });
  }

  BW.publish = {
    refresh,
    bindPublishEvents,
  };
})();
