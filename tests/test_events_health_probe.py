from __future__ import annotations

import contextlib
import http.server
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from scripts import check_so_mcp_events_health as probe
from src.session_ops.mcp_events import MCPEventsStore, MAX_DELIVERY_ATTEMPTS
from src.session_ops.mcp_event_dispatcher import MCPEventDispatcher


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
DOCUMENTATION_PATH = REPOSITORY_ROOT / "docs" / "EVENTS-OPERATIONS.md"
STATUS_CLASS_KEYS = ("2xx", "3xx", "4xx", "5xx", "other")


def readyz_snapshot(
    *,
    enabled: bool = True,
    running: bool = True,
    last_loop_at: float | None = 1_700_000_000.0,
    pending: int = 0,
    events_without_subscribers: int = 0,
    status: str = "ready",
    reasons: list[str] | None = None,
) -> dict:
    return {
        "status": status,
        "reasons": [] if reasons is None else reasons,
        "events": {
            "enabled": enabled,
            "dispatcher": {
                "running": running,
                "start_count": 1,
                "stop_count": 0,
                "loop_count": 10,
                "last_loop_at": last_loop_at,
                "last_delivery_at": 1_700_000_000.0,
                "last_exception_category": None,
                "last_exception_at": None,
                "consecutive_errors": 0,
                "delivery_count": 5,
                "last_batch_size": 2,
                "consumed_count": 5,
                "reconciled_count": 0,
            },
            "store": {
                "outbox": {
                    "events": 5,
                    "events_without_subscribers": events_without_subscribers,
                    "pending": pending,
                    "sending": 0,
                    "delivered": 5,
                    "failed": 0,
                    "dead_letter": 0,
                    "retry_exhausted": 0,
                    "attempts": 5,
                    "oldest_pending_age_seconds": 0.0,
                    "last_status_class": {
                        "2xx": 5,
                        "3xx": 0,
                        "4xx": 0,
                        "5xx": 0,
                        "other": 0,
                    },
                },
                "subscriptions": {
                    "active": 1,
                    "expired": 0,
                    "inactive": 0,
                },
                "callbacks": {
                    "callback_count": 5,
                    "callback_latency_ms_total": 100,
                    "callback_latency_ms_max": 30,
                    "callback_status_2xx": 5,
                    "callback_status_3xx": 0,
                    "callback_status_4xx": 0,
                    "callback_status_5xx": 0,
                    "callback_status_410": 0,
                    "callback_status_413": 0,
                    "callback_verification_failures": 0,
                    "subscription_refreshes": 0,
                    "secret_decryption_failures": 0,
                    "sqlite_busy_errors": 0,
                },
                "storage": {
                    "database_bytes": 4096,
                    "wal_bytes": 1024,
                },
            },
        },
    }


def start_http_server(handler_class):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_class)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}/readyz"


