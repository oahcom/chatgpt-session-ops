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


    @staticmethod
    def _parse_systemd_seconds(raw: str) -> float:
        import re

        unit_multipliers = {
            "us": 1e-6,
            "usec": 1e-6,
            "ms": 1e-3,
            "msec": 1e-3,
            "s": 1.0,
            "sec": 1.0,
            "second": 1.0,
            "seconds": 1.0,
            "m": 60.0,
            "min": 60.0,
            "minute": 60.0,
            "minutes": 60.0,
            "h": 3600.0,
            "hr": 3600.0,
            "hour": 3600.0,
            "hours": 3600.0,
            "d": 86400.0,
            "day": 86400.0,
            "days": 86400.0,
        }
        text = raw.strip()
        if not text:
            raise AssertionError(f"Unsupported systemd duration format: {raw!r}")
        token_re = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)")
        total = 0.0
        pos = 0
        matched_any = False
        while pos < len(text):
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if pos >= len(text):
                break
            m = token_re.match(text, pos)
            if m is None:
                raise AssertionError(f"Unsupported systemd duration format: {raw!r}")
            val = float(m.group(1))
            unit = (m.group(2) or "s").lower()
            if unit not in unit_multipliers:
                raise AssertionError(f"Unsupported systemd duration format: {raw!r}")
            total += val * unit_multipliers[unit]
            pos = m.end()
            matched_any = True
        if not matched_any:
            raise AssertionError(f"Unsupported systemd duration format: {raw!r}")
        return total

    def test_parse_systemd_seconds_supports_systemd_time_spans(self):
        self.assertAlmostEqual(self._parse_systemd_seconds("100ms"), 0.1)
        self.assertAlmostEqual(self._parse_systemd_seconds("5"), 5.0)
        self.assertAlmostEqual(self._parse_systemd_seconds("120s"), 120.0)
        self.assertAlmostEqual(self._parse_systemd_seconds("1m 30s"), 90.0)
        self.assertAlmostEqual(self._parse_systemd_seconds("2min 500msec"), 120.5)
        with self.assertRaises(AssertionError):
            self._parse_systemd_seconds("infinity")

    def test_restarting_deploy_services_have_reachable_start_limit_window(self):
        import configparser

        repo_root = Path(__file__).resolve().parents[1]
        # Include a 7s per-attempt startup-failure budget (Refs #498 P2-1: 6-7s crash loop).
        min_startup_failure_s = 7.0
        units = (
            repo_root / "deploy" / "so-mcp.service",
            repo_root / "deploy" / "infra" / "keycloak" / "keycloak.service",
            repo_root / "deploy" / "infra" / "cloudflared" / "cloudflared.service",
        )
        for unit_path in units:
            with self.subTest(unit=str(unit_path.relative_to(repo_root))):
                parser = configparser.ConfigParser(interpolation=None, strict=False)
                parser.read_string(unit_path.read_text(encoding="utf-8"))
                restart = parser.get("Service", "Restart", fallback="no").strip().lower()
                self.assertNotIn(
                    restart,
                    ("", "no"),
                    "Managed restarting unit must keep an active Restart= directive",
                )
                raw_delay = parser.get("Service", "RestartSec", fallback="100ms").strip()
                raw_interval = parser.get("Unit", "StartLimitIntervalSec", fallback="").strip()
                raw_burst = parser.get("Unit", "StartLimitBurst", fallback="").strip()
                self.assertTrue(raw_interval, "StartLimitIntervalSec must be set in [Unit]")
                self.assertTrue(raw_burst, "StartLimitBurst must be set in [Unit]")
                delay_s = self._parse_systemd_seconds(raw_delay)
                interval_s = self._parse_systemd_seconds(raw_interval)
                burst = int(raw_burst)
                self.assertGreaterEqual(burst, 2)
                # Burst=N allows N starts; the (N+1)-th attempt (after N restarts + startup failures) trips the limit.
                min_reachable = burst * (delay_s + min_startup_failure_s)
                self.assertGreater(
                    interval_s,
                    min_reachable,
                    f"StartLimitIntervalSec={interval_s}s lacks headroom for burst={burst} "
                    f"with RestartSec={delay_s}s + startup_failure={min_startup_failure_s}s",
                )

if __name__ == "__main__":
    unittest.main()
