#!/usr/bin/env python3
"""Stateless, fail-open Turn-1 baseline digest prefix helper for AIMBA sessions."""
from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile
import time
import unicodedata
from typing import Callable, Iterator, Optional

DIGEST_MARKER = "<!-- AIMBA_BASELINE_DIGEST:"
_ANCHORED_PREFIX_RE = re.compile(r"\A<!-- AIMBA_BASELINE_DIGEST: [^\r\n>]+ -->\r?\n")
ENV_DIGEST_PATH = "AIMBA_BASELINE_DIGEST_PATH"
DEFAULT_MAX_DIGEST_BYTES = 4096
DEFAULT_MAX_TOTAL_UTF8_BYTES = 131072
DEFAULT_TTL_SECONDS = 6 * 3600
MAX_FUTURE_SKEW_SECONDS = 300

_BIDI_CODEPOINTS = frozenset({
    0x061C, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
    0x2066, 0x2067, 0x2068, 0x2069,
})


def _warn(msg: str) -> None:
    print(f"WARN [baseline_prefix]: {msg}", file=sys.stderr)


def _is_safe_text(text: str) -> bool:
    if not text or "\x00" in text:
        return False
    for ch in text:
        if unicodedata.category(ch) == "Cc" and ch not in "\r\n\t":
            return False
        if ord(ch) in _BIDI_CODEPOINTS:
            return False
    return any(ch.isprintable() and not ch.isspace() for ch in text)


def _load_valid_digest(
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> Optional[str]:
    try:
        st = os.stat(path)
    except OSError as exc:
        _warn(f"digest unreadable ({path}): {exc}")
        return None
    if st.st_size <= 0 or st.st_size > max_bytes:
        _warn(f"digest size out of bounds ({st.st_size} bytes > {max_bytes})")
        return None
    age = time.time() - st.st_mtime
    if age < -MAX_FUTURE_SKEW_SECONDS:
        _warn(f"digest mtime is in the future ({int(-age)}s ahead > {MAX_FUTURE_SKEW_SECONDS}s skew); fail-open")
        return None
    if age > ttl_seconds:
        _warn(f"digest stale ({int(age)}s > {ttl_seconds}s TTL); fail-open")
        return None
    try:
        raw = open(path, "rb").read()
        if len(raw) > max_bytes:
            _warn(f"digest read size exceeds {max_bytes} bytes")
            return None
        digest = raw.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        _warn(f"digest decode/read error: {exc}")
        return None
    if not _is_safe_text(digest):
        _warn("digest contains unsafe control/bidi/NUL characters; fail-open")
        return None
    if not _ANCHORED_PREFIX_RE.match(digest + "\n"):
        digest = f"{DIGEST_MARKER} mtime={int(st.st_mtime)} -->\n{digest}"
    return digest


def prepend_baseline_digest(
    text: str,
    *,
    max_total_chars: int = 32768,
    digest_path: Optional[str] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> str:
    """Prepend cached AIMBA baseline digest to a Turn-1 prompt (strictly fail-open)."""
    if not isinstance(text, str) or not text:
        return text
    if _ANCHORED_PREFIX_RE.match(text):
        return text
    path = digest_path if digest_path is not None else os.environ.get(ENV_DIGEST_PATH, "").strip()
    if not path:
        return text
    digest = _load_valid_digest(path, ttl_seconds=ttl_seconds)
    if not digest:
        return text
    combined = f"{digest}\n\n---\n\n{text}"
    if len(combined) > max_total_chars or len(combined.encode("utf-8")) > DEFAULT_MAX_TOTAL_UTF8_BYTES:
        _warn(
            f"prefixed prompt exceeds limits (chars={len(combined)}/{max_total_chars}, "
            f"bytes={len(combined.encode('utf-8'))}/{DEFAULT_MAX_TOTAL_UTF8_BYTES}); fail-open"
        )
        return text
    return combined


@contextlib.contextmanager
def maybe_prefixed_prompt_file(
    prompt_file: str,
    *,
    validator: Optional[Callable[[str, str], None]] = None,
    max_total_chars: int = 32768,
) -> Iterator[str]:
    """Yield a 0o600 temp file with baseline digest prepended when enabled, else original path."""
    path = os.environ.get(ENV_DIGEST_PATH, "").strip()
    if not path:
        yield prompt_file
        return
    try:
        with open(prompt_file, encoding="utf-8") as f:
            raw_text = f.read()
    except OSError:
        yield prompt_file
        return
    if validator is not None:
        validator(raw_text, prompt_file)
    stripped = raw_text.strip()
    if not any(not line.strip().startswith("#") for line in stripped.splitlines()):
        yield prompt_file
        return
    prefixed = prepend_baseline_digest(raw_text, max_total_chars=max_total_chars)
    if prefixed == raw_text:
        yield prompt_file
        return
    base = os.path.basename(prompt_file).replace(os.sep, "_")[:48]
    fd, tmp_path = tempfile.mkstemp(prefix=f"aimba_{base}_", suffix=".tmp")
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as tf:
            tf.write(prefixed)
        yield tmp_path
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
