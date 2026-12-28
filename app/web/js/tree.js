/* BookWorkshop Lite — Part / Chapter / Scene Tree & Drag-Drop Reorder */
"use strict";

(function () {
  const BW = window.BW;
  const { $, escapeHtml, formatNumber, showToast } = BW.util;

  const STATUS_META = {
    draft: { label: "초고", dotClass: "dot-draft" },
    revise: { label: "1차 퇴고", dotClass: "dot-revise" },
    proof: { label: "교정", dotClass: "dot-proof" },
    done: { label: "탈고", dotClass: "dot-done" },
  };
  const STATUS_CYCLE = ["draft", "revise", "proof", "done"];

  const collapsedParts = new Set();
  const collapsedChapters = new Set();
  let draggingSceneId = null;

  function statusMeta(status) {
    return STATUS_META[status] || STATUS_META.draft;
  }

  function nextStatus(current) {
    const idx = STATUS_CYCLE.indexOf(current);
    return STATUS_CYCLE[(idx + 1) % STATUS_CYCLE.length];
  }

  function firstChapterId(book) {
    for (const part of book?.parts || []) {
      if (part.chapters && part.chapters.length) return part.chapters[0].id;
    }
    return null;
  }

  function activeSceneChapterId(book, sceneId) {
    for (const part of book?.parts || []) {
      for (const ch of part.chapters || []) {
        if ((ch.scenes || []).some((sc) => sc.id === sceneId)) return ch.id;
      }
    }
    return firstChapterId(book);
  }

  function renderTree(book) {
    BW.state.book = book;
    const container = $("treeScroll");
    if (!container) return;
    if (!book) {
      $("bookTitleHeading").textContent = "열린 책 없음";
      $("treeFootTotal").textContent = "전체 0자";
      $("treeFootNoSpace").textContent = "공백 제외 0자";
      container.innerHTML = '<div style="padding:14px; font-size:13px; color:var(--muted);">좌측 하단 📂 버튼으로 새 책을 만들거나 기존 책 폴더를 여세요.</div>';
      return;
    }

    $("bookTitleHeading").textContent = book.title || "제목 없음";
    const totals = book.totals || { with_spaces: 0, without_spaces: 0 };
    $("treeFootTotal").textContent = `전체 ${formatNumber(totals.with_spaces)}자`;
    $("treeFootNoSpace").textContent = `공백 제외 ${formatNumber(totals.without_spaces)}자`;

    const activeId = BW.state.activeSceneId;
    const htmlParts = [];

    for (const part of book.parts || []) {
      const partCollapsed = collapsedParts.has(part.id);
      const canDeletePart = (!part.chapters || !part.chapters.length) && (book.parts || []).length > 1;
      htmlParts.push(`
        <div class="tree-part" data-part-id="${escapeHtml(part.id)}">
          <span class="tree-part-title" title="클릭하여 접기/펼치기 · 더블클릭하여 이름 변경">${partCollapsed ? "▸" : "▾"} ${escapeHtml(part.title)}</span>
          <span class="tree-chapter-actions">
            <span class="ch-count">${formatNumber(part.with_spaces || 0)}자</span>
            ${canDeletePart ? `<button class="tree-mini-btn" data-action="delete-part" data-part-id="${escapeHtml(part.id)}" type="button" title="빈 부 삭제">×</button>` : ""}
            <button class="tree-mini-btn" data-action="add-chapter" data-part-id="${escapeHtml(part.id)}" type="button" title="이 부에 장 추가">＋</button>
          </span>
        </div>
      `);

      if (partCollapsed) continue;

      for (const ch of part.chapters || []) {
        const chCollapsed = collapsedChapters.has(ch.id);
        const canDeleteChapter = !ch.scenes || !ch.scenes.length;
        htmlParts.push(`
          <div class="tree-chapter" data-chapter-id="${escapeHtml(ch.id)}">
            <span class="tree-chapter-label" title="클릭하여 접기/펼치기 · 더블클릭하여 이름 변경">
              <span>${chCollapsed ? "📁" : "📂"}</span>
              <span>${escapeHtml(ch.title)}</span>
            </span>
            <span class="tree-chapter-actions">
              <span class="ch-count">${formatNumber(ch.with_spaces || 0)}자</span>
              ${canDeleteChapter ? `<button class="tree-mini-btn" data-action="delete-chapter" data-chapter-id="${escapeHtml(ch.id)}" type="button" title="빈 장 삭제">×</button>` : ""}
              <button class="tree-mini-btn" data-action="continuous-ch" data-chapter-id="${escapeHtml(ch.id)}" type="button" title="이 장 전체 이어 보기">📄</button>
              <button class="tree-mini-btn" data-action="add-scene-ch" data-chapter-id="${escapeHtml(ch.id)}" type="button" title="이 장에 새 씬 추가">＋</button>
            </span>
          </div>
        `);

        if (chCollapsed) continue;

        htmlParts.push(`<div class="tree-scenes" data-chapter-id="${escapeHtml(ch.id)}">`);
        if (!ch.scenes || !ch.scenes.length) {
          htmlParts.push('<div style="font-size:12px; color:var(--faint); padding:6px 8px;">씬 없음 (＋로 추가)</div>');
        } else {
          const dragAttr = document.body?.classList?.contains("platform-android") ? "" : 'draggable="true"';
          for (const sc of ch.scenes) {
            const isActive = sc.id === activeId && !BW.state.activeChapterContinuousId;
            const m = sc.metrics || { with_spaces: 0, without_spaces: 0 };
            htmlParts.push(`
              <div class="scene-item ${isActive ? "active" : ""}" role="button" tabindex="0" ${dragAttr} data-scene-id="${escapeHtml(sc.id)}" data-chapter-id="${escapeHtml(ch.id)}">
                <span class="item-title">
                  <span class="item-title-text">${escapeHtml(sc.title)}</span>
                  <button class="tree-mini-btn scene-del-btn" data-action="trash-scene" data-scene-id="${escapeHtml(sc.id)}" data-scene-title="${escapeHtml(sc.title)}" type="button" title="휴지통으로 이동" aria-label="휴지통으로 이동">×</button>
                </span>
                <span class="item-sub">
                  <span></span>
                  <span>${formatNumber(m.with_spaces)}자</span>
                </span>
              </div>
            `);
          }
        }
        htmlParts.push("</div>");
      }
    }

    const holds = book.hold_scenes || [];
    htmlParts.push('<div class="tree-hold">');
    htmlParts.push(`<div class="tree-chapter" style="color:var(--muted); cursor:default;"><span>📦 보류 / 컷 씬</span><span class="ch-count">${holds.length}개</span></div>`);
    if (holds.length) {
      for (const sc of holds) {
        const isActive = sc.id === activeId;
        htmlParts.push(`
          <div class="hold-row">
            <button class="hold-open-btn ${isActive ? "active" : ""}" type="button" data-action="open-hold" data-scene-id="${escapeHtml(sc.id)}" title="${escapeHtml(sc.title)}">${escapeHtml(sc.title)}</button>
            <button class="mini-btn" type="button" data-action="restore-hold" data-scene-id="${escapeHtml(sc.id)}" title="목차로 복귀">복귀</button>
            <button class="tree-mini-btn scene-del-btn" data-action="trash-scene" data-scene-id="${escapeHtml(sc.id)}" data-scene-title="${escapeHtml(sc.title)}" type="button" title="휴지통으로 이동" aria-label="휴지통으로 이동">×</button>
          </div>
        `);
      }
    }
    htmlParts.push("</div>");

    container.innerHTML = htmlParts.join("");
    container.querySelector(".scene-item.active")?.scrollIntoView?.({ block: "nearest" });
  }

  function buildPartsOrderFromMove(draggedId, targetChapterId, targetSceneId) {
    const book = BW.state.book;
    if (!book) return null;
    const cloned = JSON.parse(JSON.stringify(book.parts));
    let draggedObj = null;

    for (const part of cloned) {
      for (const ch of part.chapters) {
        const idx = ch.scenes.findIndex((s) => s.id === draggedId);
        if (idx !== -1) {
          draggedObj = ch.scenes.splice(idx, 1)[0];
          break;
        }
      }
      if (draggedObj) break;
    }
    if (!draggedObj) return null;

    let inserted = false;
    for (const part of cloned) {
      for (const ch of part.chapters) {
        if (ch.id === targetChapterId) {
          if (targetSceneId) {
            const tIdx = ch.scenes.findIndex((s) => s.id === targetSceneId);
            if (tIdx !== -1) {
              ch.scenes.splice(tIdx, 0, draggedObj);
              inserted = true;
              break;
            }
          }
          ch.scenes.push(draggedObj);
          inserted = true;
          break;
        }
      }
      if (inserted) break;
    }
    if (!inserted) return null;

    return cloned.map((p) => ({
      id: p.id,
      collapsed: Boolean(p.collapsed),
      chapters: p.chapters.map((c) => ({
        id: c.id,
        collapsed: Boolean(c.collapsed),
        scenes: c.scenes.map((s) => s.id),
      })),
    }));
  }

  function bindTreeEvents() {
    const container = $("treeScroll");
    if (!container) return;

    container.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-action]");
      if (btn) {
        e.stopPropagation();
        const action = btn.dataset.action;
        if (action === "add-chapter") {
          const title = await BW.ui.promptDialog({
            title: "새 장(Chapter) 추가",
            placeholder: "비워 두면 자동으로 번호가 붙습니다",
            confirmText: "추가",
          });
          if (title === null) return;
          const res = await BW.api.callApi("create_chapter", btn.dataset.partId, title);
          if (!res.ok) return showToast(res.error, "error");
          renderTree(res.book);
          BW.inspector?.updateStats();
          return;
        }
        if (action === "delete-part") {
          const ok = await BW.ui.confirmDialog({
            title: "빈 부(Part) 삭제",
            message: "비어 있는 부(Part)를 목차에서 삭제하시겠습니까?",
            confirmText: "삭제",
            danger: true,
          });
          if (!ok) return;
          const res = await BW.api.callApi("delete_part", btn.dataset.partId);
          if (!res.ok) return showToast(res.error, "error");
          renderTree(res.book);
          BW.inspector?.updateStats();
          showToast("빈 부를 삭제했습니다.");
          return;
        }
        if (action === "delete-chapter") {
          const ok = await BW.ui.confirmDialog({
            title: "빈 장(Chapter) 삭제",
            message: "비어 있는 장(Chapter)을 목차에서 삭제하시겠습니까?",
            confirmText: "삭제",
            danger: true,
          });
          if (!ok) return;
          const cid = btn.dataset.chapterId;
          const res = await BW.api.callApi("delete_chapter", cid);
          if (!res.ok) return showToast(res.error, "error");
          if (BW.state.activeChapterContinuousId === cid) {
            BW.editor?.exitChapterContinuousUI?.();
          }
          renderTree(res.book);
          BW.inspector?.updateStats();
          showToast("빈 장을 삭제했습니다.");
          return;
        }
        if (action === "add-scene-ch") {
          const res = await BW.api.callApi("create_scene", btn.dataset.chapterId, "");
          if (!res.ok) return showToast(res.error, "error");
          renderTree(res.book);
          await BW.editor.openScene(res.scene.id);
          return;
        }
        if (action === "continuous-ch") {
          await BW.editor.openChapterContinuous(btn.dataset.chapterId);
          return;
        }
        if (action === "open-hold") {
          await BW.editor.openScene(btn.dataset.sceneId);
          return;
        }
        if (action === "restore-hold") {
          const res = await BW.api.callApi("restore_scene_from_hold", btn.dataset.sceneId, null);
          if (!res.ok) return showToast(res.error, "error");
          renderTree(res.book);
          BW.inspector?.updateStats();
          showToast("보류함에서 목차로 복귀했습니다.", "success");
          return;
        }
        if (action === "trash-scene") {
          const sid = btn.dataset.sceneId;
          const title = btn.dataset.sceneTitle || "이 씬";
          const ok = await BW.ui.confirmDialog({
            title: "휴지통으로 이동",
            message: `"${title}" 씬을 휴지통으로 보내시겠습니까?\n(휴지통에서 언제든 복구 가능하며 타자 이력은 보존됩니다)`,
            confirmText: "휴지통으로 이동",
            danger: true,
          });
          if (!ok) return;
          await BW.editor.flushCurrent();
          const res = await BW.api.callApi("trash_scene", sid);
          if (!res.ok) return showToast(res.error, "error");
          renderTree(res.book);
          BW.inspector?.updateStats?.();
          const firstScene = (res.book?.parts || []).flatMap((p) => p.chapters || []).flatMap((c) => c.scenes || [])[0]?.id || null;
          if (BW.state.activeChapterContinuousId) {
            const chId = BW.state.activeChapterContinuousId;
            const targetCh = (res.book?.parts || []).flatMap((p) => p.chapters || []).find((c) => c.id === chId);
            if (targetCh && targetCh.scenes && targetCh.scenes.length) {
              await BW.editor.openChapterContinuous(chId);
            } else {
              BW.editor?.exitChapterContinuousUI?.();
              if (firstScene) await BW.editor.openScene(firstScene);
              else BW.editor.clearScene("활성 씬이 없습니다. 목차에서 새 씬을 추가하세요.");
            }
          } else if (sid === BW.state.activeSceneId) {
            if (firstScene) await BW.editor.openScene(firstScene);
            else BW.editor.clearScene("활성 씬이 없습니다. 목차에서 새 씬을 추가하세요.");
          }
          showToast("휴지통으로 이동했습니다.");
          return;
        }
      }

      const sceneBtn = e.target.closest(".scene-item[data-scene-id]");
      if (sceneBtn) {
        await BW.editor.openScene(sceneBtn.dataset.sceneId);
        return;
      }

      const chEl = e.target.closest(".tree-chapter[data-chapter-id]");
      if (chEl) {
        const cid = chEl.dataset.chapterId;
        if (collapsedChapters.has(cid)) collapsedChapters.delete(cid);
        else collapsedChapters.add(cid);
        renderTree(BW.state.book);
        return;
      }

      const partTitle = e.target.closest(".tree-part-title");
      if (partTitle) {
        const pid = partTitle.closest(".tree-part").dataset.partId;
        if (collapsedParts.has(pid)) collapsedParts.delete(pid);
        else collapsedParts.add(pid);
        renderTree(BW.state.book);
      }
    });

    container.addEventListener("dblclick", async (e) => {
      if (e.target.closest("[data-action]")) return;
      const partTitle = e.target.closest(".tree-part-title");
      if (partTitle) {
        const pid = partTitle.closest(".tree-part").dataset.partId;
        const part = (BW.state.book?.parts || []).find((p) => p.id === pid);
        const nextTitle = await BW.ui.promptDialog({
          title: "부(Part) 이름 변경",
          defaultValue: part?.title || "",
          confirmText: "변경",
        });
        if (!nextTitle || !nextTitle.trim()) return;
        const res = await BW.api.callApi("rename_part", pid, nextTitle.trim());
        if (!res.ok) return showToast(res.error, "error");
        renderTree(res.book);
        return;
      }
      const chLabel = e.target.closest(".tree-chapter-label");
      if (chLabel) {
        const cid = chLabel.closest(".tree-chapter").dataset.chapterId;
        let currentTitle = "";
        for (const p of BW.state.book?.parts || []) {
          const found = p.chapters.find((c) => c.id === cid);
          if (found) { currentTitle = found.title; break; }
        }
        const nextTitle = await BW.ui.promptDialog({
          title: "장(Chapter) 이름 변경",
          defaultValue: currentTitle,
          confirmText: "변경",
        });
        if (!nextTitle || !nextTitle.trim()) return;
        const res = await BW.api.callApi("rename_chapter", cid, nextTitle.trim());
        if (!res.ok) return showToast(res.error, "error");
        renderTree(res.book);
        BW.inspector?.updateStats();
        return;
      }
      const sceneItem = e.target.closest(".scene-item[data-scene-id]");
      if (sceneItem) {
        const sid = sceneItem.dataset.sceneId;
        const currentTitle = sceneItem.querySelector(".item-title-text")?.textContent || "";
        const nextTitle = await BW.ui.promptDialog({
          title: "씬 이름 변경",
          defaultValue: currentTitle,
          confirmText: "변경",
        });
        if (!nextTitle || !nextTitle.trim()) return;
        const res = await BW.api.callApi("rename_scene", sid, nextTitle.trim());
        if (!res.ok) return showToast(res.error, "error");
        renderTree(res.book);
        if (sid === BW.state.activeSceneId && !BW.state.activeChapterContinuousId) {
          $("crumbTitle").textContent = nextTitle.trim();
        }
      }
    });

    container.addEventListener("keydown", async (e) => {
      if ((e.key === "Enter" || e.key === " ") && e.target.classList?.contains("scene-item")) {
        e.preventDefault();
        await BW.editor.openScene(e.target.dataset.sceneId);
      }
    });

    // Drag & Drop Reordering
    container.addEventListener("dragstart", (e) => {
      const item = e.target.closest(".scene-item[data-scene-id]");
      if (!item) return;
      draggingSceneId = item.dataset.sceneId;
      item.classList.add("dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", draggingSceneId);
      }
    });

    container.addEventListener("dragend", () => {
      draggingSceneId = null;
      container.querySelectorAll(".dragging, .is-drag-over").forEach((el) => {
        el.classList.remove("dragging", "is-drag-over");
      });
    });

    container.addEventListener("dragover", (e) => {
      if (!draggingSceneId) return;
      const list = e.target.closest(".tree-scenes[data-chapter-id]");
      if (!list) return;
      e.preventDefault();
      container.querySelectorAll(".is-drag-over").forEach((el) => el.classList.remove("is-drag-over"));
      list.classList.add("is-drag-over");
    });

    container.addEventListener("drop", async (e) => {
      if (!draggingSceneId) return;
      const list = e.target.closest(".tree-scenes[data-chapter-id]");
      if (!list) return;
      e.preventDefault();
      const targetChapterId = list.dataset.chapterId;
      const targetScene = e.target.closest(".scene-item[data-scene-id]");
      const targetSceneId = targetScene ? targetScene.dataset.sceneId : null;
      if (targetSceneId === draggingSceneId) return;

      const order = buildPartsOrderFromMove(draggingSceneId, targetChapterId, targetSceneId);
      draggingSceneId = null;
      if (!order) return;
      const res = await BW.api.callApi("reorder_tree", order);
      if (!res.ok) return showToast(res.error || "순서 변경 실패", "error");
      renderTree(res.book);
      BW.inspector?.updateStats();
    });

    // Header actions
    const requireOpenBook = () => {
      if (BW.state.book) return true;
      showToast("먼저 좌측 하단 📂 버튼으로 책 공방을 열거나 만드세요.");
      $("bookModal")?.classList.remove("hidden");
      return false;
    };

    $("addSceneBtn")?.addEventListener("click", async () => {
      if (!requireOpenBook()) return;
      const chId = activeSceneChapterId(BW.state.book, BW.state.activeSceneId);
      if (!chId) return showToast("먼저 장(Chapter)을 만드세요.", "error");
      const res = await BW.api.callApi("create_scene", chId, "");
      if (!res.ok) return showToast(res.error, "error");
      renderTree(res.book);
      await BW.editor.openScene(res.scene.id);
    });

    $("addChapterBtn")?.addEventListener("click", async () => {
      if (!requireOpenBook()) return;
      const partId = BW.state.book?.parts?.[0]?.id;
      if (!partId) return;
      const title = await BW.ui.promptDialog({
        title: "새 장(Chapter) 추가",
        placeholder: "비워 두면 자동으로 번호가 붙습니다",
        confirmText: "추가",
      });
      if (title === null) return;
      const res = await BW.api.callApi("create_chapter", partId, title);
      if (!res.ok) return showToast(res.error, "error");
      renderTree(res.book);
      BW.inspector?.updateStats();
    });

    $("addPartBtn")?.addEventListener("click", async () => {
      if (!requireOpenBook()) return;
      const title = await BW.ui.promptDialog({
        title: "새 부(Part) 추가",
        placeholder: "비워 두면 자동으로 번호가 붙습니다",
        confirmText: "추가",
      });
      if (title === null) return;
      const res = await BW.api.callApi("create_part", title);
      if (!res.ok) return showToast(res.error, "error");
      renderTree(res.book);
    });
  }

  function setActiveScene(sceneId) {
    const sid = sceneId || null;
    BW.state.activeSceneId = sid;
    const container = $("treeScroll");
    if (!container || typeof container.querySelectorAll !== "function") return false;
    let found = false;
    const items = container.querySelectorAll(".scene-item[data-scene-id], .hold-open-btn[data-scene-id]");
    for (const el of items) {
      const match = Boolean(sid && el.dataset?.sceneId === sid && !BW.state.activeChapterContinuousId);
      el.classList?.toggle?.("active", match);
      if (match) found = true;
    }
    return found;
  }

  BW.tree = {
    STATUS_META,
    statusMeta,
    nextStatus,
    renderTree,
    setActiveScene,
    bindTreeEvents,
    updateSceneMetricsInBook(sceneId, metrics, revision, dirty) {
      const book = BW.state.book;
      if (!book) return;
      let totalWith = 0;
      let totalWithout = 0;
      for (const part of book.parts || []) {
        let partChars = 0;
        for (const ch of part.chapters || []) {
          let chChars = 0;
          for (const sc of ch.scenes || []) {
            if (sc.id === sceneId) {
              sc.metrics = metrics;
              sc.revision = revision;
              sc.dirty = dirty;
            }
            const m = sc.metrics || { with_spaces: 0, without_spaces: 0 };
            chChars += m.with_spaces;
            totalWith += m.with_spaces;
            totalWithout += m.without_spaces;
          }
          ch.with_spaces = chChars;
          partChars += chChars;
        }
        part.with_spaces = partChars;
      }
      book.totals = { with_spaces: totalWith, without_spaces: totalWithout };
      $("treeFootTotal").textContent = `전체 ${formatNumber(totalWith)}자`;
      $("treeFootNoSpace").textContent = `공백 제외 ${formatNumber(totalWithout)}자`;
      const btn = document.querySelector(`.scene-item[data-scene-id="${sceneId}"] .item-sub span:last-child`);
      if (btn) btn.textContent = `${formatNumber(metrics.with_spaces)}자`;
    },
  };
})();
