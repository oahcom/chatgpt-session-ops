from __future__ import annotations

import hashlib
import importlib
import json
import os
import stat
import time
from pathlib import Path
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


@pytest.mark.parametrize("allowed_uids", [[True], [False], [-1]])
def test_invalid_explicit_allowed_uids_fail_closed(
    tmp_path, allowed_uids
):
    digest = write_digest(tmp_path / "digest.md")
    result = result_for(digest, allowed_uids=allowed_uids)
    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)

    permitted, error = prefix._resolve_permitted_uids(allowed_uids)
    assert permitted is None
    assert error == "allowed_uids contains an invalid UID"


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


def test_maybe_prefixed_prompt_file_closes_fd_when_fchmod_fails(
    tmp_path, monkeypatch
):
    digest = write_digest(tmp_path / "digest.md")
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Inspect this repository.\n", encoding="utf-8")
    monkeypatch.setenv("AIMBA_BASELINE_DIGEST_PATH", str(digest))

    real_mkstemp = prefix.tempfile.mkstemp
    real_close = os.close
    created = {}
    closed = []

    def tracked_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created["fd"] = fd
        created["path"] = path
        return fd, path

    def tracked_close(fd):
        if fd == created.get("fd"):
            closed.append(fd)
        return real_close(fd)

    def fail_fchmod(fd, mode):
        raise OSError("simulated fchmod failure")

    monkeypatch.setattr(prefix.tempfile, "mkstemp", tracked_mkstemp)
    monkeypatch.setattr(prefix.os, "close", tracked_close)
    monkeypatch.setattr(prefix.os, "fchmod", fail_fchmod)

    with pytest.raises(OSError, match="simulated fchmod failure"):
        with prefix.maybe_prefixed_prompt_file(str(prompt_file)):
            pass

    assert closed == [created["fd"]]
    assert not os.path.exists(created["path"])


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


@pytest.mark.parametrize("source_digest", [None, ""])
def test_sync_once_rejects_missing_or_empty_source_repository_digest(
    tmp_path, monkeypatch, source_digest
):
    install_sync_mocks(
        monkeypatch,
        attestation=attestation_payload(source_digest=source_digest),
    )
    assert sync.sync_once(dest=str(tmp_path / "baseline"), gh_bin="gh") == 1


def test_sync_once_rejects_missing_source_repository_digest_key(
    tmp_path, monkeypatch
):
    payload = attestation_payload()
    del payload[0]["verificationResult"]["signature"]["certificate"][
        "sourceRepositoryDigest"
    ]
    install_sync_mocks(monkeypatch, attestation=payload)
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


@pytest.mark.parametrize(
    "head_sha",
    ["../main", "", "not-a-sha"],
)
def test_origin_main_verification_rejects_invalid_sha_before_running_gh(
    monkeypatch, head_sha
):
    def unexpected_run(*args, **kwargs):
        pytest.fail("gh must not execute for an invalid commit SHA")

    monkeypatch.setattr(sync, "_run", unexpected_run)
    assert sync._verify_commit_is_on_origin_main("gh", head_sha) is False


@pytest.mark.parametrize("failure_stage", ["write", "flush", "fsync"])
def test_sync_once_unlinks_temporary_attestation_file_on_write_failure(
    tmp_path, monkeypatch, failure_stage
):
    install_sync_mocks(monkeypatch)
    real_named_temporary_file = sync.tempfile.NamedTemporaryFile
    created = {}

    class FailingTemporaryFile:
        def __init__(self, temporary):
            self.temporary = temporary
            self.name = temporary.name
            created["path"] = self.name

        def __enter__(self):
            self.temporary.__enter__()
            return self

        def __exit__(self, *args):
            return self.temporary.__exit__(*args)

        def write(self, data):
            if failure_stage == "write":
                raise OSError("simulated temporary file write failure")
            return self.temporary.write(data)

        def flush(self):
            if failure_stage == "flush":
                raise OSError("simulated temporary file flush failure")
            return self.temporary.flush()

        def fileno(self):
            return self.temporary.fileno()

    def tracked_named_temporary_file(*args, **kwargs):
        return FailingTemporaryFile(
            real_named_temporary_file(*args, **kwargs)
        )

    monkeypatch.setattr(
        sync.tempfile,
        "NamedTemporaryFile",
        tracked_named_temporary_file,
    )

    if failure_stage == "fsync":
        def failing_fsync(fd):
            raise OSError("simulated temporary file fsync failure")

        monkeypatch.setattr(sync.os, "fsync", failing_fsync)

    assert sync.sync_once(
        dest=str(tmp_path / "baseline.md"),
        gh_bin=DEFAULT_GH_BIN,
    ) == 1
    assert "path" in created
    assert not os.path.exists(created["path"])


