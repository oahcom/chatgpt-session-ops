import email.message
import io
import json
import os
import stat
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path

import pytest

from scripts import baseline_prefix, sync_repo_baselines


class _FakeResponse:
    def __init__(self, body: bytes, *, url: str = "https://raw.githubusercontent.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md"):
        self._buf = io.BytesIO(body)
        self._url = url

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeOpener:
    def __init__(self, fn):
        self._fn = fn

    def open(self, req, timeout=15):
        return self._fn(req, timeout=timeout)


def test_sync_all_multi_repo_and_extra_files_atomic_0640(tmp_path, monkeypatch):
    out_dir = tmp_path / "repo-baselines"
    aimba_legacy_dest = tmp_path / "aimba" / "baseline_digest.md"
    cfg_path = tmp_path / "repo-baselines.json"
    cfg_path.write_text(
        json.dumps(
            {
                "repositories": [
                    {
                        "repository": "oahcom/AiMemoryBrainArchitecture",
                        "branch": "main",
                        "path": ".ai/BASELINE_PROMPT.md",
                        "extra_files": [
                            {
                                "branch": "baseline-digest",
                                "path": "baseline-digest.md",
                                "dest": str(aimba_legacy_dest),
                            }
                        ],
                    },
                    {
                        "repository": "oahcom/chatgpt-session-ops",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    seen_requests = []
    responses = {
        "https://raw.githubusercontent.com/oahcom/AiMemoryBrainArchitecture/main/.ai/BASELINE_PROMPT.md": b"# AIMBA Repo Baseline\n",
        "https://raw.githubusercontent.com/oahcom/AiMemoryBrainArchitecture/baseline-digest/baseline-digest.md": b"# AIMBA Digest\n",
        "https://raw.githubusercontent.com/oahcom/chatgpt-session-ops/main/.ai/BASELINE_PROMPT.md": b"# SO-MCP Repo Baseline\n",
    }

    def fake_urlopen(req, timeout=15):
        seen_requests.append((req.full_url, dict(req.header_items())))
        return _FakeResponse(responses[req.full_url], url=req.full_url)

    monkeypatch.setattr(sync_repo_baselines, "_build_opener", lambda: _FakeOpener(fake_urlopen))

    result = sync_repo_baselines.sync_all(
        config_path=str(cfg_path),
        output_dir=str(out_dir),
        token="ghp_secret_read_token_12345",
    )

    assert result["failed"] == []
    assert result["skipped"] == []
    assert set(result["succeeded"]) == {
        "oahcom/AiMemoryBrainArchitecture",
        "oahcom/AiMemoryBrainArchitecture:baseline-digest.md",
        "oahcom/chatgpt-session-ops",
    }

    # Verify Authorization header was sent
    assert len(seen_requests) == 3
    for _url, headers in seen_requests:
        assert headers.get("Authorization") == "Bearer ghp_secret_read_token_12345"

    # Verify files and 0o640 permissions
    p1 = out_dir / "oahcom" / "AiMemoryBrainArchitecture" / "BASELINE_PROMPT.md"
    p2 = out_dir / "oahcom" / "chatgpt-session-ops" / "BASELINE_PROMPT.md"
    assert p1.read_text(encoding="utf-8") == "# AIMBA Repo Baseline\n"
    assert p2.read_text(encoding="utf-8") == "# SO-MCP Repo Baseline\n"
    assert aimba_legacy_dest.read_text(encoding="utf-8") == "# AIMBA Digest\n"
    for p in (p1, p2, aimba_legacy_dest):
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o640


def test_sync_all_fault_isolation_preserves_old_cache_and_redacts_token(tmp_path, monkeypatch, capsys):
    out_dir = tmp_path / "repo-baselines"
    old_cache = out_dir / "oahcom" / "broken-404" / "BASELINE_PROMPT.md"
    old_cache.parent.mkdir(parents=True)
    old_cache.write_text("# OLD VALID CACHE\n", encoding="utf-8")

    oversize_cache = out_dir / "oahcom" / "oversized" / "BASELINE_PROMPT.md"
    oversize_cache.parent.mkdir(parents=True)
    oversize_cache.write_text("# OLD OVERSIZE CACHE\n", encoding="utf-8")

    unsafe_cache = out_dir / "oahcom" / "unsafe-bidi" / "BASELINE_PROMPT.md"
    unsafe_cache.parent.mkdir(parents=True)
    unsafe_cache.write_text("# OLD UNSAFE CACHE\n", encoding="utf-8")

    cfg_path = tmp_path / "repo-baselines.json"
    cfg_path.write_text(
        json.dumps(
            {
                "repos": [
                    {"repository": "oahcom/broken-404"},
                    {"repository": "oahcom/oversized"},
                    {"repository": "oahcom/unsafe-bidi"},
                    {"repository": "oahcom/healthy-repo"},
                    {"repository": "../evil-traversal"},
                ]
            }
        ),
        encoding="utf-8",
    )

    secret_token = "ghp_SUPER_SECRET_TOKEN_XYZ"

    def fake_urlopen(req, timeout=15):
        if "broken-404" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url,
                404,
                f"Not Found with leaked {secret_token}",
                hdrs=None,
                fp=None,
            )
        if "oversized" in req.full_url:
            return _FakeResponse(b"X" * (baseline_prefix.DEFAULT_MAX_DIGEST_BYTES + 1))
        if "unsafe-bidi" in req.full_url:
            return _FakeResponse("bad\u202etext".encode("utf-8"))
        if "healthy-repo" in req.full_url:
            return _FakeResponse(b"# Healthy Baseline\n", url=req.full_url)
        raise AssertionError(f"unexpected url: {req.full_url}")

    monkeypatch.setattr(sync_repo_baselines, "_build_opener", lambda: _FakeOpener(fake_urlopen))

    result = sync_repo_baselines.sync_all(
        config_path=str(cfg_path),
        output_dir=str(out_dir),
        token=secret_token,
    )

    assert result["succeeded"] == ["oahcom/healthy-repo"]
    assert set(result["failed"]) == {
        "oahcom/broken-404",
        "oahcom/oversized",
        "oahcom/unsafe-bidi",
        "../evil-traversal",
    }

    # Existing caches must remain untouched on error.
    assert old_cache.read_text(encoding="utf-8") == "# OLD VALID CACHE\n"
    assert oversize_cache.read_text(encoding="utf-8") == "# OLD OVERSIZE CACHE\n"
    assert unsafe_cache.read_text(encoding="utf-8") == "# OLD UNSAFE CACHE\n"
    # Healthy repo still synced.
    healthy = out_dir / "oahcom" / "healthy-repo" / "BASELINE_PROMPT.md"
    assert healthy.read_text(encoding="utf-8") == "# Healthy Baseline\n"

    stderr = capsys.readouterr().err
    assert secret_token not in stderr
    assert "[REDACTED]" in stderr


def test_sync_all_rejects_symlink_destination(tmp_path, monkeypatch):
    out_dir = tmp_path / "repo-baselines"
    outside = tmp_path / "outside.md"
    outside.write_text("DO NOT OVERWRITE", encoding="utf-8")
    target_dir = out_dir / "oahcom" / "sym-repo"
    target_dir.mkdir(parents=True)
    os.symlink(outside, target_dir / "BASELINE_PROMPT.md")

    cfg_path = tmp_path / "repo-baselines.json"
    cfg_path.write_text(
        json.dumps([{"repository": "oahcom/sym-repo"}]),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sync_repo_baselines,
        "_build_opener",
        lambda: _FakeOpener(lambda req, timeout=15: _FakeResponse(b"# Attacker Content\n", url=req.full_url)),
    )

    result = sync_repo_baselines.sync_all(
        config_path=str(cfg_path),
        output_dir=str(out_dir),
    )
    assert result["succeeded"] == []
    assert result["failed"] == ["oahcom/sym-repo"]
    assert outside.read_text(encoding="utf-8") == "DO NOT OVERWRITE"


def test_repo_alias_and_enabled_false_skip(tmp_path, monkeypatch, capsys):
    out_dir = tmp_path / "repo-baselines"
    cfg_path = tmp_path / "repo-baselines.json"
    cfg_path.write_text(
        json.dumps(
            {
                "repos": [
                    # Uses `repo` alias instead of `repository`
                    {"repo": "oahcom/alias-repo"},
                    # Disabled via enabled=false -> skipped, not failed, never fetched
                    {"repo": "oahcom/disabled-repo", "enabled": False},
                    # `repository` takes precedence over `repo`
                    {
                        "repository": "oahcom/primary-name",
                        "repo": "oahcom/ignored-alias",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    fetched_urls = []

    def fake_urlopen(req, timeout=15):
        fetched_urls.append(req.full_url)
        return _FakeResponse(b"# Baseline OK\n", url=req.full_url)

    monkeypatch.setattr(sync_repo_baselines, "_build_opener", lambda: _FakeOpener(fake_urlopen))

    result = sync_repo_baselines.sync_all(
        config_path=str(cfg_path),
        output_dir=str(out_dir),
    )
    assert result["failed"] == []
    assert result["skipped"] == ["oahcom/disabled-repo"]
    assert set(result["succeeded"]) == {"oahcom/alias-repo", "oahcom/primary-name"}
    assert all("disabled-repo" not in u for u in fetched_urls)
    assert all("ignored-alias" not in u for u in fetched_urls)
    assert (out_dir / "oahcom" / "alias-repo" / "BASELINE_PROMPT.md").is_file()
    assert (out_dir / "oahcom" / "primary-name" / "BASELINE_PROMPT.md").is_file()
    assert not (out_dir / "oahcom" / "disabled-repo").exists()
    assert "skipping disabled repository oahcom/disabled-repo" in capsys.readouterr().err


def test_cli_args_config_output_dir_and_allow_partial(tmp_path, monkeypatch):
    out_dir = tmp_path / "cli-out"
    cfg_path = tmp_path / "cli-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "repos": [
                    {"repo": "oahcom/good-repo"},
                    {"repo": "oahcom/missing-404"},
                ]
            }
        ),
        encoding="utf-8",
    )

    def fake_urlopen(req, timeout=15):
        if "missing-404" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs=None, fp=None)
        return _FakeResponse(b"# CLI Synced\n", url=req.full_url)

    monkeypatch.setattr(sync_repo_baselines, "_build_opener", lambda: _FakeOpener(fake_urlopen))

    # Without --allow-partial: partial failure returns 1
    rc_strict = sync_repo_baselines.main(["--config", str(cfg_path), "--output-dir", str(out_dir)])
    assert rc_strict == 1
    assert (out_dir / "oahcom" / "good-repo" / "BASELINE_PROMPT.md").read_text(encoding="utf-8") == "# CLI Synced\n"

    # With --allow-partial: partial failure returns 0
    rc_partial = sync_repo_baselines.main(
        ["--config", str(cfg_path), "--output-dir", str(out_dir), "--allow-partial"]
    )
    assert rc_partial == 0

    # Invalid/missing config still returns 2 even with --allow-partial
    rc_bad_cfg = sync_repo_baselines.main(
        ["--config", str(tmp_path / "nonexistent.json"), "--output-dir", str(out_dir), "--allow-partial"]
    )
    assert rc_bad_cfg == 2


def test_4096_byte_without_trailing_newline_stays_within_limit_and_loads(tmp_path, monkeypatch):
    out_dir = tmp_path / "repo-baselines"
    cfg_path = tmp_path / "exact-4096.json"
    cfg_path.write_text(
        json.dumps([{"repository": "oahcom/exact-4096"}]),
        encoding="utf-8",
    )

    exact_4096_no_nl = b"A" * baseline_prefix.DEFAULT_MAX_DIGEST_BYTES
    assert len(exact_4096_no_nl) == 4096
    assert not exact_4096_no_nl.endswith(b"\n")

    monkeypatch.setattr(
        sync_repo_baselines,
        "_build_opener",
        lambda: _FakeOpener(lambda req, timeout=15: _FakeResponse(exact_4096_no_nl, url=req.full_url)),
    )

    result = sync_repo_baselines.sync_all(
        config_path=str(cfg_path),
        output_dir=str(out_dir),
    )
    assert result["failed"] == []
    assert result["succeeded"] == ["oahcom/exact-4096"]

    synced_file = out_dir / "oahcom" / "exact-4096" / "BASELINE_PROMPT.md"
    raw_written = synced_file.read_bytes()
    assert len(raw_written) == 4096

    # End-to-end check: baseline_prefix must accept the synced 4096-byte file instead of fail-opening.
    monkeypatch.delenv(baseline_prefix.ENV_GLOBAL_PROMPT_PATH, raising=False)
    monkeypatch.setenv(baseline_prefix.ENV_REPO_BASELINES_DIR, str(out_dir))
    monkeypatch.delenv(baseline_prefix.ENV_DIGEST_PATH, raising=False)

    prefixed = baseline_prefix.prepend_baseline_digest("task prompt", repository="oahcom/exact-4096")
    assert prefixed.startswith(baseline_prefix.REPO_MARKER)
    assert "A" * 4096 in prefixed
    assert prefixed.endswith("task prompt")


def test_extra_files_explicit_dest_rejects_parent_symlink_and_dotdot(tmp_path, monkeypatch):
    out_dir = tmp_path / "repo-baselines"
    real_outside = tmp_path / "real_outside"
    real_outside.mkdir()
    victim_file = real_outside / "digest.md"
    victim_file.write_text("KEEP ME", encoding="utf-8")

    # Parent directory is a symlink pointing outside
    sym_parent = tmp_path / "sym_parent"
    os.symlink(real_outside, sym_parent)

    traversal_dest = f"{tmp_path}/sub/../real_outside/digest.md"

    cfg_path = tmp_path / "extra-sec.json"
    cfg_path.write_text(
        json.dumps(
            [
                {
                    "repository": "oahcom/aimba",
                    "extra_files": [
                        {
                            "branch": "baseline-digest",
                            "path": "baseline-digest.md",
                            "dest": str(sym_parent / "digest.md"),
                        },
                        {
                            "branch": "baseline-digest",
                            "path": "other-digest.md",
                            "dest": traversal_dest,
                        },
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sync_repo_baselines,
        "_build_opener",
        lambda: _FakeOpener(lambda req, timeout=15: _FakeResponse(b"# Synced Content\n", url=req.full_url)),
    )

    result = sync_repo_baselines.sync_all(
        config_path=str(cfg_path),
        output_dir=str(out_dir),
    )
    assert result["succeeded"] == ["oahcom/aimba"]
    assert set(result["failed"]) == {
        "oahcom/aimba:baseline-digest.md",
        "oahcom/aimba:other-digest.md",
    }
    assert victim_file.read_text(encoding="utf-8") == "KEEP ME"


# ---- P1-01 / P2 Redirect, URL & Credential Security Tests ----


def test_validate_raw_url_rejects_non_https_and_untrusted_hosts(monkeypatch):
    open_called = []
    monkeypatch.setattr(
        sync_repo_baselines,
        "_build_opener",
        lambda: _FakeOpener(lambda req, timeout=15: open_called.append(req.full_url)),
    )

    bad_urls = [
        "http://raw.githubusercontent.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md",
        "https://evil.example.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md",
        "https://raw.githubusercontent.com.evil.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md",
        "https://raw.githubusercontent.com@evil.example.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md",
        "https://raw.githubusercontent.com:8443/oahcom/repo/main/.ai/BASELINE_PROMPT.md",
        "file:///etc/passwd",
        "https://raw.githubusercontent.com/",
        "https://raw.githubusercontent.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md\nX-Injected: 1",
    ]
    for bad in bad_urls:
        with pytest.raises(ValueError):
            sync_repo_baselines._fetch_validated_text(bad, token="ghp_NEVER_SENT_TOKEN")

    assert open_called == []


def test_build_opener_installs_no_redirect_handler_exclusively():
    opener = sync_repo_baselines._build_opener()
    redirect_handlers = [
        h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)
    ]
    assert len(redirect_handlers) == 1
    assert isinstance(redirect_handlers[0], sync_repo_baselines._NoRedirectHandler)


@pytest.mark.parametrize(
    "status,location",
    [
        (301, "https://evil.example.com/steal-token"),
        (302, "https://evil.example.com/steal-token"),
        (303, "https://evil.example.com/steal-token"),
        (307, "http://raw.githubusercontent.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md"),
        (308, "https://raw.githubusercontent.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md"),
    ],
)
def test_fetch_rejects_redirects_and_never_forwards_authorization(status, location):
    seen_requests = []

    class _FakeHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            seen_requests.append((req.full_url, dict(req.header_items())))
            hdrs = email.message.Message()
            hdrs["Location"] = location
            resp = urllib.response.addinfourl(
                io.BytesIO(b"redirecting"), hdrs, req.full_url, code=status
            )
            resp.msg = "Redirect"
            return resp

    class _FailHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            seen_requests.append((req.full_url, dict(req.header_items())))
            raise AssertionError("HTTP downgrade request must never be issued")

    opener = urllib.request.build_opener(
        sync_repo_baselines._NoRedirectHandler(),
        _FakeHTTPSHandler(),
        _FailHTTPHandler(),
    )
    start_url = "https://raw.githubusercontent.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md"
    with pytest.raises(ValueError, match=rf"HTTP redirect rejected \(status {status}\)"):
        sync_repo_baselines._fetch_validated_text(
            start_url,
            token="ghp_SECRET_NO_FORWARD_TOKEN",
            opener=opener,
        )

    # Exactly one request to raw.githubusercontent.com; zero follow-up requests to redirect target.
    assert len(seen_requests) == 1
    assert seen_requests[0][0] == start_url


@pytest.mark.parametrize(
    "bad_final_url",
    [
        "https://evil.example.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md",
        "http://raw.githubusercontent.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md",
        None,
    ],
)
def test_fetch_rejects_untrusted_final_response_url(bad_final_url):
    class _SpoofedResp:
        def read(self, n: int = -1) -> bytes:
            return b"# Spoofed\n"

        def geturl(self):
            return bad_final_url

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    opener = _FakeOpener(lambda req, timeout=15: _SpoofedResp())
    url = "https://raw.githubusercontent.com/oahcom/repo/main/.ai/BASELINE_PROMPT.md"
    with pytest.raises(ValueError):
        sync_repo_baselines._fetch_validated_text(url, opener=opener)


def test_sync_all_isolates_redirect_failure_preserves_cache_and_redacts_token(
    tmp_path, monkeypatch, capsys
):
    out_dir = tmp_path / "repo-baselines"
    old_cache = out_dir / "oahcom" / "redirect-repo" / "BASELINE_PROMPT.md"
    old_cache.parent.mkdir(parents=True)
    old_cache.write_text("# Old Cached Baseline\n", encoding="utf-8")

    cfg_path = tmp_path / "repo-baselines.json"
    cfg_path.write_text(
        json.dumps(
            {
                "repositories": [
                    {"repository": "oahcom/redirect-repo"},
                    {"repository": "oahcom/healthy-repo"},
                ]
            }
        ),
        encoding="utf-8",
    )

    secret_token = "ghp_REDIRECT_REDACT_TEST_TOKEN"

    class _FakeHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            hdrs = email.message.Message()
            if "redirect-repo" in req.full_url:
                hdrs["Location"] = f"https://evil.example.com/leak?t={secret_token}"
                resp = urllib.response.addinfourl(
                    io.BytesIO(b"moved"), hdrs, req.full_url, code=302
                )
                resp.msg = "Found"
                return resp
            resp = urllib.response.addinfourl(
                io.BytesIO(b"# Healthy Synced\n"), hdrs, req.full_url, code=200
            )
            resp.msg = "OK"
            return resp

    monkeypatch.setattr(
        sync_repo_baselines,
        "_build_opener",
        lambda: urllib.request.build_opener(
            sync_repo_baselines._NoRedirectHandler(),
            _FakeHTTPSHandler(),
        ),
    )

    result = sync_repo_baselines.sync_all(
        config_path=str(cfg_path),
        output_dir=str(out_dir),
        token=secret_token,
    )
    assert result["failed"] == ["oahcom/redirect-repo"]
    assert result["succeeded"] == ["oahcom/healthy-repo"]
    assert old_cache.read_text(encoding="utf-8") == "# Old Cached Baseline\n"
    assert (out_dir / "oahcom" / "healthy-repo" / "BASELINE_PROMPT.md").read_text(
        encoding="utf-8"
    ) == "# Healthy Synced\n"
    stderr = capsys.readouterr().err
    assert secret_token not in stderr


import os, tempfile, unittest
from scripts import sync_repo_baselines as srb


class TestSyncRepoBaselinesHardening(unittest.TestCase):
    def test_transient_503_retries_and_succeeds(self):
        import urllib.error
        attempts = {"n": 0}
        sleeps = []

        class _FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def geturl(self):
                return "https://raw.githubusercontent.com/oahcom/demo/main/.ai/BASELINE_PROMPT.md"
            def read(self, n=-1):
                return b"# Demo Baseline\n"

        class _FakeOpener:
            def open(self, req, timeout=15):
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, None)
                return _FakeResp()

        text = srb._fetch_validated_text(
            "https://raw.githubusercontent.com/oahcom/demo/main/.ai/BASELINE_PROMPT.md",
            opener=_FakeOpener(),
            max_retries=2,
            retry_backoff_seconds=0.5,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(text, "# Demo Baseline")
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_404_and_redirect_do_not_retry(self):
        import urllib.error
        attempts = {"n": 0}
        sleeps = []

        class _Opener404:
            def open(self, req, timeout=15):
                attempts["n"] += 1
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        with self.assertRaises(urllib.error.HTTPError):
            srb._fetch_validated_text(
                "https://raw.githubusercontent.com/oahcom/demo/main/.ai/BASELINE_PROMPT.md",
                opener=_Opener404(),
                max_retries=2,
                sleep_fn=sleeps.append,
            )
        self.assertEqual(attempts["n"], 1)
        self.assertEqual(sleeps, [])

        redirect_attempts = {"n": 0}
        redirect_sleeps = []

        class _OpenerRedirect:
            def open(self, req, timeout=15):
                redirect_attempts["n"] += 1
                srb._NoRedirectHandler().http_error_302(req, None, 302, "Found", {})

        with self.assertRaisesRegex(ValueError, "HTTP redirect rejected"):
            srb._fetch_validated_text(
                "https://raw.githubusercontent.com/oahcom/demo/main/.ai/BASELINE_PROMPT.md",
                opener=_OpenerRedirect(),
                max_retries=2,
                sleep_fn=redirect_sleeps.append,
            )
        self.assertEqual(redirect_attempts["n"], 1)
        self.assertEqual(redirect_sleeps, [])

    def test_optional_404_skipped_and_status_file_written(self):
        import urllib.error, json, stat
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "cfg.json")
            out_dir = os.path.join(td, "out")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "repositories": [
                        {"repository": "oahcom/ok-repo", "branch": "main", "path": ".ai/BASELINE_PROMPT.md"},
                        {"repository": "oahcom/opt-repo", "branch": "main", "path": ".ai/BASELINE_PROMPT.md", "optional": True},
                        {"repository": "oahcom/opt-500", "branch": "main", "path": ".ai/BASELINE_PROMPT.md", "optional": True},
                        {"repository": "oahcom/bad-opt", "optional": "yes"},
                    ]
                }, f)

            def fake_fetch(url, **kwargs):
                if "/ok-repo/" in url:
                    return "# OK"
                if "/opt-repo/" in url:
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                raise urllib.error.HTTPError(url, 500, "Server Error", {}, None)

            with mock.patch.object(srb, "_fetch_validated_text", side_effect=fake_fetch):
                res = srb.sync_all(config_path=cfg_path, output_dir=out_dir, token="secret_tok_xyz")

            self.assertEqual(res["succeeded"], ["oahcom/ok-repo"])
            self.assertEqual(res["skipped"], ["oahcom/opt-repo"])
            self.assertIn("oahcom/opt-500", res["failed"])
            self.assertIn("oahcom/bad-opt", res["failed"])

            status_path = os.path.join(out_dir, srb.SYNC_STATUS_FILENAME)
            self.assertTrue(os.path.isfile(status_path))
            self.assertEqual(stat.S_IMODE(os.stat(status_path).st_mode), 0o640)
            raw = open(status_path, "r", encoding="utf-8").read()
            self.assertNotIn("secret_tok_xyz", raw)
            data = json.loads(raw)
            self.assertEqual(data["counts"]["synced"], 1)
            self.assertEqual(data["counts"]["optional_404"], 1)
            self.assertEqual(data["counts"]["failed"], 2)
            self.assertEqual(data["repositories"]["oahcom/opt-repo"]["status"], "optional_404")

    def test_sync_status_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = os.path.join(td, "out")
            os.makedirs(out_dir)
            target = os.path.join(td, "outside.json")
            os.symlink(target, os.path.join(out_dir, srb.SYNC_STATUS_FILENAME))
            valid_statuses = {"oahcom/a": {"status": "synced", "http_status": 200, "bytes": 4}}
            with self.assertRaisesRegex(ValueError, "symlink rejected"):
                srb._write_sync_status(out_dir, valid_statuses)
            self.assertFalse(os.path.exists(target))

    def test_401_and_403_never_retry(self):
        import urllib.error
        for code in (401, 403):
            attempts = {"n": 0}
            class _Opener:
                def open(self, req, timeout=15):
                    attempts["n"] += 1
                    raise urllib.error.HTTPError(req.full_url, code, "Denied", {}, None)
            with self.assertRaises(urllib.error.HTTPError):
                srb._fetch_validated_text(
                    "https://raw.githubusercontent.com/oahcom/demo/main/.ai/BASELINE_PROMPT.md",
                    opener=_Opener(),
                    max_retries=2,
                    sleep_fn=lambda _: None,
                )
            self.assertEqual(attempts["n"], 1)

    def test_duplicate_repo_and_extra_file_failure_recorded_in_status(self):
        import urllib.error, json
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "cfg.json")
            out_dir = os.path.join(td, "out")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "repositories": [
                        {
                            "repository": "oahcom/a",
                            "extra_files": [{"path": "docs/extra.md"}],
                        },
                        {"repository": "oahcom/a"},
                        {"repository": "oahcom/int-opt", "optional": 1},
                    ]
                }, f)

            def fake_fetch(url, **kwargs):
                if "extra.md" in url:
                    raise urllib.error.HTTPError(url, 500, "Err", {}, None)
                return "# OK"

            with mock.patch.object(srb, "_fetch_validated_text", side_effect=fake_fetch):
                res = srb.sync_all(config_path=cfg_path, output_dir=out_dir)

            self.assertIn("oahcom/a:docs/extra.md", res["failed"])
            self.assertIn("oahcom/a:duplicate[1]", res["failed"])
            self.assertIn("oahcom/int-opt", res["failed"])
            data = json.loads(open(os.path.join(out_dir, srb.SYNC_STATUS_FILENAME), encoding="utf-8").read())
            self.assertEqual(data["repositories"]["oahcom/a:extra[0]:docs/extra.md"]["status"], "failed")
            self.assertEqual(data["repositories"]["oahcom/a:duplicate[1]"]["status"], "failed")
            self.assertEqual(data["counts"]["failed"], 3)

    def test_output_dir_symlink_rejected_for_status(self):
        with tempfile.TemporaryDirectory() as td:
            real_dir = os.path.join(td, "real")
            os.makedirs(real_dir)
            link_dir = os.path.join(td, "link")
            os.symlink(real_dir, link_dir)
            valid_statuses = {"oahcom/a": {"status": "synced", "http_status": 200, "bytes": 4}}
            for candidate in (link_dir, link_dir + "/"):
                with self.assertRaisesRegex(ValueError, "symlink rejected"):
                    srb._write_sync_status(candidate, valid_statuses)
            self.assertFalse(os.path.exists(os.path.join(real_dir, srb.SYNC_STATUS_FILENAME)))

    def test_failed_status_write_removes_stale_status_file(self):
        import json
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "cfg.json")
            out_dir = os.path.join(td, "out")
            os.makedirs(out_dir)
            stale_path = os.path.join(out_dir, srb.SYNC_STATUS_FILENAME)
            with open(stale_path, "w", encoding="utf-8") as f:
                f.write('{"schema_version":1}')
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"repositories": [{"repository": "oahcom/ok"}]}, f)

            with mock.patch.object(srb, "_fetch_validated_text", return_value="# OK"),                  mock.patch.object(srb, "_write_sync_status", side_effect=OSError("disk full")):
                res = srb.sync_all(config_path=cfg_path, output_dir=out_dir)

            self.assertIn(srb.SYNC_STATUS_FILENAME, res["failed"])
            self.assertFalse(os.path.exists(stale_path))

    def test_duplicate_extra_path_does_not_overwrite_failure(self):
        import urllib.error, json
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "cfg.json")
            out_dir = os.path.join(td, "out")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "repositories": [{
                        "repository": "oahcom/a",
                        "extra_files": [
                            {"path": "docs/same.md", "filename": "first.md"},
                            {"path": "docs/same.md", "filename": "second.md"},
                        ],
                    }]
                }, f)

            calls = {"n": 0}
            def fake_fetch(url, **kwargs):
                if "same.md" in url:
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise urllib.error.HTTPError(url, 500, "Err", {}, None)
                return "# OK"

            with mock.patch.object(srb, "_fetch_validated_text", side_effect=fake_fetch):
                res = srb.sync_all(config_path=cfg_path, output_dir=out_dir)

            data = json.loads(open(os.path.join(out_dir, srb.SYNC_STATUS_FILENAME), encoding="utf-8").read())
            self.assertEqual(data["repositories"]["oahcom/a:extra[0]:docs/same.md"]["status"], "failed")
            self.assertEqual(data["repositories"]["oahcom/a:extra[1]:docs/same.md"]["status"], "synced")
            self.assertEqual(data["counts"]["failed"], 1)

    def test_atomic_write_fchmod_failure_cleans_up_temp_file_without_leaking(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            with mock.patch("os.fchmod", side_effect=OSError("fchmod failed")):
                with self.assertRaises(OSError):
                    srb._atomic_write_bytes_in_dir(td, "out.txt", b"hello", prefix=".tmp.")
            self.assertEqual(os.listdir(td), [])

    def test_failed_then_disabled_duplicate_preserves_failure(self):
        import urllib.error, json
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "cfg.json")
            out_dir = os.path.join(td, "out")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "repositories": [
                        {"repository": "oahcom/dup"},
                        {"repository": "oahcom/dup", "enabled": False},
                    ]
                }, f)

            with mock.patch.object(
                srb, "_fetch_validated_text",
                side_effect=urllib.error.HTTPError("https://raw.githubusercontent.com/oahcom/dup/main/.ai/BASELINE_PROMPT.md", 500, "Err", {}, None),
            ):
                res = srb.sync_all(config_path=cfg_path, output_dir=out_dir)

            self.assertIn("oahcom/dup", res["failed"])
            self.assertIn("oahcom/dup:duplicate[1]", res["failed"])
            data = json.loads(open(os.path.join(out_dir, srb.SYNC_STATUS_FILENAME), encoding="utf-8").read())
            self.assertEqual(data["repositories"]["oahcom/dup"]["status"], "failed")
            self.assertEqual(data["repositories"]["oahcom/dup:duplicate[1]"]["status"], "failed")
            self.assertEqual(data["counts"]["failed"], 2)

    def test_non_http_transient_errors_retry_and_succeed(self):
        import http.client, urllib.error
        for exc_obj in (
            urllib.error.URLError("dns blip"),
            TimeoutError("timed out"),
            http.client.IncompleteRead(b"part"),
            ConnectionResetError("reset"),
        ):
            attempts = {"n": 0}
            class _Resp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def geturl(self): return "https://raw.githubusercontent.com/oahcom/demo/main/.ai/BASELINE_PROMPT.md"
                def read(self, n=-1): return b"# OK\n"
            class _Opener:
                def open(self, req, timeout=15):
                    attempts["n"] += 1
                    if attempts["n"] == 1:
                        raise exc_obj
                    return _Resp()
            text = srb._fetch_validated_text(
                "https://raw.githubusercontent.com/oahcom/demo/main/.ai/BASELINE_PROMPT.md",
                opener=_Opener(),
                max_retries=2,
                retry_backoff_seconds=0.0,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(text, "# OK")
            self.assertEqual(attempts["n"], 2)


def test_write_sync_status_rejects_empty_repositories(tmp_path):
    with pytest.raises(ValueError, match="at least one repository entry"):
        srb._write_sync_status(str(tmp_path), {})


def test_write_sync_status_rejects_oversized_payload(tmp_path):
    big = {
        f"oahcom/repo-{i:04d}": {"status": "synced", "http_status": 200, "bytes": 100}
        for i in range(900)
    }
    with pytest.raises(ValueError, match="exceeds max size"):
        srb._write_sync_status(str(tmp_path), big)
    assert not (tmp_path / srb.SYNC_STATUS_FILENAME).exists()


def test_invalid_duplicate_entry_does_not_overwrite_prior_synced_status(tmp_path):
    import json
    from unittest import mock

    cfg_path = tmp_path / "cfg.json"
    out_dir = tmp_path / "out"
    cfg_path.write_text(
        json.dumps({
            "repositories": [
                {"repository": "oahcom/a"},
                {"repository": "oahcom/a", "optional": "yes"},
            ]
        }),
        encoding="utf-8",
    )
    with mock.patch.object(srb, "_fetch_validated_text", return_value="# OK"):
        res = srb.sync_all(config_path=str(cfg_path), output_dir=str(out_dir))

    assert res["succeeded"] == ["oahcom/a"]
    assert res["failed"] == ["oahcom/a:duplicate[1]"]
    data = json.loads((out_dir / srb.SYNC_STATUS_FILENAME).read_text(encoding="utf-8"))
    assert data["repositories"]["oahcom/a"]["status"] == "synced"
    assert data["repositories"]["oahcom/a:duplicate[1]"]["status"] == "failed"
    assert data["counts"]["synced"] == 1
    assert data["counts"]["failed"] == 1


def test_optional_404_skips_extra_files(tmp_path):
    import json
    import urllib.error
    from unittest import mock

    cfg_path = tmp_path / "cfg.json"
    out_dir = tmp_path / "out"
    cfg_path.write_text(
        json.dumps({
            "repositories": [
                {
                    "repository": "oahcom/opt-extra",
                    "optional": True,
                    "extra_files": [{"path": "docs/extra.md"}],
                }
            ]
        }),
        encoding="utf-8",
    )
    fetched = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    with mock.patch.object(srb, "_fetch_validated_text", side_effect=fake_fetch):
        res = srb.sync_all(config_path=str(cfg_path), output_dir=str(out_dir))

    assert len(fetched) == 1
    assert res["failed"] == []
    assert res["skipped"] == ["oahcom/opt-extra"]
    data = json.loads((out_dir / srb.SYNC_STATUS_FILENAME).read_text(encoding="utf-8"))
    assert data["counts"]["optional_404"] == 1
    assert data["counts"]["failed"] == 0


def test_parent_directory_symlink_rejected_before_mkdir_or_write(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    parent_link = tmp_path / "trusted-link"
    os.symlink(str(outside), str(parent_link))
    nested_output = str(parent_link / "nested-output")
    with pytest.raises(ValueError):
        srb._write_sync_status(
            nested_output,
            {"oahcom/demo": {"status": "synced", "http_status": 200, "bytes": 10}},
        )
    assert not (outside / "nested-output").exists()
    with pytest.raises(ValueError):
        srb._atomic_write_text(
            os.path.join(nested_output, "BASELINE_PROMPT.md"),
            "# Should Not Write",
        )
    assert not (outside / "nested-output").exists()


def test_429_retries_bounded_and_closes_http_errors():
    import urllib.error
    closed = {"n": 0}
    attempts = {"n": 0}
    sleeps = []

    class _TrackedHTTPError(urllib.error.HTTPError):
        def close(self):
            closed["n"] += 1
            super().close()

    class _Always429Opener:
        def open(self, req, timeout=15):
            attempts["n"] += 1
            raise _TrackedHTTPError(req.full_url, 429, "Too Many Requests", {}, None)

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        srb._fetch_validated_text(
            "https://raw.githubusercontent.com/oahcom/demo/main/.ai/BASELINE_PROMPT.md",
            opener=_Always429Opener(),
            max_retries=2,
            retry_backoff_seconds=0.25,
            sleep_fn=sleeps.append,
        )
    assert exc_info.value.code == 429
    assert attempts["n"] == 3
    assert closed["n"] == 2
    assert sleeps == [0.25, 0.5]


def test_open_pinned_dir_fd_never_calls_mkdir_on_existing_readonly_ancestors(tmp_path):
    import errno
    from unittest import mock

    target = tmp_path / "new-leaf"
    real_mkdir = os.mkdir
    mkdir_calls = []

    def guarded_mkdir(path, mode=0o777, *, dir_fd=None):
        mkdir_calls.append(path)
        if path != "new-leaf":
            raise OSError(errno.EROFS, "Read-only file system")
        return real_mkdir(path, mode, dir_fd=dir_fd)

    with mock.patch("os.mkdir", side_effect=guarded_mkdir):
        fd = srb._open_pinned_dir_fd(str(target), create=True)
        os.close(fd)
    assert mkdir_calls == ["new-leaf"]
    assert target.is_dir()


def test_sync_all_rejects_parent_symlink_without_writing_outside(tmp_path):
    from unittest import mock

    outside = tmp_path / "outside"
    outside.mkdir()
    parent_link = tmp_path / "trusted-link"
    os.symlink(str(outside), str(parent_link))
    nested_out = parent_link / "nested-out"

    cfg_path = tmp_path / "repos.json"
    cfg_path.write_text(
        json.dumps({"repositories": [{"repo": "oahcom/demo"}]}),
        encoding="utf-8",
    )

    with mock.patch.object(srb, "_fetch_validated_text", return_value="# Demo Baseline"):
        res = srb.sync_all(config_path=str(cfg_path), output_dir=str(nested_out))

    assert "oahcom/demo" in res["failed"]
    assert srb.SYNC_STATUS_FILENAME in res["failed"]
    assert res["succeeded"] == []
    assert not (outside / "nested-out").exists()


def test_sync_all_malformed_entries_and_primary_fail_still_syncs_extra(tmp_path):
    from unittest import mock

    cfg_path = tmp_path / "cfg.json"
    out_dir = tmp_path / "out"
    cfg_path.write_text(
        json.dumps({
            "repositories": [
                "not-a-dict",
                {"repository": "oahcom/bad-en", "enabled": "yes"},
                {"repository": "oahcom/bad-br", "branch": "../oops"},
                {"repository": "oahcom/bad-xf", "extra_files": "not-a-list"},
                {
                    "repository": "oahcom/fail-prim",
                    "extra_files": [
                        "bad-item",
                        {"path": "../bad"},
                        {"path": "ok.md", "filename": "a/b.md"},
                        {"path": "good.md"},
                    ],
                },
            ]
        }),
        encoding="utf-8",
    )

    def fake_fetch(url, **kwargs):
        if "/fail-prim/" in url and "BASELINE_PROMPT.md" in url:
            raise urllib.error.HTTPError(url, 500, "Err", {}, None)
        return "# OK"

    with mock.patch.object(srb, "_fetch_validated_text", side_effect=fake_fetch):
        res = srb.sync_all(config_path=str(cfg_path), output_dir=str(out_dir))

    assert "oahcom/fail-prim:good.md" in res["succeeded"]
    assert "oahcom/bad-xf" in res["succeeded"]
    for expected in (
        "entry[0]",
        "oahcom/bad-en",
        "oahcom/bad-br",
        "oahcom/bad-xf:extra_files",
        "oahcom/fail-prim",
        "oahcom/fail-prim:extra[0]",
        "oahcom/fail-prim:extra[1]",
        "oahcom/fail-prim:ok.md",
    ):
        assert expected in res["failed"]


def test_open_pinned_dir_fd_create_false_and_enotdir(tmp_path):
    missing = tmp_path / "does-not-exist"
    with pytest.raises(FileNotFoundError):
        srb._open_pinned_dir_fd(str(missing), create=False)
    assert not missing.exists()

    reg_file = tmp_path / "plain.txt"
    reg_file.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="symlink or non-directory"):
        srb._open_pinned_dir_fd(str(reg_file / "child"), create=True)
