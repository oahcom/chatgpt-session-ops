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
    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(baseline_prefix.ENV_REPO_BASELINES_DIR, raising=False)
    assert baseline_prefix.prepend_baseline_digest("hello world") == "hello world"


def test_prepend_success_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(baseline_prefix.ENV_REPO_BASELINES_DIR, raising=False)
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# Main Baseline\n- 6 gates\n", encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))
    out = baseline_prefix.prepend_baseline_digest("task body")
    assert out.startswith(baseline_prefix.DIGEST_MARKER)
    assert "# Main Baseline" in out
    assert out.endswith("task body")
    assert baseline_prefix.prepend_baseline_digest(out) == out


def test_h1_spoofed_marker_in_body_or_incomplete_still_injects(tmp_path, monkeypatch):
    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(baseline_prefix.ENV_REPO_BASELINES_DIR, raising=False)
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
    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(baseline_prefix.ENV_REPO_BASELINES_DIR, raising=False)
    future = tmp_path / "future.md"
    future.write_text("# Future Baseline\n", encoding="utf-8")
    fut_ts = time.time() + 3600 * 24 * 30
    os.utime(future, (fut_ts, fut_ts))
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(future))
    assert baseline_prefix.prepend_baseline_digest("hello") == "hello"


def test_prepend_fail_open_on_missing_stale_corrupt_or_oversized(tmp_path, monkeypatch):
    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(baseline_prefix.ENV_REPO_BASELINES_DIR, raising=False)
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
    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(baseline_prefix.ENV_REPO_BASELINES_DIR, raising=False)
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
    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(baseline_prefix.ENV_REPO_BASELINES_DIR, raising=False)
    digest = tmp_path / "baseline_digest.md"
    digest.write_text("# 基线摘要\n" + "中" * 500, encoding="utf-8")
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(digest))
    body = "😀" * 32600
    assert baseline_prefix.prepend_baseline_digest(body, max_total_chars=32768) == body


def test_multithreaded_concurrent_temp_files_are_isolated_and_cleaned(tmp_path, monkeypatch):
    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.delenv(baseline_prefix.ENV_REPO_BASELINES_DIR, raising=False)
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


# ---- Two-layer & multi-repo baseline tests ----


def test_shipped_global_baseline_prompt_within_2048_bytes_and_safe():
    root = Path(__file__).resolve().parents[1]
    global_file = root / "config" / "global-baseline-prompt.md"
    assert global_file.is_file()
    raw = global_file.read_bytes()
    assert 0 < len(raw) <= 2048
    text = raw.decode("utf-8")
    assert baseline_prefix._is_safe_text(text)


def test_two_layer_prepend_order_and_idempotency(tmp_path, monkeypatch):
    global_file = tmp_path / "global.md"
    global_file.write_text("# Global Rules\n- Source of truth", encoding="utf-8")
    # Static global file older than 6h must NOT expire.
    very_old = time.time() - (30 * 24 * 3600)
    os.utime(global_file, (very_old, very_old))

    repo_dir = tmp_path / "baselines"
    target = repo_dir / "oahcom" / "chatgpt-session-ops" / "BASELINE_PROMPT.md"
    target.parent.mkdir(parents=True)
    target.write_text("# SO-MCP Repo Baseline\n- Keep SQLite atomic", encoding="utf-8")

    monkeypatch.setenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, str(global_file))
    monkeypatch.setenv(baseline_prefix.ENV_REPO_BASELINES_DIR, str(repo_dir))
    monkeypatch.delenv(baseline_prefix.ENV_DIGEST_PATH, raising=False)

    out = baseline_prefix.prepend_baseline_digest(
        "review PR #1",
        repository="oahcom/chatgpt-session-ops",
    )
    assert out.startswith(baseline_prefix.GLOBAL_MARKER)
    assert baseline_prefix.REPO_MARKER in out
    assert "repo=oahcom/chatgpt-session-ops" in out
    assert out.index("# Global Rules") < out.index("# SO-MCP Repo Baseline") < out.index("review PR #1")
    # Idempotent: second call must not double-prepend.
    assert baseline_prefix.prepend_baseline_digest(out, repository="oahcom/chatgpt-session-ops") == out


