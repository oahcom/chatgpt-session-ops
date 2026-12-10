"""Dual-view harvest sanitizer: preserves raw provenance while cleaning display text."""

from __future__ import annotations

from collections import deque
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Mapping, Sequence

DISPLAY_JSX_TAGS: tuple[str, ...] = (
    "badge", "box", "row", "col", "column", "divider", "grid",
    "subtitle", "card", "stack", "chip", "pill", "icon", "tag",
)

_TOOL_JSON_KEYS: frozenset[str] = frozenset({
    "path", "file_path", "filepath", "tool", "tool_name", "tool_call",
    "tool_calls", "function", "arguments", "command", "cmd", "query",
    "queries", "url", "urls", "repo", "repository", "branch", "ref",
    "patch", "diff", "line_start", "line_end", "start_line", "end_line",
    "mcp", "call_id", "action",
})

_JSX_TAG_RE = re.compile(
    rf"</?(?:{'|'.join(DISPLAY_JSX_TAGS)})(?:\s[^<>]*|/?)>", re.IGNORECASE
)
_BUTTON_OPEN_RE = re.compile(
    r"<button\s(?=[^<>]*(?:type=[\"\']primary[\"\']|variant=))[^<>]*>", re.IGNORECASE
)
_BUTTON_CLOSE_RE = re.compile(r"</button\s*>", re.IGNORECASE)
_OPEN_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BACKTICK_RUN_RE = re.compile(r"`+")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_INLINE_SPACE_RE = re.compile(r"(?<=\S)[ \t]{2,}(?=\S)")
_POST_CODE_SPACE_RE = re.compile(r"^[ \t]{2,}")
_BLANK_WS_LINE_RE = re.compile(r"(?m)^[ \t]+$")


def compute_reply_sha256(raw_text: str) -> str:
    """Compute UTF-8 SHA-256 over raw_text; fail closed on lone surrogates."""
    try:
        encoded = raw_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("raw_text contains invalid UTF-8 surrogate code points") from exc
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class DualViewReply:
    """Dual-view reply separating raw provenance from cleaned display text."""

    raw_text: str
    raw_sha256: str
    display_text: str | None
    stripped_jsx_tags: int = 0


@dataclass(frozen=True)
class SanitizeDecision:
    """Outcome of sanitizing a harvested assistant reply."""

    accepted: bool
    raw_text: str
    raw_sha256: str
    display_text: str | None
    warning_code: str | None
    stripped_jsx_tags: int = 0

    def to_dual_view(self) -> DualViewReply:
        """Project decision into DualViewReply."""
        return DualViewReply(self.raw_text, self.raw_sha256, self.display_text, self.stripped_jsx_tags)


def _normalize_for_compare(text: str) -> str:
    """Normalize line endings and strip non-empty lines for comparison."""
    lines = [line.strip() for line in text.replace("\r\n", "\n").splitlines()]
    return "\n".join(line for line in lines if line)


def _is_tool_json_value(parsed: object) -> tuple[bool, bool]:
    """Return (is_valid_container, has_tool_keys) for decoded JSON."""
    if isinstance(parsed, dict):
        return (bool(parsed), bool({str(k).lower() for k in parsed} & _TOOL_JSON_KEYS))
    if isinstance(parsed, list) and parsed and all(isinstance(i, dict) for i in parsed):
        has_keys = any(bool({str(k).lower() for k in i} & _TOOL_JSON_KEYS) for i in parsed)
        return True, has_keys
    return False, False


def is_raw_tool_json_payload(text: str) -> bool:
    """Return True if text consists solely of raw tool-call JSON blocks."""
    stripped = text.strip()
    if not stripped or stripped[0] not in ("{", "["):
        return False

    decoder = json.JSONDecoder()
    pos, length = 0, len(stripped)
    found_tool_payload = False
    while pos < length:
        while pos < length and stripped[pos].isspace():
            pos += 1
        if pos >= length:
            break
        if stripped[pos] not in ("{", "["):
            return False
        try:
            parsed, next_pos = decoder.raw_decode(stripped, pos)
        except (ValueError, RecursionError):
            return False
        is_container, has_tool_keys = _is_tool_json_value(parsed)
        if not is_container:
            return False
        found_tool_payload = found_tool_payload or has_tool_keys
        pos = next_pos
    return found_tool_payload


