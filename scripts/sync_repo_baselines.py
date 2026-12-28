#!/usr/bin/env python3
"""Read-only multi-repository baseline prompt synchronizer with per-repo fault isolation."""
from __future__ import annotations

import argparse
import errno
import hashlib
import hmac
import http.client
import json
import os
import re
import sys
import secrets
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

try:
    from scripts.baseline_prefix import (
        DEFAULT_MAX_DIGEST_BYTES,
        ENV_REPO_BASELINES_DIR,
        REPO_BASELINE_FILENAME,
        _is_safe_text,
        validate_repository_name,
    )
except ImportError:
    from baseline_prefix import (
        DEFAULT_MAX_DIGEST_BYTES,
        ENV_REPO_BASELINES_DIR,
        REPO_BASELINE_FILENAME,
        _is_safe_text,
        validate_repository_name,
    )

ENV_CONFIG_PATH = "SO_MCP_REPO_BASELINES_CONFIG"
ENV_GITHUB_TOKEN = "SO_MCP_GITHUB_READ_TOKEN"

DEFAULT_CONFIG_PATH = "/etc/so-mcp/repo-baselines.json"
DEFAULT_OUTPUT_DIR = "/var/lib/so-mcp/repo-baselines"
DEFAULT_BRANCH = "main"
DEFAULT_REPO_PATH = ".ai/BASELINE_PROMPT.md"
DEFAULT_TIMEOUT_SECONDS = 15
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BACKOFF_SECONDS = 1.0
RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
SYNC_STATUS_FILENAME = ".sync-status.json"
MAX_SYNC_STATUS_BYTES = 65536
RAW_GITHUB_HOST = "raw.githubusercontent.com"
RAW_GITHUB_BASE = f"https://{RAW_GITHUB_HOST}"
API_GITHUB_HOST = "api.github.com"
API_GITHUB_BASE = f"https://{API_GITHUB_HOST}"
BASELINE_DIGEST_JSON_FILENAME = "baseline_digest.json"
DEFAULT_DIGEST_BRANCH = "baseline-digest"
DEFAULT_DIGEST_PATH = "baseline-digest.json"
DEFAULT_DIGEST_SHA256_PATH = "baseline-digest.sha256"
MAX_GITHUB_API_BYTES = 65536
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_API_BRANCH_PATH_RE = re.compile(r"^/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/branches/[^\s\x00-\x1f?#]+$")


def _redact_token(msg: str, token: Optional[str]) -> str:
    if token:
        return msg.replace(token, "[REDACTED]")
    return msg


def _warn(msg: str, *, token: Optional[str] = None) -> None:
    print(f"WARN [sync_repo_baselines]: {_redact_token(msg, token)}", file=sys.stderr)


def _info(msg: str, *, token: Optional[str] = None) -> None:
    print(f"INFO [sync_repo_baselines]: {_redact_token(msg, token)}", file=sys.stderr)


def _validate_ref_or_path(value: Any, *, allow_slash: bool = True) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned != value:
        return None
    if cleaned.startswith("/") or cleaned.endswith("/") or "\\" in cleaned or ".." in cleaned:
        return None
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        return None
    parts = cleaned.split("/")
    if not allow_slash and len(parts) != 1:
        return None
    if any(not p or p in (".", "..") for p in parts):
        return None
    return cleaned


def _build_raw_url(owner: str, repo: str, branch: str, repo_path: str) -> str:
    quoted_branch = "/".join(urllib.parse.quote(seg, safe="") for seg in branch.split("/"))
    quoted_path = "/".join(urllib.parse.quote(seg, safe="") for seg in repo_path.split("/"))
    return f"{RAW_GITHUB_BASE}/{owner}/{repo}/{quoted_branch}/{quoted_path}"


def _encode_bounded_payload(text: str, *, max_bytes: int = DEFAULT_MAX_DIGEST_BYTES) -> bytes:
    """Encode validated text while guaranteeing on-disk bytes stay strictly <= max_bytes."""
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"baseline size invalid ({len(raw_bytes)} bytes, max {max_bytes})")
    with_newline = raw_bytes + b"\n"
    if len(with_newline) <= max_bytes:
        return with_newline
    # Exact max_bytes without trailing newline: omit extra '\n' to avoid 4097-byte overflow.
    return raw_bytes


