import inspect
import os
import stat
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
    assert baseline_prefix.DIGEST_MARKER in out
    assert "# Main Baseline" in out
    assert out.endswith("task body")
    assert baseline_prefix.prepend_baseline_digest(out) == out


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


def test_maybe_prefixed_prompt_file_preserves_comment_only_rejection_and_cleans_up(tmp_path, monkeypatch):
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# Baseline\n", encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))

    comment_only = tmp_path / "comments.txt"
    comment_only.write_text("# only comments\n# still comments\n", encoding="utf-8")
    with baseline_prefix.maybe_prefixed_prompt_file(str(comment_only), validator=chatgpt_send.validate_prompt_text) as p:
        assert p == str(comment_only)

    real_prompt = tmp_path / "task.txt"
    real_prompt.write_text("real prompt body\n", encoding="utf-8")
    created_tmp = None
    with baseline_prefix.maybe_prefixed_prompt_file(str(real_prompt), validator=chatgpt_send.validate_prompt_text) as p:
        created_tmp = p
        assert p != str(real_prompt)
        assert "task.txt" in os.path.basename(p)
        mode = stat.S_IMODE(os.stat(p).st_mode)
        assert mode == 0o600
        content = Path(p).read_text(encoding="utf-8")
        assert baseline_prefix.DIGEST_MARKER in content
        assert "real prompt body" in content
    assert not os.path.exists(created_tmp)


def test_create_chat_rotating_signature_accepts_record_prompt_file():
    sig = inspect.signature(chatgpt_send.create_chat_rotating)
    assert "record_prompt_file" in sig.parameters
    assert sig.parameters["record_prompt_file"].default is None


def test_missing_prompt_file_yields_original_path_for_native_error(tmp_path, monkeypatch):
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# Baseline\n", encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))
    missing = str(tmp_path / "does_not_exist.txt")
    with baseline_prefix.maybe_prefixed_prompt_file(missing, validator=chatgpt_send.validate_prompt_text) as p:
        assert p == missing


def test_multibyte_utf8_byte_limit_fails_open(tmp_path, monkeypatch):
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# 基线摘要\n" + "中" * 500, encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))
    # 32700 4-byte emoji chars -> < 32768 chars but > 131072 UTF-8 bytes when prefixed
    body = "😀" * 32600
    assert baseline_prefix.prepend_baseline_digest(body, max_total_chars=32768) == body


def test_concurrent_temp_files_are_isolated(tmp_path, monkeypatch):
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# Baseline\n", encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))
    src = tmp_path / "shared.txt"
    src.write_text("prompt body\n", encoding="utf-8")
    with baseline_prefix.maybe_prefixed_prompt_file(str(src)) as p1:
        with baseline_prefix.maybe_prefixed_prompt_file(str(src)) as p2:
            assert p1 != p2
            assert os.path.exists(p1) and os.path.exists(p2)
        assert os.path.exists(p1) and not os.path.exists(p2)
    assert not os.path.exists(p1)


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
