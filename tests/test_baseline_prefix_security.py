from __future__ import annotations

import hashlib
import importlib
import json
import os
import stat
import time
from types import SimpleNamespace
from typing import Any

import pytest


sync = importlib.import_module("scripts.sync_aimba_baseline")
prefix = importlib.import_module("scripts.baseline_prefix")

DEFAULT_GH_BIN = "/usr/local/bin/gh"
IDENTITY = (
    "https://github.com/oahcom/AiMemoryBrainArchitecture/"
    ".github/workflows/baseline-digest.yml@refs/heads/main"
)
ISSUER = "https://token.actions.githubusercontent.com"
HEAD_SHA = "a" * 40
DIGEST_BYTES = (
    json.dumps({"format_version": 1, "head_sha": HEAD_SHA}) + "\n"
).encode("utf-8")
DIGEST_TEXT = DIGEST_BYTES.decode("utf-8")


# ---------------------------------------------------------------------------
# baseline_prefix fixtures and helpers
# ---------------------------------------------------------------------------

def write_digest(
    path,
    content: str = DIGEST_TEXT,
    *,
    age: float = 0,
    mode: int = 0o640,
):
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    os.utime(path, (time.time() - age, time.time() - age))
    return path


def result_for(path, text="Please inspect the repository.", **kwargs):
    return prefix.prepend_baseline_digest_result(
        text, digest_path=str(path), **kwargs
    )


def assert_status(result, status):
    assert isinstance(result, prefix.PrefixResult)
    assert result.status is status


# ---------------------------------------------------------------------------
# Backward-compatible prefix behavior and result statuses
# ---------------------------------------------------------------------------

def test_constants_and_public_types():
    assert prefix.InjectionStatus.INJECTED.value == "INJECTED"
    assert prefix.InjectionStatus.DISABLED.value == "DISABLED"
    assert prefix.InjectionStatus.STALE.value == "STALE"
    assert prefix.InjectionStatus.VERIFICATION_FAILED.value == "VERIFICATION_FAILED"
    assert prefix.InjectionStatus.SECURITY_REJECTED.value == "SECURITY_REJECTED"
    assert set(prefix.InjectionStatus) == {
        prefix.InjectionStatus.INJECTED,
        prefix.InjectionStatus.DISABLED,
        prefix.InjectionStatus.STALE,
        prefix.InjectionStatus.VERIFICATION_FAILED,
        prefix.InjectionStatus.SECURITY_REJECTED,
    }


def test_backward_compatible_happy_path(tmp_path, monkeypatch):
    digest = write_digest(tmp_path / "digest.md")
    monkeypatch.delenv("AIMBA_BASELINE_DIGEST_PATH", raising=False)

    result = prefix.prepend_baseline_digest_result(
        "Inspect the repository.", digest_path=str(digest)
    )
    assert_status(result, prefix.InjectionStatus.INJECTED)
    assert result.text.startswith("<!-- AIMBA_BASELINE_DIGEST:")
    assert result.text.endswith("Inspect the repository.")
    assert prefix.prepend_baseline_digest(
        "Inspect the repository.", digest_path=str(digest)
    ) == result.text


def test_unconfigured_path_is_disabled(monkeypatch):
    monkeypatch.delenv("AIMBA_BASELINE_DIGEST_PATH", raising=False)
    text = "Inspect the repository."
    result = prefix.prepend_baseline_digest_result(text)
    assert_status(result, prefix.InjectionStatus.DISABLED)
    assert result.text == text
    assert prefix.prepend_baseline_digest(text) == text


def test_already_anchored_prompt_is_idempotent_and_disabled(tmp_path):
    digest = write_digest(tmp_path / "digest.md")
    text = "<!-- AIMBA_BASELINE_DIGEST: mtime=123 -->\nExisting prompt."
    result = prefix.prepend_baseline_digest_result(
        text, digest_path=str(digest)
    )
    assert_status(result, prefix.InjectionStatus.DISABLED)
    assert result.text == text
    assert prefix.prepend_baseline_digest(
        text, digest_path=str(digest)
    ) == text


