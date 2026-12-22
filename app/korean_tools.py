"""Korean text analysis, smart particle (josa) search/replace, and metric helpers."""

from __future__ import annotations

import re
from typing import Any

# Ordered pairs: (with_batchim, without_batchim)
KOREAN_JOSA_PAIRS: tuple[tuple[str, str], ...] = (
    # Copula / sentence-ending / conjunctive
    ("이었습니다", "였습니다"),
    ("이었어요", "였어요"),
    ("이었다", "였다"),
    ("이에요", "예요"),
    ("이야", "야"),
    ("이다", "다"),
    ("이고", "고"),
    ("이며", "며"),
    ("이면", "면"),
    ("이라", "라"),
    ("이랑", "랑"),
    ("이란", "란"),
    ("이나", "나"),
    ("이든", "든"),
    ("이나마", "나마"),
    ("이건", "건"),
    ("이네", "네"),
    ("이던", "던"),
    ("이라도", "라도"),
    ("이라서", "라서"),
    ("이라고", "라고"),
    ("이야말로", "야말로"),
    ("이랑은", "랑은"),
    ("이랑을", "랑을"),
    # Instrumental / directional (rieul batchim exception)
    ("으로서", "로서"),
    ("으로써", "써"),
    ("으로", "로"),
    ("으로는", "로는"),
    ("으로도", "로도"),
    ("으로만", "로만"),
    ("으로의", "로의"),
    # Case particles & compounds
    ("과의", "와의"),
    ("과도", "와도"),
    ("과만", "와만"),
    ("은", "는"),
    ("이", "가"),
    ("을", "를"),
    ("과", "와"),
    ("아", "야"),
)

KOREAN_INVARIANT_JOSA: tuple[str, ...] = (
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
)

RIEUL_EXCEPTION_JOSA: frozenset[str] = frozenset({
    "으로", "로", "으로서", "로서", "으로써", "써",
    "으로는", "로는", "으로도", "로도", "으로만", "로만", "으로의", "로의",
})

ALL_KOREAN_JOSA: tuple[str, ...] = tuple(
    sorted(
        {item for pair in KOREAN_JOSA_PAIRS for item in pair} | set(KOREAN_INVARIANT_JOSA),
        key=len,
        reverse=True,
    )
)

_BOUNDARY_CHARS = r'[\s.,!?~\'"`()\[\]{}«»“”‘’—–―─:;/\\<>…‥·•～「」『』〈〉《》]'
_HORIZONTAL_OR_LINE_SPACE_RE = re.compile(r"[ \t\r\n\u00a0\u3000]")
_HANGUL_FOLLOW_RE = re.compile(r"[가-힣]")


def _last_hangul_offset(word: str) -> int | None:
    stripped = str(word or "").strip()
    if not stripped:
        return None
    code = ord(stripped[-1]) - 0xAC00
    if 0 <= code <= 11171:
        return code
    return None


def has_korean_batchim(word: str) -> bool:
    """Return True if the last non-whitespace character is a Hangul syllable with jongseong."""
    code = _last_hangul_offset(word)
    if code is None:
        return False
    return (code % 28) != 0


def is_rieul_batchim(word: str) -> bool:
    """Return True if the last non-whitespace character ends with ㄹ (jongseong index 8)."""
    code = _last_hangul_offset(word)
    if code is None:
        return False
    return (code % 28) == 8


def adjust_korean_josa(replacement_word: str, target_josa: str) -> str:
    """Adjust a Korean particle to match the batchim of replacement_word."""
    if not replacement_word or not target_josa:
        return target_josa
    has_b = has_korean_batchim(replacement_word)
    is_r = is_rieul_batchim(replacement_word)
    for with_b, without_b in KOREAN_JOSA_PAIRS:
        if target_josa == with_b or target_josa == without_b:
            if target_josa in RIEUL_EXCEPTION_JOSA:
                return without_b if (not has_b or is_r) else with_b
            return with_b if has_b else without_b
    return target_josa


