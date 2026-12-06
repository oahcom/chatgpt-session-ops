"""Adversarial security regressions for baseline prefixing and synchronization.

These tests exercise the public fail-open prefixing API and the compact
attestation/install helpers directly. No deprecated result/status API is used.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import pwd
import stat
import subprocess
import tempfile
import time
import urllib.error
from pathlib import Path
from unittest import mock

import pytest

from scripts import baseline_prefix as bp
from scripts import sync_aimba_baseline as syncer


BODY = "original prompt body"
UID = os.geteuid()


def _write(path: Path, content: str = "# Trusted baseline\n", mode: int = 0o640):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def _configure_digest(monkeypatch, path):
    monkeypatch.delenv(bp.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(bp.ENV_REPO_BASELINES_DIR, raising=False)
    monkeypatch.setenv(bp.ENV_DIGEST_PATH, str(path))
    monkeypatch.delenv(bp.ENV_ALLOWED_UIDS, raising=False)


def _configure_layers(monkeypatch, global_path=None, repo_dir=None):
    monkeypatch.delenv(bp.ENV_DIGEST_PATH, raising=False)
    monkeypatch.delenv(bp.ENV_ALLOWED_UIDS, raising=False)
    if global_path is None:
        monkeypatch.delenv(bp.ENV_GLOBAL_PROMPT_PATH, raising=False)
    else:
        monkeypatch.setenv(bp.ENV_GLOBAL_PROMPT_PATH, str(global_path))
    if repo_dir is None:
        monkeypatch.delenv(bp.ENV_REPO_BASELINES_DIR, raising=False)
    else:
        monkeypatch.setenv(bp.ENV_REPO_BASELINES_DIR, str(repo_dir))


def _assert_warn(capsys, count=None):
    output = capsys.readouterr().err
    assert "WARN [baseline_prefix]:" in output
    if count is not None:
        assert output.count("WARN [baseline_prefix]:") == count
    return output


def _assert_no_warn(capsys):
    assert "WARN [baseline_prefix]:" not in capsys.readouterr().err


def _prefix(path, body=BODY, **kwargs):
    return bp.prepend_baseline_digest(body, digest_path=path, **kwargs)


def test_single_file_normal_path_and_anchored_idempotency(
    tmp_path, monkeypatch, capsys
):
    digest = _write(tmp_path / "digest.md")
    _configure_digest(monkeypatch, digest)

    first = _prefix(digest)
    assert first.startswith(bp.DIGEST_MARKER)
    assert first.endswith(BODY)
    assert _prefix(digest, first) == first
    _assert_no_warn(capsys)


def test_unconfigured_path_does_not_inject_or_warn(monkeypatch, capsys):
    monkeypatch.delenv(bp.ENV_DIGEST_PATH, raising=False)
    monkeypatch.delenv(bp.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(bp.ENV_REPO_BASELINES_DIR, raising=False)

    assert bp.prepend_baseline_digest(BODY) == BODY
    _assert_no_warn(capsys)


@pytest.mark.parametrize(
    "timestamp",
    [
        pytest.param(lambda now: now - 6 * 3600 - 10, id="expired"),
        pytest.param(lambda now: now + 301, id="future-skew"),
    ],
)
def test_single_file_rejects_stale_and_future_mtime(
    tmp_path, monkeypatch, capsys, timestamp
):
    digest = _write(tmp_path / "timestamp.md")
    value = timestamp(time.time())
    os.utime(digest, (value, value))
    _configure_digest(monkeypatch, digest)

    assert _prefix(digest) == BODY
    _assert_warn(capsys)


@pytest.mark.parametrize(
    "content",
    [
        "bad\x00text",
        "bad\x01text",
        "bad\u202etext",
    ],
)
def test_single_file_rejects_unsafe_text(
    tmp_path, monkeypatch, capsys, content
):
    digest = _write(tmp_path / "unsafe.md", content)
    _configure_digest(monkeypatch, digest)

    assert _prefix(digest) == BODY
    _assert_warn(capsys)


def test_single_file_rejects_digest_over_4096_bytes(
    tmp_path, monkeypatch, capsys
):
    digest = _write(tmp_path / "oversized.md", "A" * 4097)
    _configure_digest(monkeypatch, digest)

    assert _prefix(digest) == BODY
    _assert_warn(capsys)


def test_single_file_rejects_combined_character_limit(
    tmp_path, monkeypatch, capsys
):
    digest = _write(tmp_path / "digest.md", "baseline")
    _configure_digest(monkeypatch, digest)

    assert _prefix(digest, "B" * 100, max_total_chars=50) == "B" * 100
    _assert_warn(capsys)


def test_single_file_missing_path_fails_open(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "missing.md"
    _configure_digest(monkeypatch, missing)

    assert _prefix(missing) == BODY
    _assert_warn(capsys)


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="O_NOFOLLOW unavailable")
def test_single_file_rejects_symlink(tmp_path, monkeypatch, capsys):
    target = _write(tmp_path / "target.md")
    link = tmp_path / "link.md"
    link.symlink_to(target)
    _configure_digest(monkeypatch, link)

    assert _prefix(link) == BODY
    _assert_warn(capsys)


def test_single_file_rejects_directory(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "directory"
    directory.mkdir()
    _configure_digest(monkeypatch, directory)

    assert _prefix(directory) == BODY
    _assert_warn(capsys)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO unavailable")
def test_single_file_rejects_fifo_without_blocking(
    tmp_path, monkeypatch, capsys
):
    fifo = tmp_path / "baseline.fifo"
    os.mkfifo(fifo)
    _configure_digest(monkeypatch, fifo)

    started = time.monotonic()
    assert _prefix(fifo) == BODY
    assert time.monotonic() - started < 2
    _assert_warn(capsys)


@pytest.mark.parametrize("uids", [[True], [False], [-1]])
def test_explicit_invalid_allowed_uids_fail_closed(
    tmp_path, monkeypatch, capsys, uids
):
    digest = _write(tmp_path / "digest.md")
    _configure_digest(monkeypatch, digest)

    assert bp.prepend_baseline_digest(
        BODY, digest_path=digest, allowed_uids=uids
    ) == BODY
    _assert_warn(capsys)


def test_environment_allowed_uids_accepts_multiple_decimal_uids(
    tmp_path, monkeypatch, capsys
):
    digest = _write(tmp_path / "digest.md")
    monkeypatch.setenv(bp.ENV_ALLOWED_UIDS, f"{UID},0")
    _configure_digest(monkeypatch, digest)
    monkeypatch.setenv(bp.ENV_ALLOWED_UIDS, f"{UID},0")

    assert _prefix(digest) != BODY
    _assert_no_warn(capsys)


@pytest.mark.parametrize("value", ["invalid", "1,,2", "-1", "1,abc"])
def test_environment_allowed_uids_invalid_string_fails_closed(
    tmp_path, monkeypatch, capsys, value
):
    digest = _write(tmp_path / "digest.md")
    _configure_digest(monkeypatch, digest)
    monkeypatch.setenv(bp.ENV_ALLOWED_UIDS, value)

    assert _prefix(digest) == BODY
    _assert_warn(capsys)


def test_empty_allowed_uids_environment_uses_default(
    tmp_path, monkeypatch, capsys
):
    digest = _write(tmp_path / "digest.md")
    _configure_digest(monkeypatch, digest)
    monkeypatch.setenv(bp.ENV_ALLOWED_UIDS, "")

    assert _prefix(digest) != BODY
    _assert_no_warn(capsys)


def test_explicit_allowed_uids_override_invalid_environment(
    tmp_path, monkeypatch, capsys
):
    digest = _write(tmp_path / "digest.md")
    _configure_digest(monkeypatch, digest)
    monkeypatch.setenv(bp.ENV_ALLOWED_UIDS, "not-a-uid")

    assert bp.prepend_baseline_digest(
        BODY, digest_path=digest, allowed_uids=[UID]
    ) != BODY
    _assert_no_warn(capsys)


def test_default_trusted_uids_include_so_mcp(monkeypatch):
    monkeypatch.delenv(bp.ENV_ALLOWED_UIDS, raising=False)
    monkeypatch.setattr(bp.os, "geteuid", lambda: 1234)
    monkeypatch.setattr(
        bp.pwd, "getpwnam", lambda name: mock.Mock(pw_uid=2345)
    )

    assert bp._resolve_permitted_uids() == {0, 1234, 2345}


def test_default_trusted_uids_fall_back_when_so_mcp_missing(monkeypatch):
    monkeypatch.delenv(bp.ENV_ALLOWED_UIDS, raising=False)

    def missing(_name):
        raise KeyError("so-mcp")

    monkeypatch.setattr(bp.os, "geteuid", lambda: 1234)
    monkeypatch.setattr(bp.pwd, "getpwnam", missing)

    assert bp._resolve_permitted_uids() == {0, 1234}


@pytest.mark.parametrize("mode", [0o660, 0o646])
def test_single_file_rejects_group_or_world_writable(
    tmp_path, monkeypatch, capsys, mode
):
    digest = _write(tmp_path / "writable.md", mode=mode)
    _configure_digest(monkeypatch, digest)

    assert _prefix(digest) == BODY
    _assert_warn(capsys)


def test_maybe_prefixed_prompt_file_fchmod_failure_closes_and_cleans(
    tmp_path, monkeypatch
):
    digest = _write(tmp_path / "digest.md")
    _configure_digest(monkeypatch, digest)
    source = tmp_path / "prompt.txt"
    source.write_text(BODY, encoding="utf-8")

    real_mkstemp = tempfile.mkstemp
    created = {}

    def tracked_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created["fd"] = fd
        created["path"] = path
        return fd, path

    closed = []
    real_close = os.close

    def tracked_close(fd):
        if fd == created.get("fd"):
            closed.append(fd)
        return real_close(fd)

    def fail_fchmod(_fd, _mode):
        raise OSError("fchmod denied")

    monkeypatch.setattr(bp.tempfile, "mkstemp", tracked_mkstemp)
    monkeypatch.setattr(bp.os, "close", tracked_close)
    monkeypatch.setattr(bp.os, "fchmod", fail_fchmod)

    with pytest.raises(OSError, match="fchmod denied"):
        with bp.maybe_prefixed_prompt_file(source):
            pytest.fail("must not yield an insecure temporary file")

    assert closed == [created["fd"]]
    assert not os.path.exists(created["path"])


def test_repo_path_traversal_is_rejected(tmp_path, monkeypatch, capsys):
    repo_dir = tmp_path / "baselines"
    repo_dir.mkdir()
    _configure_layers(monkeypatch, repo_dir=repo_dir)

    assert bp.prepend_baseline_digest(
        BODY, repository="../escape"
    ) == BODY
    _assert_warn(capsys)


def test_repo_path_symlink_is_rejected(tmp_path, monkeypatch, capsys):
    repo_dir = tmp_path / "baselines"
    outside = _write(tmp_path / "outside" / bp.REPO_BASELINE_FILENAME)
    link_dir = repo_dir / "oahcom"
    link_dir.mkdir(parents=True)
    (link_dir / "demo").symlink_to(outside.parent, target_is_directory=True)
    _configure_layers(monkeypatch, repo_dir=repo_dir)

    assert bp.prepend_baseline_digest(
        BODY, repository="oahcom/demo"
    ) == BODY
    _assert_warn(capsys)


def test_global_prompt_symlink_is_rejected(tmp_path, monkeypatch, capsys):
    target = _write(tmp_path / "target.md")
    link = tmp_path / "global-link.md"
    link.symlink_to(target)
    _configure_layers(monkeypatch, global_path=link)

    assert bp.prepend_baseline_digest(BODY) == BODY
    _assert_warn(capsys)


def test_global_prompt_world_writable_is_rejected(
    tmp_path, monkeypatch, capsys
):
    global_file = _write(tmp_path / "global.md", mode=0o646)
    _configure_layers(monkeypatch, global_path=global_file)

    assert bp.prepend_baseline_digest(BODY) == BODY
    _assert_warn(capsys)


def test_global_prompt_untrusted_uid_is_rejected(
    tmp_path, monkeypatch, capsys
):
    global_file = _write(tmp_path / "global.md")
    _configure_layers(monkeypatch, global_path=global_file)
    monkeypatch.setenv(bp.ENV_ALLOWED_UIDS, "987654321")

    assert bp.prepend_baseline_digest(BODY) == BODY
    _assert_warn(capsys)


def test_stale_repo_layer_does_not_disable_valid_global_layer(
    tmp_path, monkeypatch, capsys
):
    global_file = _write(tmp_path / "global.md", "# Global baseline\n")
    repo_file = _write(
        tmp_path / "baselines/oahcom/demo/BASELINE_PROMPT.md",
        "# Stale repo baseline\n",
    )
    old = time.time() - 7 * 3600
    os.utime(repo_file, (old, old))
    _configure_layers(
        monkeypatch,
        global_path=global_file,
        repo_dir=repo_file.parents[2],
    )

    result = bp.prepend_baseline_digest(BODY, repository="oahcom/demo")
    assert bp.GLOBAL_MARKER in result
    assert "# Global baseline" in result
    assert "# Stale repo baseline" not in result
    _assert_warn(capsys, count=1)


def test_rejected_global_layer_does_not_disable_valid_repo_layer(
    tmp_path, monkeypatch, capsys
):
    global_target = _write(tmp_path / "global-target.md")
    global_link = tmp_path / "global-link.md"
    global_link.symlink_to(global_target)

    repo_file = _write(
        tmp_path / "baselines/oahcom/demo/BASELINE_PROMPT.md",
        "# Repo baseline\n",
    )
    _configure_layers(
        monkeypatch,
        global_path=global_link,
        repo_dir=repo_file.parents[2],
    )

    result = bp.prepend_baseline_digest(BODY, repository="oahcom/demo")
    assert bp.REPO_MARKER in result
    assert "# Repo baseline" in result
    assert result.endswith(BODY)
    _assert_warn(capsys, count=1)


def test_two_layer_combined_limit_fails_open_with_one_warning(
    tmp_path, monkeypatch, capsys
):
    global_file = _write(tmp_path / "global.md", "G" * 100)
    repo_file = _write(
        tmp_path / "baselines/oahcom/demo/BASELINE_PROMPT.md",
        "R" * 100,
    )
    _configure_layers(
        monkeypatch,
        global_path=global_file,
        repo_dir=repo_file.parents[2],
    )

    assert bp.prepend_baseline_digest(
        BODY,
        repository="oahcom/demo",
        max_total_chars=50,
    ) == BODY
    _assert_warn(capsys, count=1)


# ---------------------------------------------------------------------------
# Attestation, GitHub CLI, atomic installation, and service hardening.
# ---------------------------------------------------------------------------

def _valid_raw():
    return (
        b'{"format_version":1,"head_sha":"'
        + b"a" * 40
        + b'"}\n'
    )


def _valid_attestation(raw):
    head_sha = json.loads(raw.decode())["head_sha"]
    return [{
        "certificate": {
            "buildSignerURI": syncer.EXPECTED_WORKFLOW_IDENTITY,
            "subjectAlternativeName": syncer.EXPECTED_WORKFLOW_IDENTITY,
            "buildTrigger": "push",
            "runnerEnvironment": "github-hosted",
            "issuer": syncer.EXPECTED_ISSUER,
            "runInvocationURI": (
                "https://github.com/oahcom/AiMemoryBrainArchitecture/"
                "actions/runs/123/attempts/1"
            ),
            "sourceRepositoryDigest": head_sha,
        },
        "statement": {
            "subject": [{"digest": {"sha256": hashlib.sha256(raw).hexdigest()}}]
        },
    }]


def _mock_gh(monkeypatch, raw, *, attestation=None, compare="ahead",
             version="2.102.0", verify_exit=0, compare_exit=0):
    records = _valid_attestation(raw) if attestation is None else attestation
    commands = []

    def fake_run(command, **kwargs):
        commands.append(list(command))
        if "--version" in command:
            return subprocess.CompletedProcess(
                command, 0, stdout=f"gh version {version}\n", stderr=""
            )
        if "attestation" in command:
            return subprocess.CompletedProcess(
                command, verify_exit, stdout=json.dumps(records), stderr="verify error"
            )
        return subprocess.CompletedProcess(
            command, compare_exit, stdout=json.dumps({"status": compare}),
            stderr="compare error",
        )

    monkeypatch.setattr(syncer, "_run", fake_run)
    return commands


def _mock_fetch(monkeypatch, raw):
    monkeypatch.setattr(
        syncer.urllib.request,
        "urlopen",
        lambda request, timeout=15: io.BytesIO(raw),
    )


def test_sync_once_success_attestation_contract_and_installed_mode(
    tmp_path, monkeypatch
):
    raw = _valid_raw()
    commands = _mock_gh(monkeypatch, raw)
    _mock_fetch(monkeypatch, raw)
    destination = tmp_path / "installed" / "baseline.md"

    assert syncer.sync_once(
        url="https://example.test/digest",
        dest=str(destination),
        gh_bin="/usr/bin/gh",
    ) == 0
    assert destination.read_bytes() == raw
    assert stat.S_IMODE(destination.stat().st_mode) == 0o640

    verify = next(command for command in commands if "attestation" in command)
    assert verify[:3] == ["/usr/bin/gh", "attestation", "verify"]
    assert "--cert-identity" in verify
    assert syncer.EXPECTED_WORKFLOW_IDENTITY in verify
    assert verify[verify.index("--source-ref") + 1] == "refs/heads/main"
    assert "--deny-self-hosted-runners" in verify
    assert verify[verify.index("--format") + 1] == "json"
    assert "--signer-workflow" not in verify


@pytest.mark.parametrize("version", ["2.101.99", "2.100.0", "1.99.0"])
def test_sync_rejects_gh_below_minimum(tmp_path, monkeypatch, version):
    raw = _valid_raw()
    commands = _mock_gh(monkeypatch, raw, version=version)
    _mock_fetch(monkeypatch, raw)

    assert syncer.sync_once(dest=str(tmp_path / "digest")) == 1
    assert not any("attestation" in command for command in commands)
    assert not (tmp_path / "digest").exists()


def test_sync_rejects_missing_gh(tmp_path, monkeypatch):
    monkeypatch.setattr(
        syncer, "_run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("gh"))
    )
    _mock_fetch(monkeypatch, _valid_raw())

    assert syncer.sync_once(dest=str(tmp_path / "digest")) == 1
    assert not (tmp_path / "digest").exists()


def test_sync_rejects_nonzero_attestation_exit(tmp_path, monkeypatch):
    raw = _valid_raw()
    _mock_gh(monkeypatch, raw, verify_exit=1)
    _mock_fetch(monkeypatch, raw)

    assert syncer.sync_once(dest=str(tmp_path / "digest")) == 1
    assert not (tmp_path / "digest").exists()


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("buildSignerURI", "https://attacker.invalid/workflow"),
        ("subjectAlternativeName", ""),
        ("buildTrigger", "pull_request"),
        ("runnerEnvironment", "self-hosted"),
        ("issuer", "https://attacker.invalid"),
        ("runInvocationURI", "not-a-run-uri"),
        ("sourceRepositoryDigest", ""),
    ],
)
def test_attestation_rejects_invalid_certificate_fields(
    monkeypatch, field, bad_value
):
    raw = _valid_raw()
    record = _valid_attestation(raw)
    record[0]["certificate"][field] = bad_value
    _mock_gh(monkeypatch, raw, attestation=record)

    assert not syncer._verify_with_gh(
        "gh",
        "/tmp/subject",
        expected_sha256=hashlib.sha256(raw).hexdigest(),
        expected_head_sha="a" * 40,
    )


def test_attestation_rejects_missing_certificate_field(monkeypatch):
    raw = _valid_raw()
    record = _valid_attestation(raw)
    del record[0]["certificate"]["issuer"]
    _mock_gh(monkeypatch, raw, attestation=record)

    assert not syncer._verify_with_gh(
        "gh", "/tmp/subject",
        expected_sha256=hashlib.sha256(raw).hexdigest(),
        expected_head_sha="a" * 40,
    )


def test_attestation_rejects_mismatched_subject_digest(monkeypatch):
    raw = _valid_raw()
    record = _valid_attestation(raw)
    record[0]["statement"]["subject"][0]["digest"]["sha256"] = "0" * 64
    _mock_gh(monkeypatch, raw, attestation=record)

    assert not syncer._verify_with_gh(
        "gh", "/tmp/subject",
        expected_sha256=hashlib.sha256(raw).hexdigest(),
        expected_head_sha="a" * 40,
    )


def test_attestation_accepts_supported_nested_certificate_shape(monkeypatch):
    raw = _valid_raw()
    record = _valid_attestation(raw)[0]
    record["verificationResult"] = {
        "signature": {"certificate": record.pop("certificate")},
        "statement": record.pop("statement"),
    }
    _mock_gh(monkeypatch, raw, attestation=[record])

    assert syncer._verify_with_gh(
        "gh", "/tmp/subject",
        expected_sha256=hashlib.sha256(raw).hexdigest(),
        expected_head_sha="a" * 40,
    )


@pytest.mark.parametrize("status", ["diverged", "behind"])
def test_compare_rejects_non_ancestor_status(monkeypatch, status):
    commands = _mock_gh(monkeypatch, _valid_raw(), compare=status)

    assert not syncer._verify_commit_is_on_origin_main("gh", "a" * 40)
    compare = next(command for command in commands if "compare/" in " ".join(command))
    assert compare[-1].endswith("/compare/" + "a" * 40 + "...main")


def test_compare_api_failure_fails_closed(monkeypatch):
    _mock_gh(monkeypatch, _valid_raw(), compare_exit=1)
    assert not syncer._verify_commit_is_on_origin_main("gh", "a" * 40)


@pytest.mark.parametrize("sha", ["", "z" * 40, "a" * 39, "a" * 41, None])
def test_compare_rejects_invalid_sha_before_calling_gh(monkeypatch, sha):
    calls = []
    monkeypatch.setattr(syncer, "_run", lambda *a, **k: calls.append(a))
    assert not syncer._verify_commit_is_on_origin_main("gh", sha)
    assert calls == []


@pytest.mark.parametrize("failure", ["write", "flush", "fsync"])
def test_sync_temp_subject_failure_cleans_temp_file(
    tmp_path, monkeypatch, failure
):
    raw = _valid_raw()
    _mock_gh(monkeypatch, raw)
    _mock_fetch(monkeypatch, raw)
    created = {}

    class BrokenTemporary:
        def __init__(self, *args, **kwargs):
            fd, path = tempfile.mkstemp(dir=tmp_path)
            os.close(fd)
            created["path"] = path
            self.name = path
            self.file = open(path, "wb")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.file.close()

        def write(self, value):
            if failure == "write":
                raise OSError("write failed")
            return self.file.write(value)

        def flush(self):
            if failure == "flush":
                raise OSError("flush failed")
            return self.file.flush()

        def fileno(self):
            return self.file.fileno()

    real_fsync = syncer.os.fsync

    def maybe_fsync(fd):
        if failure == "fsync":
            raise OSError("fsync failed")
        return real_fsync(fd)

    monkeypatch.setattr(syncer.tempfile, "NamedTemporaryFile", BrokenTemporary)
    monkeypatch.setattr(syncer.os, "fsync", maybe_fsync)

    assert syncer.sync_once(dest=str(tmp_path / "destination")) == 1
    assert not os.path.exists(created["path"])
    assert not (tmp_path / "destination").exists()


def test_atomic_install_does_not_double_close_transferred_fd(
    tmp_path, monkeypatch
):
    real_fdopen = syncer.os.fdopen
    real_close = syncer.os.close
    real_open = syncer.os.open
    transferred = []
    closes = []
    directory_fds = set()

    def tracked_fdopen(fd, mode):
        transferred.append(fd)
        return real_fdopen(fd, mode)

    def tracked_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == os.fspath(tmp_path):
            directory_fds.add(fd)
        return fd

    def tracked_close(fd):
        if fd in transferred and fd not in directory_fds:
            closes.append(fd)
        directory_fds.discard(fd)
        return real_close(fd)

    monkeypatch.setattr(syncer.os, "fdopen", tracked_fdopen)
    monkeypatch.setattr(syncer.os, "open", tracked_open)
    monkeypatch.setattr(syncer.os, "close", tracked_close)

    destination = tmp_path / "baseline.md"
    syncer._atomic_install(str(destination), b"verified\n")

    assert len(transferred) == 1
    assert closes.count(transferred[0]) == 0
    assert destination.read_bytes() == b"verified\n"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o640


def test_atomic_install_fdopen_write_failure_does_not_double_close(
    tmp_path, monkeypatch
):
    real_fdopen = syncer.os.fdopen
    real_close = syncer.os.close
    transferred = []
    close_calls = []

    class BrokenWriter:
        def __init__(self, fd):
            self.fd = fd

        def __enter__(self):
            return self

        def __exit__(self, *args):
            real_close(self.fd)
            return False

        def write(self, _content):
            raise OSError("write failed")

        def flush(self):
            pass

        def fileno(self):
            return self.fd

    def tracked_fdopen(fd, mode):
        transferred.append(fd)
        return BrokenWriter(fd)

    def tracked_close(fd):
        if fd in transferred:
            close_calls.append(fd)
        return real_close(fd)

    monkeypatch.setattr(syncer.os, "fdopen", tracked_fdopen)
    monkeypatch.setattr(syncer.os, "close", tracked_close)

    with pytest.raises(OSError, match="write failed"):
        syncer._atomic_install(str(tmp_path / "baseline.md"), b"data")

    assert len(transferred) == 1
    assert close_calls == []
    assert list(tmp_path.iterdir()) == []


def test_systemd_service_contains_all_hardening_directives():
    service = (
        Path(__file__).resolve().parents[1]
        / "deploy"
        / "aimba-baseline-sync.service"
    )
    content = service.read_text(encoding="utf-8")

    required = (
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
    )
    for directive in required:
        assert directive in content
