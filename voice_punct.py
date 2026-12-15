"""Offline punctuation-only guard for voice-typer text.

This module performs no network or model work. It only calls the supplied
``suggest`` callable with the original text, extracts punctuation suggestions
via strict one-way alignment, and rebuilds the result from the original text.

Guarantees:
- every original character (including whitespace, newlines and punctuation)
  is preserved exactly;
- the only added characters are from ``，。！？、；：``;
- if alignment is uncertain, the original text is returned unchanged;
- the final string is independently verified by removing recorded insertions
  and comparing the remainder with the original.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import Callable, Dict, List, Optional, Sequence, Tuple

__all__ = ["punctuate"]

_ALLOWED = "，。！？、；："
_MIN_CONTENT_CHARS = 4

# Half-width / full-width punctuation that may be normalised to an allowed
# Chinese punctuation mark. Original marks are never rewritten in the output.
_PUNCT_MAP: Dict[str, str] = {
    ",": "，",
    "，": "，",
    "、": "、",
    "､": "、",
    ".": "。",
    "。": "。",
    "｡": "。",
    "!": "！",
    "！": "！",
    "?": "？",
    "？": "？",
    ";": "；",
    "；": "；",
    ":": "：",
    "：": "：",
}

_VS15 = 0xFE0E
_VS16 = 0xFE0F
_ZWJ = 0x200D
_KEYCAP = 0x20E3


def _is_punctuation(ch: str) -> bool:
    return unicodedata.category(ch).startswith("P")


def _mapped_punctuation(ch: str) -> Optional[str]:
    return _PUNCT_MAP.get(ch)


def _is_content(ch: str) -> bool:
    return not ch.isspace() and not _is_punctuation(ch)


def _is_regional_indicator(ch: str) -> bool:
    cp = ord(ch)
    return 0x1F1E6 <= cp <= 0x1F1FF


def _is_emoji_base(ch: str) -> bool:
    cp = ord(ch)
    return cp >= 0x1F000 or unicodedata.category(ch) == "So" or _is_regional_indicator(ch)


def _is_emoji_continuation(ch: str) -> bool:
    cp = ord(ch)
    cat = unicodedata.category(ch)
    return (
        cp in (_VS15, _VS16, _ZWJ, _KEYCAP)
        or 0x1F3FB <= cp <= 0x1F3FF
        or cat in ("Mn", "Me")
        or _is_emoji_base(ch)
    )


def _protected_layout(text: str) -> Tuple[List[bool], List[int]]:
    """Mark boundaries that would split a protected token.

    Returns ``(protected_boundary, span_end_at_pos)``. A span ``[s, e)`` makes
    internal boundaries ``s+1 .. e-1`` unsafe; boundaries ``s`` and ``e`` stay
    safe so punctuation may be placed before/after a whole token.
    """
    n = len(text)
    diff = [0] * (n + 2)
    span_end = [-1] * n

    def add_span(start: int, end: int) -> None:
        if start < 0:
            start = 0
        if end > n:
            end = n
        if end <= start:
            return
        for i in range(start, end):
            span_end[i] = end
        diff[start + 1] += 1
        diff[end] -= 1

    # URLs and e-mail addresses may contain punctuation internally.
    url_re = re.compile(
        r"(?:https?://|ftp://|www\.)[^\s㐀-䶿一-鿿豈-﫿"
        r"，。！？、；：“”‘’（）《》]+",
        re.IGNORECASE,
    )
    email_re = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
    number_re = re.compile(
        r"(?<![\dA-Za-z])\d+(?:\.\d+)*(?:[eE][+\-]?\d+)?"
        r"(?:[%℃°]|元|块|岁|年|月|日|号|时|分|秒)?(?![\dA-Za-z])"
    )
    latin_re = re.compile(r"[A-Za-z0-9_]+(?:[./\-+][A-Za-z0-9_]+)*")
    cpp_sharp_re = re.compile(r"(?<![A-Za-z0-9])[A-Za-z](?:\+\+|#)")

    for pattern in (url_re, email_re, number_re, latin_re, cpp_sharp_re):
        for match in pattern.finditer(text):
            add_span(match.start(), match.end())

    # Backtick-delimited code stays intact, including its delimiters.
    code_start: Optional[int] = None
    for i, ch in enumerate(text):
        if ch == "`":
            if code_start is None:
                code_start = i
            else:
                add_span(code_start, i + 1)
                code_start = None
    if code_start is not None:
        add_span(code_start, n)

    # Emoji grapheme-like clusters (ZWJ sequences, skin tones, flags, keycaps).
    i = 0
    while i < n:
        ch = text[i]
        next_cp = ord(text[i + 1]) if i + 1 < n else -1
        is_base = _is_emoji_base(ch) or (
            ch.isdigit() and next_cp in (_VS15, _VS16)
        )
        if is_base:
            j = i + 1
            while j < n and _is_emoji_continuation(text[j]):
                j += 1
            if j - i >= 2:
                add_span(i, j)
            i = j if j > i else i + 1
        else:
            i += 1

    protected_boundary = [False] * (n + 1)
    running = 0
    for b in range(n + 1):
        running += diff[b]
        protected_boundary[b] = running > 0
    return protected_boundary, span_end


def _make_gap_info(
    text: str, anchor_positions: Sequence[int], span_end: Sequence[int]
) -> Optional[Callable[[int], Tuple[int, bool]]]:
    """Map an inter-anchor gap to one safe original boundary.

    The boolean says whether the original gap already contains an unprotected
    punctuation mark; such a gap must not receive another mark.
    """
    n_anchors = len(anchor_positions)
    if n_anchors == 0:
        return None

    def has_original_punct(lo: int, hi: int) -> bool:
        for j in range(lo, hi):
            if _is_punctuation(text[j]) and span_end[j] < 0:
                return True
        return False

    prefix_blocked = has_original_punct(0, anchor_positions[0])
    suffix_blocked = has_original_punct(anchor_positions[-1] + 1, len(text))
    inner_blocked: List[bool] = []
    for k in range(1, n_anchors):
        inner_blocked.append(
            has_original_punct(anchor_positions[k - 1] + 1, anchor_positions[k])
        )

    def safe_boundary_after(pos: int, limit: int) -> int:
        end = span_end[pos] if 0 <= pos < len(text) else -1
        if end > pos:
            # The next anchor may be inside the same protected token. Move
            # past the whole token instead of stopping at an unsafe boundary.
            return end if end <= len(text) else len(text)
        boundary = pos + 1
        return boundary if boundary <= limit else limit

    def info(gap: int) -> Tuple[int, bool]:
        if gap <= 0:
            return 0, prefix_blocked
        if gap < n_anchors:
            prev = anchor_positions[gap - 1]
            nxt = anchor_positions[gap]
            return safe_boundary_after(prev, nxt), inner_blocked[gap - 1]
        prev = anchor_positions[-1]
        return safe_boundary_after(prev, len(text)), suffix_blocked

    return info


def _align_suggestion(
    text: str, suggestion: str, anchor_positions: Sequence[int]
) -> Optional[List[Tuple[str, int]]]:
    """Strict left-to-right matching of all non-space, non-punctuation chars.

    Returns extracted punctuation candidates as ``(mark, gap_index)`` pairs, or
    ``None`` as soon as a content character is changed, added or dropped.
    """
    candidates: List[Tuple[str, int]] = []
    anchor_count = len(anchor_positions)
    matched = 0

    for ch in suggestion:
        if ch.isspace():
            continue
        mapped = _mapped_punctuation(ch)
        if mapped is not None:
            candidates.append((mapped, matched))
            continue
        if _is_punctuation(ch):
            continue
        if matched >= anchor_count or ch != text[anchor_positions[matched]]:
            return None
        matched += 1

    if matched != anchor_count:
        return None
    return candidates


def _select_insertions(
    text: str,
    candidates: Sequence[Tuple[str, int]],
    gap_info: Callable[[int], Tuple[int, bool]],
    protected_boundary: Sequence[bool],
    span_end: Sequence[int],
    anchor_positions: Sequence[int],
) -> List[Tuple[int, str]]:
    """Choose new punctuation marks that are safe to insert into ``text``."""
    original_counts: Counter = Counter()
    for i, ch in enumerate(text):
        mapped = _mapped_punctuation(ch)
        # Dots inside URLs, e-mails, decimals and code are token characters,
        # not existing sentence punctuation. They must not consume the
        # "already present" budget.
        if mapped is not None and span_end[i] < 0:
            original_counts[mapped] += 1

    def protected_marks_in_gap(gap: int) -> Counter:
        n_anchors = len(anchor_positions)
        if gap <= 0:
            lo, hi = 0, anchor_positions[0]
        elif gap < n_anchors:
            lo, hi = anchor_positions[gap - 1] + 1, anchor_positions[gap]
        else:
            lo, hi = anchor_positions[-1] + 1, len(text)
        found: Counter = Counter()
        for j in range(lo, hi):
            if span_end[j] < 0:
                continue
            mapped = _mapped_punctuation(text[j])
            if mapped is not None:
                found[mapped] += 1
        return found

    # A dot echoed inside a URL / decimal is not a new suggestion.
    token_mark_gaps = [protected_marks_in_gap(gap) for gap in range(len(anchor_positions) + 1)]
    effective = [
        (mark, gap)
        for mark, gap in candidates
        if not (0 <= gap < len(token_mark_gaps) and token_mark_gaps[gap][mark] > 0)
    ]

    budget = max(0, len(effective) - sum(original_counts.values()))
    if budget == 0 or not effective:
        return []

    remaining = Counter(original_counts)
    marked: List[Tuple[int, int, str, int, int]] = []
    for order, (mark, gap) in enumerate(effective):
        novel = remaining[mark] == 0
        if not novel:
            remaining[mark] -= 1
        boundary, blocked = gap_info(gap)
        if blocked or boundary <= 0 or boundary > len(text):
            continue
        if protected_boundary[boundary]:
            continue
        if mark not in _ALLOWED:
            continue
        marked.append((0 if novel else 1, order, mark, gap, boundary))

    # At most one mark per original gap; prefer a genuinely new mark over a
    # moved copy of punctuation that already existed in the original.
    best_by_gap: Dict[int, Tuple[int, int, str, int, int]] = {}
    for item in marked:
        gap = item[3]
        current = best_by_gap.get(gap)
        if current is None or item[:2] < current[:2]:
            best_by_gap[gap] = item

    chosen: List[Tuple[int, str]] = []
    used_boundaries = set()
    for _rank, _order, mark, _gap, boundary in sorted(
        best_by_gap.values(), key=lambda item: item[:2]
    ):
        if len(chosen) >= budget:
            break
        if boundary in used_boundaries:
            continue
        used_boundaries.add(boundary)
        chosen.append((boundary, mark))

    chosen.sort(key=lambda item: item[0])
    return chosen


def _build_and_verify(text: str, insertions: Sequence[Tuple[int, str]]) -> str:
    """Rebuild from the original and independently verify the result."""
    if not insertions:
        return text

    parts: List[str] = []
    inserted_output_indices: List[int] = []
    cursor = 0
    output_index = 0

    for boundary, mark in insertions:
        if boundary < cursor or boundary > len(text) or mark not in _ALLOWED:
            return text
        chunk = text[cursor:boundary]
        parts.append(chunk)
        output_index += len(chunk)
        parts.append(mark)
        inserted_output_indices.append(output_index)
        output_index += 1
        cursor = boundary

    parts.append(text[cursor:])
    result = "".join(parts)

    inserted = set(inserted_output_indices)
    restored = "".join(
        ch for index, ch in enumerate(result) if index not in inserted
    )
    if restored != text:
        return text
    for index in inserted:
        if index >= len(result) or result[index] not in _ALLOWED:
            return text
    return result


def punctuate(text: str, suggest: Callable[[str], str]) -> str:
    """Return ``text`` with punctuation-only suggestions applied.

    ``suggest`` is called with the original text and may return model output
    with different whitespace or punctuation. Any content change causes the
    whole original text to be returned unchanged.
    """
    if not isinstance(text, str) or not callable(suggest):
        return text

    anchor_positions = [
        i for i, ch in enumerate(text) if _is_content(ch)
    ]
    if len(anchor_positions) < _MIN_CONTENT_CHARS:
        return text

    try:
        suggestion = suggest(text)
    except Exception:
        return text

    if not isinstance(suggestion, str) or not suggestion:
        return text
    if suggestion == text:
        return text

    candidates = _align_suggestion(text, suggestion, anchor_positions)
    if not candidates:
        return text

    protected_boundary, span_end = _protected_layout(text)
    gap_info = _make_gap_info(text, anchor_positions, span_end)
    if gap_info is None:
        return text

    insertions = _select_insertions(
        text,
        candidates,
        gap_info,
        protected_boundary,
        span_end,
        anchor_positions,
    )
    return _build_and_verify(text, insertions)
