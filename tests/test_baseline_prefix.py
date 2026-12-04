import concurrent.futures
import inspect
import os
import stat
import threading
import time
from pathlib import Path

from scripts import baseline_prefix, chatgpt_send


def test_prepend_disabled_when_env_unset(monkeypatch):
    monkeypatch.delenv(baseline_prefix.ENV_DIGEST_PATH, raising=False)
    assert baseline_prefix.prepend_baseline_digest("hello world") == "hello world"


def test_prepend_success_and_idempotent(tmp_path, monkeypatch):
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# Main Baseline\n- 6 gates\n", encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))
    out = baseline_prefix.prepend_baseline_digest("task body")
    assert out.startswith(baseline_prefix.DIGEST_MARKER)
    assert "# Main Baseline" in out
    assert out.endswith("task body")
    assert baseline_prefix.prepend_baseline_digest(out) == out


def test_h1_spoofed_marker_in_body_or_incomplete_still_injects(tmp_path, monkeypatch):
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# Real Baseline\n", encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))

    mid = "user text\n<!-- AIMBA_BASELINE_DIGEST: fake -->\nmore text"
    out_mid = baseline_prefix.prepend_baseline_digest(mid)
    assert out_mid.startswith(baseline_prefix.DIGEST_MARKER)
    assert "# Real Baseline" in out_mid
    assert out_mid.endswith(mid)

    incomplete = "<!-- AIMBA_BASELINE_DIGEST: no-close-tag\nbody"
    out_inc = baseline_prefix.prepend_baseline_digest(incomplete)
    assert out_inc.startswith(baseline_prefix.DIGEST_MARKER)
    assert "# Real Baseline" in out_inc
    assert out_inc.endswith(incomplete)


def test_h2_future_mtime_fails_open(tmp_path, monkeypatch):
    future = tmp_path / "future.md"
    future.write_text("# Future Baseline\n", encoding="utf-8")
    fut_ts = time.time() + 3600 * 24 * 30
    os.utime(future, (fut_ts, fut_ts))
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(future))
    assert baseline_prefix.prepend_baseline_digest("hello") == "hello"


def test_prepend_fail_open_on_missing_stale_corrupt_or_oversized(tmp_path, monkeypatch):
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(tmp_path / "missing.md"))
    assert baseline_prefix.prepend_baseline_digest("hello") == "hello"

    stale = tmp_path / "stale.md"
    stale.write_text("ok digest", encoding="utf-8")
    old = time.time() - (7 * 3600)
    os.utime(stale, (old, old))
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(stale))
    assert baseline_prefix.prepend_baseline_digest("hello") == "hello"

    bad = tmp_path / "bad.md"
    bad.write_text("bad\x00text", encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(bad))
    assert baseline_prefix.prepend_baseline_digest("hello") == "hello"

    good = tmp_path / "good.md"
    good.write_text("A" * 200, encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(good))
    assert baseline_prefix.prepend_baseline_digest("B" * 300, max_total_chars=350) == "B" * 300


def test_maybe_prefixed_prompt_file_preserves_comment_only_and_missing_file(tmp_path, monkeypatch):
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# Baseline\n", encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))

    comment_only = tmp_path / "comments.txt"
    comment_only.write_text("# only comments\n# still comments\n", encoding="utf-8")
    with baseline_prefix.maybe_prefixed_prompt_file(str(comment_only), validator=chatgpt_send.validate_prompt_text) as p:
        assert p == str(comment_only)

    missing = str(tmp_path / "does_not_exist.txt")
    with baseline_prefix.maybe_prefixed_prompt_file(missing, validator=chatgpt_send.validate_prompt_text) as p:
        assert p == missing


def test_multibyte_utf8_byte_limit_fails_open(tmp_path, monkeypatch):
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# 基线摘要\n" + "中" * 500, encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))
    body = "😀" * 32600
    assert baseline_prefix.prepend_baseline_digest(body, max_total_chars=32768) == body


