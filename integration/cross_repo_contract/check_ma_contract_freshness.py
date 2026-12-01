#!/usr/bin/env python3
"""Fail-closed check of MA contract content and reviewed-history ancestry.

Consistency guarantee:
    This gate provides a check-time consistency guarantee, not an atomic
    merge-time guarantee. At the time the freshness check executes, the
    observed MA main commit must descend from reviewed_head_sha, and both
    reviewed_head_sha and the observed live_head must contain the pinned
    contract Git blob and byte count. MA main is checked again after the
    freshness probe to detect branch movement during execution.

CI security assumptions:
    ci.yml runs this gate on push and pull_request events, never
    pull_request_target. The workflow uses permissions: contents: read
    in a private repository and authenticates to oahcom/ai-memory-adapter
    with a read-only MA_CHECKOUT_TOKEN scoped to that repository.

Authentication:
    MA_TOKEN is supplied to git through a temporary GIT_ASKPASS helper.
    The token is never placed in command-line arguments, URLs, or git
    configuration files. Git transport is used instead of the GitHub REST
    API, avoiding REST API rate-limit dependencies.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
PIN_PATH = ROOT / "integration/cross_repo_contract/ma_contract_pin.json"
EXPECTED_CONTRACT_PATH = "docs/integration/session-ops-contract-v0.2.md"
HEADER_PREFIX = b"<!-- SO-MA-VENDOR-PROVENANCE\n"
HEADER_END = b"-->\n"
SHA40 = re.compile(r"^[0-9a-f]{40}$")


class GateError(Exception):
    """A fail-closed gate error with an actionable message."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise GateError(message)


def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    """Build a JSON object while rejecting duplicate keys."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise GateError(f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def read_json(path: Path) -> dict:
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=reject_duplicate_keys,
        )
    except GateError:
        raise
    except FileNotFoundError as exc:
        raise GateError(f"required pin record is missing: {path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GateError(f"cannot read valid JSON pin record {path}: {exc}") from exc

    require(isinstance(value, dict), "pin record must be a JSON object")
    return value


def api_free_git_env(askpass_path: Path, token: str) -> dict[str, str]:
    """Construct a sanitized git environment with askpass authentication."""
    env = {
        "GIT_ASKPASS": str(askpass_path),
        "GIT_TERMINAL_PROMPT": "0",
        "MA_TOKEN": token,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }

    # Preserve certificate and proxy configuration where required by the
    # runner, without exposing the authentication token through git config.
    for key in (
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CURL_CA_BUNDLE",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "https_proxy",
        "http_proxy",
        "all_proxy",
        "no_proxy",
    ):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value

    return env


def create_askpass(directory: Path) -> Path:
    """Create a private executable helper for git credential prompts."""
    helper = directory / "git-askpass.sh"
    helper.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  *Username*|*username*) printf "%s\\n" "x-access-token" ;;\n'
        '  *Password*|*password*) printf "%s\\n" "$MA_TOKEN" ;;\n'
        '  *) exit 1 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    helper.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return helper


def run_git(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    description: str,
) -> str:
    """Run git without exposing credentials in diagnostics."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=180,
        )
    except subprocess.TimeoutExpired as exc:
        raise GateError(f"git operation timed out: {description}") from exc
    except OSError as exc:
        raise GateError(f"cannot execute git for {description}: {exc}") from exc

    if result.returncode != 0:
        # Never include arbitrary stderr: transport diagnostics may contain
        # credential-related information from a remote or helper.
        raise GateError(
            f"git operation failed ({description}, exit {result.returncode})"
        )

    return result.stdout.strip()


def read_remote_head(
    repo_url: str,
    branch: str,
    *,
    cwd: Path,
    env: dict[str, str],
) -> str:
    """Read exactly one advertised branch head through git transport."""
    output = run_git(
        [
            "ls-remote",
            "--heads",
            repo_url,
            f"refs/heads/{branch}",
        ],
        cwd=cwd,
        env=env,
        description="read remote branch head",
    )

    lines = output.splitlines()
    require(
        len(lines) == 1,
        "git ls-remote did not return exactly one matching branch head",
    )

    parts = lines[0].split("\t")
    require(
        len(parts) == 2 and parts[1] == f"refs/heads/{branch}",
        "git ls-remote returned an unexpected branch reference",
    )

    head = parts[0]
    require(
        isinstance(head, str) and SHA40.fullmatch(head) is not None,
        "git ls-remote returned an invalid lowercase 40-character commit SHA",
    )
    return head