class ProbeSummaryTests(unittest.TestCase):
    def test_healthy_nested_snapshot_is_ok(self):
        snapshot = readyz_snapshot()
        report = probe.evaluate_readyz_snapshot(
            snapshot,
            now=1_700_000_010.0,
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["http_status"], 200)
        self.assertTrue(report["summary"]["enabled"])
        self.assertEqual(report["summary"]["dispatcher"]["last_loop_at"],
                         1_700_000_000.0)

    def test_nested_schema_is_used_instead_of_flat_fields(self):
        snapshot = readyz_snapshot()
        snapshot["events_enabled"] = False
        snapshot["dispatcher_running"] = False
        report = probe.evaluate_readyz_snapshot(
            snapshot,
            now=1_700_000_010.0,
        )
        self.assertEqual(report["status"], "ok")
        self.assertTrue(report["summary"]["enabled"])
        self.assertTrue(report["summary"]["dispatcher"]["running"])

    def test_dispatcher_stopped_is_critical(self):
        snapshot = readyz_snapshot(running=False)
        report = probe.evaluate_readyz_snapshot(snapshot, now=1_700_000_010.0)
        self.assertEqual(report["status"], "critical")
        self.assertIn("dispatcher_stopped", probe.alert_ids(report["alerts"]))

    def test_dispatcher_stale_uses_float_unix_timestamp(self):
        snapshot = readyz_snapshot(last_loop_at=1_699_999_900.5)
        report = probe.evaluate_readyz_snapshot(snapshot, now=1_700_000_000.5)
        self.assertIn("dispatcher_stale", probe.alert_ids(report["alerts"]))

    def test_pending_without_heartbeat_is_not_progressing(self):
        snapshot = readyz_snapshot(last_loop_at=None, pending=1)
        report = probe.evaluate_readyz_snapshot(snapshot, now=1_700_000_010.0)
        self.assertIn(
            "dispatcher_not_progressing",
            probe.alert_ids(report["alerts"]),
        )

    def test_events_disabled_is_only_critical_when_required(self):
        snapshot = readyz_snapshot(enabled=False)
        optional_report = probe.evaluate_readyz_snapshot(snapshot)
        required_report = probe.evaluate_readyz_snapshot(
            snapshot,
            require_events_enabled=True,
        )
        self.assertEqual(optional_report["status"], "ok")
        self.assertIn(
            "events_disabled_required",
            probe.alert_ids(required_report["alerts"]),
        )
        self.assertEqual(required_report["exit_code"], 2)

    def test_events_without_subscribers_is_warning_only(self):
        snapshot = readyz_snapshot(events_without_subscribers=1)
        report = probe.evaluate_readyz_snapshot(
            snapshot,
            now=1_700_000_010.0,
        )
        alerts = [
            alert for alert in report["alerts"]
            if alert["rule_id"] == "events_without_subscribers"
        ]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "warning")
        self.assertEqual(report["status"], "warning")
        self.assertEqual(report["exit_code"], 1)

    def test_events_without_subscribers_disabled_at_zero_threshold(self):
        snapshot = readyz_snapshot(events_without_subscribers=10)
        thresholds = probe.AlertThresholds(warn_events_without_subscribers=0)
        report = probe.evaluate_readyz_snapshot(
            snapshot,
            thresholds=thresholds,
        )
        self.assertNotIn(
            "events_without_subscribers",
            probe.alert_ids(report["alerts"]),
        )

    def test_last_status_class_is_allowlisted_integer_mapping(self):
        snapshot = readyz_snapshot()
        snapshot["events"]["store"]["outbox"]["last_status_class"] = {
            "2xx": 4,
            "3xx": 3,
            "4xx": 2,
            "5xx": 1,
            "other": 0,
            "unexpected": 999,
            "https://attacker.invalid/private": 100,
        }
        summary = probe._summary(snapshot["events"])
        self.assertEqual(
            summary["outbox"]["last_status_class"],
            {"2xx": 4, "3xx": 3, "4xx": 2, "5xx": 1, "other": 0},
        )
        self.assertTrue(all(
            isinstance(value, int)
            for value in summary["outbox"]["last_status_class"].values()
        ))

    def test_non_dict_last_status_class_becomes_empty_mapping(self):
        for value in ("5xx", ["2xx"], 5, None):
            with self.subTest(value=value):
                snapshot = readyz_snapshot()
                snapshot["events"]["store"]["outbox"]["last_status_class"] = value
                summary = probe._summary(snapshot["events"])
                self.assertEqual(summary["outbox"]["last_status_class"], {})

    def test_unknown_status_class_keys_are_removed(self):
        snapshot = readyz_snapshot()
        snapshot["events"]["store"]["outbox"]["last_status_class"] = {
            "2xx": 2,
            "unexpected": 100,
        }
        result = probe._summary(snapshot["events"])["outbox"]["last_status_class"]
        self.assertEqual(result, {
            "2xx": 2, "3xx": 0, "4xx": 0, "5xx": 0, "other": 0,
        })

    def test_negative_and_non_numeric_metrics_are_bounded(self):
        snapshot = readyz_snapshot()
        outbox = snapshot["events"]["store"]["outbox"]
        outbox["pending"] = -10
        outbox["events"] = "not-a-number"
        outbox["last_status_class"] = {"2xx": -4, "5xx": "bad"}
        summary = probe._summary(snapshot["events"])
        self.assertEqual(summary["outbox"]["pending"], 0)
        self.assertEqual(summary["outbox"]["events"], 0)
        self.assertEqual(summary["outbox"]["last_status_class"]["2xx"], 0)
        self.assertEqual(summary["outbox"]["last_status_class"]["5xx"], 0)

    def test_http_503_is_critical(self):
        report = probe.evaluate_readyz_snapshot(
            readyz_snapshot(),
            http_status=503,
        )
        self.assertIn("http_503", probe.alert_ids(report["alerts"]))
        self.assertEqual(report["exit_code"], 2)

    def test_degraded_status_maps_known_reason(self):
        snapshot = readyz_snapshot(
            status="degraded",
            reasons=["dispatcher_stale"],
        )
        report = probe.evaluate_readyz_snapshot(snapshot)
        self.assertIn("dispatcher_stale", probe.alert_ids(report["alerts"]))

    def test_degraded_status_without_known_reason_has_generic_rule(self):
        snapshot = readyz_snapshot(status="degraded", reasons=["unknown_reason"])
        report = probe.evaluate_readyz_snapshot(
            snapshot,
            now=1_700_000_010.0,
        )
        self.assertIn("server_degraded", probe.alert_ids(report["alerts"]))

    def test_unavailable_snapshot_is_critical(self):
        snapshot = readyz_snapshot()
        snapshot["events"]["snapshot"] = "unavailable"
        report = probe.evaluate_readyz_snapshot(snapshot)
        self.assertIn("snapshot_unavailable", probe.alert_ids(report["alerts"]))
        self.assertEqual(report["exit_code"], 2)

    def test_consecutive_errors_threshold(self):
        snapshot = readyz_snapshot()
        snapshot["events"]["dispatcher"]["consecutive_errors"] = 1
        report = probe.evaluate_readyz_snapshot(snapshot)
        self.assertIn("consecutive_errors", probe.alert_ids(report["alerts"]))

    def test_pending_age_and_count_thresholds(self):
        snapshot = readyz_snapshot(pending=20)
        snapshot["events"]["store"]["outbox"]["oldest_pending_age_seconds"] = 60.0
        report = probe.evaluate_readyz_snapshot(snapshot)
        ids = probe.alert_ids(report["alerts"])
        self.assertIn("pending_age_warning", ids)
        self.assertIn("pending_count_warning", ids)

    def test_retry_exhaustion_threshold(self):
        snapshot = readyz_snapshot()
        snapshot["events"]["store"]["outbox"]["retry_exhausted"] = 1
        report = probe.evaluate_readyz_snapshot(snapshot)
        self.assertIn("retry_exhausted", probe.alert_ids(report["alerts"]))

    def test_callback_thresholds(self):
        snapshot = readyz_snapshot()
        callbacks = snapshot["events"]["store"]["callbacks"]
        callbacks["callback_status_5xx"] = 3
        callbacks["callback_status_410"] = 1
        callbacks["callback_status_413"] = 1
        callbacks["callback_verification_failures"] = 1
        report = probe.evaluate_readyz_snapshot(snapshot)
        ids = probe.alert_ids(report["alerts"])
        self.assertIn("callback_5xx_warning", ids)
        self.assertIn("callback_410_warning", ids)
        self.assertIn("callback_413_warning", ids)
        self.assertIn("callback_verification_warning", ids)

    def test_secret_decryption_sqlite_and_wal_thresholds(self):
        snapshot = readyz_snapshot()
        store = snapshot["events"]["store"]
        store["callbacks"]["secret_decryption_failures"] = 1
        store["callbacks"]["sqlite_busy_errors"] = 1
        store["storage"]["wal_bytes"] = 52428800
        report = probe.evaluate_readyz_snapshot(snapshot)
        ids = probe.alert_ids(report["alerts"])
        self.assertIn("secret_decryption_failures", ids)
        self.assertIn("sqlite_busy_warning", ids)
        self.assertIn("wal_bytes_warning", ids)

    def test_threshold_validation_rejects_negative_values(self):
        thresholds = probe.AlertThresholds(warn_pending_count=-1)
        with self.assertRaises(ValueError):
            probe._validate_thresholds(thresholds)

    def test_threshold_validation_rejects_warning_above_critical(self):
        thresholds = probe.AlertThresholds(
            warn_pending_age_seconds=121.0,
            crit_pending_age_seconds=120.0,
        )
        with self.assertRaises(ValueError):
            probe._validate_thresholds(thresholds)

    def test_every_alert_has_exact_runbook_reference(self):
        snapshot = readyz_snapshot(running=False)
        report = probe.evaluate_readyz_snapshot(snapshot)
        for alert in report["alerts"]:
            self.assertEqual(
                alert["runbook_ref"],
                "docs/EVENTS-OPERATIONS.md#" + probe.RUNBOOK[alert["rule_id"]],
            )

    def test_evaluation_rejects_missing_required_nested_metric(self):
        snapshot = readyz_snapshot()
        del snapshot["events"]["dispatcher"]["consecutive_errors"]
        report = probe.evaluate_readyz_snapshot(
            snapshot,
            now=1_700_000_010.0,
        )
        self.assertIn("probe_error", probe.alert_ids(report["alerts"]))
        self.assertEqual(report["exit_code"], 2)

    def test_evaluation_rejects_negative_boolean_and_non_numeric_metrics(self):
        for invalid in (-1, True, float("nan"), "0"):
            with self.subTest(invalid=invalid):
                snapshot = readyz_snapshot()
                snapshot["events"]["store"]["outbox"]["pending"] = invalid
                report = probe.evaluate_readyz_snapshot(
                    snapshot,
                    now=1_700_000_010.0,
                )
                self.assertIn("probe_error", probe.alert_ids(report["alerts"]))
                self.assertEqual(report["exit_code"], 2)

    def test_unavailable_snapshot_returns_without_spurious_probe_error(self):
        snapshot = {"status": "ready", "reasons": [], "events": {
            "enabled": True,
            "snapshot": "unavailable",
        }}
        report = probe.evaluate_readyz_snapshot(snapshot, http_status=503)
        ids = probe.alert_ids(report["alerts"])
        self.assertIn("http_503", ids)
        self.assertIn("snapshot_unavailable", ids)
        self.assertNotIn("probe_error", ids)

    def test_disabled_events_still_report_degraded_server(self):
        snapshot = {
            "status": "degraded",
            "reasons": [],
            "events": {"enabled": False},
        }
        report = probe.evaluate_readyz_snapshot(
            snapshot,
            require_events_enabled=True,
        )
        ids = probe.alert_ids(report["alerts"])
        self.assertIn("events_disabled_required", ids)
        self.assertIn("server_degraded", ids)

    def test_count_threshold_rejects_float(self):
        with self.assertRaises(ValueError):
            probe._validate_thresholds(
                probe.AlertThresholds(warn_pending_count=1.5)
            )


