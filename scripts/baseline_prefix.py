#!/usr/bin/env python3
"""Stateless, fail-open Turn-1 two-layer baseline prompt prefix helper."""
from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
import sys
import tempfile
import time
import unicodedata
from typing import Callable, Iterator, Optional, Sequence, Tuple

try:
    import pwd
except ImportError:
    pwd = None


DIGEST_MARKER = "<!-- AIMBA_BASELINE_DIGEST:"
GLOBAL_MARKER = "<!-- SO_MCP_GLOBAL_BASELINE:"
REPO_MARKER = "<!-- SO_MCP_REPO_BASELINE:"

_ANCHORED_PREFIX_RE = re.compile(
    r"\A<!-- AIMBA_BASELINE_DIGEST: [^\r\n>]+ -->\r?\n"
)
_ANCHORED_GLOBAL_RE = re.compile(
    r"\A<!-- SO_MCP_GLOBAL_BASELINE: [^\r\n>]+ -->\r?\n"
)
_ANCHORED_REPO_RE = re.compile(
    r"\A<!-- SO_MCP_REPO_BASELINE: [^\r\n>]+ -->\r?\n"
)
_ANY_ANCHORED_PREFIX_RE = re.compile(
    r"\A<!-- (?:AIMBA_BASELINE_DIGEST|SO_MCP_GLOBAL_BASELINE|SO_MCP_REPO_BASELINE): [^\r\n>]+ -->\r?\n"
)

ENV_DIGEST_PATH = "AIMBA_BASELINE_DIGEST_PATH"
ENV_ALLOWED_UIDS = "AIMBA_BASELINE_ALLOWED_UIDS"
ENV_GLOBAL_PROMPT_PATH = "SO_MCP_GLOBAL_PROMPT_PATH"
ENV_REPO_BASELINES_DIR = "SO_MCP_REPO_BASELINES_DIR"

REPO_BASELINE_FILENAME = "BASELINE_PROMPT.md"
REPOSITORY_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9.-]*$"
)
MAX_REPOSITORY_LENGTH = 201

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


def _resolve_permitted_uids(
    allowed_uids: Optional[Sequence[int]] = None,
) -> Optional[set[int]]:
    """Resolve trusted owners; invalid explicit or environmental input fails closed."""
    if allowed_uids is not None:
        try:
            permitted: set[int] = set()
            for uid in allowed_uids:
                if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
                    _warn("allowed_uids contains an invalid UID; refusing baseline")
                    return None
                permitted.add(uid)
            return permitted
        except (TypeError, ValueError):
            _warn("allowed_uids is not a valid UID collection; refusing baseline")
            return None

    configured = os.environ.get(ENV_ALLOWED_UIDS, "")
    if configured:
        permitted = set()
        for token in configured.split(","):
            token = token.strip()
            if not token or re.fullmatch(r"[0-9]+", token) is None:
                _warn(f"{ENV_ALLOWED_UIDS} contains an invalid UID; refusing baseline")
                return None
            try:
                permitted.add(int(token, 10))
            except ValueError:
                _warn(f"{ENV_ALLOWED_UIDS} contains an invalid UID; refusing baseline")
                return None
        return permitted

    permitted = {os.geteuid(), 0}
    if pwd is not None:
        try:
            permitted.add(pwd.getpwnam("so-mcp").pw_uid)
        except KeyError:
            pass
    return permitted


def validate_repository_name(
    repository: Optional[str],
) -> Optional[Tuple[str, str]]:
    """Strictly validate owner/repo; reject traversal and absolute paths."""
    if not isinstance(repository, str):
        return None
    if not repository or len(repository) > MAX_REPOSITORY_LENGTH:
        return None
    if repository.startswith("/") or "\\" in repository or ".." in repository:
        return None
    if not REPOSITORY_RE.fullmatch(repository):
        return None
    owner, repo = repository.split("/", 1)
    if owner in (".", "..") or repo in (".", ".."):
        return None
    return owner, repo


def resolve_repo_baseline_path(
    baselines_dir: str,
    repository: str,
) -> Optional[str]:
    """Resolve a repository baseline strictly within realpath(baselines_dir)."""
    parsed = validate_repository_name(repository)
    if parsed is None:
        _warn(f"invalid repository identifier rejected: {repository!r}")
        return None
    owner, repo = parsed
    if not baselines_dir:
        return None

    base_real = os.path.realpath(baselines_dir)
    if not os.path.isdir(base_real):
        return None

    expected = os.path.join(
        base_real, owner, repo, REPO_BASELINE_FILENAME
    )
    current = base_real
    for segment in (owner, repo, REPO_BASELINE_FILENAME):
        current = os.path.join(current, segment)
        if os.path.islink(current):
            _warn(f"symlink rejected in repo baseline path for {owner}/{repo}")
            return None

    candidate = os.path.realpath(expected)
    try:
        common = os.path.commonpath([base_real, candidate])
    except ValueError:
        _warn(f"repo baseline path escapes root for {owner}/{repo}")
        return None
    if common != base_real or candidate != expected:
        _warn(f"repo baseline realpath mismatch for {owner}/{repo}")
        return None
    return candidate