def check_contract_at_revision(
    revision: str,
    contract_path: str,
    expected_blob: str,
    expected_bytes: int,
    *,
    cwd: Path,
    env: dict[str, str],
) -> None:
    """Verify the pinned contract tree entry and its actual object size."""
    output = run_git(
        [
            "ls-tree",
            "-l",
            revision,
            "--",
            contract_path,
        ],
        cwd=cwd,
        env=env,
        description=f"inspect contract tree at {revision}",
    )

    lines = output.splitlines()
    require(
        len(lines) == 1,
        f"MA contract path did not resolve to exactly one tree entry at {revision}",
    )

    metadata, separator, returned_path = lines[0].partition("\t")
    require(
        bool(separator) and returned_path == contract_path,
        f"MA contract tree entry has an unexpected path at {revision}",
    )

    fields = metadata.split()
    require(
        len(fields) == 4,
        f"MA contract tree entry has an invalid format at {revision}",
    )

    mode, object_type, blob_sha, size_text = fields

    require(
        mode in ("100644", "100755"),
        f"MA contract path has an unsupported Git mode at {revision}: {mode}",
    )
    require(
        object_type == "blob",
        f"MA contract path is not a Git blob at {revision}",
    )
    require(
        SHA40.fullmatch(blob_sha) is not None,
        f"MA contract tree entry has an invalid blob SHA at {revision}",
    )

    try:
        tree_bytes = int(size_text)
    except ValueError as exc:
        raise GateError(
            f"MA contract tree entry has an invalid byte count at {revision}"
        ) from exc

    require(
        tree_bytes == expected_bytes,
        f"MA v0.2 contract byte-count mismatch at {revision}: "
        f"expected {expected_bytes}, got {tree_bytes}",
    )
    require(
        blob_sha == expected_blob,
        f"MA v0.2 contract blob mismatch at {revision}: "
        f"expected {expected_blob}, got {blob_sha}",
    )

    actual_size_text = run_git(
        ["cat-file", "-s", blob_sha],
        cwd=cwd,
        env=env,
        description=f"verify contract blob size at {revision}",
    )

    try:
        actual_size = int(actual_size_text)
    except ValueError as exc:
        raise GateError(
            f"git cat-file returned an invalid object size at {revision}"
        ) from exc

    require(
        actual_size == expected_bytes,
        f"MA contract Git object byte-count mismatch at {revision}: "
        f"expected {expected_bytes}, got {actual_size}",
    )


def parse_vendor_header(path: Path) -> tuple[dict[str, str], bytes]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise GateError(f"cannot read vendored contract {path}: {exc}") from exc

    require(
        raw.startswith(HEADER_PREFIX),
        "vendored contract provenance header is missing or is not at byte zero",
    )

    end = raw.find(HEADER_END, len(HEADER_PREFIX))
    require(end >= 0, "vendored contract provenance header has no closing marker")

    try:
        header_text = raw[:end].decode("ascii")
    except UnicodeDecodeError as exc:
        raise GateError("vendored contract provenance header must be ASCII") from exc

    lines = header_text.splitlines()
    require(
        lines and lines[0] == "<!-- SO-MA-VENDOR-PROVENANCE",
        "vendored contract provenance header has an invalid opening marker",
    )

    fields: dict[str, str] = {}
    for line in lines[1:]:
        require(": " in line, f"invalid provenance header field: {line!r}")
        key, value = line.split(": ", 1)
        require(key not in fields, f"duplicate provenance header field: {key}")
        fields[key] = value

    body = raw[end + len(HEADER_END):]
    return fields, body