@pytest.mark.parametrize("age", [21601, 36000])
def test_stale_digest_ttl_is_fail_open(tmp_path, age):
    digest = write_digest(tmp_path / "digest.md", age=age)
    text = "Prompt remains unchanged."
    result = result_for(digest, text, ttl_seconds=21600)
    assert_status(result, prefix.InjectionStatus.STALE)
    assert result.text == text


def test_future_mtime_skew_is_stale(tmp_path):
    digest = tmp_path / "digest.md"
    digest.write_text(DIGEST_TEXT, encoding="utf-8")
    future = time.time() + 600
    os.utime(digest, (future, future))
    text = "Prompt remains unchanged."
    result = result_for(digest, text)
    assert_status(result, prefix.InjectionStatus.STALE)
    assert result.text == text


@pytest.mark.parametrize(
    "unsafe",
    [
        "bad\x00digest",
        "bad\x01digest",
        "bad\u202edigest",
        "bad\u2066digest",
    ],
)
def test_unsafe_digest_text_fails_verification(tmp_path, unsafe):
    digest = write_digest(tmp_path / "digest.md", unsafe)
    result = result_for(digest)
    assert_status(result, prefix.InjectionStatus.VERIFICATION_FAILED)
    assert result.text == "Please inspect the repository."


def test_oversized_digest_fails_verification(tmp_path):
    digest = write_digest(tmp_path / "digest.md", "x" * 4097)
    result = result_for(digest)
    assert_status(result, prefix.InjectionStatus.VERIFICATION_FAILED)
    assert result.text == "Please inspect the repository."


def test_oversized_prompt_fails_verification(tmp_path):
    digest = write_digest(tmp_path / "digest.md")
    text = "p" * 100
    result = result_for(digest, text, max_total_chars=80)
    assert_status(result, prefix.InjectionStatus.VERIFICATION_FAILED)
    assert result.text == text


def test_missing_digest_fails_verification(tmp_path):
    missing = tmp_path / "missing.md"
    result = result_for(missing)
    assert_status(result, prefix.InjectionStatus.VERIFICATION_FAILED)
    assert result.text == "Please inspect the repository."


# ---------------------------------------------------------------------------
# SEC-NEG-06: filesystem object, ownership, and permission rejection
# ---------------------------------------------------------------------------

def test_symlink_is_security_rejected(tmp_path):
    target = write_digest(tmp_path / "target.md")
    link = tmp_path / "link.md"
    link.symlink_to(target)
    result = result_for(link)
    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)
    assert result.text == "Please inspect the repository."


def test_directory_is_security_rejected(tmp_path):
    directory = tmp_path / "digest-dir"
    directory.mkdir()
    result = result_for(directory)
    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO is unavailable")
def test_fifo_is_security_rejected_without_blocking(tmp_path):
    fifo = tmp_path / "digest.fifo"
    os.mkfifo(fifo)
    started = time.monotonic()
    result = result_for(fifo)
    elapsed = time.monotonic() - started
    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)
    assert elapsed < 1.0


def test_untrusted_uid_is_security_rejected(tmp_path):
    digest = write_digest(tmp_path / "digest.md")
    result = result_for(digest, allowed_uids=[999999])
    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)


@pytest.mark.parametrize(
    ("configured_uids", "owner_uid", "expected_status"),
    [
        ("1000", 1000, prefix.InjectionStatus.INJECTED),
        ("1000", 2000, prefix.InjectionStatus.SECURITY_REJECTED),
        ("1000,2000", 1000, prefix.InjectionStatus.INJECTED),
        ("1000,2000", 2000, prefix.InjectionStatus.INJECTED),
        ("1000,2000", 3000, prefix.InjectionStatus.SECURITY_REJECTED),
    ],
)
def test_allowed_uids_environment_variable(
    tmp_path,
    monkeypatch,
    configured_uids,
    owner_uid,
    expected_status,
):
    digest = write_digest(tmp_path / "digest.md")
    monkeypatch.setenv(prefix.ENV_ALLOWED_UIDS, configured_uids)
    monkeypatch.setattr(os, "geteuid", lambda: 5000)
    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o640,
            st_uid=owner_uid,
            st_size=len(DIGEST_BYTES),
            st_mtime=time.time(),
        ),
    )

    result = result_for(digest)
    assert_status(result, expected_status)


