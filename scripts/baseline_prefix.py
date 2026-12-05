#!/usr/bin/env python3
"""Stateless, fail-open Turn-1 baseline digest prefix helper for AIMBA sessions."""
from __future__ import annotations

import contextlib
import errno
import os
import re
try:
    import pwd
except ImportError:
    pwd = None

import stat
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterator, Optional, Sequence

DIGEST_MARKER = "<!-- AIMBA_BASELINE_DIGEST:"
_ANCHORED_PREFIX_RE = re.compile(r"\A<!-- AIMBA_BASELINE_DIGEST: [^\r\n>]+ -->\r?\n")
ENV_DIGEST_PATH = "AIMBA_BASELINE_DIGEST_PATH"
ENV_ALLOWED_UIDS = "AIMBA_BASELINE_ALLOWED_UIDS"
DEFAULT_MAX_DIGEST_BYTES = 4096
DEFAULT_MAX_TOTAL_UTF8_BYTES = 131072
DEFAULT_TTL_SECONDS = 6 * 3600
MAX_FUTURE_SKEW_SECONDS = 300


class InjectionStatus(str, Enum):
    INJECTED = "INJECTED"
    DISABLED = "DISABLED"
    STALE = "STALE"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"
    SECURITY_REJECTED = "SECURITY_REJECTED"


@dataclass(frozen=True)
class PrefixResult:
    text: str
    status: InjectionStatus
    reason: str = ""


def _resolve_permitted_uids(
    allowed_uids: Optional[Sequence[int]],
) -> tuple[Optional[set[int]], Optional[str]]:
    """Resolve trusted digest owners using explicit, environment, then defaults."""
    if allowed_uids is not None:
        try:
            permitted_uids: set[int] = set()
            for uid in allowed_uids:
                if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
                    return None, "allowed_uids contains an invalid UID"
                permitted_uids.add(uid)
            return permitted_uids, None
        except (TypeError, ValueError):
            return None, "allowed_uids contains an invalid UID"

    configured_uids = os.environ.get(ENV_ALLOWED_UIDS)
    if configured_uids:
        permitted_uids: set[int] = set()
        for token in configured_uids.split(","):
            token = token.strip()
            if not token or re.fullmatch(r"[0-9]+", token) is None:
                return None, (
                    f"{ENV_ALLOWED_UIDS} contains an invalid UID list"
                )
            try:
                permitted_uids.add(int(token, 10))
            except ValueError:
                return None, (
                    f"{ENV_ALLOWED_UIDS} contains an invalid UID list"
                )
        return permitted_uids, None

    permitted_uids = {os.geteuid(), 0}
    if pwd is not None:
        try:
            permitted_uids.add(pwd.getpwnam("so-mcp").pw_uid)
        except KeyError:
            pass
    return permitted_uids, None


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


def _failure(
    text: str,
    status: InjectionStatus,
    reason: str,
) -> PrefixResult:
    if status not in (InjectionStatus.INJECTED, InjectionStatus.DISABLED):
        _warn(f"{status.value}: {reason}")
    return PrefixResult(text=text, status=status, reason=reason)


