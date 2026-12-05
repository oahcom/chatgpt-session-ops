#!/usr/bin/env python3
"""Read-only multi-repository baseline prompt synchronizer with per-repo fault isolation."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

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
RAW_GITHUB_HOST = "raw.githubusercontent.com"
RAW_GITHUB_BASE = f"https://{RAW_GITHUB_HOST}"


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


def _fetch_validated_text(
    url: str,
    *,
    token: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> str:
    _validate_raw_url(url)
    headers = {"User-Agent": "so-mcp-repo-baselines-sync/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    active_opener = opener if opener is not None else _build_opener()
    with active_opener.open(req, timeout=timeout) as resp:
        geturl = getattr(resp, "geturl", None)
        final_url = geturl() if callable(geturl) else None
        if not isinstance(final_url, str):
            raise ValueError("response missing final URL")
        _validate_raw_url(final_url)
        raw = resp.read(max_bytes + 1)
    if not raw or len(raw) > max_bytes:
        raise ValueError(f"baseline size invalid ({len(raw)} bytes, max {max_bytes})")
    text = raw.decode("utf-8").strip()
    if not _is_safe_text(text):
        raise ValueError("baseline failed safety validation (control/bidi/NUL or empty)")
    # Validate final encoded size upfront so _atomic_write_text never exceeds max_bytes.
    _encode_bounded_payload(text, max_bytes=max_bytes)
    return text


def _atomic_write_text(
    dest: str,
    text: str,
    *,
    max_bytes: int = DEFAULT_MAX_DIGEST_BYTES,
) -> None:
    payload = _encode_bounded_payload(text, max_bytes=max_bytes)
    dest_dir = os.path.dirname(os.path.abspath(dest))
    os.makedirs(dest_dir, mode=0o750, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".baseline.", dir=dest_dir)
    try:
        os.chmod(tmp_path, 0o640)
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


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
    os.makedirs(output_dir, mode=0o750, exist_ok=True)
    base_real = os.path.realpath(output_dir)
    repo_dir = os.path.join(base_real, owner, repo)
    os.makedirs(repo_dir, mode=0o750, exist_ok=True)
    cur = base_real
    for seg in (owner, repo):
        cur = os.path.join(cur, seg)
        if os.path.islink(cur):
            raise ValueError(f"symlink rejected in destination directory for {owner}/{repo}")
    dest = os.path.join(repo_dir, filename)
    if os.path.islink(dest):
        raise ValueError(f"symlink rejected at destination file for {owner}/{repo}/{filename}")
    dest_real = os.path.realpath(dest)
    if os.path.commonpath([base_real, dest_real]) != base_real or dest_real != dest:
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

    for idx, entry in enumerate(cfg["repositories"]):
        if not isinstance(entry, dict):
            label = f"entry[{idx}]"
            _warn(f"skipping non-object config entry {label}", token=eff_token)
            failed.append(label)
            continue

        raw_repo = (
            entry.get("repository")
            if entry.get("repository") is not None
            else entry.get("repo")
        )
        enabled = entry.get("enabled", True)
        if enabled is False:
            label = str(raw_repo) if raw_repo is not None else f"entry[{idx}]"
            _info(f"skipping disabled repository {label}", token=eff_token)
            skipped.append(label)
            continue
        if not isinstance(enabled, bool):
            label = str(raw_repo) if raw_repo is not None else f"entry[{idx}]"
            _warn(f"invalid enabled flag for {label}: expected boolean", token=eff_token)
            failed.append(label)
            continue

        parsed = validate_repository_name(raw_repo)
        if parsed is None:
            label = str(raw_repo) if raw_repo is not None else f"entry[{idx}]"
            _warn(f"invalid repository name in config: {label!r}", token=eff_token)
            failed.append(label)
            continue
        owner, repo = parsed
        repo_full = f"{owner}/{repo}"

        branch = _validate_ref_or_path(entry.get("branch", DEFAULT_BRANCH))
        repo_path = _validate_ref_or_path(entry.get("path", DEFAULT_REPO_PATH))
        if branch is None or repo_path is None:
            _warn(f"invalid branch or path for {repo_full}", token=eff_token)
            failed.append(repo_full)
            continue

        try:
            url = _build_raw_url(owner, repo, branch, repo_path)
            text = _fetch_validated_text(url, token=eff_token, timeout=timeout)
            dest = _safe_repo_dest(eff_output_dir, owner, repo, REPO_BASELINE_FILENAME)
            _atomic_write_text(dest, text)
            succeeded.append(repo_full)
        except Exception as exc:
            _warn(f"failed to sync {repo_full} ({branch}:{repo_path}): {exc}", token=eff_token)
            failed.append(repo_full)

        extra_files = entry.get("extra_files")
        if extra_files is None:
            continue
        if not isinstance(extra_files, list):
            _warn(f"invalid extra_files (expected list) for {repo_full}", token=eff_token)
            failed.append(f"{repo_full}:extra_files")
            continue

        for eidx, extra in enumerate(extra_files):
            extra_label = f"{repo_full}:extra[{eidx}]"
            if not isinstance(extra, dict):
                _warn(f"skipping non-object extra_file {extra_label}", token=eff_token)
                failed.append(extra_label)
                continue
            extra_branch = _validate_ref_or_path(extra.get("branch", branch))
            extra_path = _validate_ref_or_path(extra.get("path"))
            if extra_branch is None or extra_path is None:
                _warn(f"invalid extra_file branch/path for {extra_label}", token=eff_token)
                failed.append(extra_label)
                continue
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
                succeeded.append(f"{repo_full}:{extra_path}")
            except Exception as exc:
                _warn(
                    f"failed to sync extra_file {repo_full} ({extra_branch}:{extra_path}): {exc}",
                    token=eff_token,
                )
                failed.append(f"{repo_full}:{extra_path}")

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