def _validate_raw_url(url: str) -> str:
    """Enforce strictly https://raw.githubusercontent.com/<path> with no userinfo or custom port."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    cleaned = url.strip()
    if not cleaned or cleaned != url or any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise ValueError("URL contains invalid whitespace or control characters")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme != "https":
        raise ValueError(f"URL scheme must be https (got {parsed.scheme!r})")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain userinfo credentials")
    if (parsed.hostname or "").lower() != RAW_GITHUB_HOST:
        raise ValueError(f"URL host not allowed (got {parsed.hostname!r})")
    if parsed.port is not None:
        raise ValueError(f"URL custom port not allowed (got {parsed.port!r})")
    if not parsed.path.startswith("/") or len(parsed.path) <= 1:
        raise ValueError("URL path must be non-empty")
    return cleaned


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all HTTP 3xx redirects to prevent cross-origin credential leaks and SSRF."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError(f"HTTP redirect rejected (status {code})")

    def http_error_302(self, req, fp, code, msg, headers):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise ValueError(f"HTTP redirect rejected (status {code})")

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler())


def _is_retryable_fetch_error(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRYABLE_HTTP_STATUSES
    return isinstance(exc, (urllib.error.URLError, TimeoutError, http.client.IncompleteRead, ConnectionResetError))


def _build_api_branch_url(owner: str, repo: str, branch: str) -> str:
    quoted_branch = "/".join(urllib.parse.quote(seg, safe="") for seg in branch.split("/"))
    return f"{API_GITHUB_BASE}/repos/{owner}/{repo}/branches/{quoted_branch}"


def _validate_github_api_branch_url(url: str) -> str:
    """Enforce strictly https://api.github.com/repos/<owner>/<repo>/branches/<branch> with no redirects."""
    if not isinstance(url, str):
        raise ValueError("API URL must be a string")
    cleaned = url.strip()
    if not cleaned or cleaned != url or any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise ValueError("API URL contains invalid whitespace or control characters")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme != "https":
        raise ValueError(f"API URL scheme must be https (got {parsed.scheme!r})")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("API URL must not contain userinfo credentials")
    if (parsed.hostname or "").lower() != API_GITHUB_HOST:
        raise ValueError(f"API URL host not allowed (got {parsed.hostname!r})")
    if parsed.port is not None:
        raise ValueError(f"API URL custom port not allowed (got {parsed.port!r})")
    if (
        parsed.query
        or parsed.fragment
        or ".." in parsed.path
        or ".." in urllib.parse.unquote(parsed.path)
        or not _API_BRANCH_PATH_RE.fullmatch(parsed.path)
    ):
        raise ValueError(f"API URL path not allowed (got {parsed.path!r})")
    return cleaned


def _fetch_bytes_with_validator(
    url: str,
    *,
    validator: Callable[[str], str],
    extra_headers: Optional[Dict[str, str]] = None,
    token: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    opener: Optional[urllib.request.OpenerDirector] = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bytes:
    validator(url)
    headers = {"User-Agent": "so-mcp-repo-baselines-sync/1.0"}
    if extra_headers:
        headers.update(extra_headers)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    active_opener = opener if opener is not None else _build_opener()
    attempts = max(0, int(max_retries)) + 1
    raw = b""
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers=headers)
        try:
            with active_opener.open(req, timeout=timeout) as resp:
                geturl = getattr(resp, "geturl", None)
                final_url = geturl() if callable(geturl) else None
                if not isinstance(final_url, str):
                    raise ValueError("response missing final URL")
                validator(final_url)
                raw = resp.read(max_bytes + 1)
            break
        except Exception as exc:
            if attempt + 1 >= attempts or not _is_retryable_fetch_error(exc):
                raise
            if isinstance(exc, urllib.error.HTTPError):
                try:
                    exc.close()
                except Exception:
                    pass
            delay = max(0.0, float(retry_backoff_seconds)) * (attempt + 1)
            if delay > 0:
                sleep_fn(delay)
    if not raw or len(raw) > max_bytes:
        raise ValueError(f"payload size invalid ({len(raw)} bytes, max {max_bytes})")
    return raw


