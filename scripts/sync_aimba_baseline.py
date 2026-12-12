#!/usr/bin/env python3
"""Fetch, verify, and atomically install the AIMBA baseline digest."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Optional, Sequence

try:
    from scripts.baseline_prefix import DEFAULT_MAX_DIGEST_BYTES, _is_safe_text
except ImportError:
    from baseline_prefix import DEFAULT_MAX_DIGEST_BYTES, _is_safe_text


DEFAULT_URL = (
    "https://raw.githubusercontent.com/oahcom/"
    "AiMemoryBrainArchitecture/baseline-digest/baseline-digest.md"
)
DEFAULT_DEST = "/var/lib/aimba/baseline_digest.md"
DEFAULT_GH_BIN = "/usr/local/bin/gh"
GH_BIN_ENV = "AIMBA_GH_BIN"
GH_MINIMUM_VERSION = (2, 102, 0)

UPSTREAM_REPOSITORY = "oahcom/AiMemoryBrainArchitecture"
EXPECTED_WORKFLOW_IDENTITY = (
    "https://github.com/oahcom/AiMemoryBrainArchitecture/"
    ".github/workflows/baseline-digest.yml@refs/heads/main"
)
EXPECTED_ISSUER = "https://token.actions.githubusercontent.com"

EXPECTED_RUN_URI_RE = re.compile(
    r"^https://github\.com/oahcom/AiMemoryBrainArchitecture/"
    r"actions/runs/[0-9]+/attempts/[0-9]+$"
)
COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
GH_VERSION_RE = re.compile(r"\bgh version\s+(\d+)\.(\d+)\.(\d+)\b")

FETCH_ATTEMPTS = 4


def _error(message: str) -> None:
    print(f"ERROR [aimba-baseline-sync]: {message}", file=sys.stderr)


def _run(
    command: Sequence[str],
    *,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(command),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _gh_version(gh_bin: str) -> Optional[tuple[int, int, int]]:
    try:
        result = _run([gh_bin, "--version"], timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _error(f"unable to execute gh version check: {exc}")
        return None

    if result.returncode != 0:
        _error(
            f"gh --version failed (exit={result.returncode}): "
            f"{result.stderr.strip()}"
        )
        return None

    match = GH_VERSION_RE.search(result.stdout or "")
    if match is None:
        _error("gh --version output did not contain a parseable semantic version")
        return None
    return tuple(int(part) for part in match.groups())


def _read_digest(url: str) -> Optional[bytes]:
    """Fetch with four attempts, retrying only transient network failures."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "aimba-baseline-sync/2.0"},
    )

    raw: Optional[bytes] = None
    for attempt in range(FETCH_ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                raw = response.read(DEFAULT_MAX_DIGEST_BYTES + 1)
            break
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and not 500 <= exc.code < 600:
                raise
            if attempt + 1 >= FETCH_ATTEMPTS:
                raise
            time.sleep(0.25 * (2 ** attempt))
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionResetError,
            OSError,
        ):
            if attempt + 1 >= FETCH_ATTEMPTS:
                raise
            time.sleep(0.25 * (2 ** attempt))

    if raw is None:
        return None
    if not 0 < len(raw) <= DEFAULT_MAX_DIGEST_BYTES:
        _error(
            f"digest size invalid ({len(raw)} bytes; "
            f"permitted range is 1..{DEFAULT_MAX_DIGEST_BYTES})"
        )
        return None
    return raw


def _parse_digest_payload(raw: bytes) -> Optional[tuple[str, str]]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        _error(f"digest is not valid UTF-8: {exc}")
        return None

    # Unexpected validation exceptions deliberately propagate.
    if not _is_safe_text(text):
        _error("digest failed safety validation")
        return None

    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        _error(f"digest is not valid JSON: {exc}")
        return None

    if not isinstance(payload, dict):
        _error("digest JSON payload must be an object")
        return None

    head_sha = payload.get("head_sha")
    if not isinstance(head_sha, str) or not COMMIT_SHA_RE.fullmatch(head_sha):
        _error("digest head_sha must be exactly 40 hexadecimal characters")
        return None
    return text.strip(), head_sha.lower()


