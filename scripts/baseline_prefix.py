#!/usr/bin/env python3
"""Stateless, fail-open Turn-1 two-layer baseline prompt prefix helper."""
from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile
import time
import unicodedata
from typing import Callable, Iterator, Optional, Tuple

DIGEST_MARKER = "<!-- AIMBA_BASELINE_DIGEST:"
GLOBAL_MARKER = "<!-- SO_MCP_GLOBAL_BASELINE:"
REPO_MARKER = "<!-- SO_MCP_REPO_BASELINE:"

_ANCHORED_PREFIX_RE = re.compile(r"\A<!-- AIMBA_BASELINE_DIGEST: [^\r\n>]+ -->\r?\n")
_ANCHORED_GLOBAL_RE = re.compile(r"\A<!-- SO_MCP_GLOBAL_BASELINE: [^\r\n>]+ -->\r?\n")
_ANCHORED_REPO_RE = re.compile(r"\A<!-- SO_MCP_REPO_BASELINE: [^\r\n>]+ -->\r?\n")
_ANY_ANCHORED_PREFIX_RE = re.compile(
    r"\A<!-- (?:AIMBA_BASELINE_DIGEST|SO_MCP_GLOBAL_BASELINE|SO_MCP_REPO_BASELINE): [^\r\n>]+ -->\r?\n"
)

ENV_DIGEST_PATH = "AIMBA_BASELINE_DIGEST_PATH"
ENV_GLOBAL_PROMPT_PATH = "SO_MCP_GLOBAL_PROMPT_PATH"
ENV_REPO_BASELINES_DIR = "SO_MCP_REPO_BASELINES_DIR"

REPO_BASELINE_FILENAME = "BASELINE_PROMPT.md"
REPOSITORY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9][A-Za-z0-9.-]*$")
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


def validate_repository_name(repository: Optional[str]) -> Optional[Tuple[str, str]]:
    """Strictly validate owner/repo name; reject traversal, absolute paths, and backslashes."""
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


def resolve_repo_baseline_path(baselines_dir: str, repository: str) -> Optional[str]:
    """Resolve <DIR>/<owner>/<repo>/BASELINE_PROMPT.md constrained strictly within realpath(DIR)."""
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
    expected = os.path.join(base_real, owner, repo, REPO_BASELINE_FILENAME)
    # Reject symlinks along any component beneath base_real and verify realpath containment.
    cur = base_real
    for segment in (owner, repo, REPO_BASELINE_FILENAME):
        cur = os.path.join(cur, segment)
        if os.path.islink(cur):
            _warn(f"symlink rejected in repo baseline path for {owner}/{repo}")
            return None
    cand_real = os.path.realpath(expected)
    try:
        common = os.path.commonpath([base_real, cand_real])
    except ValueError:
        _warn(f"repo baseline path escapes root for {owner}/{repo}")
        return None
    if common != base_real or cand_real != expected:
        _warn(f"repo baseline realpath mismatch for {owner}/{repo}")
        return None
    return cand_real


def _load_valid_prompt_file(
    path: str,
    *,
    marker_prefix: str,
    anchored_re: re.Pattern[str],
    marker_attrs: str = "",
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    ttl_seconds: Optional[int] = DEFAULT_TTL_SECONDS,
    check_future_skew: bool = True,
    label: str = "digest",
) -> Optional[str]:
    try:
        st = os.stat(path)
    except OSError as exc:
        _warn(f"{label} unreadable ({path}): {exc}")
        return None
    if st.st_size <= 0 or st.st_size > max_bytes:
        _warn(f"{label} size out of bounds ({st.st_size} bytes > {max_bytes})")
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
    try:
        with open(path, "rb") as f:
            raw = f.read(max_bytes + 1)
        if len(raw) > max_bytes:
            _warn(f"{label} read size exceeds {max_bytes} bytes")
            return None
        content = raw.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        _warn(f"{label} decode/read error: {exc}")
        return None
    if not _is_safe_text(content):
        _warn(f"{label} contains unsafe control/bidi/NUL characters; fail-open")
        return None
    if not anchored_re.match(content + "\n"):
        attrs = f"{marker_attrs} " if marker_attrs else ""
        content = f"{marker_prefix} {attrs}mtime={int(st.st_mtime)} -->\n{content}"
    return content