def build_korean_search_pattern(
    query: str,
    *,
    enable_josa: bool = False,
    case_sensitive: bool = False,
    word_match: bool = False,
) -> re.Pattern[str]:
    """Build a compiled regex for searching Korean terms with optional josa matching."""
    if not query:
        raise ValueError("검색어를 입력하세요.")
    flags = 0 if case_sensitive else re.IGNORECASE
    pattern = re.escape(query)
    if enable_josa:
        josa_part = "|".join(re.escape(josa) for josa in ALL_KOREAN_JOSA)
        pattern += f"({josa_part})?(?={_BOUNDARY_CHARS}|$)"
    elif word_match:
        pattern = rf"\b{pattern}\b"
    return re.compile(pattern, flags)


def _preview_snippet(text: str, start: int, end: int, radius: int = 24) -> str:
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    snippet = text[left:right].replace("\n", " ")
    if left > 0:
        snippet = "…" + snippet
    if right < len(text):
        snippet = snippet + "…"
    return snippet


def find_matches(
    text: str,
    query: str,
    *,
    enable_josa: bool = False,
    case_sensitive: bool = False,
    word_match: bool = False,
) -> list[dict[str, Any]]:
    """Return match positions, captured josa (if any), and surrounding previews."""
    if not query or not text:
        return []
    pattern = build_korean_search_pattern(
        query,
        enable_josa=enable_josa,
        case_sensitive=case_sensitive,
        word_match=word_match,
    )
    matches: list[dict[str, Any]] = []
    for m in pattern.finditer(text):
        josa = m.group(1) if (enable_josa and m.lastindex and m.lastindex >= 1 and m.group(1)) else ""
        matches.append({
            "start": m.start(),
            "end": m.end(),
            "matched": m.group(0),
            "josa": josa,
            "preview": _preview_snippet(text, m.start(), m.end()),
        })
    return matches


def replace_text_korean(
    text: str,
    query: str,
    replacement: str,
    *,
    enable_josa: bool = True,
    case_sensitive: bool = False,
    word_match: bool = False,
) -> dict[str, Any]:
    """Replace occurrences of query in text, automatically adjusting attached Korean josa."""
    if not query:
        raise ValueError("검색어를 입력하세요.")
    pattern = build_korean_search_pattern(
        query,
        enable_josa=enable_josa,
        case_sensitive=case_sensitive,
        word_match=word_match,
    )

    count = 0
    adjusted_count = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal count, adjusted_count
        count += 1
        josa = match.group(1) if (enable_josa and match.lastindex and match.lastindex >= 1 and match.group(1)) else ""
        if not josa:
            return replacement
        adjusted = adjust_korean_josa(replacement, josa)
        if adjusted != josa:
            adjusted_count += 1
        return replacement + adjusted

    new_text = pattern.sub(_repl, text)

    warnings: list[dict[str, Any]] = []
    if enable_josa and query not in replacement:
        residual_flags = 0 if case_sensitive else re.IGNORECASE
        residual_re = re.compile(re.escape(query), residual_flags)
        for rm in residual_re.finditer(new_text):
            after_char = new_text[rm.end() : rm.end() + 1]
            before_char = new_text[rm.start() - 1 : rm.start()] if rm.start() > 0 else ""
            if _HANGUL_FOLLOW_RE.match(after_char) or _HANGUL_FOLLOW_RE.match(before_char):
                warnings.append({
                    "offset": rm.start(),
                    "preview": _preview_snippet(new_text, rm.start(), rm.end()),
                    "reason": "인식되지 않은 어미·접사 또는 복합어 일부로 남아 확인이 필요합니다.",
                })

    return {
        "text": new_text,
        "count": count,
        "adjusted_count": adjusted_count,
        "warnings": warnings,
    }


def count_text_metrics(text: str) -> dict[str, int]:
    """Compute character, line, and paragraph metrics without 200-char manuscript paper counts."""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return {
            "with_spaces": 0,
            "without_spaces": 0,
            "lines": 0,
            "paragraphs": 0,
        }
    without_spaces = len(_HORIZONTAL_OR_LINE_SPACE_RE.sub("", normalized))
    raw_lines = normalized.split("\n")
    paragraphs = sum(1 for line in raw_lines if line.strip())
    return {
        "with_spaces": len(normalized),
        "without_spaces": without_spaces,
        "lines": len(raw_lines),
        "paragraphs": paragraphs,
    }