def test_baseline_sync_systemd_service_security_contract():
    service_path = (
        Path(__file__).resolve().parents[1]
        / "deploy"
        / "aimba-baseline-sync.service"
    )
    service = service_path.read_text(encoding="utf-8")

    required_directives = [
        "User=so-mcp",
        "Group=chatgpt-sender",
        "UMask=0027",
        "EnvironmentFile=-/etc/default/aimba-baseline-sync",
        "ExecStart=/usr/bin/python3 /srv/chatgpt-session-ops/scripts/sync_aimba_baseline.py",
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "ProtectSystem=strict",
        "ProtectHome=true",
        "ReadWritePaths=/var/lib/aimba",
    ]
    for directive in required_directives:
        assert directive in service.splitlines(), directive

    assert "/home/ubuntu" not in service
    assert ".local/bin/gh" not in service


@pytest.mark.parametrize(
    "failure_stage",
    ["replace", "file-fsync", "directory-fsync"],
)
def test_atomic_install_failure_does_not_double_close_adopted_fd(
    tmp_path, monkeypatch, failure_stage
):
    real_mkstemp = sync.tempfile.mkstemp
    real_close = os.close
    real_fsync = os.fsync
    real_replace = os.replace
    created = {}
    close_calls = []
    directory_fds = []
    fsync_calls = []

    def tracked_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created["fd"] = fd
        created["path"] = path
        return fd, path

    def tracked_close(fd):
        if fd == created.get("fd") or fd in directory_fds:
            close_calls.append(fd)
        return real_close(fd)

    real_open = os.open

    def tracked_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(tmp_path):
            directory_fds.append(fd)
        return fd

    def failing_fsync(fd):
        fsync_calls.append(fd)
        if failure_stage == "file-fsync" and len(fsync_calls) == 1:
            raise OSError("simulated file fsync failure")
        if failure_stage == "directory-fsync" and len(fsync_calls) == 2:
            raise OSError("simulated directory fsync failure")
        return real_fsync(fd)

    def failing_replace(source, destination):
        if failure_stage == "replace":
            raise OSError("simulated replace failure")
        return real_replace(source, destination)

    monkeypatch.setattr(sync.tempfile, "mkstemp", tracked_mkstemp)
    monkeypatch.setattr(sync.os, "close", tracked_close)
    monkeypatch.setattr(sync.os, "open", tracked_open)
    monkeypatch.setattr(sync.os, "fsync", failing_fsync)
    monkeypatch.setattr(sync.os, "replace", failing_replace)

    destination = tmp_path / "baseline.md"
    with pytest.raises(OSError):
        sync._atomic_install(str(destination), b"verified baseline\n")

    if failure_stage == "directory-fsync":
        assert len(directory_fds) == 1
        assert close_calls == directory_fds
    else:
        assert close_calls == []
    assert not os.path.exists(created["path"])
    assert list(tmp_path.glob(".baseline_digest.")) == []
    if failure_stage == "directory-fsync":
        assert destination.read_bytes() == b"verified baseline\n"
    else:
        assert not destination.exists()

# SEC-MULTI-LAYER-BASELINE-REGRESSION-TESTS
#
# These cases exercise the structured status path used by the two-layer
# baseline loader. Environment fallbacks are cleared so each test controls
# exactly which layers are configured.

def multi_layer_result(
    *,
    text="Please inspect the repository.",
    repository=None,
    global_prompt_path=None,
    repo_baselines_dir=None,
    max_total_chars=32768,
    ttl_seconds=prefix.DEFAULT_TTL_SECONDS,
    allowed_uids=None,
):
    return prefix.prepend_baseline_digest_result(
        text,
        repository=repository,
        global_prompt_path=global_prompt_path,
        repo_baselines_dir=repo_baselines_dir,
        max_total_chars=max_total_chars,
        ttl_seconds=ttl_seconds,
        allowed_uids=allowed_uids,
    )


def clear_multi_layer_environment(monkeypatch):
    monkeypatch.delenv(prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(prefix.ENV_REPO_BASELINES_DIR, raising=False)
    monkeypatch.delenv(prefix.ENV_DIGEST_PATH, raising=False)


def write_repo_prompt(root, content=DIGEST_TEXT, *, age=0, mode=0o640):
    destination = root / "owner" / "repo" / prefix.REPO_BASELINE_FILENAME
    destination.parent.mkdir(parents=True, exist_ok=True)
    return write_digest(destination, content, age=age, mode=mode)


def test_multi_layer_repository_traversal_is_security_rejected(
    tmp_path, monkeypatch, capsys
):
    clear_multi_layer_environment(monkeypatch)
    result = multi_layer_result(
        repository="../etc/passwd",
        repo_baselines_dir=str(tmp_path),
    )

    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)
    assert result.text == "Please inspect the repository."
    assert "SECURITY_REJECTED" in capsys.readouterr().err


def test_multi_layer_repository_symlink_is_security_rejected(
    tmp_path, monkeypatch
):
    clear_multi_layer_environment(monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    write_digest(outside / prefix.REPO_BASELINE_FILENAME)

    baselines = tmp_path / "baselines"
    baselines.mkdir()
    (baselines / "owner").symlink_to(outside, target_is_directory=True)

    result = multi_layer_result(
        repository="owner/repo",
        repo_baselines_dir=str(baselines),
    )

    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)
    assert result.text == "Please inspect the repository."