def _match_open_fence(line: str) -> tuple[str, int] | None:
    """Return (fence_char, fence_len) if line opens a code fence."""
    match = _OPEN_FENCE_RE.match(line)
    if not match:
        return None
    marker, info = match.group(1), match.group(2)
    if marker[0] == "`" and "`" in info:
        return None
    return marker[0], len(marker)


def _split_fenced_blocks(text: str) -> list[tuple[bool, str]]:
    """Split text into (is_fenced_code, chunk) respecting CommonMark fences."""
    chunks: list[tuple[bool, str]] = []
    buf: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    for line in text.split("\n"):
        if fence_char is not None:
            buf.append(line)
            if re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line):
                chunks.append((True, "\n".join(buf)))
                buf, fence_char, fence_len = [], None, 0
            continue
        opened = _match_open_fence(line)
        if opened is None:
            buf.append(line)
            continue
        if buf:
            chunks.append((False, "\n".join(buf)))
            buf = []
        fence_char, fence_len = opened
        buf.append(line)

    if buf:
        chunks.append((fence_char is not None, "\n".join(buf)))
    return chunks


def _strip_display_buttons(segment: str) -> tuple[str, int]:
    """Strip display <button> pairs in O(N) time."""
    closes = [m.span() for m in _BUTTON_CLOSE_RE.finditer(segment)]
    if not closes:
        return segment, 0
    out: list[str] = []
    pos = ci = pairs = 0
    for m in _BUTTON_OPEN_RE.finditer(segment):
        if ci >= len(closes):
            break
        if m.start() < pos:
            continue
        while ci < len(closes) and closes[ci][0] < m.end():
            ci += 1
        if ci >= len(closes):
            break
        cs, ce = closes[ci]
        out.extend((segment[pos : m.start()], segment[m.end() : cs]))
        pos, ci, pairs = ce, ci + 1, pairs + 1
    out.append(segment[pos:])
    return "".join(out), pairs


def _iter_inline_code_spans(chunk: str) -> list[tuple[int, int]]:
    """Find CommonMark backtick inline-code spans in O(N) time."""
    runs = [(m.start(), m.end()) for m in _BACKTICK_RUN_RE.finditer(chunk)]
    if len(runs) < 2:
        return []
    by_len: dict[int, deque[int]] = {}
    for idx, (s, e) in enumerate(runs):
        by_len.setdefault(e - s, deque()).append(idx)
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(runs):
        s, e = runs[i]
        q = by_len[e - s]
        while q and q[0] <= i:
            q.popleft()
        if q:
            end_idx = q.popleft()
            spans.append((s, runs[end_idx][1]))
            i = end_idx + 1
        else:
            i += 1
    return spans


def _clean_plain_segment(segment: str, after_inline_code: bool) -> tuple[str, int]:
    """Strip JSX tags and collapse inline repeated spaces."""
    try:
        xml_root = ET.fromstring(segment.strip())
    except (ET.ParseError, UnicodeEncodeError):
        xml_root = None
    if xml_root is not None and any(
        element.tag.rsplit("}", 1)[-1].lower() not in DISPLAY_JSX_TAGS
        for element in xml_root.iter()
    ):
        return segment, 0

    cleaned, button_pairs = _strip_display_buttons(segment)
    cleaned, count = _JSX_TAG_RE.subn("", cleaned)
    count += button_pairs * 2
    cleaned = _INLINE_SPACE_RE.sub(" ", cleaned)
    if after_inline_code and cleaned and cleaned[0] in (" ", "\t"):
        cleaned = _POST_CODE_SPACE_RE.sub(" ", cleaned)
    return cleaned, count


def _clean_prose_chunk(chunk: str) -> tuple[str, int]:
    """Strip display JSX outside inline code spans."""
    parts: list[str] = []
    stripped_count, pos, after_code = 0, 0, False
    for start, end in _iter_inline_code_spans(chunk):
        cleaned, count = _clean_plain_segment(chunk[pos:start], after_code)
        stripped_count += count
        parts.extend((cleaned, chunk[start:end]))
        pos, after_code = end, True

    cleaned, count = _clean_plain_segment(chunk[pos:], after_code)
    stripped_count += count
    parts.append(cleaned)
    return _BLANK_WS_LINE_RE.sub("", "".join(parts)), stripped_count