def _read_digest_result(
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    allowed_uids: Optional[Sequence[int]] = None,
) -> tuple[Optional[str], InjectionStatus, str, Optional[int]]:
    """Open once, validate the descriptor, and read only from that descriptor.

    O_NONBLOCK is important here: without it, opening a FIFO read-only can
    block indefinitely before fstat has a chance to reject the non-regular
    file. It has no effect on ordinary regular-file reads.
    """
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return (
            None,
            InjectionStatus.SECURITY_REJECTED,
            "O_NOFOLLOW is unavailable; refusing an unprotected open",
            None,
        )
    flags |= nofollow

    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return (
                None,
                InjectionStatus.SECURITY_REJECTED,
                f"symlink digest path rejected: {exc}",
                None,
            )
        return (
            None,
            InjectionStatus.VERIFICATION_FAILED,
            f"digest is missing or unreadable: {exc}",
            None,
        )

    try:
        try:
            st = os.fstat(fd)
        except OSError as exc:
            return (
                None,
                InjectionStatus.VERIFICATION_FAILED,
                f"digest descriptor stat failed: {exc}",
                None,
            )

        if not stat.S_ISREG(st.st_mode):
            return (
                None,
                InjectionStatus.SECURITY_REJECTED,
                "digest is not a regular file",
                None,
            )

        permitted_uids, uid_error = _resolve_permitted_uids(allowed_uids)
        if permitted_uids is None:
            return (
                None,
                InjectionStatus.SECURITY_REJECTED,
                uid_error or "trusted UID configuration is invalid",
                None,
            )

        if st.st_uid not in permitted_uids:
            return (
                None,
                InjectionStatus.SECURITY_REJECTED,
                f"digest owner UID {st.st_uid} is not trusted",
                None,
            )

        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return (
                None,
                InjectionStatus.SECURITY_REJECTED,
                "digest has group-writable or world-writable permissions",
                None,
            )

        if st.st_size <= 0 or st.st_size > max_bytes:
            return (
                None,
                InjectionStatus.VERIFICATION_FAILED,
                f"digest size out of bounds ({st.st_size} bytes; maximum {max_bytes})",
                None,
            )

        age = time.time() - st.st_mtime
        if age < -MAX_FUTURE_SKEW_SECONDS:
            return (
                None,
                InjectionStatus.STALE,
                f"digest mtime is {int(-age)}s in the future",
                None,
            )
        if age > ttl_seconds:
            return (
                None,
                InjectionStatus.STALE,
                f"digest age {int(age)}s exceeds TTL {ttl_seconds}s",
                None,
            )

        try:
            chunks = bytearray()
            while len(chunks) <= max_bytes:
                remaining = max_bytes + 1 - len(chunks)
                if remaining <= 0:
                    break
                block = os.read(fd, remaining)
                if not block:
                    break
                chunks.extend(block)
        except OSError as exc:
            return (
                None,
                InjectionStatus.VERIFICATION_FAILED,
                f"digest read failed: {exc}",
                None,
            )

        raw = bytes(chunks)
        if len(raw) == 0 or len(raw) > max_bytes:
            return (
                None,
                InjectionStatus.VERIFICATION_FAILED,
                f"digest read size out of bounds ({len(raw)} bytes)",
                None,
            )

        try:
            digest = raw.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            return (
                None,
                InjectionStatus.VERIFICATION_FAILED,
                f"digest is not valid UTF-8: {exc}",
                None,
            )

        if not _is_safe_text(digest):
            return (
                None,
                InjectionStatus.VERIFICATION_FAILED,
                "digest contains unsafe control, bidi, or NUL characters",
                None,
            )

        return digest, InjectionStatus.INJECTED, "", int(st.st_mtime)
    finally:
        os.close(fd)


def _load_valid_digest(
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    allowed_uids: Optional[Sequence[int]] = None,
) -> Optional[str]:
    """Backward-compatible string-returning digest loader."""
    digest, status, reason, mtime = _read_digest_result(
        path,
        max_bytes=max_bytes,
        ttl_seconds=ttl_seconds,
        allowed_uids=allowed_uids,
    )
    if digest is None:
        if status not in (InjectionStatus.INJECTED, InjectionStatus.DISABLED):
            _warn(f"{status.value}: {reason}")
        return None

    if not _ANCHORED_PREFIX_RE.match(digest + "\n"):
        digest = f"{DIGEST_MARKER} mtime={mtime} -->\n{digest}"
    return digest


def _prefix_text_result(
    text: str,
    *,
    max_total_chars: int,
    digest_path: Optional[str],
    ttl_seconds: int,
    allowed_uids: Optional[Sequence[int]],
) -> PrefixResult:
    if not isinstance(text, str) or not text:
        return PrefixResult(text=text, status=InjectionStatus.DISABLED)

    if _ANCHORED_PREFIX_RE.match(text):
        return PrefixResult(
            text=text,
            status=InjectionStatus.DISABLED,
            reason="prompt already contains an anchored baseline prefix",
        )

    path = (
        digest_path
        if digest_path is not None
        else os.environ.get(ENV_DIGEST_PATH, "").strip()
    )
    if not path:
        return PrefixResult(
            text=text,
            status=InjectionStatus.DISABLED,
            reason="baseline digest path is not configured",
        )

    digest, status, reason, mtime = _read_digest_result(
        path,
        max_bytes=DEFAULT_MAX_DIGEST_BYTES,
        ttl_seconds=ttl_seconds,
        allowed_uids=allowed_uids,
    )
    if digest is None:
        return _failure(text, status, reason)

    if not _ANCHORED_PREFIX_RE.match(digest + "\n"):
        digest = f"{DIGEST_MARKER} mtime={mtime} -->\n{digest}"

    combined = f"{digest}\n\n---\n\n{text}"
    combined_bytes = len(combined.encode("utf-8"))
    if (
        len(combined) > max_total_chars
        or combined_bytes > DEFAULT_MAX_TOTAL_UTF8_BYTES
    ):
        return _failure(
            text,
            InjectionStatus.VERIFICATION_FAILED,
            "prefixed prompt exceeds limits "
            f"(chars={len(combined)}/{max_total_chars}, "
            f"bytes={combined_bytes}/{DEFAULT_MAX_TOTAL_UTF8_BYTES})",
        )

    return PrefixResult(
        text=combined,
        status=InjectionStatus.INJECTED,
    )