def test_multi_layer_global_symlink_is_security_rejected(
    tmp_path, monkeypatch
):
    clear_multi_layer_environment(monkeypatch)
    target = write_digest(tmp_path / "target.md")
    link = tmp_path / "global.md"
    link.symlink_to(target)

    result = multi_layer_result(global_prompt_path=str(link))

    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)
    assert result.text == "Please inspect the repository."


def test_multi_layer_global_world_writable_file_is_security_rejected(
    tmp_path, monkeypatch
):
    clear_multi_layer_environment(monkeypatch)
    global_prompt = write_digest(
        tmp_path / "global.md",
        mode=0o602,
    )

    result = multi_layer_result(
        global_prompt_path=str(global_prompt),
    )

    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)
    assert result.text == "Please inspect the repository."


def test_multi_layer_global_untrusted_owner_is_security_rejected(
    tmp_path, monkeypatch
):
    clear_multi_layer_environment(monkeypatch)
    global_prompt = write_digest(tmp_path / "global.md")

    monkeypatch.setattr(
        prefix.os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o640,
            st_uid=999999,
            st_size=len(DIGEST_BYTES),
            st_mtime=time.time(),
        ),
    )

    result = multi_layer_result(
        global_prompt_path=str(global_prompt),
        allowed_uids=[os.geteuid()],
    )

    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)
    assert result.text == "Please inspect the repository."


def test_multi_layer_repository_stale_digest_preserves_stale_status(
    tmp_path, monkeypatch
):
    clear_multi_layer_environment(monkeypatch)
    baselines = tmp_path / "baselines"
    baselines.mkdir()
    write_repo_prompt(baselines, age=21601)

    result = multi_layer_result(
        repository="owner/repo",
        repo_baselines_dir=str(baselines),
        ttl_seconds=21600,
    )

    assert_status(result, prefix.InjectionStatus.STALE)
    assert result.text == "Please inspect the repository."


def test_multi_layer_security_rejection_takes_precedence_over_stale_layer(
    tmp_path, monkeypatch
):
    clear_multi_layer_environment(monkeypatch)
    global_prompt = write_digest(
        tmp_path / "global.md",
        mode=0o602,
    )
    baselines = tmp_path / "baselines"
    baselines.mkdir()
    write_repo_prompt(baselines, age=21601)

    result = multi_layer_result(
        repository="owner/repo",
        global_prompt_path=str(global_prompt),
        repo_baselines_dir=str(baselines),
        ttl_seconds=21600,
    )

    assert_status(result, prefix.InjectionStatus.SECURITY_REJECTED)
    assert result.text == "Please inspect the repository."


def test_multi_layer_valid_repository_survives_global_layer_rejection(
    tmp_path, monkeypatch, capsys
):
    clear_multi_layer_environment(monkeypatch)
    global_prompt = write_digest(
        tmp_path / "global.md",
        mode=0o602,
    )
    baselines = tmp_path / "baselines"
    baselines.mkdir()
    write_repo_prompt(baselines)

    result = multi_layer_result(
        repository="owner/repo",
        global_prompt_path=str(global_prompt),
        repo_baselines_dir=str(baselines),
    )

    assert_status(result, prefix.InjectionStatus.INJECTED)
    assert "<!-- SO_MCP_REPO_BASELINE:" in result.text
    assert "Please inspect the repository." in result.text
    warnings = capsys.readouterr().err
    assert warnings.count("WARN [baseline_prefix]:") == 1
    assert "SECURITY_REJECTED" in warnings


def test_multi_layer_no_applicable_layer_is_disabled(
    tmp_path, monkeypatch
):
    clear_multi_layer_environment(monkeypatch)
    baselines = tmp_path / "baselines"
    baselines.mkdir()

    result = multi_layer_result(
        repository=None,
        repo_baselines_dir=str(baselines),
    )

    assert_status(result, prefix.InjectionStatus.DISABLED)
    assert result.text == "Please inspect the repository."


def test_multi_layer_combined_size_failure_warns_exactly_once(
    tmp_path, monkeypatch, capsys
):
    clear_multi_layer_environment(monkeypatch)
    global_prompt = write_digest(tmp_path / "global.md")
    baselines = tmp_path / "baselines"
    baselines.mkdir()
    write_repo_prompt(baselines)

    result = multi_layer_result(
        repository="owner/repo",
        global_prompt_path=str(global_prompt),
        repo_baselines_dir=str(baselines),
        max_total_chars=80,
    )

    assert_status(result, prefix.InjectionStatus.VERIFICATION_FAILED)
    assert result.text == "Please inspect the repository."
    warnings = capsys.readouterr().err
    assert warnings.count("WARN [baseline_prefix]:") == 1
    assert "VERIFICATION_FAILED" in warnings