def check_vendor_path(vendor_path_value: str) -> Path:
    """Require the exact vendored path and reject symlink-based redirection."""
    require(
        vendor_path_value == EXPECTED_CONTRACT_PATH,
        f"vendored_copy.path must be exactly {EXPECTED_CONTRACT_PATH!r}",
    )

    expected_path = ROOT / EXPECTED_CONTRACT_PATH
    vendor_path = ROOT / vendor_path_value

    # Check every path component below ROOT, including parent directories.
    current = ROOT
    for component in Path(EXPECTED_CONTRACT_PATH).parts:
        current = current / component
        require(
            not current.is_symlink(),
            f"vendored contract path contains a symlink: {current}",
        )

    require(
        not vendor_path.is_symlink(),
        "vendored contract file must not be a symlink",
    )

    try:
        resolved_vendor = vendor_path.resolve(strict=True)
        resolved_expected = expected_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise GateError(f"cannot safely resolve vendored contract path: {exc}") from exc

    require(
        resolved_vendor == resolved_expected,
        "vendored contract path resolves outside its exact expected repository path",
    )

    return vendor_path


def check_vendor_copy(pin: dict, ma: dict, vendor: dict) -> None:
    vendor_path_value = vendor.get("path")
    require(
        isinstance(vendor_path_value, str) and vendor_path_value,
        "vendored_copy.path must be a non-empty string",
    )

    vendor_path = check_vendor_path(vendor_path_value)
    fields, body = parse_vendor_header(vendor_path)

    expected_header = {
        "status": vendor["status"],
        "upstream_repository": ma["repository"],
        "upstream_branch": ma["branch"],
        "upstream_reviewed_head_sha": ma["reviewed_head_sha"],
        "upstream_contract_path": ma["contract_path"],
        "upstream_contract_blob_sha": ma["expected_contract_blob_sha"],
        "upstream_contract_bytes": str(ma["expected_contract_bytes"]),
        "vendored_body_sha256": vendor["body_sha256"],
        "vendored_body_bytes": str(vendor["body_bytes"]),
        "vendored_body_lines": str(vendor["body_lines"]),
        "source_revision": vendor["source_revision"],
        "divergence": vendor["divergence"],
    }

    require(
        fields == expected_header,
        "vendored contract provenance header does not match "
        "integration/cross_repo_contract/ma_contract_pin.json",
    )

    expected_body_hash = vendor["body_sha256"]
    expected_body_bytes = vendor["body_bytes"]
    expected_body_lines = vendor["body_lines"]

    require(
        isinstance(expected_body_hash, str)
        and re.fullmatch(r"[0-9a-f]{64}", expected_body_hash) is not None,
        "vendored body_sha256 must be a canonical lowercase SHA-256",
    )
    require(
        type(expected_body_bytes) is int and expected_body_bytes > 0,
        "vendored body_bytes must be a positive integer",
    )
    require(
        type(expected_body_lines) is int and expected_body_lines > 0,
        "vendored body_lines must be a positive integer",
    )

    actual_hash = hashlib.sha256(body).hexdigest()
    actual_bytes = len(body)
    actual_lines = len(body.splitlines())

    require(
        actual_hash == expected_body_hash,
        "vendored contract body SHA-256 mismatch: "
        f"expected {expected_body_hash}, got {actual_hash}",
    )
    require(
        actual_bytes == expected_body_bytes,
        "vendored contract body byte-count mismatch: "
        f"expected {expected_body_bytes}, got {actual_bytes}",
    )
    require(
        actual_lines == expected_body_lines,
        "vendored contract body line-count mismatch: "
        f"expected {expected_body_lines}, got {actual_lines}",
    )

    if vendor["status"] == "synchronized":
        git_blob_sha = hashlib.sha1(
            b"blob " + str(len(body)).encode("ascii") + b"\0" + body
        ).hexdigest()
        require(
            git_blob_sha == ma["expected_contract_blob_sha"],
            "synchronized vendored body does not match the reviewed MA contract Git blob: "
            f"expected {ma['expected_contract_blob_sha']}, got {git_blob_sha}",
        )