@pytest.mark.parametrize(
    "configured_uids",
    [
        " ",
        "  ",
        "abc",
        "-1",
        "1000,",
        ",1000",
        "1000,,2000",
        "1000,abc",
        "1000,-2000",
    ],
)
def test_invalid_allowed_uids_environment_variable_fails_closed(
    tmp_path,
    monkeypatch,
    configured_uids,
):
    digest = write_digest(tmp_path / "digest.md")
    monkeypatch.setenv(prefix.ENV_ALLOWED_UIDS, configured_uids)

    result = result_for(digest)
    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)


def test_explicit_allowed_uids_override_environment_variable(
    tmp_path,
    monkeypatch,
):
    digest = write_digest(tmp_path / "digest.md")
    monkeypatch.setenv(prefix.ENV_ALLOWED_UIDS, "invalid")

    result = result_for(digest, allowed_uids=[os.geteuid()])
    assert_status(result, prefix.InjectionStatus.INJECTED)


def test_empty_allowed_uids_environment_variable_uses_default(
    tmp_path,
    monkeypatch,
):
    digest = write_digest(tmp_path / "digest.md")
    monkeypatch.setenv(prefix.ENV_ALLOWED_UIDS, "")
    monkeypatch.setattr(
        prefix,
        "pwd",
        SimpleNamespace(
            getpwnam=lambda name: SimpleNamespace(pw_uid=os.geteuid())
        ),
    )

    result = result_for(digest)
    assert_status(result, prefix.InjectionStatus.INJECTED)


def test_default_allowed_uids_trust_so_mcp_owner(
    tmp_path,
    monkeypatch,
):
    digest = write_digest(tmp_path / "digest.md")
    current_uid = os.geteuid()
    so_mcp_uid = current_uid + 10000
    monkeypatch.delenv(prefix.ENV_ALLOWED_UIDS, raising=False)
    monkeypatch.setattr(
        prefix,
        "pwd",
        SimpleNamespace(
            getpwnam=lambda name: SimpleNamespace(pw_uid=so_mcp_uid)
        ),
    )
    monkeypatch.setattr(os, "geteuid", lambda: current_uid)
    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o640,
            st_uid=so_mcp_uid,
            st_size=len(DIGEST_BYTES),
            st_mtime=time.time(),
        ),
    )

    result = result_for(digest)
    assert_status(result, prefix.InjectionStatus.INJECTED)

    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o640,
            st_uid=so_mcp_uid + 1,
            st_size=len(DIGEST_BYTES),
            st_mtime=time.time(),
        ),
    )
    result = result_for(digest)
    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)


def test_default_allowed_uids_without_so_mcp_user(
    tmp_path,
    monkeypatch,
):
    digest = write_digest(tmp_path / "digest.md")
    current_uid = os.geteuid()
    monkeypatch.delenv(prefix.ENV_ALLOWED_UIDS, raising=False)

    def missing_user(name):
        assert name == "so-mcp"
        raise KeyError(name)

    monkeypatch.setattr(
        prefix,
        "pwd",
        SimpleNamespace(getpwnam=missing_user),
    )
    monkeypatch.setattr(os, "geteuid", lambda: current_uid)
    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o640,
            st_uid=current_uid,
            st_size=len(DIGEST_BYTES),
            st_mtime=time.time(),
        ),
    )

    result = result_for(digest)
    assert_status(result, prefix.InjectionStatus.INJECTED)

    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o640,
            st_uid=current_uid + 10000,
            st_size=len(DIGEST_BYTES),
            st_mtime=time.time(),
        ),
    )
    result = result_for(digest)
    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)


@pytest.mark.parametrize("mode", [0o660, 0o644 | 0o002])
def test_group_or_world_writable_digest_is_security_rejected(tmp_path, mode):
    digest = write_digest(tmp_path / "digest.md", mode=mode)
    result = result_for(digest)
    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)


# ---------------------------------------------------------------------------
# maybe_prefixed_prompt_file status reporting
# ---------------------------------------------------------------------------