def _load_valid_digest(
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> Optional[str]:
    return _load_valid_prompt_file(
        path,
        marker_prefix=DIGEST_MARKER,
        anchored_re=_ANCHORED_PREFIX_RE,
        max_bytes=max_bytes,
        ttl_seconds=ttl_seconds,
        check_future_skew=True,
        label="digest",
    )


def _combine_if_within_limits(prefix: str, text: str, *, max_total_chars: int) -> str:
    combined = f"{prefix}\n\n---\n\n{text}"
    combined_bytes = len(combined.encode("utf-8"))
    if len(combined) > max_total_chars or combined_bytes > DEFAULT_MAX_TOTAL_UTF8_BYTES:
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
    digest_path: Optional[str] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    repository: Optional[str] = None,
    global_prompt_path: Optional[str] = None,
    repo_baselines_dir: Optional[str] = None,
) -> str:
    """Prepend Turn-1 baseline prompt(s) strictly fail-open.

    Routing order:
    1. Explicit legacy `digest_path` argument -> legacy single-file AIMBA digest mode.
    2. Multi-repo mode when `SO_MCP_GLOBAL_PROMPT_PATH` or `SO_MCP_REPO_BASELINES_DIR`
       (or their explicit kwargs) is configured:
       - Layer 1: static global prompt (no 6h TTL expiry).
       - Layer 2: per-repository cached prompt at <DIR>/<owner>/<repo>/BASELINE_PROMPT.md
         (6h TTL + 300s future skew guard).
       Never falls back to `AIMBA_BASELINE_DIGEST_PATH` in multi-repo mode.
    3. Legacy fallback when multi-repo settings are absent and `AIMBA_BASELINE_DIGEST_PATH` is set.
    """
    if not isinstance(text, str) or not text:
        return text
    if _ANY_ANCHORED_PREFIX_RE.match(text):
        return text

    # Explicit legacy argument always preserves 100% legacy behavior.
    if digest_path is not None:
        path = str(digest_path).strip()
        if not path:
            return text
        digest = _load_valid_digest(path, ttl_seconds=ttl_seconds)
        if not digest:
            return text
        return _combine_if_within_limits(digest, text, max_total_chars=max_total_chars)

    eff_global = (
        str(global_prompt_path).strip()
        if global_prompt_path is not None
        else os.environ.get(ENV_GLOBAL_PROMPT_PATH, "").strip()
    )
    eff_repo_dir = (
        str(repo_baselines_dir).strip()
        if repo_baselines_dir is not None
        else os.environ.get(ENV_REPO_BASELINES_DIR, "").strip()
    )

    if eff_global or eff_repo_dir:
        layers: list[str] = []
        if eff_global:
            # Layer 1 is a static file shipped with code; do not expire it on 6h mtime TTL.
            layer1 = _load_valid_prompt_file(
                eff_global,
                marker_prefix=GLOBAL_MARKER,
                anchored_re=_ANCHORED_GLOBAL_RE,
                max_bytes=DEFAULT_MAX_DIGEST_BYTES,
                ttl_seconds=None,
                check_future_skew=False,
                label="global prompt",
            )
            if layer1:
                layers.append(layer1)

        if eff_repo_dir and repository is not None:
            repo_path = resolve_repo_baseline_path(eff_repo_dir, repository)
            if repo_path:
                parsed = validate_repository_name(repository)
                repo_attr = f"repo={parsed[0]}/{parsed[1]}" if parsed else ""
                layer2 = _load_valid_prompt_file(
                    repo_path,
                    marker_prefix=REPO_MARKER,
                    anchored_re=_ANCHORED_REPO_RE,
                    marker_attrs=repo_attr,
                    max_bytes=DEFAULT_MAX_DIGEST_BYTES,
                    ttl_seconds=ttl_seconds,
                    check_future_skew=True,
                    label=f"repo baseline ({repository})",
                )
                if layer2:
                    layers.append(layer2)

        if not layers:
            return text
        prefix = "\n\n---\n\n".join(layers)
        return _combine_if_within_limits(prefix, text, max_total_chars=max_total_chars)

    # Legacy single-repo compatibility when multi-repo env vars are not configured.
    legacy_path = os.environ.get(ENV_DIGEST_PATH, "").strip()
    if not legacy_path:
        return text
    digest = _load_valid_digest(legacy_path, ttl_seconds=ttl_seconds)
    if not digest:
        return text
    return _combine_if_within_limits(digest, text, max_total_chars=max_total_chars)


@contextlib.contextmanager
def maybe_prefixed_prompt_file(
    prompt_file: str,
    *,
    validator: Optional[Callable[[str, str], None]] = None,
    max_total_chars: int = 32768,
    repository: Optional[str] = None,
) -> Iterator[str]:
    """Yield a 0o600 temp file with baseline prefix prepended when enabled, else original path."""
    enabled = bool(
        os.environ.get(ENV_GLOBAL_PROMPT_PATH, "").strip()
        or os.environ.get(ENV_REPO_BASELINES_DIR, "").strip()
        or os.environ.get(ENV_DIGEST_PATH, "").strip()
    )
    if not enabled:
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
    prefixed = prepend_baseline_digest(
        raw_text,
        max_total_chars=max_total_chars,
        repository=repository,
    )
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
