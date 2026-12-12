import hashlib
import io
import json
import os
import stat
import subprocess
import urllib.error
import urllib.request

import pytest

from scripts import sync_aimba_baseline as syncer


def _valid_payload():
    return (
        b'{"format_version": 1, "head_sha": "'
        + b"a" * 40
        + b'"}\n'
    )


def _mock_verification(monkeypatch, raw):
    payload = json.loads(raw.decode("utf-8"))
    head_sha = payload["head_sha"]
    digest = hashlib.sha256(raw).hexdigest()

    certificate = {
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
    }
    attestation = [
        {
            "certificate": certificate,
            "statement": {
                "subject": [
                    {
                        "digest": {
                            "sha256": digest,
                        }
                    }
                ]
            },
        }
    ]

    def fake_run(command, **kwargs):
        if "--version" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="gh version 2.102.0\n",
                stderr="",
            )
        if "attestation" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(attestation),
                stderr="",
            )
        return subprocess.CompletedProcess(
            command,
            0,
            stdout='{"status":"ahead"}',
            stderr="",
        )

    monkeypatch.setattr(syncer, "_run", fake_run)


def _install_response(monkeypatch, raw):
    def fake_urlopen(request, timeout=15):
        return io.BytesIO(raw)

    monkeypatch.setattr(syncer.urllib.request, "urlopen", fake_urlopen)