def test_multithreaded_concurrent_temp_files_are_isolated_and_cleaned(tmp_path, monkeypatch):
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# Baseline\n", encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))
    src = tmp_path / "shared.txt"
    src.write_text("prompt body\n", encoding="utf-8")

    barrier = threading.Barrier(16)
    active_lock = threading.Lock()
    peak_active = set()

    def worker(_i):
        with baseline_prefix.maybe_prefixed_prompt_file(str(src), validator=chatgpt_send.validate_prompt_text) as p:
            assert p != str(src)
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
            txt = Path(p).read_text(encoding="utf-8")
            assert txt.startswith(baseline_prefix.DIGEST_MARKER)
            assert txt.endswith("prompt body\n")
            with active_lock:
                peak_active.add(p)
            # Synchronize all 16 threads so all 16 temp files exist concurrently on disk
            barrier.wait(timeout=10)
            assert os.path.exists(p)
            return p

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        paths = list(pool.map(worker, range(16)))

    assert len(set(paths)) == 16
    assert len(peak_active) == 16
    assert all(not os.path.exists(p) for p in paths)


def test_sync_preserves_existing_digest_on_error(tmp_path, monkeypatch):
    from scripts import sync_aimba_baseline

    dest = tmp_path / "baseline_digest.md"
    dest.write_text("OLD VALID DIGEST\n", encoding="utf-8")

    def boom(*args, **kwargs):
        raise OSError("network down")

    monkeypatch.setattr(sync_aimba_baseline.urllib.request, "urlopen", boom)
    try:
        sync_aimba_baseline.sync_once(url="https://example.invalid/digest", dest=str(dest))
    except OSError:
        pass
    assert dest.read_text(encoding="utf-8") == "OLD VALID DIGEST\n"


def test_create_chat_rotating_signature_accepts_record_prompt_file():
    sig = inspect.signature(chatgpt_send.create_chat_rotating)
    assert "record_prompt_file" in sig.parameters
    assert sig.parameters["record_prompt_file"].default is None


def test_digest_size_limit_4096_bytes_boundary(tmp_path):
    """Exact 4096-byte digest succeeds; 4097-byte digest Fail-Opens untouched."""
    exact_file = tmp_path / "exact.md"
    exact_payload = "a" * baseline_prefix.DEFAULT_MAX_DIGEST_BYTES
    exact_file.write_text(exact_payload, encoding="utf-8")
    assert len(exact_file.read_bytes()) == 4096

    res_ok = baseline_prefix.prepend_baseline_digest("hello", digest_path=exact_file)
    assert res_ok.startswith("<!-- AIMBA_BASELINE_DIGEST:")
    assert res_ok.endswith("hello")

    over_file = tmp_path / "over.md"
    over_file.write_text("a" * (baseline_prefix.DEFAULT_MAX_DIGEST_BYTES + 1), encoding="utf-8")
    assert len(over_file.read_bytes()) == 4097

    res_fail_open = baseline_prefix.prepend_baseline_digest("hello", digest_path=over_file)
    assert res_fail_open == "hello"


def test_utf8_byte_limit_131072_isolated_from_char_limit(tmp_path):
    """Isolate the 131072 UTF-8 byte cap by raising max_total_chars above prompt length."""
    digest_file = tmp_path / "digest.md"
    digest_file.write_text("baseline-v1", encoding="utf-8")

    # 45,000 CJK chars = 45,000 chars (< 60,000 max_total_chars) but 135,000 UTF-8 bytes (> 131,072 bytes).
    cjk_prompt = "测" * 45000
    assert len(cjk_prompt) < 60000
    assert len(cjk_prompt.encode("utf-8")) > baseline_prefix.DEFAULT_MAX_TOTAL_UTF8_BYTES

    res = baseline_prefix.prepend_baseline_digest(
        cjk_prompt,
        digest_path=digest_file,
        max_total_chars=60000,
    )
    assert res == cjk_prompt
