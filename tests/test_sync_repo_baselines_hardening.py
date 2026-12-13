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