def _read_safe_prompt(
    path: os.PathLike[str] | str,
    *,
    max_bytes: int,
    ttl_seconds: Optional[int],
    check_future_skew: bool,
    allowed_uids: Optional[Sequence[int]],
    label: str,
) -> Optional[tuple[str, int]]:
    """Read and validate one regular file through a single no-follow descriptor."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        _warn(f"{label}: O_NOFOLLOW is unavailable; refusing unprotected open")
        return None

    permitted = _resolve_permitted_uids(allowed_uids)
    if permitted is None:
        return None

    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | nofollow
    )
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            _warn(f"{label} symlink rejected ({path}): {exc}")
        else:
            _warn(f"{label} unreadable ({path}): {exc}")
        return None

    try:
        try:
            st = os.fstat(fd)
        except OSError as exc:
            _warn(f"{label} descriptor stat failed: {exc}")
            return None

        if not stat.S_ISREG(st.st_mode):
            _warn(f"{label} is not a regular file; refusing baseline")
            return None
        if st.st_uid not in permitted:
            _warn(f"{label} owner UID {st.st_uid} is not trusted")
            return None
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            _warn(f"{label} is group-writable or world-writable")
            return None
        if not 0 < st.st_size <= max_bytes:
            _warn(
                f"{label} size out of bounds "
                f"({st.st_size} bytes; permitted 1..{max_bytes})"
            )
            return None

        age = time.time() - st.st_mtime
        if check_future_skew and age < -MAX_FUTURE_SKEW_SECONDS:
            _warn(
                f"{label} mtime is in the future "
                f"({int(-age)}s ahead > {MAX_FUTURE_SKEW_SECONDS}s skew); fail-open"
            )
            return None
        if ttl_seconds is not None and age > ttl_seconds:
            _warn(f"{label} stale ({int(age)}s > {ttl_seconds}s TTL); fail-open")
            return None

        raw = bytearray()
        try:
            while len(raw) < max_bytes + 1:
                block = os.read(fd, max_bytes + 1 - len(raw))
                if not block:
                    break
                raw.extend(block)
        except OSError as exc:
            _warn(f"{label} read failed: {exc}")
            return None

        if not 0 < len(raw) <= max_bytes:
            _warn(f"{label} read size out of bounds ({len(raw)} bytes)")
            return None
        try:
            content = bytes(raw).decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            _warn(f"{label} is not valid UTF-8: {exc}")
            return None
        if not _is_safe_text(content):
            _warn(f"{label} contains unsafe control/bidi/NUL characters; fail-open")
            return None
        return content, int(st.st_mtime)
    finally:
        os.close(fd)


def _load_valid_prompt_file(
    path: os.PathLike[str] | str,
    *,
    marker_prefix: str,
    anchored_re: re.Pattern[str],
    marker_attrs: str = "",
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    ttl_seconds: Optional[int] = DEFAULT_TTL_SECONDS,
    check_future_skew: bool = True,
    allowed_uids: Optional[Sequence[int]] = None,
    label: str = "digest",
) -> Optional[str]:
    loaded = _read_safe_prompt(
        path,
        max_bytes=max_bytes,
        ttl_seconds=ttl_seconds,
        check_future_skew=check_future_skew,
        allowed_uids=allowed_uids,
        label=label,
    )
    if loaded is None:
        return None

    content, mtime = loaded
    if not anchored_re.match(content + "\n"):
        attrs = f"{marker_attrs} " if marker_attrs else ""
        content = f"{marker_prefix} {attrs}mtime={mtime} -->\n{content}"
    return content


def _load_valid_digest(
    path: os.PathLike[str] | str,
    *,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    allowed_uids: Optional[Sequence[int]] = None,
) -> Optional[str]:
    return _load_valid_prompt_file(
        path,
        marker_prefix=DIGEST_MARKER,
        anchored_re=_ANCHORED_PREFIX_RE,
        max_bytes=max_bytes,
        ttl_seconds=ttl_seconds,
        check_future_skew=True,
        allowed_uids=allowed_uids,
        label="digest",
    )


def _combine_if_within_limits(
    prefix: str,
    text: str,
    *,
    max_total_chars: int,
) -> str:
    combined = f"{prefix}\n\n---\n\n{text}"
    combined_bytes = len(combined.encode("utf-8"))
    if (
        len(combined) > max_total_chars
        or combined_bytes > DEFAULT_MAX_TOTAL_UTF8_BYTES
    ):
        _warn(
            f"prefixed prompt exceeds limits (chars={len(combined)}/{max_total_chars}, "
            f"bytes={combined_bytes}/{DEFAULT_MAX_TOTAL_UTF8_BYTES}); fail-open"
        )
        return text
    return combined


def prepend_baseline_digest(
    text: str,
    *,
    max_total_chars: int = 32768,
    digest_path: Optional[os.PathLike[str] | str] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    repository: Optional[str] = None,
    global_prompt_path: Optional[os.PathLike[str] | str] = None,
    repo_baselines_dir: Optional[os.PathLike[str] | str] = None,
    allowed_uids: Optional[Sequence[int]] = None,
) -> str:
    """Prepend configured baseline prompt(s), preserving fail-open behavior.

    Routing order:
    1. Explicit digest_path selects legacy single-file mode.
    2. Configured global/repository paths select two-layer mode without fallback.
    3. Otherwise use the legacy environment digest path when configured.
    """
    if not isinstance(text, str) or not text:
        return text
    if _ANY_ANCHORED_PREFIX_RE.match(text):
        return text

    if digest_path is not None:
        path = os.fspath(digest_path).strip()
        if not path:
            return text
        digest = _load_valid_digest(
            path, ttl_seconds=ttl_seconds, allowed_uids=allowed_uids
        )
        return (
            _combine_if_within_limits(
                digest, text, max_total_chars=max_total_chars
            )
            if digest else text
        )

    eff_global = (
        os.fspath(global_prompt_path).strip()
        if global_prompt_path is not None
        else os.environ.get(ENV_GLOBAL_PROMPT_PATH, "").strip()
    )
    eff_repo_dir = (
        os.fspath(repo_baselines_dir).strip()
        if repo_baselines_dir is not None
        else os.environ.get(ENV_REPO_BASELINES_DIR, "").strip()
    )

    if eff_global or eff_repo_dir:
        layers: list[str] = []
        if eff_global:
            layer = _load_valid_prompt_file(
                eff_global,
                marker_prefix=GLOBAL_MARKER,
                anchored_re=_ANCHORED_GLOBAL_RE,
                max_bytes=DEFAULT_MAX_DIGEST_BYTES,
                ttl_seconds=None,
                check_future_skew=False,
                allowed_uids=allowed_uids,
                label="global prompt",
            )
            if layer:
                layers.append(layer)

        if eff_repo_dir and repository is not None:
            repo_path = resolve_repo_baseline_path(eff_repo_dir, repository)
            if repo_path:
                parsed = validate_repository_name(repository)
                repo_attr = f"repo={parsed[0]}/{parsed[1]}" if parsed else ""
                layer = _load_valid_prompt_file(
                    repo_path,
                    marker_prefix=REPO_MARKER,
                    anchored_re=_ANCHORED_REPO_RE,
                    marker_attrs=repo_attr,
                    max_bytes=DEFAULT_MAX_DIGEST_BYTES,
                    ttl_seconds=ttl_seconds,
                    check_future_skew=True,
                    allowed_uids=allowed_uids,
                    label=f"repo baseline ({repository})",
                )
                if layer:
                    layers.append(layer)

        if not layers:
            return text
        return _combine_if_within_limits(
            "\n\n---\n\n".join(layers),
            text,
            max_total_chars=max_total_chars,
        )

    legacy_path = os.environ.get(ENV_DIGEST_PATH, "").strip()
    if not legacy_path:
        return text
    digest = _load_valid_digest(
        legacy_path, ttl_seconds=ttl_seconds, allowed_uids=allowed_uids
    )
    return (
        _combine_if_within_limits(
            digest, text, max_total_chars=max_total_chars
        )
        if digest else text
    )


@contextlib.contextmanager
def maybe_prefixed_prompt_file(
    prompt_file: os.PathLike[str] | str,
    *,
    validator: Optional[Callable[[str, str], None]] = None,
    max_total_chars: int = 32768,
    repository: Optional[str] = None,
) -> Iterator[str]:
    """Yield a securely written temporary prompt when baseline prefixing applies."""
    enabled = bool(
        os.environ.get(ENV_GLOBAL_PROMPT_PATH, "").strip()
        or os.environ.get(ENV_REPO_BASELINES_DIR, "").strip()
        or os.environ.get(ENV_DIGEST_PATH, "").strip()
    )
    if not enabled:
        yield os.fspath(prompt_file)
        return

    try:
        with open(prompt_file, encoding="utf-8") as source:
            raw_text = source.read()
    except (OSError, UnicodeDecodeError) as exc:
        _warn(f"prompt file is unreadable: {exc}")
        yield os.fspath(prompt_file)
        return

    if validator is not None:
        validator(raw_text, os.fspath(prompt_file))

    stripped = raw_text.strip()
    if not any(not line.strip().startswith("#") for line in stripped.splitlines()):
        yield os.fspath(prompt_file)
        return

    prefixed = prepend_baseline_digest(
        raw_text,
        max_total_chars=max_total_chars,
        repository=repository,
    )
    if prefixed == raw_text:
        yield os.fspath(prompt_file)
        return

    base = os.path.basename(os.fspath(prompt_file)).replace(os.sep, "_")[:48]
    fd, tmp_path = tempfile.mkstemp(prefix=f"aimba_{base}_", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        temporary_fd = fd
        fd = None
        with os.fdopen(temporary_fd, "w", encoding="utf-8") as temporary:
            temporary.write(prefixed)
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