class ProbeHttpTests(unittest.TestCase):
    def test_real_loopback_readyz_endpoint(self):
        body = json.dumps(readyz_snapshot()).encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server, thread, url = start_http_server(Handler)
        try:
            snapshot, status = probe.probe_readyz_url(url)
            self.assertEqual(status, 200)
            self.assertEqual(snapshot["events"]["enabled"], True)
            report = probe.evaluate_readyz_snapshot(
                snapshot,
                http_status=status,
                now=1_700_000_010.0,
            )
            self.assertEqual(report["exit_code"], 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_redirect_is_refused_without_following_it(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            def log_message(self, *_args):
                pass

        server, thread, url = start_http_server(Handler)
        try:
            snapshot, status = probe.probe_readyz_url(url)
            self.assertEqual(snapshot, {"error_category": "RedirectRefused"})
            self.assertEqual(status, 302)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_invalid_json_response_has_json_decode_category(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"{not-json"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server, thread, url = start_http_server(Handler)
        try:
            snapshot, status = probe.probe_readyz_url(url)
            self.assertEqual(snapshot, {"error_category": "JSONDecodeError"})
            self.assertEqual(status, 200)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_transport_error_is_bounded(self):
        class BrokenOpener:
            def open(self, *_args, **_kwargs):
                raise OSError("injected transport failure")

        with mock.patch.object(
            probe.urllib.request,
            "build_opener",
            return_value=BrokenOpener(),
        ):
            snapshot, status = probe.probe_readyz_url(
                "http://127.0.0.1:1/readyz",
            )
        self.assertEqual(snapshot, {"error_category": "OSError"})
        self.assertIsNone(status)

    def test_non_object_json_is_invalid_payload(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"[]"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server, thread, url = start_http_server(Handler)
        try:
            snapshot, status = probe.probe_readyz_url(url)
            self.assertEqual(snapshot, {"error_category": "InvalidPayload"})
            self.assertEqual(status, 200)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class ProbeCliAndDocumentationTests(unittest.TestCase):
    def test_cli_snapshot_file_uses_float_now_and_json_default(self):
        snapshot = readyz_snapshot()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            output = __import__("io").StringIO()
            with mock.patch("sys.stdout", output):
                exit_code = probe.main([
                    "--snapshot-file", str(path),
                    "--now", "1700000010.5",
                ])
        report = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["http_status"], None)

    def test_cli_text_format_and_warning_exit_code(self):
        snapshot = readyz_snapshot(events_without_subscribers=1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            output = __import__("io").StringIO()
            with mock.patch("sys.stdout", output):
                exit_code = probe.main([
                    "--snapshot-file", str(path),
                    "--format", "text",
                    "--now", "1700000010.0",
                ])
        self.assertEqual(exit_code, 1)
        self.assertIn("MCP Events health: warning", output.getvalue())
        self.assertIn("WARNING events_without_subscribers", output.getvalue())

    def test_documentation_contains_every_runbook_rule_and_anchor(self):
        documentation = DOCUMENTATION_PATH.read_text(encoding="utf-8")
        for rule_id, anchor in probe.RUNBOOK.items():
            with self.subTest(rule_id=rule_id):
                self.assertIn(f"`{rule_id}`", documentation)
                self.assertIn(f'id="{anchor}"', documentation)

    def test_default_url_format_and_exit_code_contract(self):
        args = probe._parse_args([])
        self.assertEqual(args.url, "http://127.0.0.1:8791/readyz")
        self.assertEqual(args.format, "json")
        self.assertEqual(
            probe.SEVERITY_CODE,
            {"ok": 0, "warning": 1, "critical": 2},
        )


class RedactionTests(unittest.TestCase):
    def setUp(self):
        self.injected = {
            "url": "https://redact-me.invalid/private/path?token=URL_SECRET_91",
            "authorization": "Bearer BEARER_SECRET_82",
            "event_id": "evt_EVENT_IDENTIFIER_73",
            "work_item_id": "wi_WORKITEM_IDENTIFIER_64",
            "principal_id": "principal_PRINCIPAL_IDENTIFIER_55",
        }

    def _assert_not_present(self, rendered: str):
        for secret in self.injected.values():
            self.assertNotIn(secret, rendered)
        self.assertNotIn("URL_SECRET_91", rendered)
        self.assertNotIn("BEARER_SECRET_82", rendered)
        self.assertNotIn("EVENT_IDENTIFIER_73", rendered)
        self.assertNotIn("WORKITEM_IDENTIFIER_64", rendered)
        self.assertNotIn("PRINCIPAL_IDENTIFIER_55", rendered)

    def test_unknown_payload_fields_never_enter_json_or_text_report(self):
        snapshot = readyz_snapshot()
        snapshot["unexpected_payload"] = dict(self.injected)
        snapshot["events"]["unexpected_payload"] = dict(self.injected)
        snapshot["events"]["store"]["outbox"]["unexpected_payload"] = dict(
            self.injected
        )
        snapshot["reasons"] = [
            self.injected["url"],
            self.injected["authorization"],
            self.injected["event_id"],
            self.injected["work_item_id"],
            self.injected["principal_id"],
        ]
        report = probe.evaluate_readyz_snapshot(snapshot)
        json_output = json.dumps(report, sort_keys=True)
        text_output = probe.format_text_report(report)
        self._assert_not_present(json_output)
        self._assert_not_present(text_output)
        for unexpected_key in (
            "unexpected_payload", "authorization", "event_id",
            "work_item_id", "principal_id",
        ):
            self.assertNotIn(unexpected_key, json_output)
            self.assertNotIn(unexpected_key, text_output)

    def test_degraded_reason_strings_are_not_reflected(self):
        snapshot = readyz_snapshot(
            status="degraded",
            reasons=[
                "dispatcher_stale",
                self.injected["url"],
                self.injected["authorization"],
                self.injected["event_id"],
                self.injected["work_item_id"],
                self.injected["principal_id"],
            ],
        )
        report = probe.evaluate_readyz_snapshot(snapshot)
        rendered = json.dumps(report) + probe.format_text_report(report)
        self._assert_not_present(rendered)

    def test_error_report_does_not_reflect_exception_message(self):
        injected_error = (
            self.injected["url"] + " " +
            self.injected["authorization"] + " " +
            self.injected["event_id"] + " " +
            self.injected["work_item_id"] + " " +
            self.injected["principal_id"]
        )
        snapshot = {"error_category": injected_error}
        report = probe.evaluate_readyz_snapshot(snapshot)
        rendered = json.dumps(report) + probe.format_text_report(report)
        self._assert_not_present(rendered)
        self.assertEqual(report["error_category"], "other")

    def test_error_category_allowlist_is_bounded(self):
        self.assertEqual(probe._category("RedirectRefused"), "RedirectRefused")
        self.assertEqual(probe._category("InvalidPayload"), "InvalidPayload")
        self.assertEqual(probe._category("injected arbitrary value"), "other")


class MCPEventsFaultDrillIntegrationTests(unittest.TestCase):
    def test_health_snapshot_and_readonly_db_have_no_filesystem_security_side_effects(self):
        with tempfile.TemporaryDirectory() as directory:
            store, _db_path = self._new_store(directory)
            with (
                mock.patch(
                    "src.session_ops.events_store.schema_init.prepare_private_sqlite_path"
                ) as prepare_path,
                mock.patch(
                    "src.session_ops.events_store.schema_init.secure_sqlite_artifacts"
                ) as secure_artifacts,
                mock.patch("os.chmod") as chmod,
            ):
                store.health_snapshot()
                with store._readonly_db() as db:
                    self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)

            prepare_path.assert_not_called()
            chmod.assert_not_called()
            secure_artifacts.assert_not_called()

    def test_readonly_db_does_not_create_a_missing_database(self):
        with tempfile.TemporaryDirectory() as directory:
            missing_db = os.path.join(directory, "not-created-by-readonly.sqlite3")
            store = MCPEventsStore.__new__(MCPEventsStore)
            store.database = missing_db
            store._metrics_lock = threading.Lock()
            store._process_metrics = {"sqlite_busy_errors": 0}

            with self.assertRaises(sqlite3.OperationalError):
                with store._readonly_db():
                    self.fail("a missing database must not be created by a read-only open")
            self.assertFalse(os.path.exists(missing_db))

    def test_real_store_dispatcher_health_served_over_loopback_readyz(self):
        with tempfile.TemporaryDirectory() as directory:
            store, db_path = self._new_store(directory)
            dispatcher = MCPEventDispatcher(
                store,
                poll_seconds=0.05,
                cleanup_interval_seconds=3600,
            )
            dispatcher.start()
            try:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    health = dispatcher.health_snapshot()
                    if health.get("running") is True:
                        break
                    time.sleep(0.02)
                self.assertTrue(dispatcher.health_snapshot()["running"])

                snapshot = {
                    "status": "ready",
                    "reasons": [],
                    "events": {
                        "enabled": True,
                        "dispatcher": dispatcher.health_snapshot(),
                        "store": store.health_snapshot(),
                    },
                }
                body = json.dumps(snapshot).encode("utf-8")

                class Handler(http.server.BaseHTTPRequestHandler):
                    def do_GET(self):
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def log_message(self, *_args):
                        pass

                server, thread, url = start_http_server(Handler)
                try:
                    actual, status = probe.probe_readyz_url(url)
                    self.assertEqual(status, 200)
                    self.assertEqual(actual["events"]["enabled"], True)
                    report = probe.evaluate_readyz_snapshot(
                        actual,
                        now=time.time(),
                        http_status=status,
                    )
                    self.assertIn(report["status"], ("ok", "warning", "critical"))
                    self.assertIn("outbox", report["summary"])
                    self.assertIn("callbacks", report["summary"])
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)
            finally:
                dispatcher.stop()
                self.assertFalse(dispatcher.health_snapshot()["running"])

    def test_real_store_callback_status_metrics_for_410_413_and_5xx(self):
        with tempfile.TemporaryDirectory() as directory:
            for status_code, metric in (
                (410, "callback_status_410"),
                (413, "callback_status_413"),
                (503, "callback_status_5xx"),
            ):
                with self.subTest(status_code=status_code):
                    db_path = os.path.join(directory, f"status-{status_code}.db")
                    store = MCPEventsStore(
                        db_path,
                        encryption_key=b"E" * 32,
                        post_json=lambda *_args, code=status_code: (code, b""),
                    )
                    store._post_with_metrics(
                        "https://example.invalid/",
                        b"{}",
                        {},
                    )
                    metrics = store.health_snapshot()["callbacks"]
                    self.assertGreaterEqual(metrics[metric], 1)

    def test_real_store_secret_and_sqlite_fault_counters(self):
        with tempfile.TemporaryDirectory() as directory:
            store, _db_path = self._new_store(directory)
            store._increment_metric("secret_decryption_failures")
            store._increment_metric("sqlite_busy_errors")
            callbacks = store.health_snapshot()["callbacks"]
            self.assertGreaterEqual(callbacks["secret_decryption_failures"], 1)
            self.assertGreaterEqual(callbacks["sqlite_busy_errors"], 1)
            snapshot = {
                "status": "ready",
                "reasons": [],
                "events": {
                    "enabled": True,
                    "dispatcher": {
                        "running": True,
                        "last_loop_at": time.time(),
                        "consecutive_errors": 0,
                    },
                    "store": store.health_snapshot(),
                },
            }
            report = probe.evaluate_readyz_snapshot(
                snapshot,
                now=time.time(),
            )
            ids = probe.alert_ids(report["alerts"])
            self.assertIn("secret_decryption_failures", ids)
            self.assertIn("sqlite_busy_warning", ids)

    def test_real_store_schema_contains_expected_events_tables(self):
        with tempfile.TemporaryDirectory() as directory:
            store, _db_path = self._new_store(directory)
            with store._db() as db:
                rows = db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            names = {
                row["name"] if hasattr(row, "keys") else row[0]
                for row in rows
            }
            self.assertTrue({
                "event_subscriptions",
                "event_outbox",
                "event_deliveries",
            }.issubset(names))

    def test_health_snapshot_indexes_and_covering_query_plans(self):
        with tempfile.TemporaryDirectory() as directory:
            store, _db_path = self._new_store(directory)
            with store._readonly_db() as db:
                indexes = {
                    row["name"]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    ).fetchall()
                }
                self.assertIn("idx_event_outbox_name_event_id", indexes)
                self.assertIn("idx_event_deliveries_status_event", indexes)

                unsub_plan = [
                    row["detail"]
                    for row in db.execute(
                        """EXPLAIN QUERY PLAN
                           SELECT count(*) FROM event_outbox e
                           WHERE e.name='chatgpt.job.completed'
                             AND NOT EXISTS (
                                 SELECT 1 FROM event_deliveries d WHERE d.event_id=e.event_id
                             )"""
                    ).fetchall()
                ]
                self.assertTrue(
                    any("USING COVERING INDEX idx_event_outbox_name_event_id" in line for line in unsub_plan),
                    f"unexpected unsubscribed plan: {unsub_plan}",
                )
                self.assertFalse(
                    any(line.startswith("SCAN e") or "SCAN event_outbox" in line for line in unsub_plan),
                    f"full table scan detected in unsubscribed plan: {unsub_plan}",
                )

                oldest_plan = [
                    row["detail"]
                    for row in db.execute(
                        """EXPLAIN QUERY PLAN
                           SELECT MIN(e.created_at) AS oldest
                           FROM event_deliveries d JOIN event_outbox e ON e.event_id=d.event_id
                           WHERE d.status IN ('pending','sending')"""
                    ).fetchall()
                ]
                self.assertTrue(
                    any("USING COVERING INDEX idx_event_deliveries_status_event" in line for line in oldest_plan),
                    f"unexpected oldest_pending plan: {oldest_plan}",
                )

    def test_health_snapshot_empty_and_mixed_state_aggregates(self):
        now = 1_700_000_500.0
        with tempfile.TemporaryDirectory() as directory:
            db_path = os.path.join(directory, "snapshot-agg.sqlite3")
            store = MCPEventsStore(
                db_path,
                encryption_key=b"E" * 32,
                clock=lambda: now,
                post_json=lambda *_args: (204, b""),
            )
            empty = store.health_snapshot()["outbox"]
            self.assertEqual(empty["events"], 0)
            self.assertEqual(empty["events_without_subscribers"], 0)
            self.assertEqual(empty["pending"], 0)
            self.assertEqual(empty["sending"], 0)
            self.assertEqual(empty["delivered"], 0)
            self.assertEqual(empty["failed"], 0)
            self.assertEqual(empty["dead_letter"], 0)
            self.assertEqual(empty["retry_exhausted"], 0)
            self.assertEqual(empty["attempts"], 0)
            self.assertEqual(empty["oldest_pending_age_seconds"], 0)
            self.assertEqual(empty["last_status_class"], {})

            with store._db() as db:
                db.execute(
                    """INSERT INTO event_subscriptions
                       (id, tenant_id, principal_id, name, arguments_json, callback_url,
                        secret_enc, active, created_at)
                       VALUES ('sub1', 't1', 'p1', 'chatgpt.job.completed', '{}',
                               'https://example.invalid/cb', X'00', 1, 1700000000)"""
                )
                outbox_rows = [
                    ("e1", "k1", "t1", "p1", "chatgpt.job.completed", "{}", now - 90.0),
                    ("e2", "k2", "t1", "p1", "chatgpt.job.completed", "{}", now - 40.0),
                    ("e3", "k3", "t1", "p1", "chatgpt.job.completed", "{}", now - 30.0),
                    ("e4", "k4", "t1", "p1", "chatgpt.job.completed", "{}", now - 20.0),
                    ("e5", "k5", "t1", "p1", "chatgpt.job.completed", "{}", now - 10.0),
                    ("e6", "k6", "t1", "p1", "chatgpt.job.completed", "{}", now - 5.0),
                    ("e7", "k7", "t1", "p1", "other.event", "{}", now - 5.0),
                ]
                db.executemany(
                    "INSERT INTO event_outbox (event_id, event_key, tenant_id, principal_id, name, data_json, created_at) VALUES (?,?,?,?,?,?,?)",
                    outbox_rows,
                )
                delivery_rows = [
                    ("e1", "sub1", "pending", 1, 0, None),
                    ("e2", "sub1", "sending", 2, 0, 503),
                    ("e3", "sub1", "delivered", 1, 0, 200),
                    ("e4", "sub1", "failed", MAX_DELIVERY_ATTEMPTS, 0, 429),
                    ("e5", "sub1", "failed", 1, 0, 199),
                ]
                db.executemany(
                    "INSERT INTO event_deliveries (event_id, subscription_id, status, attempts, next_attempt_at, last_status) VALUES (?,?,?,?,?,?)",
                    delivery_rows,
                )

            with mock.patch("src.session_ops.events_store.schema_init.secure_sqlite_artifacts") as sec_mock:
                mixed = store.health_snapshot()["outbox"]
                sec_mock.assert_not_called()

            self.assertEqual(mixed["events"], 7)
            self.assertEqual(mixed["events_without_subscribers"], 1)
            self.assertEqual(mixed["pending"], 1)
            self.assertEqual(mixed["sending"], 1)
            self.assertEqual(mixed["delivered"], 1)
            self.assertEqual(mixed["failed"], 2)
            self.assertEqual(mixed["dead_letter"], 2)
            self.assertEqual(mixed["retry_exhausted"], 1)
            self.assertEqual(mixed["attempts"], 1 + 2 + 1 + MAX_DELIVERY_ATTEMPTS + 1)
            self.assertEqual(mixed["oldest_pending_age_seconds"], 90)
            self.assertEqual(mixed["last_status_class"], {"2xx": 1, "4xx": 1, "5xx": 1, "other": 1})

    @staticmethod
    def _new_store(directory: str):
        db_path = os.path.join(directory, "fault-drill.sqlite3")
        store = MCPEventsStore(
            db_path,
            encryption_key=b"E" * 32,
            post_json=lambda *_args: (204, b""),
        )
        return store, db_path

    def test_load_snapshot_from_file_and_degraded_unknown_reason_boundaries(self):
        with tempfile.TemporaryDirectory() as directory:
            bad_list = os.path.join(directory, "list.json")
            with open(bad_list, "w", encoding="utf-8") as handle:
                handle.write("[1, 2, 3]")
            self.assertEqual(
                probe._load_snapshot_from_file(bad_list),
                {"error_category": "InvalidPayload"},
            )
            missing = os.path.join(directory, "missing.json")
            self.assertEqual(
                probe._load_snapshot_from_file(missing),
                {"error_category": "FileNotFoundError"},
            )

        alerts = []
        probe._check_degraded_reasons(
            alerts, {"status": "degraded", "reasons": ["unmapped_reason"]}
        )
        self.assertEqual(probe.alert_ids(alerts), {"server_degraded"})


if __name__ == "__main__":
    unittest.main()
