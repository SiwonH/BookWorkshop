/* BookWorkshop Lite — Korean Josa Engine & Text/Stateful Wrapping Macros */
"use strict";

(function () {
  const BW = window.BW;
  const { $, escapeHtml, showToast } = BW.util;

  const KOREAN_JOSA_PAIRS = [
    ["이었습니다", "였습니다"],
    ["이었어요", "였어요"],
    ["이었다", "였다"],
    ["이에요", "예요"],
    ["이야", "야"],
    ["이다", "다"],
    ["이고", "고"],
    ["이며", "며"],
    ["이면", "면"],
    ["이라", "라"],
    ["이랑", "랑"],
    ["이란", "란"],
    ["이나", "나"],
    ["이든", "든"],
    ["이나마", "나마"],
    ["이건", "건"],
    ["이네", "네"],
    ["이던", "던"],
    ["이라도", "라도"],
    ["이라서", "라서"],
    ["이라고", "라고"],
    ["이야말로", "야말로"],
    ["이랑은", "랑은"],
    ["이랑을", "랑을"],
    ["으로서", "로서"],
    ["으로써", "써"],
    ["으로", "로"],
    ["으로는", "로는"],
    ["으로도", "로도"],
    ["으로만", "로만"],
    ["으로의", "로의"],
    ["과의", "와의"],
    ["과도", "와도"],
    ["과만", "와만"],
    ["은", "는"],
    ["이", "가"],
    ["을", "를"],
    ["과", "와"],
    ["아", "야"],
  ];

  const KOREAN_INVARIANT_JOSA = [
    "의",
    "에게", "에게는", "에게도", "에게만", "에게서",
    "한테", "한테는", "한테도", "한테만", "한테서",
    "께", "께는", "께도", "께만",
    "보다", "보다는", "보다도",
    "에서", "에서는", "에서도", "에서만", "서",
    "도", "만", "까지", "까지는", "까지도",
    "부터", "부터는", "부터도",
    "마저", "마저는", "마저도",
    "조차", "조차도",
    "요", "마다", "만한", "만큼", "마냥", "치고",
    "입니다", "입니까", "인가", "인", "인데요", "인걸", "일까", "이자",
  ];

  const RIEUL_EXCEPTION_JOSA = new Set([
    "으로", "로", "으로서", "로서", "으로써", "써",
    "으로는", "로는", "으로도", "로도", "으로만", "로만", "으로의", "로의",
  ]);

  const ALL_KOREAN_JOSA = [...new Set([...KOREAN_JOSA_PAIRS.flat(), ...KOREAN_INVARIANT_JOSA])]
    .sort((a, b) => b.length - a.length);

  function hasKoreanBatchim(word) {
    if (!word || typeof word !== "string") return false;
    const lastChar = word.trim().slice(-1);
    const code = lastChar.charCodeAt(0) - 0xac00;
    if (code < 0 || code > 11171) return false;
    return (code % 28) !== 0;
  }

  function isRieulBatchim(word) {
    if (!word || typeof word !== "string") return false;
    const lastChar = word.trim().slice(-1);
    const code = lastChar.charCodeAt(0) - 0xac00;
    if (code < 0 || code > 11171) return false;
    return (code % 28) === 8;
  }

  function adjustKoreanJosa(replacementWord, targetJosa) {
    if (!replacementWord || !targetJosa) return targetJosa;
    const hasB = hasKoreanBatchim(replacementWord);
    const isR = isRieulBatchim(replacementWord);
    for (const [withB, withoutB] of KOREAN_JOSA_PAIRS) {
      if (targetJosa === withB || targetJosa === withoutB) {
        if (RIEUL_EXCEPTION_JOSA.has(targetJosa)) {
          return (!hasB || isR) ? withoutB : withB;
        }
        return hasB ? withB : withoutB;
      }
    }
    return targetJosa;
  }

  function escapeRegex(str) {
    return String(str || "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function buildKoreanSearchRegex(query, enableJosa, caseSensitive) {
    if (!query) return null;
    const flags = caseSensitive ? "g" : "gi";
    let pattern = escapeRegex(query);
    if (enableJosa) {
      const josaPart = ALL_KOREAN_JOSA.map(escapeRegex).join("|");
      pattern += `(${josaPart})?(?=[\\s.,!?~'"\`\\(\\)\\[\\]\\{\\}«»“”‘’—–―─:;/\\\\<>…‥·•～「」『』〈〉《》]|$)`;
    }
    return new RegExp(pattern, flags);
  }

  BW.josa = {
    hasKoreanBatchim,
    isRieulBatchim,
    adjustKoreanJosa,
    buildKoreanSearchRegex,
  };

  // ---------------- Text Transform & Stateful Macro Engine ----------------
  function effectiveRules() {
    const raw = BW.state.textTransforms?.effective;
    return Array.isArray(raw) ? raw.filter((r) => r && r.enabled !== false) : [];
  }

  function replaceRules() {
    return effectiveRules().filter((r) => (r.kind || "replace") === "replace");
  }

  function statefulRules() {
    return effectiveRules().filter((r) => r.kind === "stateful");
  }

  function findTransformCandidate(value, caret) {
    if (typeof value !== "string" || caret <= 0) return null;
    const rules = replaceRules();
    let best = null;
    for (const rule of rules) {
      if (!rule.source) continue;
      const triggerKeys = rule.trigger_keys || ["Space", "Enter"];
      if (!triggerKeys.includes("Space") && !triggerKeys.includes("Enter")) continue;
      const start = caret - rule.source.length;
      if (start >= 0 && value.slice(start, caret) === rule.source) {
        if (!best || rule.source.length > best.source.length) {
          best = { ...rule, start, end: caret };
        }
      }
    }
    return best;
  }

  function showMacroStatus(msg) {
    const el = $("macroStatusText");
    if (el) el.textContent = msg || "";
  }

  function activateStatefulMacro(event, ctx) {
    if (!ctx.activeSceneId || ctx.isComposing || ctx.activeMacro) return false;
    if (!event || event.isComposing || event.shiftKey || event.ctrlKey || event.metaKey || event.altKey) return false;
    const pressed = event.key === " " ? "Space" : event.key;
    if (pressed !== "Space" && pressed !== "Enter") return false;
    const sel = ctx.getSelection();
    if (sel.start !== sel.end) return false;
    const value = ctx.getValue();
    const caret = sel.start;
    const rule = statefulRules().find(
      (item) => caret >= item.source.length && value.slice(caret - item.source.length, caret) === item.source
    );
    if (!rule) return false;
    event.preventDefault();
    const start = caret - rule.source.length;
    const next = value.slice(0, start) + rule.target + value.slice(caret);
    const nextCaret = start + rule.target.length;
    ctx.commitEdit(next, nextCaret, nextCaret, ctx.getIndents(), false);
    ctx.setActiveMacro({
      start,
      suffix: rule.suffix,
      endKeys: rule.end_keys || ["Enter"],
      source: rule.source,
    });
    showMacroStatus(`${rule.source} → ${rule.target} 감싸기 입력 중 (${(rule.end_keys || ["Enter"]).join("/")}로 닫기)`);
    return true;
  }

  function handleStatefulMacroEnd(event, ctx) {
    const macro = ctx.activeMacro;
    if (!macro || event.isComposing || ctx.isComposing) return false;
    const pressed = event.key === " " ? "Space" : event.key;
    if (!macro.endKeys.includes(pressed)) return false;
    const sel = ctx.getSelection();
    if (sel.start !== sel.end || sel.start < macro.start) {
      ctx.setActiveMacro(null);
      showMacroStatus("");
      return false;
    }
    event.preventDefault();
    const boundary = pressed === "Enter" ? "\n" : " ";
    const caret = sel.start;
    const value = ctx.getValue();
    let nextIndents = ctx.getIndents();
    if (pressed === "Enter") {
      const lineIdx = value.slice(0, caret).split("\n").length - 1;
      const inherit = BW.state.editorPrefs?.effective?.indent_on_enter ? (nextIndents[lineIdx] || 0) : 0;
      nextIndents = nextIndents.slice();
      nextIndents.splice(lineIdx + 1, 0, inherit);
    }
    if (event.shiftKey) {
      const next = value.slice(0, caret) + boundary + value.slice(caret);
      ctx.commitEdit(next, caret + boundary.length, caret + boundary.length, nextIndents, true, { revealCaret: pressed === "Enter" });
      showMacroStatus("매크로 닫기 건너뜀 (Shift)");
      return true;
    }
    const insert = macro.suffix + boundary;
    const next = value.slice(0, caret) + insert + value.slice(caret);
    ctx.setActiveMacro(null);
    ctx.commitEdit(next, caret + insert.length, caret + insert.length, nextIndents, true, { revealCaret: pressed === "Enter" });
    showMacroStatus(`매크로 닫기 ${macro.suffix}`);
    return true;
  }

  function handleTextTransformBoundary(event, ctx) {
    if (!ctx.activeSceneId || ctx.isComposing || event.isComposing || event.ctrlKey || event.metaKey || event.altKey) return false;
    const isSpace = event.key === " ";
    const isEnter = event.key === "Enter";
    if (!isSpace && !isEnter) return false;
    const sel = ctx.getSelection();
    if (sel.start !== sel.end) return false;
    const value = ctx.getValue();
    const candidate = findTransformCandidate(value, sel.start);
    if (!candidate) return false;

    const pressedKey = isEnter ? "Enter" : "Space";
    const triggerKeys = candidate.trigger_keys || ["Space", "Enter"];
    if (!triggerKeys.includes(pressedKey)) return false;

    event.preventDefault();
    const keepBoundary = Boolean(candidate.keep_boundary);
    const boundary = isEnter ? "\n" : " ";
    const nextIndents = ctx.getIndents().slice();
    if (isEnter && (keepBoundary || event.shiftKey)) {
      const lineIdx = value.slice(0, candidate.start).split("\n").length - 1;
      const inherit = BW.state.editorPrefs?.effective?.indent_on_enter ? (nextIndents[lineIdx] || 0) : 0;
      nextIndents.splice(lineIdx + 1, 0, inherit);
    }
    if (event.shiftKey) {
      const next = value.slice(0, candidate.end) + boundary + value.slice(candidate.end);
      ctx.commitEdit(next, candidate.end + boundary.length, candidate.end + boundary.length, nextIndents, true, { revealCaret: isEnter });
      showMacroStatus(`${candidate.source} 변환 건너뜀`);
      return true;
    }
    if (keepBoundary) {
      const next = value.slice(0, candidate.start) + candidate.target + boundary + value.slice(candidate.end);
      const caret = candidate.start + candidate.target.length + boundary.length;
      ctx.commitEdit(next, caret, caret, nextIndents, true, { revealCaret: isEnter });
    } else {
      const next = value.slice(0, candidate.start) + candidate.target + value.slice(candidate.end);
      const caret = candidate.start + candidate.target.length;
      ctx.commitEdit(next, caret, caret, nextIndents, true);
    }
    showMacroStatus(`${candidate.source} → ${candidate.target} 변환`);
    return true;
  }

  function handleInstantTextTransform(selection, content, ctx) {
    if (ctx.isComposing || selection.start !== selection.end) return false;
    const caret = selection.start;
    const autoRules = replaceRules().filter((r) => (r.trigger_keys || []).includes("Auto"));
    for (const rule of autoRules) {
      const start = caret - rule.source.length;
      if (start >= 0 && content.slice(start, caret) === rule.source) {
        const next = content.slice(0, start) + rule.target + content.slice(caret);
        const nextCaret = start + rule.target.length;
        ctx.commitEdit(next, nextCaret, nextCaret, ctx.getIndents(), true);
        showMacroStatus(`${rule.source} → ${rule.target} 즉시 변환`);
        return true;
      }
    }
    return false;
  }

  // ---------------- Macro Settings Modal UI ----------------
  let draftRules = [];

  function renderMacrosList() {
    const list = $("macroRulesList");
    if (!list) return;
    if (!draftRules.length) {
      list.innerHTML = '<div style="font-size:13px; color:var(--muted); padding:12px 0;">등록된 매크로 규칙이 없습니다. 위 버튼으로 규칙을 추가하세요.</div>';
      return;
    }
    list.innerHTML = draftRules
      .map((rule, idx) => {
        const isStateful = rule.kind === "stateful";
        const triggerKeys = rule.trigger_keys || ["Space", "Enter"];
        const endKeys = rule.end_keys || ["Enter"];
        return `
          <div class="macro-rule-row" data-idx="${idx}">
            <div class="field-row" style="justify-content:space-between;">
              <strong style="font-size:12.5px; color:var(--accent);">${isStateful ? "감싸기 매크로" : "치환 규칙"} #${idx + 1}</strong>
              <div class="field-row">
                <label class="search-opt"><input type="checkbox" class="mr-enabled" ${rule.enabled !== false ? "checked" : ""}> 사용</label>
                <button type="button" class="mini-btn danger mr-del">삭제</button>
              </div>
            </div>
            <div class="field-row">
              <input class="field-input mr-source" style="flex:1;" placeholder="입력 (예: -- 또는 ')" value="${escapeHtml(rule.source || "")}">
              <span>→</span>
              <input class="field-input mr-target" style="flex:1;" placeholder="${isStateful ? "여는 문자 (예: “)" : "치환 문자 (예: ―)"}" value="${escapeHtml(rule.target || "")}">
              ${isStateful ? `<input class="field-input mr-suffix" style="flex:1;" placeholder="닫는 문자 (예: ”)" value="${escapeHtml(rule.suffix || "")}">` : ""}
            </div>
            ${
              isStateful
                ? `<div class="field-row" style="font-size:12px;">
                    <span>닫기 키:</span>
                    <label class="search-opt"><input type="checkbox" class="mr-endkey" value="Enter" ${endKeys.includes("Enter") ? "checked" : ""}> Enter</label>
                    <label class="search-opt"><input type="checkbox" class="mr-endkey" value="Space" ${endKeys.includes("Space") ? "checked" : ""}> Space</label>
                  </div>`
                : `<div class="field-row" style="font-size:12px;">
                    <span>발동 키:</span>
                    <label class="search-opt"><input type="checkbox" class="mr-trig" value="Space" ${triggerKeys.includes("Space") ? "checked" : ""}> Space</label>
                    <label class="search-opt"><input type="checkbox" class="mr-trig" value="Enter" ${triggerKeys.includes("Enter") ? "checked" : ""}> Enter</label>
                    <label class="search-opt"><input type="checkbox" class="mr-trig" value="Auto" ${triggerKeys.includes("Auto") ? "checked" : ""}> 즉시(Auto)</label>
                    <label class="search-opt" style="margin-left:auto;"><input type="checkbox" class="mr-keep" ${rule.keep_boundary ? "checked" : ""}> 공백/줄바꿈 유지</label>
                  </div>`
            }
          </div>`;
      })
      .join("");
  }

  function syncDraftFromDom() {
    const rows = document.querySelectorAll("#macroRulesList .macro-rule-row");
    rows.forEach((row) => {
      const idx = Number(row.dataset.idx);
      const rule = draftRules[idx];
      if (!rule) return;
      rule.enabled = row.querySelector(".mr-enabled").checked;
      rule.source = row.querySelector(".mr-source").value;
      rule.target = row.querySelector(".mr-target").value;
      if (rule.kind === "stateful") {
        rule.suffix = row.querySelector(".mr-suffix").value;
        const checkedEnds = [...row.querySelectorAll(".mr-endkey:checked")].map((el) => el.value);
        rule.end_keys = checkedEnds.length ? checkedEnds : ["Enter"];
      } else {
        rule.keep_boundary = row.querySelector(".mr-keep").checked;
        const checkedTrigs = [...row.querySelectorAll(".mr-trig:checked")].map((el) => el.value);
        rule.trigger_keys = checkedTrigs.length ? checkedTrigs : ["Space", "Enter"];
      }
    });
  }

  function loadScopeIntoDraft() {
    const scope = $("macrosScopeSelect")?.value || "book";
    const tt = BW.state.textTransforms || {};
    const list = scope === "global" ? (tt.global || []) : (tt.book_override || tt.effective || []);
    draftRules = JSON.parse(JSON.stringify(list));
    renderMacrosList();
  }

  function openMacrosModal() {
    const scopeSel = $("macrosScopeSelect");
    if (scopeSel) {
      scopeSel.value = BW.state.textTransforms?.source === "global" ? "global" : "book";
    }
    loadScopeIntoDraft();
    $("macrosModal")?.classList.remove("hidden");
  }

  function initMacrosModal() {
    $("macrosScopeSelect")?.addEventListener("change", loadScopeIntoDraft);
    $("addReplaceMacroBtn")?.addEventListener("click", () => {
      syncDraftFromDom();
      draftRules.push({
        kind: "replace",
        source: "",
        target: "",
        enabled: true,
        keep_boundary: false,
        trigger_keys: ["Space", "Enter"],
      });
      renderMacrosList();
    });
    $("addStatefulMacroBtn")?.addEventListener("click", () => {
      syncDraftFromDom();
      draftRules.push({
        kind: "stateful",
        source: "",
        target: "“",
        suffix: "”",
        enabled: true,
        end_keys: ["Enter"],
      });
      renderMacrosList();
    });
    $("macroRulesList")?.addEventListener("click", (e) => {
      const del = e.target.closest(".mr-del");
      if (!del) return;
      syncDraftFromDom();
      const idx = Number(del.closest(".macro-rule-row").dataset.idx);
      draftRules.splice(idx, 1);
      renderMacrosList();
    });
    $("saveMacrosBtn")?.addEventListener("click", async () => {
      syncDraftFromDom();
      const scope = $("macrosScopeSelect").value;
      const res = await BW.api.callApi("set_text_transforms", scope, draftRules);
      if (!res.ok) {
        showToast(res.error || "매크로 저장 실패", "error");
        return;
      }
      BW.state.textTransforms = {
        global: res.global,
        book_override: res.book_override,
        effective: res.effective,
        source: res.source,
      };
      $("macrosModal")?.classList.add("hidden");
      showToast("문자 변환 매크로가 저장되었습니다.", "success");
    });
  }

  BW.macros = {
    effectiveRules,
    statefulRules,
    findTransformCandidate,
    activateStatefulMacro,
    handleStatefulMacroEnd,
    handleTextTransformBoundary,
    handleInstantTextTransform,
    showMacroStatus,
    openMacrosModal,
    initMacrosModal,
  };
})();