def _fetch_github_branch_head_sha(
    owner: str,
    repo: str,
    branch: str,
    *,
    token: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> str:
    url = _build_api_branch_url(owner, repo, branch)
    raw = _fetch_bytes_with_validator(
        url,
        validator=_validate_github_api_branch_url,
        extra_headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        token=token,
        timeout=timeout,
        max_bytes=MAX_GITHUB_API_BYTES,
        opener=opener,
    )
    data = json.loads(raw.decode("utf-8"))
    commit = data.get("commit") if isinstance(data, dict) else None
    sha = commit.get("sha") if isinstance(commit, dict) else None
    norm_sha = str(sha or "").strip().lower()
    if not _HEX40_RE.fullmatch(norm_sha):
        raise ValueError(f"invalid branch head_sha from api.github.com: {sha!r}")
    return norm_sha


def _validate_nonempty_str_list(raw: Any, field: str) -> None:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"baseline_digest.json {field} must be a non-empty list of strings")
    if any(not isinstance(item, str) or not item.strip() for item in raw):
        raise ValueError(f"baseline_digest.json {field} entries must be non-empty strings")


def _validate_baseline_digest_json(
    raw_bytes: bytes,
    *,
    expected_repo: str,
    expected_head_sha: Optional[str] = None,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
) -> bytes:
    if not raw_bytes or len(raw_bytes) > max_bytes:
        raise ValueError(f"baseline_digest.json size invalid ({len(raw_bytes)} bytes, max {max_bytes})")
    if b"\x00" in raw_bytes or b"\r" in raw_bytes:
        raise ValueError("baseline_digest.json must be LF-only UTF-8 without NUL")
    doc = json.loads(raw_bytes.decode("utf-8", errors="strict"))
    if not isinstance(doc, dict):
        raise ValueError("baseline_digest.json must be a JSON object")
    fmt_ver = doc.get("format_version")
    if isinstance(fmt_ver, bool) or fmt_ver != 2:
        raise ValueError(f"baseline_digest.json unsupported format_version: {fmt_ver!r} (expected 2)")
    digest_repo = str(doc.get("repo") or "").strip().lower()
    if digest_repo != expected_repo.strip().lower():
        raise ValueError(f"baseline_digest.json repo mismatch ({digest_repo!r} != {expected_repo!r})")
    digest_sha = str(doc.get("head_sha") or "").strip().lower()
    if not _HEX40_RE.fullmatch(digest_sha):
        raise ValueError(f"baseline_digest.json invalid head_sha: {doc.get('head_sha')!r}")
    if expected_head_sha is not None and not hmac.compare_digest(digest_sha, expected_head_sha.strip().lower()):
        raise ValueError(f"baseline_digest.json head_sha mismatch ({digest_sha} != {expected_head_sha})")
    _validate_nonempty_str_list(doc.get("required_contexts"), "required_contexts")
    _validate_nonempty_str_list(doc.get("architecture_red_lines"), "architecture_red_lines")
    return raw_bytes