def strip_display_jsx_tags(text: str) -> tuple[str, int]:
    """Strip leaked display JSX tags while preserving fenced/inline code."""
    if not text:
        return "", 0
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    stripped_count = 0
    rebuilt: list[str] = []
    for is_code, chunk in _split_fenced_blocks(normalized):
        if is_code:
            rebuilt.append(chunk)
        else:
            cleaned, count = _clean_prose_chunk(chunk)
            stripped_count += count
            rebuilt.append(cleaned)
    return _MULTI_BLANK_RE.sub("\n\n", "\n".join(rebuilt)).strip(), stripped_count


def is_truncated_regression(candidate: str, previous_full: str | None) -> bool:
    """Detect prefix, suffix, or whole-line-subset truncation regressions."""
    if not previous_full:
        return False
    norm_prev = _normalize_for_compare(previous_full)
    norm_cand = _normalize_for_compare(candidate)
    if not norm_cand or not norm_prev or len(norm_cand) >= len(norm_prev):
        return False

    cand_len = len(norm_cand)
    if cand_len < 40 and not (cand_len >= 24 and cand_len * 4 >= len(norm_prev)):
        return False
    if norm_prev.startswith(norm_cand) or norm_prev.endswith(norm_cand):
        return True
    return f"\n{norm_cand}\n" in f"\n{norm_prev}\n"


is_truncated_tail_regression = is_truncated_regression


class HarvestSanitizer:
    """Produces dual-view replies (raw provenance + cleaned display view)."""

    @staticmethod
    def _reject(
        raw_text: str, raw_sha256: str, previous_reply: str | None,
        warning_code: str, stripped_jsx_tags: int = 0,
    ) -> SanitizeDecision:
        return SanitizeDecision(
            False, raw_text, raw_sha256, previous_reply, warning_code, stripped_jsx_tags
        )

    def sanitize_assistant_reply(
        self, candidate_raw: str, previous_latest_reply: str | None = None
    ) -> SanitizeDecision:
        """Preserve raw_text/raw_sha256 verbatim while sanitizing display_text."""
        try:
            raw_sha256 = compute_reply_sha256(candidate_raw)
        except ValueError:
            return self._reject(candidate_raw, "", previous_latest_reply, "INVALID_UTF8_SURROGATE")

        if is_raw_tool_json_payload(candidate_raw):
            return self._reject(candidate_raw, raw_sha256, previous_latest_reply, "RAW_TOOL_JSON_REJECTED")

        cleaned, stripped_count = strip_display_jsx_tags(candidate_raw)
        if not cleaned:
            return self._reject(candidate_raw, raw_sha256, previous_latest_reply, "EMPTY_AFTER_SANITIZE", stripped_count)
        if is_raw_tool_json_payload(cleaned):
            return self._reject(candidate_raw, raw_sha256, previous_latest_reply, "RAW_TOOL_JSON_REJECTED", stripped_count)
        if is_truncated_regression(cleaned, previous_latest_reply):
            return self._reject(candidate_raw, raw_sha256, previous_latest_reply, "TRUNCATED_OVERWRITE_REJECTED", stripped_count)
        return SanitizeDecision(True, candidate_raw, raw_sha256, cleaned, None, stripped_count)

    def filter_harvested_messages(
        self, messages: Sequence[Mapping[str, str]]
    ) -> list[dict[str, str]]:
        """Filter raw tool JSON and return dual-view dicts for assistant turns."""
        filtered: list[dict[str, str]] = []
        for msg in messages:
            role = (msg.get("role") or "").strip().lower()
            content = msg.get("content") or ""
            if role != "assistant":
                filtered.append({"role": role, "content": content})
                continue
            decision = self.sanitize_assistant_reply(content)
            if not decision.accepted or decision.display_text is None:
                continue
            filtered.append({
                "role": "assistant",
                "raw_text": decision.raw_text,
                "raw_sha256": decision.raw_sha256,
                "display_text": decision.display_text,
            })
        return filtered
