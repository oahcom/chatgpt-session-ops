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

try:
    import pwd
except ImportError:
    pwd = None

from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterator, Optional, Sequence, Tuple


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


def _read_digest_result(
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    ttl_seconds: Optional[int] = DEFAULT_TTL_SECONDS,
    check_future_skew: bool = True,
    allowed_uids: Optional[Sequence[int]] = None,
) -> tuple[Optional[str], InjectionStatus, str, Optional[int]]:
    """Open once, validate the descriptor, and read only from that descriptor.

    O_NONBLOCK prevents opening a FIFO read-only from blocking indefinitely
    before fstat can reject the non-regular file.
    """
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return (
            None,
            InjectionStatus.SECURITY_REJECTED,
            "O_NOFOLLOW is unavailable; refusing an unprotected open",
            None,
        )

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
                (
                    f"digest size out of bounds "
                    f"({st.st_size} bytes; maximum {max_bytes})"
                ),
                None,
            )

        age = time.time() - st.st_mtime

        if check_future_skew and age < -MAX_FUTURE_SKEW_SECONDS:
            return (
                None,
                InjectionStatus.STALE,
                f"digest mtime is {int(-age)}s in the future",
                None,
            )

        if ttl_seconds is not None and age > ttl_seconds:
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



def _resolve_repo_baseline_path_result(
    baselines_dir: str,
    repository: str,
) -> tuple[Optional[str], InjectionStatus, str]:
    """Resolve a repository baseline and preserve its failure status."""
    parsed = validate_repository_name(repository)

    if parsed is None:
        return (
            None,
            InjectionStatus.SECURITY_REJECTED,
            f"invalid repository identifier rejected: {repository!r}",
        )

    owner, repo = parsed

    if not baselines_dir:
        return (
            None,
            InjectionStatus.DISABLED,
            "repository baseline directory is not configured",
        )

    base_real = os.path.realpath(baselines_dir)

    if not os.path.isdir(base_real):
        return (
            None,
            InjectionStatus.VERIFICATION_FAILED,
            f"repository baseline directory is missing or unreadable: {base_real}",
        )

    expected = os.path.join(
        base_real,
        owner,
        repo,
        REPO_BASELINE_FILENAME,
    )

    cur = base_real

    for segment in (owner, repo, REPO_BASELINE_FILENAME):
        cur = os.path.join(cur, segment)

        if os.path.islink(cur):
            return (
                None,
                InjectionStatus.SECURITY_REJECTED,
                f"symlink rejected in repo baseline path for {owner}/{repo}",
            )

    cand_real = os.path.realpath(expected)

    try:
        common = os.path.commonpath([base_real, cand_real])
    except ValueError:
        return (
            None,
            InjectionStatus.SECURITY_REJECTED,
            f"repo baseline path escapes root for {owner}/{repo}",
        )

    if common != base_real or cand_real != expected:
        return (
            None,
            InjectionStatus.SECURITY_REJECTED,
            f"repo baseline realpath mismatch for {owner}/{repo}",
        )

    return cand_real, InjectionStatus.INJECTED, ""

def resolve_repo_baseline_path(
    baselines_dir: str,
    repository: str,
) -> Optional[str]:
    """Backward-compatible path-only repository baseline resolver."""
    path, status, reason = _resolve_repo_baseline_path_result(
        baselines_dir,
        repository,
    )

    if path is None and status not in (
        InjectionStatus.INJECTED,
        InjectionStatus.DISABLED,
    ):
        _warn(f"{status.value}: {reason}")

    return path


def _load_valid_prompt_file_result(
    path: str,
    *,
    marker_prefix: str,
    anchored_re: re.Pattern[str],
    marker_attrs: str = "",
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    ttl_seconds: Optional[int] = DEFAULT_TTL_SECONDS,
    check_future_skew: bool = True,
    allowed_uids: Optional[Sequence[int]] = None,
    label: str = "digest",
) -> tuple[Optional[str], InjectionStatus, str]:
    """Load a hardened prompt file without discarding its failure status."""
    content, status, reason, mtime = _read_digest_result(
        path,
        max_bytes=max_bytes,
        ttl_seconds=ttl_seconds,
        check_future_skew=check_future_skew,
        allowed_uids=allowed_uids,
    )

    if content is None:
        return (
            None,
            status,
            f"{label} rejected ({path}): {reason}",
        )

    if not anchored_re.match(content + "\n"):
        attrs = f"{marker_attrs} " if marker_attrs else ""
        content = (
            f"{marker_prefix} {attrs}mtime={mtime} -->\n"
            f"{content}"
        )

    return content, InjectionStatus.INJECTED, ""

