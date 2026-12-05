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