def _extract_attestation_parts(record: object) -> Optional[tuple[dict, dict]]:
    if not isinstance(record, dict):
        return None
    verification = record.get("verificationResult")
    if isinstance(verification, dict):
        signature = verification.get("signature")
        certificate = (
            signature.get("certificate")
            if isinstance(signature, dict) else None
        )
        statement = verification.get("statement")
    else:
        certificate = None
        statement = None
    if not isinstance(certificate, dict):
        certificate = record.get("certificate")
    if not isinstance(statement, dict):
        statement = record.get("statement")
    if not isinstance(certificate, dict) or not isinstance(statement, dict):
        return None
    return certificate, statement


def _attestation_record_matches(
    record: object,
    *,
    expected_sha256: str,
    expected_head_sha: str,
) -> bool:
    parts = _extract_attestation_parts(record)
    if parts is None:
        return False
    certificate, statement = parts
    expected_fields = {
        "buildSignerURI": EXPECTED_WORKFLOW_IDENTITY,
        "subjectAlternativeName": EXPECTED_WORKFLOW_IDENTITY,
        "buildTrigger": "push",
        "runnerEnvironment": "github-hosted",
        "issuer": EXPECTED_ISSUER,
    }
    if any(
        certificate.get(field) != expected
        for field, expected in expected_fields.items()
    ):
        return False
    run_uri = certificate.get("runInvocationURI")
    if (
        not isinstance(run_uri, str)
        or not EXPECTED_RUN_URI_RE.fullmatch(run_uri)
    ):
        return False
    source_digest = certificate.get("sourceRepositoryDigest")
    if (
        not isinstance(source_digest, str)
        or source_digest.lower() != expected_head_sha.lower()
    ):
        return False
    subjects = statement.get("subject")
    if not isinstance(subjects, list):
        return False
    return any(
        isinstance(subject, dict)
        and isinstance(subject.get("digest"), dict)
        and subject["digest"].get("sha256") == expected_sha256
        for subject in subjects
    )


