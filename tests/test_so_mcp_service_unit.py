"""Contract tests for the production SO MCP systemd unit."""

import unittest
from pathlib import Path


class SoMcpServiceUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.unit = (
            Path(__file__).resolve().parents[1] / "deploy" / "so-mcp.service"
        ).read_text(encoding="utf-8")

    def test_service_runs_from_repository_deployment_root(self):
        self.assertIn("WorkingDirectory=/srv/chatgpt-session-ops", self.unit)
        self.assertIn(
            "ExecStart=/srv/chatgpt-session-ops/.venv/bin/python -m scripts.run_mcp_server",
            self.unit,
        )
        self.assertNotIn("/opt/so-mcp", self.unit)

    def test_deployment_archive_includes_runtime_import_dependencies(self):
        paths_file = Path(__file__).resolve().parents[1] / "deploy" / "paths.txt"
        managed_paths = {
            line.strip()
            for line in paths_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        for required in (
            "src/session_ops/chatgpt_direct_client.py",
            "scripts/chatgpt_send.py",
            "scripts/pow_solver.py",
        ):
            with self.subTest(path=required):
                self.assertIn(required, managed_paths)

    def test_service_runs_with_account_vault_group(self):
        self.assertIn("User=ubuntu", self.unit)
        self.assertIn("Group=chatgpt-sender", self.unit)
        self.assertNotIn("Group=ubuntu", self.unit)

    def test_graceful_shutdown_window_covers_long_chatgpt_jobs(self):
        self.assertIn("TimeoutStopSec=1900", self.unit)
        self.assertNotIn("TimeoutStopSec=15", self.unit)

    def test_account_vault_is_read_only_and_runtime_is_writable(self):
        self.assertIn("ReadWritePaths=/var/lib/so-mcp\n", self.unit)
        self.assertIn(
            "ReadOnlyPaths=/var/lib/chatgpt-session-ops/accounts", self.unit
        )
        self.assertNotIn(
            "ReadWritePaths=/var/lib/so-mcp /var/lib/chatgpt-session-ops/accounts",
            self.unit,
        )

    def test_runtime_hardening_is_preserved(self):
        self.assertIn("LimitNOFILE=8192:524288", self.unit)
        self.assertIn("UMask=0077", self.unit)
        self.assertIn("NoNewPrivileges=true", self.unit)
        self.assertIn("ProtectSystem=strict", self.unit)
        self.assertIn("ProtectHome=true", self.unit)


if __name__ == "__main__":
    unittest.main()
