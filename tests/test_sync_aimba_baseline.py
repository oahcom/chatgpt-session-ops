"""Focused retry and durability tests for the baseline digest fetcher."""

from __future__ import annotations

import io
import os
import stat

import pytest

from scripts import sync_aimba_baseline as syncer


def test_sync_retries_two_timeouts_then_succeeds_and_fsyncs_parent(
    tmp_path, monkeypatch
):
    dest = tmp_path / "cache" / "baseline_digest.md"
    calls = []
    events = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    def flaky_urlopen(_request, timeout):
        calls.append(timeout)
        if len(calls) < 3:
            raise TimeoutError("temporary network timeout")
        return Response(b"# Valid baseline digest\n")

    real_replace = os.replace
    real_fsync = os.fsync

    def observed_replace(source, target):
        events.append("replace")
        return real_replace(source, target)

    def observed_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            events.append("directory-fsync")
        return real_fsync(fd)

    monkeypatch.setattr(syncer.urllib.request, "urlopen", flaky_urlopen)
    monkeypatch.setattr(syncer.time, "sleep", lambda delay: events.append(("sleep", delay)))
    monkeypatch.setattr(syncer.os, "replace", observed_replace)
    monkeypatch.setattr(syncer.os, "fsync", observed_fsync)

    assert syncer.sync_once(url="https://example.invalid/digest", dest=str(dest)) == 0
    assert calls == [15, 15, 15]
    assert ("sleep", 0.25) in events
    assert ("sleep", 0.5) in events
    assert events.index("replace") < events.index("directory-fsync")
    assert dest.read_text(encoding="utf-8") == "# Valid baseline digest\n"


def test_sync_does_not_retry_digest_validation_failure(tmp_path, monkeypatch):
    calls = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    def invalid_digest(_request, timeout):
        calls.append(timeout)
        return Response(b"invalid\x00digest")

    monkeypatch.setattr(syncer.urllib.request, "urlopen", invalid_digest)
    monkeypatch.setattr(syncer.time, "sleep", lambda _delay: pytest.fail("validation must not retry"))

    assert syncer.sync_once(
        url="https://example.invalid/digest",
        dest=str(tmp_path / "baseline_digest.md"),
    ) == 1
    assert calls == [15]


def test_sync_does_not_swallow_or_retry_validation_exception(tmp_path, monkeypatch):
    calls = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    def successful_fetch(_request, timeout):
        calls.append(timeout)
        return Response(b"valid-looking digest")

    def invalid_json_validation(_text):
        raise ValueError("invalid JSON digest")

    monkeypatch.setattr(syncer.urllib.request, "urlopen", successful_fetch)
    monkeypatch.setattr(syncer, "_is_safe_text", invalid_json_validation)
    monkeypatch.setattr(syncer.time, "sleep", lambda _delay: pytest.fail("validation must not retry"))

    with pytest.raises(ValueError, match="invalid JSON digest"):
        syncer.sync_once(
            url="https://example.invalid/digest",
            dest=str(tmp_path / "baseline_digest.md"),
        )
    assert calls == [15]


def test_sync_retries_only_transient_network_exceptions(tmp_path, monkeypatch):
    calls = []

    def permanent_error(_request, timeout):
        calls.append(timeout)
        raise ValueError("not a transient network failure")

    monkeypatch.setattr(syncer.urllib.request, "urlopen", permanent_error)
    monkeypatch.setattr(syncer.time, "sleep", lambda _delay: pytest.fail("must not retry"))

    with pytest.raises(ValueError, match="not a transient"):
        syncer.sync_once(
            url="https://example.invalid/digest",
            dest=str(tmp_path / "baseline_digest.md"),
        )
    assert calls == [15]


def _http_error(code):
    return syncer.urllib.error.HTTPError(
        "https://example.invalid/digest", code, "HTTP failure", {}, None
    )


def test_sync_does_not_retry_http_404(tmp_path, monkeypatch):
    calls = []
    error = _http_error(404)

    def not_found(_request, timeout):
        calls.append(timeout)
        raise error

    monkeypatch.setattr(syncer.urllib.request, "urlopen", not_found)
    monkeypatch.setattr(syncer.time, "sleep", lambda _delay: pytest.fail("404 must not retry"))
    dest = tmp_path / "baseline.md"
    with pytest.raises(syncer.urllib.error.HTTPError) as caught:
        syncer.sync_once(url="https://example.invalid/digest", dest=str(dest))
    assert caught.value is error
    assert calls == [15]
    assert not dest.exists()


@pytest.mark.parametrize("status", [503, 429])
def test_sync_retries_transient_http_errors_then_succeeds(status, tmp_path, monkeypatch):
    calls = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    def flaky_urlopen(_request, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            raise _http_error(status)
        return Response(b"# Valid baseline digest\n")

    monkeypatch.setattr(syncer.urllib.request, "urlopen", flaky_urlopen)
    monkeypatch.setattr(syncer.time, "sleep", lambda _delay: None)
    dest = tmp_path / "baseline.md"
    assert syncer.sync_once(url="https://example.invalid/digest", dest=str(dest)) == 0
    assert calls == [15, 15]
    assert dest.read_text(encoding="utf-8") == "# Valid baseline digest\n"


@pytest.mark.parametrize("status", [503, 429])
def test_sync_raises_last_http_error_after_four_attempts_without_writing(
    status, tmp_path, monkeypatch
):
    calls = []
    errors = []

    def persistently_unavailable(_request, timeout):
        calls.append(timeout)
        error = _http_error(status)
        errors.append(error)
        raise error

    monkeypatch.setattr(syncer.urllib.request, "urlopen", persistently_unavailable)
    monkeypatch.setattr(syncer.time, "sleep", lambda _delay: None)
    dest = tmp_path / "baseline.md"
    with pytest.raises(syncer.urllib.error.HTTPError) as caught:
        syncer.sync_once(url="https://example.invalid/digest", dest=str(dest))
    assert caught.value is errors[-1]
    assert calls == [15] * syncer.FETCH_ATTEMPTS
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


def test_sync_writes_relative_destination_filename(tmp_path, monkeypatch):
    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        syncer.urllib.request,
        "urlopen",
        lambda _request, timeout: Response(b"# Valid baseline digest\n"),
    )
    assert syncer.sync_once(url="https://example.invalid/digest", dest="baseline.md") == 0
    assert (tmp_path / "baseline.md").read_text(encoding="utf-8") == (
        "# Valid baseline digest\n"
    )