def test_multi_repo_mode_never_leaks_legacy_aimba_digest(tmp_path, monkeypatch):
    global_file = tmp_path / "global.md"
    global_file.write_text("# Global Rules Only", encoding="utf-8")
    repo_dir = tmp_path / "baselines"
    repo_dir.mkdir()
    legacy_aimba = tmp_path / "aimba_legacy.md"
    legacy_aimba.write_text("# AIMBA SECRET BASELINE", encoding="utf-8")

    monkeypatch.setenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, str(global_file))
    monkeypatch.setenv(baseline_prefix.ENV_REPO_BASELINES_DIR, str(repo_dir))
    monkeypatch.setenv(baseline_prefix.ENV_DIGEST_PATH, str(legacy_aimba))

    # repository=None -> only Layer 1, never AIMBA legacy digest
    out_none = baseline_prefix.prepend_baseline_digest("task", repository=None)
    assert "# Global Rules Only" in out_none
    assert "# AIMBA SECRET BASELINE" not in out_none

    # Unmatched repository -> only Layer 1, never AIMBA legacy digest
    out_miss = baseline_prefix.prepend_baseline_digest("task", repository="oahcom/other-repo")
    assert "# Global Rules Only" in out_miss
    assert "# AIMBA SECRET BASELINE" not in out_miss


def test_repo_layer_stale_or_future_fails_open_while_keeping_global_layer(tmp_path, monkeypatch):
    global_file = tmp_path / "global.md"
    global_file.write_text("# Global Rules", encoding="utf-8")
    repo_dir = tmp_path / "baselines"
    target = repo_dir / "oahcom" / "demo" / "BASELINE_PROMPT.md"
    target.parent.mkdir(parents=True)
    target.write_text("# Stale Repo Baseline", encoding="utf-8")

    stale_ts = time.time() - (7 * 3600)
    os.utime(target, (stale_ts, stale_ts))

    monkeypatch.setenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, str(global_file))
    monkeypatch.setenv(baseline_prefix.ENV_REPO_BASELINES_DIR, str(repo_dir))
    monkeypatch.delenv(baseline_prefix.ENV_DIGEST_PATH, raising=False)

    out_stale = baseline_prefix.prepend_baseline_digest("task", repository="oahcom/demo")
    assert "# Global Rules" in out_stale
    assert "# Stale Repo Baseline" not in out_stale

    future_ts = time.time() + 600
    os.utime(target, (future_ts, future_ts))
    out_future = baseline_prefix.prepend_baseline_digest("task", repository="oahcom/demo")
    assert "# Global Rules" in out_future
    assert "# Stale Repo Baseline" not in out_future


def test_repository_validation_and_symlink_escape_rejected(tmp_path, monkeypatch):
    repo_dir = tmp_path / "baselines"
    repo_dir.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text("TOP SECRET", encoding="utf-8")

    # Symlink file escape
    escape_dir = repo_dir / "oahcom" / "escape-file"
    escape_dir.mkdir(parents=True)
    os.symlink(outside, escape_dir / "BASELINE_PROMPT.md")

    # Symlink directory escape
    outside_repo = tmp_path / "outside_repo"
    outside_repo.mkdir()
    (outside_repo / "BASELINE_PROMPT.md").write_text("OUTSIDE DIR", encoding="utf-8")
    (repo_dir / "oahcom").mkdir(exist_ok=True)
    os.symlink(outside_repo, repo_dir / "oahcom" / "escape-dir")

    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.setenv(baseline_prefix.ENV_REPO_BASELINES_DIR, str(repo_dir))
    monkeypatch.delenv(baseline_prefix.ENV_DIGEST_PATH, raising=False)

    bad_repos = [
        "",
        "../etc/passwd",
        "oahcom/../secret",
        "oahcom/repo..name",
        "/oahcom/repo",
        "oahcom\\repo",
        "oahcom/repo/extra",
        "-bad/repo",
        "oahcom/.hidden",
        "oahcom/repo with space",
        "oahcom/escape-file",
        "oahcom/escape-dir",
    ]
    for bad in bad_repos:
        assert baseline_prefix.prepend_baseline_digest("hello", repository=bad) == "hello"

    assert baseline_prefix.validate_repository_name("oahcom/chatgpt-session-ops") == (
        "oahcom",
        "chatgpt-session-ops",
    )
    assert baseline_prefix.validate_repository_name("oahcom/repo.v2") == ("oahcom", "repo.v2")