def prepend_baseline_digest_result(
    text: str,
    *,
    max_total_chars: int = 32768,
    digest_path: Optional[str] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    allowed_uids: Optional[Sequence[int]] = None,
) -> PrefixResult:
    """Return prefixed text and a structured reason for every outcome."""
    return _prefix_text_result(
        text,
        max_total_chars=max_total_chars,
        digest_path=digest_path,
        ttl_seconds=ttl_seconds,
        allowed_uids=allowed_uids,
    )


def prepend_baseline_digest(
    text: str,
    *,
    max_total_chars: int = 32768,
    digest_path: Optional[str] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> str:
    """Prepend cached AIMBA baseline digest to a Turn-1 prompt (strictly fail-open)."""
    return prepend_baseline_digest_result(
        text,
        max_total_chars=max_total_chars,
        digest_path=digest_path,
        ttl_seconds=ttl_seconds,
    ).text


def _publish_status(
    result: PrefixResult,
    *,
    status_out: Optional[list[InjectionStatus]],
    on_status: Optional[Callable[[InjectionStatus, str], None]],
) -> None:
    if status_out is not None:
        status_out.append(result.status)
    if on_status is not None:
        on_status(result.status, result.reason)


@contextlib.contextmanager
def maybe_prefixed_prompt_file(
    prompt_file: str,
    *,
    validator: Optional[Callable[[str, str], None]] = None,
    max_total_chars: int = 32768,
    status_out: Optional[list[InjectionStatus]] = None,
    on_status: Optional[Callable[[InjectionStatus, str], None]] = None,
) -> Iterator[str]:
    """Yield a private temporary prompt file when a valid baseline is available.

    The original public call signature remains compatible. Optional status
    reporting lets callers observe fail-open outcomes without changing the
    yielded-path contract.
    """
    path = os.environ.get(ENV_DIGEST_PATH, "").strip()
    if not path:
        result = PrefixResult(
            text="",
            status=InjectionStatus.DISABLED,
            reason="baseline digest path is not configured",
        )
        _publish_status(result, status_out=status_out, on_status=on_status)
        yield prompt_file
        return

    try:
        with open(prompt_file, encoding="utf-8") as prompt:
            raw_text = prompt.read()
    except (OSError, UnicodeDecodeError) as exc:
        result = _failure(
            "",
            InjectionStatus.VERIFICATION_FAILED,
            f"prompt file is unreadable: {exc}",
        )
        _publish_status(result, status_out=status_out, on_status=on_status)
        yield prompt_file
        return

    if validator is not None:
        validator(raw_text, prompt_file)

    stripped = raw_text.strip()
    if not any(
        not line.strip().startswith("#")
        for line in stripped.splitlines()
    ):
        result = PrefixResult(
            text=raw_text,
            status=InjectionStatus.DISABLED,
            reason="prompt is empty or contains only comments",
        )
        _publish_status(result, status_out=status_out, on_status=on_status)
        yield prompt_file
        return

    result = prepend_baseline_digest_result(
        raw_text,
        max_total_chars=max_total_chars,
    )
    _publish_status(result, status_out=status_out, on_status=on_status)

    if result.status is not InjectionStatus.INJECTED:
        yield prompt_file
        return

    base = os.path.basename(prompt_file).replace(os.sep, "_")[:48]
    fd, tmp_path = tempfile.mkstemp(prefix=f"aimba_{base}_", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        temporary = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with temporary:
            temporary.write(result.text)
            temporary.flush()
            os.fsync(temporary.fileno())
        yield tmp_path
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