def test_sync_retries_two_timeouts_then_succeeds_and_fsyncs_parent(
    monkeypatch, tmp_path
):
    raw = _valid_payload()
    _mock_verification(monkeypatch, raw)

    calls = []
    sleeps = []
    events = []

    def fake_urlopen(request, timeout=15):
        calls.append(timeout)
        if len(calls) < 3:
            raise TimeoutError("temporary timeout")
        return io.BytesIO(raw)

    monkeypatch.setattr(syncer.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(syncer.time, "sleep", lambda delay: sleeps.append(delay))

    real_replace = syncer.os.replace
    real_fsync = syncer.os.fsync

    def tracked_replace(source, destination):
        events.append(("replace", source, destination))
        return real_replace(source, destination)

    def tracked_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            events.append(("directory_fsync", fd))
        return real_fsync(fd)

    monkeypatch.setattr(syncer.os, "replace", tracked_replace)
    monkeypatch.setattr(syncer.os, "fsync", tracked_fsync)

    dest = tmp_path / "baseline.md"
    assert syncer.sync_once(url="https://example.test/digest", dest=str(dest)) == 0

    assert calls == [15, 15, 15]
    assert sleeps == [0.25, 0.5]
    assert dest.read_bytes() == raw
    assert [event[0] for event in events] == ["replace", "directory_fsync"]


def test_sync_does_not_retry_digest_validation_failure(monkeypatch, tmp_path):
    raw = b"invalid\x00digest"
    _mock_verification(monkeypatch, _valid_payload())

    calls = []
    sleeps = []

    def fake_urlopen(request, timeout=15):
        calls.append(timeout)
        return io.BytesIO(raw)

    monkeypatch.setattr(syncer.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(syncer.time, "sleep", lambda delay: sleeps.append(delay))

    dest = tmp_path / "baseline.md"
    assert syncer.sync_once(url="https://example.test/digest", dest=str(dest)) == 1

    assert calls == [15]
    assert sleeps == []
    assert not dest.exists()


def test_sync_does_not_swallow_or_retry_validation_exception(
    monkeypatch, tmp_path
):
    raw = _valid_payload()
    _mock_verification(monkeypatch, raw)

    calls = []
    sleeps = []

    def fake_urlopen(request, timeout=15):
        calls.append(timeout)
        return io.BytesIO(raw)

    def invalid_text(_value):
        raise ValueError("invalid JSON digest")

    monkeypatch.setattr(syncer.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(syncer, "_is_safe_text", invalid_text)
    monkeypatch.setattr(syncer.time, "sleep", lambda delay: sleeps.append(delay))

    dest = tmp_path / "baseline.md"
    with pytest.raises(ValueError, match="invalid JSON digest"):
        syncer.sync_once(url="https://example.test/digest", dest=str(dest))

    assert calls == [15]
    assert sleeps == []
    assert not dest.exists()


@pytest.mark.parametrize(
    "exception",
    [
        urllib.error.URLError("temporary network error"),
        TimeoutError("temporary timeout"),
        ConnectionResetError("connection reset"),
        OSError("temporary I/O error"),
    ],
)
def test_sync_retries_only_transient_network_exceptions(
    monkeypatch, tmp_path, exception
):
    raw = _valid_payload()
    _mock_verification(monkeypatch, raw)

    calls = []
    sleeps = []

    def fake_urlopen(request, timeout=15):
        calls.append(timeout)
        if len(calls) == 1:
            raise exception
        return io.BytesIO(raw)

    monkeypatch.setattr(syncer.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(syncer.time, "sleep", lambda delay: sleeps.append(delay))

    dest = tmp_path / "baseline.md"
    assert syncer.sync_once(url="https://example.test/digest", dest=str(dest)) == 0

    assert calls == [15, 15]
    assert sleeps == [0.25]
    assert dest.read_bytes() == raw


def test_sync_does_not_retry_http_404(monkeypatch, tmp_path):
    raw = _valid_payload()
    _mock_verification(monkeypatch, raw)

    calls = []
    sleeps = []
    error = urllib.error.HTTPError(
        "https://example.test/digest",
        404,
        "Not Found",
        hdrs=None,
        fp=None,
    )

    def fake_urlopen(request, timeout=15):
        calls.append(timeout)
        raise error

    monkeypatch.setattr(syncer.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(syncer.time, "sleep", lambda delay: sleeps.append(delay))

    dest = tmp_path / "baseline.md"
    with pytest.raises(urllib.error.HTTPError) as raised:
        syncer.sync_once(url="https://example.test/digest", dest=str(dest))

    assert raised.value is error
    assert calls == [15]
    assert sleeps == []
    assert not dest.exists()


@pytest.mark.parametrize("status", [503, 429])
def test_sync_retries_transient_http_errors_then_succeeds(
    monkeypatch, tmp_path, status
):
    raw = _valid_payload()
    _mock_verification(monkeypatch, raw)

    calls = []
    sleeps = []

    def fake_urlopen(request, timeout=15):
        calls.append(timeout)
        if len(calls) == 1:
            raise urllib.error.HTTPError(
                "https://example.test/digest",
                status,
                "Temporary HTTP error",
                hdrs=None,
                fp=None,
            )
        return io.BytesIO(raw)

    monkeypatch.setattr(syncer.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(syncer.time, "sleep", lambda delay: sleeps.append(delay))

    dest = tmp_path / "baseline.md"
    assert syncer.sync_once(url="https://example.test/digest", dest=str(dest)) == 0

    assert calls == [15, 15]
    assert sleeps == [0.25]
    assert dest.read_bytes() == raw


def test_sync_raises_last_http_error_after_four_attempts_without_writing(
    monkeypatch, tmp_path
):
    raw = _valid_payload()
    _mock_verification(monkeypatch, raw)

    calls = []
    sleeps = []
    errors = []

    def fake_urlopen(request, timeout=15):
        calls.append(timeout)
        error = urllib.error.HTTPError(
            "https://example.test/digest",
            503 if len(calls) % 2 else 429,
            "Temporary HTTP error",
            hdrs=None,
            fp=None,
        )
        errors.append(error)
        raise error

    monkeypatch.setattr(syncer.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(syncer.time, "sleep", lambda delay: sleeps.append(delay))

    dest = tmp_path / "baseline.md"
    with pytest.raises(urllib.error.HTTPError) as raised:
        syncer.sync_once(url="https://example.test/digest", dest=str(dest))

    assert raised.value is errors[-1]
    assert calls == [15, 15, 15, 15]
    assert sleeps == [0.25, 0.5, 1.0]
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


def test_sync_writes_relative_destination_filename(monkeypatch, tmp_path):
    raw = _valid_payload()
    _mock_verification(monkeypatch, raw)
    _install_response(monkeypatch, raw)
    monkeypatch.chdir(tmp_path)

    assert syncer.sync_once(
        url="https://example.test/digest",
        dest="baseline.md",
    ) == 0

    dest = tmp_path / "baseline.md"
    assert dest.read_bytes() == raw


def test_attestation_record_matches_boundaries():
    sha256 = "a" * 64
    head_sha = "b" * 40
    valid_cert = {
        "buildSignerURI": syncer.EXPECTED_WORKFLOW_IDENTITY,
        "subjectAlternativeName": syncer.EXPECTED_WORKFLOW_IDENTITY,
        "buildTrigger": "push",
        "runnerEnvironment": "github-hosted",
        "issuer": syncer.EXPECTED_ISSUER,
        "runInvocationURI": (
            "https://github.com/oahcom/AiMemoryBrainArchitecture/"
            "actions/runs/12345/attempts/1"
        ),
        "sourceRepositoryDigest": head_sha.upper(),
    }
    valid_stmt = {"subject": [{"digest": {"sha256": sha256}}]}

    assert syncer._attestation_record_matches(
        {"certificate": valid_cert, "statement": valid_stmt},
        expected_sha256=sha256,
        expected_head_sha=head_sha,
    )
    bad_runner = {**valid_cert, "runnerEnvironment": "self-hosted"}
    assert not syncer._attestation_record_matches(
        {"certificate": bad_runner, "statement": valid_stmt},
        expected_sha256=sha256,
        expected_head_sha=head_sha,
    )
    bad_uri = {**valid_cert, "runInvocationURI": "https://evil.example/runs/1"}
    assert not syncer._attestation_record_matches(
        {"certificate": bad_uri, "statement": valid_stmt},
        expected_sha256=sha256,
        expected_head_sha=head_sha,
    )
    assert not syncer._attestation_record_matches(
        {"certificate": valid_cert, "statement": {"subject": [{"digest": {"sha256": "c" * 64}}]}},
        expected_sha256=sha256,
        expected_head_sha=head_sha,
    )