def test_maybe_prefixed_prompt_file_reports_status_out_and_callback(
    tmp_path, monkeypatch
):
    digest = write_digest(tmp_path / "digest.md")
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Inspect this repository.\n", encoding="utf-8")
    monkeypatch.setenv("AIMBA_BASELINE_DIGEST_PATH", str(digest))

    status_out: list[Any] = []
    callback_results: list[Any] = []

    with prefix.maybe_prefixed_prompt_file(
        str(prompt_file),
        status_out=status_out,
        on_status=lambda status, reason: callback_results.append(
            (status, reason)
        ),
    ) as selected:
        assert selected != str(prompt_file)
        with open(selected, encoding="utf-8") as selected_file:
            selected_text = selected_file.read()
        assert selected_text.startswith("<!-- AIMBA_BASELINE_DIGEST:")
        assert selected_text.endswith("Inspect this repository.\n")

    assert not os.path.exists(selected)
    assert status_out
    assert callback_results
    reported = status_out[-1]
    status = reported.status if hasattr(reported, "status") else reported
    assert status is prefix.InjectionStatus.INJECTED
    assert callback_results[-1][0] is prefix.InjectionStatus.INJECTED


def test_maybe_prefixed_prompt_file_reports_disabled_when_unconfigured(
    tmp_path, monkeypatch
):
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Prompt body.\n", encoding="utf-8")
    monkeypatch.delenv("AIMBA_BASELINE_DIGEST_PATH", raising=False)
    status_out: list[Any] = []
    callback_results: list[Any] = []

    with prefix.maybe_prefixed_prompt_file(
        str(prompt_file),
        status_out=status_out,
        on_status=lambda status, reason: callback_results.append(
            (status, reason)
        ),
    ) as selected:
        assert selected == str(prompt_file)

    assert status_out
    assert callback_results
    reported = status_out[-1]
    status = reported.status if hasattr(reported, "status") else reported
    assert status is prefix.InjectionStatus.DISABLED
    assert callback_results[-1][0] is prefix.InjectionStatus.DISABLED


# ---------------------------------------------------------------------------
# SEC-NEG-05: signed baseline synchronization and attestation validation
# ---------------------------------------------------------------------------

EXPECTED_SHA256 = hashlib.sha256(DIGEST_BYTES).hexdigest()


def attestation_payload(
    *,
    build_trigger="push",
    signer=IDENTITY,
    runner="github-hosted",
    issuer=ISSUER,
    invocation=(
        "https://github.com/oahcom/AiMemoryBrainArchitecture/"
        "actions/runs/12345/attempts/1"
    ),
    source_digest=HEAD_SHA,
    sha256=EXPECTED_SHA256,
):
    return [{
        "verificationResult": {
            "signature": {
                "certificate": {
                    "buildSignerURI": signer,
                    "subjectAlternativeName": IDENTITY,
                    "buildTrigger": build_trigger,
                    "runnerEnvironment": runner,
                    "issuer": issuer,
                    "runInvocationURI": invocation,
                    "sourceRepositoryDigest": source_digest,
                }
            },
            "statement": {
                "subject": [{"digest": {"sha256": sha256}}]
            },
        }
    }]


