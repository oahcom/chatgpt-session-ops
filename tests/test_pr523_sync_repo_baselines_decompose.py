from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from scripts import sync_repo_baselines as srb


class TestSyncRepoBaselinesDecompose(unittest.TestCase):
    def test_sync_all_malformed_entries_and_primary_fail_still_syncs_extra(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            cfg_path = tmp_path / "cfg.json"
            out_dir = tmp_path / "out"
            cfg_path.write_text(
                json.dumps(
                    {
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
                    }
                ),
                encoding="utf-8",
            )

            def fake_fetch(url, **kwargs):
                if "/fail-prim/" in url and "BASELINE_PROMPT.md" in url:
                    raise urllib.error.HTTPError(url, 500, "Err", {}, None)
                return "# OK"

            with mock.patch.object(srb, "_fetch_validated_text", side_effect=fake_fetch):
                res = srb.sync_all(config_path=str(cfg_path), output_dir=str(out_dir))

            self.assertIn("oahcom/fail-prim:good.md", res["succeeded"])
            self.assertIn("oahcom/bad-xf", res["succeeded"])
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
                self.assertIn(expected, res["failed"])

    def test_open_pinned_dir_fd_create_false_and_enotdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            missing = tmp_path / "does-not-exist"
            with self.assertRaises(FileNotFoundError):
                srb._open_pinned_dir_fd(str(missing), create=False)
            self.assertFalse(missing.exists())

            reg_file = tmp_path / "plain.txt"
            reg_file.write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "symlink or non-directory"):
                srb._open_pinned_dir_fd(str(reg_file / "child"), create=True)