def _verify_with_gh(
    gh_bin: str,
    digest_path: str,
    *,
    expected_sha256: str,
    expected_head_sha: str,
) -> bool:
    command = [
        gh_bin,
        "attestation",
        "verify",
        digest_path,
        "--repo",
        UPSTREAM_REPOSITORY,
        "--cert-identity",
        EXPECTED_WORKFLOW_IDENTITY,
        "--source-ref",
        "refs/heads/main",
        "--deny-self-hosted-runners",
        "--format",
        "json",
    ]

    try:
        result = _run(command, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _error(f"gh attestation verify failed to execute: {exc}")
        return False

    if result.returncode != 0:
        _error(
            f"gh attestation verify failed (exit={result.returncode}): "
            f"{result.stderr.strip()}"
        )
        return False

    output = result.stdout
    if not isinstance(output, str) or not output.strip():
        _error("gh attestation verify returned empty JSON output")
        return False

    try:
        records = json.loads(output)
    except (json.JSONDecodeError, TypeError) as exc:
        _error(f"gh attestation verify returned invalid JSON: {exc}")
        return False

    if not isinstance(records, list) or not records:
        _error("gh attestation verify JSON must be a non-empty array")
        return False

    if any(
        _attestation_record_matches(
            record,
            expected_sha256=expected_sha256,
            expected_head_sha=expected_head_sha,
        )
        for record in records
    ):
        return True

    _error(
        "no attestation record satisfied all certificate and statement checks"
    )
    return False


def _verify_commit_is_on_origin_main(
    gh_bin: str,
    head_sha: str,
) -> bool:
    if not isinstance(head_sha, str) or not COMMIT_SHA_RE.fullmatch(head_sha):
        _error("origin/main ancestry check requires a valid 40-character commit SHA")
        return False

    command = [
        gh_bin,
        "api",
        f"repos/{UPSTREAM_REPOSITORY}/compare/{head_sha}...main",
    ]
    try:
        result = _run(command, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _error(f"origin/main ancestry check failed to execute: {exc}")
        return False

    if result.returncode != 0:
        _error(
            f"origin/main ancestry API request failed (exit={result.returncode}): "
            f"{result.stderr.strip()}"
        )
        return False

    try:
        comparison = json.loads(result.stdout or "")
    except (json.JSONDecodeError, TypeError) as exc:
        _error(f"origin/main ancestry API returned invalid JSON: {exc}")
        return False

    if not isinstance(comparison, dict):
        _error("origin/main ancestry API response must be a JSON object")
        return False

    status = comparison.get("status")
    if status not in ("ahead", "identical"):
        _error(
            "digest head_sha is not an ancestor of origin/main "
            f"(compare status={status!r})"
        )
        return False
    return True


def _atomic_install(dest: str, content: bytes) -> None:
    """Atomically install content and durably synchronize its directory."""
    dest_abs = os.path.abspath(dest)
    dest_dir = os.path.dirname(dest_abs)
    os.makedirs(dest_dir, mode=0o750, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(
        prefix=".baseline_digest.",
        dir=dest_dir,
    )
    dir_fd: Optional[int] = None

    try:
        os.fchmod(fd, 0o640)
        output = os.fdopen(fd, "wb")
        fd = None
        with output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())

        os.replace(tmp_path, dest_abs)
        dir_fd = os.open(
            dest_dir,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
        )
        os.fsync(dir_fd)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            finally:
                dir_fd = None
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def sync_once(
    url: str = DEFAULT_URL,
    dest: str = DEFAULT_DEST,
    *,
    gh_bin: Optional[str] = None,
) -> int:
    selected_gh = (
        gh_bin if gh_bin is not None
        else os.environ.get(GH_BIN_ENV, DEFAULT_GH_BIN)
    )
    if not isinstance(selected_gh, str) or not selected_gh.strip():
        _error("gh binary path is empty")
        return 1
    selected_gh = selected_gh.strip()

    version = _gh_version(selected_gh)
    if version is None:
        return 1
    if version < GH_MINIMUM_VERSION:
        _error(
            f"gh version {version} is below required "
            f"{GH_MINIMUM_VERSION[0]}.{GH_MINIMUM_VERSION[1]}."
            f"{GH_MINIMUM_VERSION[2]}"
        )
        return 1

    # Preserve the network exception contract: _read_digest exceptions escape.
    raw = _read_digest(url)
    if raw is None:
        return 1

    parsed = _parse_digest_payload(raw)
    if parsed is None:
        return 1
    _text, head_sha = parsed
    expected_sha256 = hashlib.sha256(raw).hexdigest()

    temporary_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix="aimba-baseline-verify-",
            suffix=".json",
            delete=False,
        ) as temporary:
            temporary_path = temporary.name
            temporary.write(raw)
            temporary.flush()
            os.fsync(temporary.fileno())
    except Exception as exc:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass
        _error(f"unable to create temporary attestation subject file: {exc}")
        return 1

    try:
        if not _verify_with_gh(
            selected_gh,
            temporary_path,
            expected_sha256=expected_sha256,
            expected_head_sha=head_sha,
        ):
            return 1
    finally:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass

    if not _verify_commit_is_on_origin_main(selected_gh, head_sha):
        return 1

    try:
        _atomic_install(dest, raw)
    except Exception as exc:
        _error(f"unable to atomically install verified digest: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(
        sync_once(
            url=os.environ.get("AIMBA_BASELINE_DIGEST_URL", DEFAULT_URL),
            dest=os.environ.get("AIMBA_BASELINE_DIGEST_PATH", DEFAULT_DEST),
            gh_bin=os.environ.get(GH_BIN_ENV, DEFAULT_GH_BIN),
        )
    )