def _sync_repo_baseline_digest(
    entry: Dict[str, Any],
    *,
    owner: str,
    repo: str,
    branch: str,
    eff_output_dir: str,
    eff_token: Optional[str],
    timeout: int,
    succeeded: List[str],
    failed: List[str],
    repo_statuses: Dict[str, Dict[str, Any]],
) -> None:
    """Sync multi-repo format_version=2 baseline_digest.json with optional SHA-256 sidecar.

    Trust boundary: verifying baseline-digest.sha256 prevents CDN skew and JSON/sidecar
    mismatch only; it does NOT protect against tampering by a principal with push access
    to the baseline-digest branch (that requires consumer-side attestation verification).
    """
    repo_full = f"{owner}/{repo}"
    flag = entry.get("sync_baseline_digest", False)
    if flag is False:
        return
    status_key = f"{repo_full}:{BASELINE_DIGEST_JSON_FILENAME}"
    if not isinstance(flag, bool):
        _warn(f"invalid sync_baseline_digest flag for {repo_full}: expected boolean", token=eff_token)
        failed.append(status_key)
        repo_statuses[status_key] = {"status": "failed", "http_status": None, "bytes": 0}
        return
    verify_sha = entry.get("verify_head_sha", True)
    verify_sidecar = entry.get("verify_sha256_sidecar", True)
    digest_branch = _validate_ref_or_path(entry.get("digest_branch", DEFAULT_DIGEST_BRANCH))
    digest_path = _validate_ref_or_path(entry.get("digest_path", DEFAULT_DIGEST_PATH))
    sidecar_path = _validate_ref_or_path(entry.get("digest_sha256_path", DEFAULT_DIGEST_SHA256_PATH))
    if (
        not isinstance(verify_sha, bool)
        or not isinstance(verify_sidecar, bool)
        or digest_branch is None
        or digest_path is None
        or (verify_sidecar and sidecar_path is None)
    ):
        _warn(f"invalid baseline_digest config for {repo_full}", token=eff_token)
        failed.append(status_key)
        repo_statuses[status_key] = {"status": "failed", "http_status": None, "bytes": 0}
        return
    try:
        expected_sha = (
            _fetch_github_branch_head_sha(owner, repo, branch, token=eff_token, timeout=timeout)
            if verify_sha else None
        )
        raw_digest = _fetch_bytes_with_validator(
            _build_raw_url(owner, repo, digest_branch, digest_path),
            validator=_validate_raw_url,
            token=eff_token,
            timeout=timeout,
            max_bytes=DEFAULT_MAX_DIGEST_BYTES,
        )
        validated = _validate_baseline_digest_json(
            raw_digest, expected_repo=repo_full, expected_head_sha=expected_sha,
        )
        actual_sha256 = hashlib.sha256(validated).hexdigest()
        if verify_sidecar:
            assert sidecar_path is not None
            raw_sidecar = _fetch_bytes_with_validator(
                _build_raw_url(owner, repo, digest_branch, sidecar_path),
                validator=_validate_raw_url,
                token=eff_token,
                timeout=timeout,
                max_bytes=128,
            )
            sidecar_text = raw_sidecar.decode("ascii")
            if "\r" in sidecar_text or not re.fullmatch(r"[0-9a-f]{64}\n?", sidecar_text):
                raise ValueError("baseline_digest.sha256 sidecar format invalid")
            recorded_sha256 = sidecar_text.rstrip("\n")
            if not hmac.compare_digest(recorded_sha256, actual_sha256):
                raise ValueError("baseline_digest.sha256 sidecar mismatch")
        dest = _safe_repo_dest(eff_output_dir, owner, repo, BASELINE_DIGEST_JSON_FILENAME)
        dest_abs = os.path.abspath(dest)
        _atomic_write_bytes_in_dir(
            os.path.dirname(dest_abs), os.path.basename(dest_abs), validated, prefix=".baseline-digest.",
        )
        succeeded.append(status_key)
        repo_statuses[status_key] = {
            "status": "synced",
            "http_status": 200,
            "bytes": len(validated),
            "sha256": actual_sha256,
        }
    except Exception as exc:
        http_status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
        _warn(f"failed to sync baseline_digest.json for {repo_full}: {exc}", token=eff_token)
        failed.append(status_key)
        repo_statuses[status_key] = {"status": "failed", "http_status": http_status, "bytes": 0}