def validate_pin(pin: dict) -> tuple[dict, dict]:
    schema_version = pin.get("schema_version")
    require(
        type(schema_version) is int and schema_version == 1,
        "unsupported pin record schema_version",
    )

    ma = pin.get("ma")
    vendor = pin.get("vendored_copy")
    require(isinstance(ma, dict), "pin record ma section must be an object")
    require(isinstance(vendor, dict), "pin record vendored_copy section must be an object")

    require(
        ma.get("repository") == "oahcom/ai-memory-adapter",
        "unexpected MA repository in pin record",
    )
    require(ma.get("branch") == "main", "MA freshness gate must track the main branch")

    reviewed_head = ma.get("reviewed_head_sha")
    require(
        isinstance(reviewed_head, str) and SHA40.fullmatch(reviewed_head) is not None,
        "reviewed_head_sha must be a lowercase 40-character commit SHA",
    )

    contract_path = ma.get("contract_path")
    require(
        contract_path == EXPECTED_CONTRACT_PATH,
        f"ma.contract_path must be exactly {EXPECTED_CONTRACT_PATH!r}",
    )

    expected_blob = ma.get("expected_contract_blob_sha")
    require(
        isinstance(expected_blob, str) and SHA40.fullmatch(expected_blob) is not None,
        "expected_contract_blob_sha must be a lowercase 40-character Git blob SHA",
    )

    expected_bytes = ma.get("expected_contract_bytes")
    require(
        type(expected_bytes) is int and expected_bytes > 0,
        "expected_contract_bytes must be a positive integer",
    )

    status = vendor.get("status")
    require(
        status in ("declared-divergence", "synchronized"),
        "vendored_copy.status must be either 'declared-divergence' or 'synchronized'",
    )

    source_revision = vendor.get("source_revision")
    require(
        isinstance(source_revision, str) and source_revision,
        "vendored_copy.source_revision must be a non-empty string",
    )

    divergence = vendor.get("divergence")
    require(
        isinstance(divergence, str),
        "vendored_copy.divergence must be a string",
    )

    if status == "declared-divergence":
        require(
            bool(divergence.strip()),
            "vendored_copy.divergence must be non-empty when status is "
            "'declared-divergence'",
        )
    else:
        require(
            not divergence,
            "vendored_copy.divergence must be empty when status is 'synchronized'",
        )
        require(
            type(vendor.get("body_bytes")) is int
            and vendor["body_bytes"] == expected_bytes,
            "synchronized vendored_copy.body_bytes must equal "
            "ma.expected_contract_bytes",
        )
        require(
            source_revision == reviewed_head,
            "synchronized vendored_copy.source_revision must equal "
            "ma.reviewed_head_sha",
        )

    return ma, vendor


def verify_remote_history_and_contract(
    repository: str,
    branch: str,
    reviewed_head: str,
    contract_path: str,
    expected_blob: str,
    expected_bytes: int,
    token: str,
) -> tuple[str, int]:
    """Verify branch ancestry and pinned contract content through git transport."""
    repo_url = f"https://github.com/{repository}.git"

    with tempfile.TemporaryDirectory(prefix="ma-contract-freshness-") as temp:
        directory = Path(temp)
        askpass_path = create_askpass(directory)
        env = api_free_git_env(askpass_path, token)

        # First branch-head observation.
        live_head = read_remote_head(
            repo_url,
            branch,
            cwd=directory,
            env=env,
        )

        # Initialize an isolated bare repository and fetch only the two
        # commits needed for ancestry and tree inspection.
        run_git(
            ["init", "--bare"],
            cwd=directory,
            env=env,
            description="initialize temporary bare repository",
        )
        run_git(
            ["remote", "add", "origin", repo_url],
            cwd=directory,
            env=env,
            description="configure temporary origin",
        )

        fetch_revisions = [reviewed_head]
        if live_head != reviewed_head:
            fetch_revisions.append(live_head)

        run_git(
            ["fetch", "--no-tags", "origin", *fetch_revisions],
            cwd=directory,
            env=env,
            description="fetch reviewed and live MA commits",
        )

        # Both revisions must resolve to commit objects.
        for revision, label in (
            (reviewed_head, "reviewed"),
            (live_head, "live"),
        ):
            object_type = run_git(
                ["cat-file", "-t", revision],
                cwd=directory,
                env=env,
                description=f"verify {label} revision object type",
            )
            require(
                object_type == "commit",
                f"MA {label} revision does not resolve to a commit object",
            )

        merge_base = run_git(
            ["merge-base", reviewed_head, live_head],
            cwd=directory,
            env=env,
            description="verify reviewed commit ancestry",
        )
        require(
            merge_base == reviewed_head,
            "reviewed MA commit is not an ancestor of live MA main; "
            "refusing a behind or diverged history",
        )

        ahead_text = run_git(
            ["rev-list", "--count", f"{reviewed_head}..{live_head}"],
            cwd=directory,
            env=env,
            description="count commits ahead of reviewed MA revision",
        )
        try:
            ahead_by = int(ahead_text)
        except ValueError as exc:
            raise GateError("git rev-list returned an invalid ahead commit count") from exc

        require(
            ahead_by >= 0
            and (
                (live_head == reviewed_head and ahead_by == 0)
                or (live_head != reviewed_head and ahead_by > 0)
            ),
            "MA live-head identity and ahead commit count are inconsistent",
        )

        # Explicitly inspect both revisions. If identical, one inspection
        # verifies both reviewed and live content.
        check_contract_at_revision(
            reviewed_head,
            contract_path,
            expected_blob,
            expected_bytes,
            cwd=directory,
            env=env,
        )

        if live_head != reviewed_head:
            check_contract_at_revision(
                live_head,
                contract_path,
                expected_blob,
                expected_bytes,
                cwd=directory,
                env=env,
            )

        # Second branch-head observation detects movement during the probe.
        second_head = read_remote_head(
            repo_url,
            branch,
            cwd=directory,
            env=env,
        )
        require(
            second_head == live_head,
            "MA main moved while the freshness probe was running; rerun after "
            "reviewing the new MA main revision",
        )

        return live_head, ahead_by


