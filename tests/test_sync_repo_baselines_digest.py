import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import sync_repo_baselines


class _FakeResp:
    def __init__(self, body: bytes, *, url: str):
        self._buf = io.BytesIO(body)
        self._url = url

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeOpener:
    def __init__(self, fn):
        self._fn = fn

    def open(self, req, timeout=15):
        return self._fn(req, timeout=timeout)


class SyncRepoBaselineDigestTests(unittest.TestCase):
    def test_validate_github_api_branch_url_ssrf_boundaries(self) -> None:
        ok = "https://api.github.com/repos/oahcom/demo/branches/main"
        self.assertEqual(sync_repo_baselines._validate_github_api_branch_url(ok), ok)
        bad_urls = [
            "http://api.github.com/repos/oahcom/demo/branches/main",
            "https://evil.example/repos/oahcom/demo/branches/main",
            "https://user:pass@api.github.com/repos/oahcom/demo/branches/main",
            "https://api.github.com:8443/repos/oahcom/demo/branches/main",
            "https://api.github.com/repos/oahcom/demo/branches/main?x=1",
            "https://api.github.com/repos/oahcom/demo/contents/foo",
            "https://api.github.com/repos/oahcom/../branches/main",
            "https://api.github.com/repos/oahcom/demo/branches/%2e%2e/secret",
        ]
        for bad in bad_urls:
            with self.assertRaises(ValueError):
                sync_repo_baselines._validate_github_api_branch_url(bad)
        with self.assertRaises(ValueError):
            sync_repo_baselines._validate_raw_url(ok)

    def test_validate_baseline_digest_json_bounds_and_identity(self) -> None:
        head_sha = "a" * 40
        good = (json.dumps({
            "format_version": 2,
            "repo": "oahcom/demo-repo",
            "head_sha": head_sha,
            "required_contexts": ["ci / test"],
            "architecture_red_lines": ["No bypass"],
        }, separators=(",", ":")) + "\n").encode("utf-8")
        self.assertEqual(
            sync_repo_baselines._validate_baseline_digest_json(
                good, expected_repo="oahcom/Demo-Repo", expected_head_sha=head_sha,
            ),
            good,
        )
        with self.assertRaisesRegex(ValueError, "repo mismatch"):
            sync_repo_baselines._validate_baseline_digest_json(
                good, expected_repo="oahcom/other", expected_head_sha=head_sha,
            )
        with self.assertRaisesRegex(ValueError, "head_sha mismatch"):
            sync_repo_baselines._validate_baseline_digest_json(
                good, expected_repo="oahcom/demo-repo", expected_head_sha="b" * 40,
            )
        with self.assertRaisesRegex(ValueError, "LF-only"):
            sync_repo_baselines._validate_baseline_digest_json(
                good.replace(b"\n", b"\r\n"), expected_repo="oahcom/demo-repo",
            )
        for bad_fv in (1, 3, True, None):
            bad_fv_bytes = (json.dumps({
                "format_version": bad_fv,
                "repo": "oahcom/demo-repo",
                "head_sha": head_sha,
                "required_contexts": ["ci / test"],
                "architecture_red_lines": ["No bypass"],
            }, separators=(",", ":")) + "\n").encode("utf-8")
            with self.assertRaisesRegex(ValueError, "format_version"):
                sync_repo_baselines._validate_baseline_digest_json(
                    bad_fv_bytes, expected_repo="oahcom/demo-repo", expected_head_sha=head_sha,
                )
        oversized = (json.dumps({
            "repo": "oahcom/demo",
            "head_sha": head_sha,
            "required_contexts": ["c"],
            "architecture_red_lines": ["x" * 4100],
        }) + "\n").encode("utf-8")
        with self.assertRaisesRegex(ValueError, "size invalid"):
            sync_repo_baselines._validate_baseline_digest_json(
                oversized, expected_repo="oahcom/demo", expected_head_sha=head_sha,
            )

    @unittest.skipIf(os.name == "nt", "POSIX dir_fd/O_NOFOLLOW/fchmod required")
    def test_sync_baseline_digest_json_verified_and_rejects_bad(self) -> None:
        head_sha = "a" * 40
        other_sha = "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "repo-baselines"
            cfg = root / "cfg.json"
            cfg.write_text(json.dumps({
                "repositories": [
                    {"repository": "oahcom/demo-repo", "branch": "trunk", "sync_baseline_digest": True},
                    {"repository": "oahcom/bad-sha", "sync_baseline_digest": True},
                    {"repository": "oahcom/bad-repo", "sync_baseline_digest": True},
                    {"repository": "oahcom/bad-sidecar", "sync_baseline_digest": True},
                    {"repository": "oahcom/crlf-sidecar", "sync_baseline_digest": True},
                    {"repository": "oahcom/redir-repo", "sync_baseline_digest": True},
                ],
            }), encoding="utf-8")
            good_bytes = (json.dumps({
                "format_version": 2,
                "repo": "oahcom/demo-repo",
                "head_sha": head_sha,
                "required_contexts": ["ci / test"],
                "architecture_red_lines": ["No bypass"],
            }, separators=(",", ":")) + "\n").encode("utf-8")
            good_sha256 = hashlib.sha256(good_bytes).hexdigest()
            bad_sidecar_bytes = (json.dumps({
                "format_version": 2,
                "repo": "oahcom/bad-sidecar",
                "head_sha": head_sha,
                "required_contexts": ["ci / test"],
                "architecture_red_lines": ["No bypass"],
            }, separators=(",", ":")) + "\n").encode("utf-8")

            def fake_open(req, timeout=15):
                url = req.full_url
                if url.endswith("/.ai/BASELINE_PROMPT.md"):
                    return _FakeResp(b"# OK\n", url=url)
                if url.startswith("https://api.github.com/repos/oahcom/redir-repo/"):
                    return _FakeResp(b"{}", url="https://evil.example/redirected")
                if url.startswith("https://api.github.com/"):
                    return _FakeResp(json.dumps({"commit": {"sha": head_sha}}).encode(), url=url)
                if "/demo-repo/" in url:
                    if url.endswith("/baseline-digest.sha256"):
                        return _FakeResp((good_sha256 + "\n").encode("ascii"), url=url)
                    return _FakeResp(good_bytes, url=url)
                if "/bad-sidecar/" in url:
                    if url.endswith("/baseline-digest.sha256"):
                        return _FakeResp(("0" * 64 + "\n").encode("ascii"), url=url)
                    return _FakeResp(bad_sidecar_bytes, url=url)
                if "/crlf-sidecar/" in url:
                    body = (json.dumps({
                        "format_version": 2,
                        "repo": "oahcom/crlf-sidecar",
                        "head_sha": head_sha,
                        "required_contexts": ["ci / test"],
                        "architecture_red_lines": ["No bypass"],
                    }, separators=(",", ":")) + "\n").encode("utf-8")
                    if url.endswith("/baseline-digest.sha256"):
                        return _FakeResp((hashlib.sha256(body).hexdigest() + "\r\n").encode("ascii"), url=url)
                    return _FakeResp(body, url=url)
                if "/bad-sha/" in url:
                    body = json.dumps({"format_version": 2, "repo": "oahcom/bad-sha", "head_sha": other_sha, "required_contexts": ["ci"], "architecture_red_lines": ["r"]}).encode() + b"\n"
                    return _FakeResp(body, url=url)
                body = json.dumps({"format_version": 2, "repo": "oahcom/other-repo", "head_sha": head_sha, "required_contexts": ["ci"], "architecture_red_lines": ["r"]}).encode() + b"\n"
                return _FakeResp(body, url=url)

            with mock.patch.object(sync_repo_baselines, "_build_opener", return_value=_FakeOpener(fake_open)):
                res = sync_repo_baselines.sync_all(config_path=str(cfg), output_dir=str(out_dir), token="secret-tok")

            self.assertIn("oahcom/demo-repo:baseline_digest.json", res["succeeded"])
            self.assertEqual(
                (out_dir / "oahcom" / "demo-repo" / "baseline_digest.json").read_bytes(),
                good_bytes,
            )
            self.assertEqual(
                set(res["failed"]),
                {
                    "oahcom/bad-sha:baseline_digest.json",
                    "oahcom/bad-repo:baseline_digest.json",
                    "oahcom/bad-sidecar:baseline_digest.json",
                    "oahcom/crlf-sidecar:baseline_digest.json",
                    "oahcom/redir-repo:baseline_digest.json",
                },
            )
            self.assertFalse((out_dir / "oahcom" / "bad-sha" / "baseline_digest.json").exists())
            self.assertFalse((out_dir / "oahcom" / "bad-repo" / "baseline_digest.json").exists())
            self.assertFalse((out_dir / "oahcom" / "bad-sidecar" / "baseline_digest.json").exists())