def _fetch_validated_text(
    url: str,
    *,
    token: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    opener: Optional[urllib.request.OpenerDirector] = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    _validate_raw_url(url)
    headers = {"User-Agent": "so-mcp-repo-baselines-sync/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    active_opener = opener if opener is not None else _build_opener()
    attempts = max(0, int(max_retries)) + 1
    raw = b""
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers=headers)
        try:
            with active_opener.open(req, timeout=timeout) as resp:
                geturl = getattr(resp, "geturl", None)
                final_url = geturl() if callable(geturl) else None
                if not isinstance(final_url, str):
                    raise ValueError("response missing final URL")
                _validate_raw_url(final_url)
                raw = resp.read(max_bytes + 1)
            break
        except Exception as exc:
            if attempt + 1 >= attempts or not _is_retryable_fetch_error(exc):
                raise
            if isinstance(exc, urllib.error.HTTPError):
                try:
                    exc.close()
                except Exception:
                    pass
            delay = max(0.0, float(retry_backoff_seconds)) * (attempt + 1)
            if delay > 0:
                sleep_fn(delay)
    if not raw or len(raw) > max_bytes:
        raise ValueError(f"baseline size invalid ({len(raw)} bytes, max {max_bytes})")
    text = raw.decode("utf-8").strip()
    if not _is_safe_text(text):
        raise ValueError("baseline failed safety validation (control/bidi/NUL or empty)")
    # Validate final encoded size upfront so _atomic_write_text never exceeds max_bytes.
    _encode_bounded_payload(text, max_bytes=max_bytes)
    return text


def _normalize_dir_path(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise ValueError("directory path must be a non-empty string")
    stripped = path.rstrip("/")
    return stripped if stripped else "/"


def _open_pinned_dir_fd(dir_path: str, *, create: bool = True) -> int:
    """Traverse from '/' with open-first per-component O_DIRECTORY|O_NOFOLLOW (safe under ProtectSystem=strict)."""
    norm_dir = os.path.abspath(_normalize_dir_path(dir_path))
    parts = [seg for seg in norm_dir.split("/") if seg]
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    cur_fd = os.open("/", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        for seg in parts:
            try:
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(seg, 0o750, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                try:
                    next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise ValueError(f"symlink or non-directory rejected in path: {dir_path}") from exc
                    raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory rejected in path: {dir_path}") from exc
                raise
            old_fd = cur_fd
            cur_fd = next_fd
            os.close(old_fd)
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _atomic_write_bytes_in_dir(dir_path: str, dest_name: str, payload: bytes, *, prefix: str) -> None:
    """Atomically write bytes strictly relative to a pinned O_DIRECTORY|O_NOFOLLOW dir_fd."""
    if not dest_name or dest_name in (".", "..") or "/" in dest_name or "/" in prefix or chr(92) in dest_name or chr(92) in prefix:
        raise ValueError("dest_name and prefix must be plain filenames within dir_path")
    norm_dir = _normalize_dir_path(dir_path)
    if os.path.islink(norm_dir):
        raise ValueError(f"symlink rejected at directory: {dir_path}")
    dir_fd = _open_pinned_dir_fd(norm_dir, create=True)
    tmp_name = None
    open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = None
        for _ in range(16):
            cand = f"{prefix}{secrets.token_hex(8)}"
            try:
                fd = os.open(cand, open_flags, 0o600, dir_fd=dir_fd)
                tmp_name = cand
                break
            except FileExistsError:
                continue
        if tmp_name is None or fd is None:
            raise OSError("failed to allocate unique temp file in pinned directory")
        try:
            f = os.fdopen(fd, "wb")
            fd = None
        finally:
            if fd is not None:
                os.close(fd)
        with f:
            f.write(payload)
            f.flush()
            os.fchmod(f.fileno(), 0o640)
            os.fsync(f.fileno())
        os.replace(tmp_name, dest_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_name = None
        os.fsync(dir_fd)
    except BaseException:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        raise
    finally:
        os.close(dir_fd)


def _atomic_write_text(
    dest: str,
    text: str,
    *,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
) -> None:
    payload = _encode_bounded_payload(text, max_bytes=max_bytes)
    dest_abs = os.path.abspath(dest)
    _atomic_write_bytes_in_dir(os.path.dirname(dest_abs), os.path.basename(dest_abs), payload, prefix=".baseline.")


def _write_sync_status(output_dir: str, repo_statuses: Dict[str, Dict[str, Any]]) -> None:
    """Atomically write machine-readable sync metadata (never includes tokens or prompt bodies)."""
    if not repo_statuses:
        raise ValueError("sync status requires at least one repository entry")
    norm_dir = _normalize_dir_path(output_dir)
    if os.path.islink(norm_dir):
        raise ValueError(f"symlink rejected at output_dir: {output_dir}")
    check_fd = _open_pinned_dir_fd(norm_dir, create=True)
    try:
        try:
            st = os.lstat(SYNC_STATUS_FILENAME, dir_fd=check_fd)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"symlink rejected at sync status path: {os.path.join(norm_dir, SYNC_STATUS_FILENAME)}")
        except FileNotFoundError:
            pass
    finally:
        os.close(check_fd)
    now = time.time()
    counts = {"synced": 0, "optional_404": 0, "disabled": 0, "failed": 0}
    for info in repo_statuses.values():
        st = info.get("status", "failed")
        if st in counts:
            counts[st] += 1
    payload_obj = {
        "schema_version": 1,
        "updated_at": datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated_epoch": int(now),
        "counts": counts,
        "repositories": repo_statuses,
    }
    payload = (json.dumps(payload_obj, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(payload) > MAX_SYNC_STATUS_BYTES:
        raise ValueError(f"sync status exceeds max size ({len(payload)} > {MAX_SYNC_STATUS_BYTES} bytes)")
    _atomic_write_bytes_in_dir(norm_dir, SYNC_STATUS_FILENAME, payload, prefix=".sync-status.")


def _validate_explicit_dest(explicit_dest: Any) -> str:
    """Validate explicit extra_file dest: reject '..' traversal and any symlink along parent chain."""
    if not isinstance(explicit_dest, str):
        raise ValueError("extra_file dest must be a non-empty string path")
    cleaned = explicit_dest.strip()
    if not cleaned or cleaned != explicit_dest:
        raise ValueError("extra_file dest must not be empty or have surrounding whitespace")
    if "\x00" in cleaned or "\\" in cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("extra_file dest contains invalid characters")
    if not os.path.isabs(cleaned):
        raise ValueError("extra_file dest must be an absolute path")
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError("extra_file dest must not contain '.' or '..' path segments")

    cur = "/"
    for seg in parts:
        cur = os.path.join(cur, seg)
        if os.path.islink(cur):
            raise ValueError(f"symlink rejected in extra_file dest path: {cur}")
    return cleaned


def _safe_repo_dest(output_dir: str, owner: str, repo: str, filename: str) -> str:
    norm_out = os.path.abspath(_normalize_dir_path(output_dir))
    repo_dir = os.path.join(norm_out, owner, repo)
    dir_fd = _open_pinned_dir_fd(repo_dir, create=True)
    try:
        try:
            st = os.lstat(filename, dir_fd=dir_fd)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"symlink rejected at destination file for {owner}/{repo}/{filename}")
        except FileNotFoundError:
            pass
    finally:
        os.close(dir_fd)
    dest = os.path.join(repo_dir, filename)
    if os.path.commonpath([norm_out, dest]) != norm_out:
        raise ValueError(f"destination path escapes output root for {owner}/{repo}/{filename}")
    return dest


def _load_config(config_path: str) -> Dict[str, Any]:
    with open(config_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        return {"repositories": data}
    if isinstance(data, dict):
        if "repositories" in data and isinstance(data["repositories"], list):
            return data
        if "repos" in data and isinstance(data["repos"], list):
            return {"output_dir": data.get("output_dir"), "repositories": data["repos"]}
    raise ValueError("config must be a JSON list or object containing 'repositories' (or 'repos') list")


def sync_all(
    *,
    config_path: Optional[str] = None,
    output_dir: Optional[str] = None,
    token: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, List[str]]:
    """Sync all whitelisted repositories with strict per-repo fault isolation."""
    eff_config_path = (
        config_path
        if config_path is not None
        else os.environ.get(ENV_CONFIG_PATH, DEFAULT_CONFIG_PATH).strip() or DEFAULT_CONFIG_PATH
    )
    eff_token = (
        token
        if token is not None
        else os.environ.get(ENV_GITHUB_TOKEN, "").strip() or None
    )

    cfg = _load_config(eff_config_path)
    eff_output_dir = (
        output_dir
        or os.environ.get(ENV_REPO_BASELINES_DIR, "").strip()
        or cfg.get("output_dir")
        or DEFAULT_OUTPUT_DIR
    )

    succeeded: List[str] = []
    failed: List[str] = []
    skipped: List[str] = []
    repo_statuses: Dict[str, Dict[str, Any]] = {}

    for idx, entry in enumerate(cfg["repositories"]):
        if not isinstance(entry, dict):
            label = f"entry[{idx}]"
            _warn(f"skipping non-object config entry {label}", token=eff_token)
            failed.append(label)
            repo_statuses[label] = {"status": "failed", "http_status": None, "bytes": 0}
            continue

        raw_repo = (
            entry.get("repository")
            if entry.get("repository") is not None
            else entry.get("repo")
        )
        enabled = entry.get("enabled", True)
        if enabled is False:
            label = str(raw_repo) if raw_repo is not None else f"entry[{idx}]"
            if label in repo_statuses:
                _warn(f"duplicate repository entry in config (disabled): {label}", token=eff_token)
                failed.append(f"{label}:duplicate[{idx}]")
                repo_statuses[f"{label}:duplicate[{idx}]"] = {"status": "failed", "http_status": None, "bytes": 0}
                continue
            _info(f"skipping disabled repository {label}", token=eff_token)
            skipped.append(label)
            repo_statuses[label] = {"status": "disabled", "http_status": None, "bytes": 0}
            continue
        if not isinstance(enabled, bool):
            label = str(raw_repo) if raw_repo is not None else f"entry[{idx}]"
            _warn(f"invalid enabled flag for {label}: expected boolean", token=eff_token)
            status_key = f"{label}:duplicate[{idx}]" if label in repo_statuses else label
            failed.append(status_key)
            repo_statuses[status_key] = {"status": "failed", "http_status": None, "bytes": 0}
            continue

        optional = entry.get("optional", False)
        if not isinstance(optional, bool):
            label = str(raw_repo) if raw_repo is not None else f"entry[{idx}]"
            _warn(f"invalid optional flag for {label}: expected boolean", token=eff_token)
            status_key = f"{label}:duplicate[{idx}]" if label in repo_statuses else label
            failed.append(status_key)
            repo_statuses[status_key] = {"status": "failed", "http_status": None, "bytes": 0}
            continue

        parsed = validate_repository_name(raw_repo)
        if parsed is None:
            label = str(raw_repo) if raw_repo is not None else f"entry[{idx}]"
            _warn(f"invalid repository name in config: {label!r}", token=eff_token)
            status_key = f"{label}:duplicate[{idx}]" if label in repo_statuses else label
            failed.append(status_key)
            repo_statuses[status_key] = {"status": "failed", "http_status": None, "bytes": 0}
            continue
        owner, repo = parsed
        repo_full = f"{owner}/{repo}"
        if repo_full in repo_statuses:
            _warn(f"duplicate repository entry in config: {repo_full}", token=eff_token)
            failed.append(f"{repo_full}:duplicate[{idx}]")
            repo_statuses[f"{repo_full}:duplicate[{idx}]"] = {"status": "failed", "http_status": None, "bytes": 0}
            continue

        branch = _validate_ref_or_path(entry.get("branch", DEFAULT_BRANCH))
        repo_path = _validate_ref_or_path(entry.get("path", DEFAULT_REPO_PATH))
        if branch is None or repo_path is None:
            _warn(f"invalid branch or path for {repo_full}", token=eff_token)
            failed.append(repo_full)
            repo_statuses[repo_full] = {"status": "failed", "http_status": None, "bytes": 0}
            continue

        try:
            url = _build_raw_url(owner, repo, branch, repo_path)
            text = _fetch_validated_text(url, token=eff_token, timeout=timeout)
            dest = _safe_repo_dest(eff_output_dir, owner, repo, REPO_BASELINE_FILENAME)
            _atomic_write_text(dest, text)
            succeeded.append(repo_full)
            repo_statuses[repo_full] = {
                "status": "synced",
                "http_status": 200,
                "bytes": len(_encode_bounded_payload(text)),
            }
        except Exception as exc:
            http_status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
            if optional and http_status == 404:
                _info(f"optional repository unavailable (404), skipping {repo_full}", token=eff_token)
                skipped.append(repo_full)
                repo_statuses[repo_full] = {"status": "optional_404", "http_status": 404, "bytes": 0}
                continue
            else:
                _warn(f"failed to sync {repo_full} ({branch}:{repo_path}): {exc}", token=eff_token)
                failed.append(repo_full)
                repo_statuses[repo_full] = {"status": "failed", "http_status": http_status, "bytes": 0}

        _sync_repo_baseline_digest(
            entry,
            owner=owner,
            repo=repo,
            branch=branch,
            eff_output_dir=eff_output_dir,
            eff_token=eff_token,
            timeout=timeout,
            succeeded=succeeded,
            failed=failed,
            repo_statuses=repo_statuses,
        )

        extra_files = entry.get("extra_files")
        if extra_files is None:
            continue
        if not isinstance(extra_files, list):
            _warn(f"invalid extra_files (expected list) for {repo_full}", token=eff_token)
            failed.append(f"{repo_full}:extra_files")
            repo_statuses[f"{repo_full}:extra_files"] = {"status": "failed", "http_status": None, "bytes": 0}
            continue

        for eidx, extra in enumerate(extra_files):
            extra_label = f"{repo_full}:extra[{eidx}]"
            if not isinstance(extra, dict):
                _warn(f"skipping non-object extra_file {extra_label}", token=eff_token)
                failed.append(extra_label)
                repo_statuses[extra_label] = {"status": "failed", "http_status": None, "bytes": 0}
                continue
            extra_branch = _validate_ref_or_path(extra.get("branch", branch))
            extra_path = _validate_ref_or_path(extra.get("path"))
            if extra_branch is None or extra_path is None:
                _warn(f"invalid extra_file branch/path for {extra_label}", token=eff_token)
                failed.append(extra_label)
                repo_statuses[extra_label] = {"status": "failed", "http_status": None, "bytes": 0}
                continue
            extra_key = f"{repo_full}:{extra_path}"
            try:
                extra_url = _build_raw_url(owner, repo, extra_branch, extra_path)
                extra_text = _fetch_validated_text(extra_url, token=eff_token, timeout=timeout)
                explicit_dest = extra.get("dest")
                if explicit_dest is not None:
                    extra_dest = _validate_explicit_dest(explicit_dest)
                else:
                    fname = extra.get("filename") or os.path.basename(extra_path)
                    valid_fname = _validate_ref_or_path(fname, allow_slash=False)
                    if valid_fname is None:
                        raise ValueError(f"invalid extra_file filename: {fname!r}")
                    extra_dest = _safe_repo_dest(eff_output_dir, owner, repo, valid_fname)
                _atomic_write_text(extra_dest, extra_text)
                status_key = f"{repo_full}:extra[{eidx}]:{extra_path}"
                succeeded.append(extra_key)
                repo_statuses[status_key] = {
                    "status": "synced",
                    "http_status": 200,
                    "bytes": len(_encode_bounded_payload(extra_text)),
                }
            except Exception as exc:
                http_status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
                status_key = f"{repo_full}:extra[{eidx}]:{extra_path}"
                _warn(
                    f"failed to sync extra_file {repo_full} ({extra_branch}:{extra_path}): {exc}",
                    token=eff_token,
                )
                failed.append(extra_key)
                repo_statuses[status_key] = {"status": "failed", "http_status": http_status, "bytes": 0}

    try:
        _write_sync_status(eff_output_dir, repo_statuses)
    except Exception as exc:
        _warn(f"failed to write {SYNC_STATUS_FILENAME}: {exc}", token=eff_token)
        failed.append(SYNC_STATUS_FILENAME)
        try:
            clean_dir = _normalize_dir_path(eff_output_dir)
            c_fd = _open_pinned_dir_fd(clean_dir, create=False)
        except (OSError, ValueError):
            c_fd = -1
        if c_fd >= 0:
            try:
                st = os.lstat(SYNC_STATUS_FILENAME, dir_fd=c_fd)
                if stat.S_ISREG(st.st_mode):
                    os.unlink(SYNC_STATUS_FILENAME, dir_fd=c_fd)
                    os.fsync(c_fd)
            except OSError:
                pass
            finally:
                os.close(c_fd)

    return {"succeeded": succeeded, "failed": failed, "skipped": skipped}


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Synchronize multi-repository baseline prompts atomically."
    )
    parser.add_argument(
        "--config",
        dest="config_path",
        default=None,
        help=f"Path to JSON whitelist config (default: ${ENV_CONFIG_PATH} or {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--output-dir",
        dest="output_dir",
        default=None,
        help=f"Directory to store synced repo baselines (default: ${ENV_REPO_BASELINES_DIR} or {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        default=False,
        help="Exit 0 even if some repositories fail to sync (config errors still exit 2).",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    token = os.environ.get(ENV_GITHUB_TOKEN, "").strip() or None
    try:
        result = sync_all(
            config_path=args.config_path,
            output_dir=args.output_dir,
            token=token,
        )
    except Exception as exc:
        _warn(f"configuration error: {exc}", token=token)
        return 2
    if result["failed"] and not args.allow_partial:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