def main() -> int:
    # ci.yml maps secrets.MA_CHECKOUT_TOKEN to the MA_TOKEN environment variable.
    token = os.environ.get("MA_TOKEN", "")
    require(
        bool(token),
        "MA_CHECKOUT_TOKEN is missing; the MA contract freshness gate cannot authenticate",
    )

    pin = read_json(PIN_PATH)
    ma, vendor = validate_pin(pin)

    repository = ma["repository"]
    branch = ma["branch"]
    reviewed_head = ma["reviewed_head_sha"]
    contract_path = ma["contract_path"]
    expected_blob = ma["expected_contract_blob_sha"]
    expected_bytes = ma["expected_contract_bytes"]

    live_head, ahead_by = verify_remote_history_and_contract(
        repository,
        branch,
        reviewed_head,
        contract_path,
        expected_blob,
        expected_bytes,
        token,
    )

    errors = []

    try:
        check_vendor_copy(pin, ma, vendor)
    except (KeyError, TypeError, OSError, GateError) as exc:
        errors.append(f"SO vendored contract provenance check failed: {exc}")

    if errors:
        print("FAIL: cross-repository MA contract freshness gate", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        print(
            "Action: review the MA main commit and contract diff. In an SO PR, "
            "refresh the reviewed_head_sha and contract pin in "
            "integration/cross_repo_contract/ma_contract_pin.json, and update "
            "the vendored provenance header together. If the SO copy is "
            "synchronized, replace its body with the reviewed MA contract "
            "blob and update its recorded body digest, byte count, and line "
            "count. Do not bypass or silently skip this gate.",
            file=sys.stderr,
        )
        return 1

    if live_head != reviewed_head:
        print(
            "WARNING: MA main advanced along the reviewed history "
            f"({reviewed_head} -> {live_head}; {ahead_by} commit(s)); "
            "the pinned v0.2 contract blob and byte count are unchanged "
            "at both revisions."
        )

    print("PASS: MA main descends from the reviewed commit")
    print(
        "PASS: MA v0.2 contract blob and byte count match "
        "at reviewed and live revisions"
    )
    print("PASS: SO vendored contract body matches its declared provenance digest")
    print(f"REVIEWED_MA_HEAD_SHA={reviewed_head}")
    print(f"LIVE_MA_HEAD_SHA={live_head}")
    print(f"MA_CONTRACT_BLOB_SHA={expected_blob}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except GateError as exc:
        print(
            f"FAIL: cross-repository MA contract freshness gate: {exc}",
            file=sys.stderr,
        )
        print(
            "Action: check MA_CHECKOUT_TOKEN, git transport availability, "
            "and repository access; then review MA main and refresh the "
            "committed SO pin/provenance in a pull request. This gate does "
            "not skip on errors.",
            file=sys.stderr,
        )
        raise SystemExit(1)