def _load_valid_prompt_file(
    path: str,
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
    """Backward-compatible string-returning prompt-file loader."""
    content, status, reason = _load_valid_prompt_file_result(
        path,
        marker_prefix=marker_prefix,
        anchored_re=anchored_re,
        marker_attrs=marker_attrs,
        max_bytes=max_bytes,
        ttl_seconds=ttl_seconds,
        check_future_skew=check_future_skew,
        allowed_uids=allowed_uids,
        label=label,
    )

    if content is None and status not in (
        InjectionStatus.INJECTED,
        InjectionStatus.DISABLED,
    ):
        _warn(f"{status.value}: {reason}")

    return content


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
        check_future_skew=True,
        allowed_uids=allowed_uids,
    )

    if digest is None:
        if status not in (
            InjectionStatus.INJECTED,
            InjectionStatus.DISABLED,
        ):
            _warn(f"{status.value}: {reason}")
        return None

    if not _ANCHORED_PREFIX_RE.match(digest + "\n"):
        digest = f"{DIGEST_MARKER} mtime={mtime} -->\n{digest}"

    return digest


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
        # The caller owns status selection and emits exactly one warning.
        return text

    return combined


def _prefix_text_result(
    text: str,
    *,
    max_total_chars: int,
    digest_path: Optional[str],
    ttl_seconds: int,
    allowed_uids: Optional[Sequence[int]],
) -> PrefixResult:
    if not isinstance(text, str) or not text:
        return PrefixResult(
            text=text,
            status=InjectionStatus.DISABLED,
        )

    if _ANY_ANCHORED_PREFIX_RE.match(text):
        return PrefixResult(
            text=text,
            status=InjectionStatus.DISABLED,
            reason="prompt already contains an anchored baseline prefix",
        )

    path = (
        os.fspath(digest_path).strip()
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
        check_future_skew=True,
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


def _multi_repo_prefix_result(
    text: str,
    *,
    max_total_chars: int,
    ttl_seconds: int,
    repository: Optional[str],
    global_prompt_path: Optional[str],
    repo_baselines_dir: Optional[str],
    allowed_uids: Optional[Sequence[int]],
) -> PrefixResult:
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

    layers: list[str] = []
    failures: list[tuple[InjectionStatus, str]] = []

    if eff_global:
        layer1, status, reason = _load_valid_prompt_file_result(
            eff_global,
            marker_prefix=GLOBAL_MARKER,
            anchored_re=_ANCHORED_GLOBAL_RE,
            max_bytes=DEFAULT_MAX_DIGEST_BYTES,
            ttl_seconds=None,
            check_future_skew=False,
            allowed_uids=allowed_uids,
            label="global prompt",
        )

        if layer1:
            layers.append(layer1)
        else:
            failures.append((status, reason))

    if eff_repo_dir and repository is not None:
        repo_path, path_status, path_reason = (
            _resolve_repo_baseline_path_result(
                eff_repo_dir,
                repository,
            )
        )

        if repo_path is None:
            if path_status not in (
                InjectionStatus.INJECTED,
                InjectionStatus.DISABLED,
            ):
                failures.append((path_status, path_reason))
        else:
            parsed = validate_repository_name(repository)
            repo_attr = (
                f"repo={parsed[0]}/{parsed[1]}"
                if parsed is not None
                else ""
            )

            layer2, status, reason = _load_valid_prompt_file_result(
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

            if layer2:
                layers.append(layer2)
            else:
                failures.append((status, reason))

    if not layers:
        if not failures:
            return PrefixResult(
                text=text,
                status=InjectionStatus.DISABLED,
                reason=(
                    "no configured baseline layer applies to this prompt"
                ),
            )

        # A security rejection must not be hidden by a less severe
        # verification or freshness failure in another configured layer.
        severity = {
            InjectionStatus.SECURITY_REJECTED: 3,
            InjectionStatus.VERIFICATION_FAILED: 2,
            InjectionStatus.STALE: 1,
        }
        status, reason = max(
            failures,
            key=lambda item: severity.get(item[0], 0),
        )
        return _failure(text, status, reason)

    # A valid layer remains usable when another configured layer fails.
    # Keep the rejected layer observable without downgrading the result.
    for status, reason in failures:
        _warn(f"{status.value}: {reason}")

    prefix = "\n\n---\n\n".join(layers)
    combined = _combine_if_within_limits(
        prefix,
        text,
        max_total_chars=max_total_chars,
    )

    if combined == text:
        combined_candidate = f"{prefix}\n\n---\n\n{text}"
        return _failure(
            text,
            InjectionStatus.VERIFICATION_FAILED,
            "prefixed prompt exceeds limits "
            f"(chars={len(combined_candidate)}/{max_total_chars}, "
            f"bytes={len(combined_candidate.encode('utf-8'))}/"
            f"{DEFAULT_MAX_TOTAL_UTF8_BYTES})",
        )

    return PrefixResult(
        text=combined,
        status=InjectionStatus.INJECTED,
    )


def prepend_baseline_digest_result(
    text: str,
    *,
    max_total_chars: int = 32768,
    digest_path: Optional[os.PathLike[str] | str] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    allowed_uids: Optional[Sequence[int]] = None,
    repository: Optional[str] = None,
    global_prompt_path: Optional[os.PathLike[str] | str] = None,
    repo_baselines_dir: Optional[os.PathLike[str] | str] = None,
) -> PrefixResult:
    """Return prefixed text and a structured reason for every outcome."""
    if not isinstance(text, str) or not text:
        return PrefixResult(
            text=text,
            status=InjectionStatus.DISABLED,
        )

    if _ANY_ANCHORED_PREFIX_RE.match(text):
        return PrefixResult(
            text=text,
            status=InjectionStatus.DISABLED,
            reason="prompt already contains an anchored baseline prefix",
        )

    # Explicit digest_path always selects legacy single-file mode.
    if digest_path is not None:
        return _prefix_text_result(
            text,
            max_total_chars=max_total_chars,
            digest_path=digest_path,
            ttl_seconds=ttl_seconds,
            allowed_uids=allowed_uids,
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

    # Multi-repository configuration takes precedence over legacy fallback.
    if eff_global or eff_repo_dir:
        return _multi_repo_prefix_result(
            text,
            max_total_chars=max_total_chars,
            ttl_seconds=ttl_seconds,
            repository=repository,
            global_prompt_path=global_prompt_path,
            repo_baselines_dir=repo_baselines_dir,
            allowed_uids=allowed_uids,
        )

    # Legacy environment fallback is available only without multi-repo settings.
    legacy_path = os.environ.get(ENV_DIGEST_PATH, "").strip()

    if not legacy_path:
        return PrefixResult(
            text=text,
            status=InjectionStatus.DISABLED,
            reason="baseline digest path is not configured",
        )

    return _prefix_text_result(
        text,
        max_total_chars=max_total_chars,
        digest_path=legacy_path,
        ttl_seconds=ttl_seconds,
        allowed_uids=allowed_uids,
    )


def prepend_baseline_digest(
    text: str,
    *,
    max_total_chars: int = 32768,
    digest_path: Optional[os.PathLike[str] | str] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    repository: Optional[str] = None,
    global_prompt_path: Optional[os.PathLike[str] | str] = None,
    repo_baselines_dir: Optional[os.PathLike[str] | str] = None,
) -> str:
    """Prepend Turn-1 baseline prompt(s) strictly fail-open."""
    return prepend_baseline_digest_result(
        text,
        max_total_chars=max_total_chars,
        digest_path=digest_path,
        ttl_seconds=ttl_seconds,
        repository=repository,
        global_prompt_path=global_prompt_path,
        repo_baselines_dir=repo_baselines_dir,
    ).text


@contextlib.contextmanager
def maybe_prefixed_prompt_file(
    prompt_file: str,
    *,
    validator: Optional[Callable[[str, str], None]] = None,
    max_total_chars: int = 32768,
    status_out: Optional[list[InjectionStatus]] = None,
    on_status: Optional[Callable[[InjectionStatus, str], None]] = None,
    repository: Optional[str] = None,
) -> Iterator[str]:
    """Yield a securely written temporary prompt when baseline prefixing applies."""
    enabled = bool(
        os.environ.get(ENV_GLOBAL_PROMPT_PATH, "").strip()
        or os.environ.get(ENV_REPO_BASELINES_DIR, "").strip()
        or os.environ.get(ENV_DIGEST_PATH, "").strip()
    )

    if not enabled:
        result = PrefixResult(
            text="",
            status=InjectionStatus.DISABLED,
            reason="baseline prompt paths are not configured",
        )
        _publish_status(
            result,
            status_out=status_out,
            on_status=on_status,
        )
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
        _publish_status(
            result,
            status_out=status_out,
            on_status=on_status,
        )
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
        _publish_status(
            result,
            status_out=status_out,
            on_status=on_status,
        )
        yield prompt_file
        return

    result = prepend_baseline_digest_result(
        raw_text,
        max_total_chars=max_total_chars,
        repository=repository,
    )

    _publish_status(
        result,
        status_out=status_out,
        on_status=on_status,
    )

    if result.status is not InjectionStatus.INJECTED:
        yield prompt_file
        return

    base = os.path.basename(prompt_file).replace(os.sep, "_")[:48]
    fd, tmp_path = tempfile.mkstemp(
        prefix=f"aimba_{base}_",
        suffix=".tmp",
    )

    try:
        os.fchmod(fd, 0o600)

        temporary = os.fdopen(
            fd,
            "w",
            encoding="utf-8",
        )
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