def completed(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def install_sync_mocks(
    monkeypatch,
    *,
    version="gh version 2.102.0 (2026-01-01)",
    attestation=None,
    verify_returncode=0,
    compare_status="ahead",
    compare_returncode=0,
    read_bytes=DIGEST_BYTES,
):
    calls: list[tuple[list[str], float]] = []
    payload = attestation if attestation is not None else attestation_payload()

    def fake_read_digest(url):
        assert url
        return read_bytes

    def fake_run(command, timeout=...):
        command = list(command)
        calls.append((command, timeout))
        if command[1:2] == ["--version"]:
            return completed(stdout=version)
        if command[1:3] == ["attestation", "verify"]:
            if verify_returncode:
                return completed(verify_returncode, stderr="verification failed")
            return completed(stdout=json.dumps(payload))
        if command[1:2] == ["api"]:
            return completed(
                compare_returncode,
                stdout=json.dumps({"status": compare_status}),
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(sync, "_read_digest", fake_read_digest)
    monkeypatch.setattr(sync, "_run", fake_run)
    return calls


def test_sync_once_happy_path_and_required_cli_contract(tmp_path, monkeypatch):
    calls = install_sync_mocks(monkeypatch)
    dest = tmp_path / "baseline.md"

    assert sync.DEFAULT_GH_BIN == DEFAULT_GH_BIN
    assert sync.GH_MINIMUM_VERSION == (2, 102, 0)
    assert sync.EXPECTED_WORKFLOW_IDENTITY == IDENTITY
    assert sync.EXPECTED_ISSUER == ISSUER
    assert sync.sync_once(dest=str(dest), gh_bin=DEFAULT_GH_BIN) == 0
    assert dest.read_bytes().strip() == DIGEST_BYTES.strip()

    commands = [command for command, _ in calls]
    verify = next(c for c in commands if c[1:3] == ["attestation", "verify"])
    compare = next(c for c in commands if c[1:2] == ["api"])
    assert "--cert-identity" in verify
    assert verify[verify.index("--cert-identity") + 1] == IDENTITY
    assert "--source-ref" in verify
    assert verify[verify.index("--source-ref") + 1] == "refs/heads/main"
    assert "--deny-self-hosted-runners" in verify
    assert "--format" in verify
    assert verify[verify.index("--format") + 1] == "json"
    assert "--signer-workflow" not in verify
    assert compare[-1] == (
        f"repos/oahcom/AiMemoryBrainArchitecture/compare/{HEAD_SHA}...main"
    )


def test_sync_once_uses_cert_identity_not_signer_workflow(tmp_path, monkeypatch):
    calls = install_sync_mocks(monkeypatch)
    assert sync.sync_once(dest=str(tmp_path / "baseline"), gh_bin="gh") == 0
    verify = next(
        command for command, _ in calls
        if command[1:3] == ["attestation", "verify"]
    )
    assert "--cert-identity" in verify
    assert "--signer-workflow" not in verify


def test_sync_once_rejects_old_gh_version(tmp_path, monkeypatch):
    install_sync_mocks(monkeypatch, version="gh version 2.101.9")
    assert sync.sync_once(dest=str(tmp_path / "baseline"), gh_bin="gh") == 1


def test_sync_once_rejects_missing_gh(tmp_path, monkeypatch):
    def missing(command, timeout=...):
        raise FileNotFoundError("gh not found")

    monkeypatch.setattr(sync, "_read_digest", lambda url: DIGEST_BYTES)
    monkeypatch.setattr(sync, "_run", missing)
    assert sync.sync_once(dest=str(tmp_path / "baseline"), gh_bin="missing-gh") == 1


def test_sync_once_rejects_nonzero_attestation_verification(tmp_path, monkeypatch):
    install_sync_mocks(monkeypatch, verify_returncode=1)
    assert sync.sync_once(dest=str(tmp_path / "baseline"), gh_bin="gh") == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"build_trigger": "workflow_dispatch"},
        {"signer": "https://attacker.example/workflow"},
        {"runner": "self-hosted"},
        {"issuer": "https://attacker.example"},
        {
            "invocation":
                "https://github.com/attacker/repo/actions/runs/123/attempts/1"
        },
        {"sha256": "0" * 64},
        {"source_digest": "b" * 40},
    ],
    ids=[
        "wrong-build-trigger",
        "wrong-build-signer-uri",
        "wrong-runner-environment",
        "wrong-issuer",
        "bad-run-invocation-uri",
        "sha256-mismatch",
        "source-repository-digest-mismatch",
    ],
)
def test_sync_once_rejects_invalid_attestation_fields(
    tmp_path, monkeypatch, changes
):
    install_sync_mocks(
        monkeypatch,
        attestation=attestation_payload(**changes),
    )
    assert sync.sync_once(dest=str(tmp_path / "baseline"), gh_bin="gh") == 1


@pytest.mark.parametrize("status", ["diverged", "behind"])
def test_sync_once_rejects_non_fast_forward_compare_status(
    tmp_path, monkeypatch, status
):
    install_sync_mocks(monkeypatch, compare_status=status)
    assert sync.sync_once(dest=str(tmp_path / "baseline"), gh_bin="gh") == 1


def test_sync_once_rejects_compare_api_failure(tmp_path, monkeypatch):
    install_sync_mocks(monkeypatch, compare_returncode=1)
    assert sync.sync_once(dest=str(tmp_path / "baseline"), gh_bin="gh") == 1
