"""Compatibility and cold-import regression tests for direct_client_pkg."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops import chatgpt_direct_client as facade
from src.session_ops import direct_client_pkg
from src.session_ops.direct_client_pkg import common
from src.session_ops.direct_client_pkg import ChatGPTDirectClient as PackageClient
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient as FacadeClient


class DirectClientPackageCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository_root = Path(__file__).resolve().parents[1]

    def _failure_api(self) -> SimpleNamespace:
        return SimpleNamespace(
            last_send_stage="requirements",
            last_status=503,
            last_error="upstream 503",
        )

    def test_from_env_defaults_to_repository_root(self) -> None:
        self.assertTrue((self.repository_root / "src").is_dir())
        self.assertTrue((self.repository_root / "scripts").is_dir())

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CHATGPT_SESSION_OPS_ROOT", None)
            with patch.object(
                PackageClient, "__init__", return_value=None
            ) as mocked_init:
                PackageClient.from_env("/var/tmp/test-from-env.sqlite3")

        mocked_init.assert_called_once()
        self.assertEqual(
            mocked_init.call_args.kwargs["repository_root"],
            self.repository_root,
        )

    def test_direct_package_and_facade_share_class_and_runtime_objects(
        self,
    ) -> None:
        self.assertIs(PackageClient, FacadeClient)
        self.assertIs(
            direct_client_pkg.ChatGPTDirectClient,
            facade.ChatGPTDirectClient,
        )

        for name in (
            "_PROCESS_CLI_OWNER_LOCK",
            "_ACTIVE_DIRECT_CLIENTS",
            "logger",
            "_LOGGER",
        ):
            with self.subTest(name=name):
                self.assertIs(
                    getattr(direct_client_pkg, name),
                    getattr(facade, name),
                )

    def test_known_send_failure_matches_between_import_paths(self) -> None:
        pkg_res = PackageClient._known_send_failure(self._failure_api(), 503)
        fac_res = FacadeClient._known_send_failure(self._failure_api(), 503)

        self.assertIsInstance(pkg_res, facade.SessionOpsError)
        self.assertIsInstance(fac_res, facade.SessionOpsError)
        self.assertEqual(
            (pkg_res.code, pkg_res.retryable, str(pkg_res)),
            (fac_res.code, fac_res.retryable, str(fac_res)),
        )

    def test_cold_direct_package_import_resolves_proxy_without_facade(self) -> None:
        script = r'''
import sys
from types import SimpleNamespace

from src.session_ops.direct_client_pkg import ChatGPTDirectClient

assert "src.session_ops.chatgpt_direct_client" not in sys.modules

api = SimpleNamespace(
    last_send_stage="requirements",
    last_status=503,
    last_error="upstream 503",
)
result = ChatGPTDirectClient._known_send_failure(api, 503)

assert result is not None
assert hasattr(result, "code")
assert hasattr(result, "retryable")
assert str(result)
assert "src.session_ops.chatgpt_direct_client" not in sys.modules
'''
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=self.repository_root,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=(
                f"Cold direct-package subprocess failed.\n"
                f"stdout:\n{completed.stdout}\n"
                f"stderr:\n{completed.stderr}"
            ),
        )

    def test_facade_attr_preserves_falsy_zero(self) -> None:
        with patch.object(
            facade, "SESSION_READ_CONTENT_BUDGET_BYTES", 0
        ):
            self.assertEqual(
                common._facade_attr(
                    "SESSION_READ_CONTENT_BUDGET_BYTES", 123
                ),
                0,
            )

    def test_facade_attr_preserves_explicit_none(self) -> None:
        with patch.object(
            facade, "SESSION_READ_CONTENT_BUDGET_BYTES", None
        ):
            self.assertIsNone(
                common._facade_attr(
                    "SESSION_READ_CONTENT_BUDGET_BYTES", 123
                )
            )


if __name__ == "__main__":
    unittest.main()
