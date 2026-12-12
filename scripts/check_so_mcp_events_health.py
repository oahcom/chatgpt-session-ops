#!/usr/bin/env python3
"""Secret-free MCP Events /readyz health and alert threshold probe.

Python 3.11+, standard library only.

Exit codes:
    0: OK
    1: WARNING
    2: CRITICAL
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


SEVERITY_CODE = {"ok": 0, "warning": 1, "critical": 2}

RUNBOOK = {
    "probe_error": "probe-errors",
    "http_503": "readiness-degraded",
    "server_degraded": "readiness-degraded",
    "snapshot_unavailable": "probe-errors",
    "events_disabled_required": "events-disabled",
    "dispatcher_stopped": "dispatcher-stopped",
    "dispatcher_stale": "dispatcher-stale",
    "dispatcher_not_progressing": "dispatcher-stale",
    "consecutive_errors": "dispatcher-errors",
    "pending_age_warning": "pending-backlog",
    "pending_age_critical": "pending-backlog",
    "pending_count_warning": "pending-backlog",
    "pending_count_critical": "pending-backlog",
    "retry_exhausted": "retry-exhaustion",
    "callback_5xx_warning": "callback-failures",
    "callback_5xx_critical": "callback-failures",
    "callback_410_warning": "callback-410",
    "callback_410_critical": "callback-410",
    "callback_413_warning": "callback-413",
    "callback_413_critical": "callback-413",
    "callback_verification_warning": "callback-verification",
    "callback_verification_critical": "callback-verification",
    "secret_decryption_failures": "secret-decryption",
    "sqlite_busy_warning": "sqlite-contention",
    "sqlite_busy_critical": "sqlite-contention",
    "events_without_subscribers": "fanout-gaps",
    "wal_bytes_warning": "sqlite-wal-growth",
    "wal_bytes_critical": "sqlite-wal-growth",
}


@dataclass(frozen=True)
class AlertThresholds:
    max_loop_age_seconds: float = 60.0
    warn_pending_age_seconds: float = 60.0
    crit_pending_age_seconds: float = 120.0
    warn_pending_count: int = 20
    crit_pending_count: int = 100
    crit_consecutive_errors: int = 1
    crit_retry_exhausted: int = 1
    warn_callback_5xx: int = 3
    crit_callback_5xx: int = 10
    warn_callback_410: int = 1
    crit_callback_410: int = 5
    warn_callback_413: int = 1
    crit_callback_413: int = 5
    warn_callback_verification_failures: int = 1
    crit_callback_verification_failures: int = 5
    crit_secret_decryption_failures: int = 1
    warn_sqlite_busy_errors: int = 1
    crit_sqlite_busy_errors: int = 5
    warn_events_without_subscribers: int = 1
    warn_wal_bytes: int = 52428800
    crit_wal_bytes: int = 209715200


def _validate_thresholds(thresholds: AlertThresholds) -> None:
    float_fields = {
        "max_loop_age_seconds",
        "warn_pending_age_seconds",
        "crit_pending_age_seconds",
    }
    for field in dataclasses.fields(thresholds):
        value = getattr(thresholds, field.name)
        if field.name in float_fields:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{field.name} must be numeric")
        elif isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{field.name} must be an integer")
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{field.name} must be finite and non-negative")

    pairs = (
        ("warn_pending_age_seconds", "crit_pending_age_seconds"),
        ("warn_pending_count", "crit_pending_count"),
        ("warn_callback_5xx", "crit_callback_5xx"),
        ("warn_callback_410", "crit_callback_410"),
        ("warn_callback_413", "crit_callback_413"),
        ("warn_callback_verification_failures",
         "crit_callback_verification_failures"),
        ("warn_sqlite_busy_errors", "crit_sqlite_busy_errors"),
        ("warn_wal_bytes", "crit_wal_bytes"),
    )
    for warning, critical in pairs:
        if getattr(thresholds, warning) > getattr(thresholds, critical):
            raise ValueError(
                f"{warning} must not exceed {critical}"
            )


def _required_events_metrics_valid(events: dict[str, Any]) -> bool:
    """Reject incomplete or malformed live metrics instead of treating them as zero."""
    dispatcher = events.get("dispatcher")
    store = events.get("store")
    if not isinstance(dispatcher, dict) or not isinstance(store, dict):
        return False

    outbox = store.get("outbox")
    callbacks = store.get("callbacks")
    storage = store.get("storage")
    if not all(isinstance(section, dict) for section in (
        outbox, callbacks, storage,
    )):
        return False

    if not isinstance(dispatcher.get("running"), bool):
        return False
    last_loop_at = dispatcher.get("last_loop_at")
    if last_loop_at is not None:
        if (
            isinstance(last_loop_at, bool)
            or not isinstance(last_loop_at, (int, float))
            or not math.isfinite(last_loop_at)
            or last_loop_at < 0
        ):
            return False

    required_metrics = (
        (dispatcher, "consecutive_errors"),
        (outbox, "pending"),
        (outbox, "oldest_pending_age_seconds"),
        (outbox, "retry_exhausted"),
        (outbox, "events_without_subscribers"),
        (callbacks, "callback_status_5xx"),
        (callbacks, "callback_status_410"),
        (callbacks, "callback_status_413"),
        (callbacks, "callback_verification_failures"),
        (callbacks, "secret_decryption_failures"),
        (callbacks, "sqlite_busy_errors"),
        (storage, "wal_bytes"),
    )
    for section, key in required_metrics:
        value = section.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            return False
    return True


def _number(value: Any, default: float = 0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if not math.isfinite(value):
        return default
    return value


def _integer(value: Any) -> int:
    number = _number(value)
    return max(0, int(number))


def _category(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    allowed = {
        "RuntimeError", "ValueError", "TypeError", "OSError",
        "TimeoutError", "ConnectionError", "HTTPError",
        "URLError", "JSONDecodeError", "UnicodeDecodeError",
        "OperationalError", "IntegrityError", "DatabaseError",
        "RedirectRefused", "InvalidPayload",
    }
    return value if value in allowed else "other"


def _alert(
    rule_id: str,
    severity: str,
    message: str,
) -> dict[str, str]:
    return {
        "rule_id": rule_id,
        "severity": severity,
        "message": message,
        "runbook_ref": (
            "docs/EVENTS-OPERATIONS.md#" + RUNBOOK[rule_id]
        ),
    }


def _threshold_rule(
    alerts: list[dict[str, str]],
    value: float,
    warning: float,
    critical: float,
    warning_id: str,
    critical_id: str,
    message: str,
) -> None:
    if value >= critical and critical > 0:
        alerts.append(_alert(critical_id, "critical", message))
    elif value >= warning and warning > 0:
        alerts.append(_alert(warning_id, "warning", message))


def _summary(events: dict[str, Any]) -> dict[str, Any]:
    dispatcher = events.get("dispatcher")
    store = events.get("store")
    if not isinstance(dispatcher, dict):
        dispatcher = {}
    if not isinstance(store, dict):
        store = {}
    outbox = store.get("outbox")
    callbacks = store.get("callbacks")
    subscriptions = store.get("subscriptions")
    storage = store.get("storage")
    if not isinstance(outbox, dict):
        outbox = {}
    if not isinstance(callbacks, dict):
        callbacks = {}
    if not isinstance(subscriptions, dict):
        subscriptions = {}
    if not isinstance(storage, dict):
        storage = {}
    last_status_class = outbox.get("last_status_class")
    if isinstance(last_status_class, dict):
        last_status_class = {
            key: _integer(last_status_class.get(key))
            for key in ("2xx", "3xx", "4xx", "5xx", "other")
        }
    else:
        last_status_class = {}
    return {
        "enabled": events.get("enabled") is True,
        "dispatcher": {
            "running": dispatcher.get("running") is True,
            "start_count": _integer(dispatcher.get("start_count")),
            "stop_count": _integer(dispatcher.get("stop_count")),
            "loop_count": _integer(dispatcher.get("loop_count")),
            "last_loop_at": (
                _number(dispatcher.get("last_loop_at"))
                if dispatcher.get("last_loop_at") is not None else None
            ),
            "last_delivery_at": (
                _number(dispatcher.get("last_delivery_at"))
                if dispatcher.get("last_delivery_at") is not None else None
            ),
            "last_exception_category": _category(
                dispatcher.get("last_exception_category")
            ),
            "last_exception_at": (
                _number(dispatcher.get("last_exception_at"))
                if dispatcher.get("last_exception_at") is not None else None
            ),
            "consecutive_errors": _integer(
                dispatcher.get("consecutive_errors")
            ),
            "delivery_count": _integer(dispatcher.get("delivery_count")),
            "last_batch_size": _integer(dispatcher.get("last_batch_size")),
            "consumed_count": _integer(dispatcher.get("consumed_count")),
            "reconciled_count": _integer(
                dispatcher.get("reconciled_count")
            ),
        },
        "outbox": {
            key: _integer(outbox.get(key))
            for key in (
                "events", "events_without_subscribers", "pending",
                "sending", "delivered", "failed", "dead_letter",
                "retry_exhausted", "attempts",
            )
        } | {
            "oldest_pending_age_seconds": _number(
                outbox.get("oldest_pending_age_seconds")
            ),
            "last_status_class": last_status_class,
        },
        "subscriptions": {
            key: _integer(subscriptions.get(key))
            for key in ("active", "expired", "inactive")
        },
        "callbacks": {
            key: _integer(callbacks.get(key))
            for key in (
                "callback_count", "callback_latency_ms_total",
                "callback_latency_ms_max", "callback_status_2xx",
                "callback_status_3xx", "callback_status_4xx",
                "callback_status_5xx", "callback_status_410",
                "callback_status_413", "callback_verification_failures",
                "subscription_refreshes", "secret_decryption_failures",
                "sqlite_busy_errors",
            )
        },
        "storage": {
            "database_bytes": _integer(storage.get("database_bytes")),
            "wal_bytes": _integer(storage.get("wal_bytes")),
        },
    }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe_readyz_url(
    url: str,
    timeout: float = 5.0,
) -> tuple[dict[str, Any], int | None]:
    """Fetch /readyz without following redirects or exposing request data."""
    try:
        opener = urllib.request.build_opener(_NoRedirectHandler)
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json"},
            method="GET",
        )
        with opener.open(request, timeout=timeout) as response:
            status = response.getcode()
            raw = response.read(1024 * 1024)
    except urllib.error.HTTPError as exc:
        try:
            if 300 <= exc.code < 400:
                return {"error_category": "RedirectRefused"}, exc.code
            status = exc.code
            try:
                raw = exc.read(1024 * 1024)
            except Exception:
                return {"error_category": type(exc).__name__}, status
        finally:
            exc.close()
    except Exception as exc:
        return {"error_category": type(exc).__name__}, None

    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return {"error_category": type(exc).__name__}, status

    if not isinstance(payload, dict):
        return {"error_category": "InvalidPayload"}, status
    return payload, status


_DEGRADED_REASON_RULE_MAP = {
    "dispatcher_stopped": "dispatcher_stopped",
    "dispatcher_errors": "consecutive_errors",
    "dispatcher_stale": "dispatcher_stale",
    "dispatcher_not_progressing": "dispatcher_not_progressing",
    "old_pending_deliveries": "pending_age_critical",
    "retry_exhausted": "retry_exhausted",
}


def _check_http_status(
    alerts: list[dict[str, str]],
    http_status: int | None,
) -> None:
    if http_status is not None and http_status != 200:
        if http_status == 503:
            alerts.append(_alert(
                "http_503", "critical", "Readiness endpoint returned HTTP 503"
            ))
        else:
            alerts.append(_alert(
                "probe_error", "critical", "Unexpected readiness HTTP status"
            ))


def _check_dispatcher_and_outbox_rules(
    alerts: list[dict[str, str]],
    dispatcher: dict[str, Any],
    outbox: dict[str, Any],
    now: float,
    thresholds: AlertThresholds,
) -> None:
    if dispatcher["running"] is False:
        alerts.append(_alert(
            "dispatcher_stopped", "critical", "Events dispatcher is not running"
        ))

    last_loop = dispatcher["last_loop_at"]
    pending = outbox["pending"]
    if last_loop is None:
        if pending > 0:
            alerts.append(_alert(
                "dispatcher_not_progressing", "critical",
                "Dispatcher has pending work but no recorded heartbeat",
            ))
    else:
        age = max(0.0, now - last_loop)
        if age > thresholds.max_loop_age_seconds:
            alerts.append(_alert(
                "dispatcher_stale", "critical",
                "Dispatcher heartbeat exceeds the configured maximum age",
            ))

    _threshold_rule(
        alerts, dispatcher["consecutive_errors"],
        thresholds.crit_consecutive_errors,
        thresholds.crit_consecutive_errors,
        "consecutive_errors", "consecutive_errors",
        "Dispatcher has consecutive processing errors",
    )
    _threshold_rule(
        alerts, outbox["oldest_pending_age_seconds"],
        thresholds.warn_pending_age_seconds,
        thresholds.crit_pending_age_seconds,
        "pending_age_warning", "pending_age_critical",
        "Oldest pending delivery exceeds its configured age threshold",
    )
    _threshold_rule(
        alerts, pending,
        thresholds.warn_pending_count,
        thresholds.crit_pending_count,
        "pending_count_warning", "pending_count_critical",
        "Pending delivery count exceeds its configured threshold",
    )
    _threshold_rule(
        alerts, outbox["retry_exhausted"],
        thresholds.crit_retry_exhausted,
        thresholds.crit_retry_exhausted,
        "retry_exhausted", "retry_exhausted",
        "One or more deliveries exhausted their retry budget",
    )
    if (
        outbox["events_without_subscribers"]
        >= thresholds.warn_events_without_subscribers
        > 0
    ):
        alerts.append(_alert(
            "events_without_subscribers", "warning",
            "Events were created without matching subscribers",
        ))


def _check_callback_and_storage_rules(
    alerts: list[dict[str, str]],
    callbacks: dict[str, Any],
    storage: dict[str, Any],
    thresholds: AlertThresholds,
) -> None:
    for field, warn, crit, prefix, description in (
        ("callback_status_5xx", thresholds.warn_callback_5xx,
         thresholds.crit_callback_5xx, "callback_5xx",
         "Callback HTTP 5xx responses"),
        ("callback_status_410", thresholds.warn_callback_410,
         thresholds.crit_callback_410, "callback_410",
         "Callback HTTP 410 responses"),
        ("callback_status_413", thresholds.warn_callback_413,
         thresholds.crit_callback_413, "callback_413",
         "Callback HTTP 413 responses"),
        ("callback_verification_failures",
         thresholds.warn_callback_verification_failures,
         thresholds.crit_callback_verification_failures,
         "callback_verification",
         "Callback request verification failures"),
    ):
        _threshold_rule(
            alerts, callbacks[field], warn, crit,
            prefix + "_warning", prefix + "_critical",
            description + " exceed configured thresholds",
        )

    _threshold_rule(
        alerts, callbacks["secret_decryption_failures"],
        thresholds.crit_secret_decryption_failures,
        thresholds.crit_secret_decryption_failures,
        "secret_decryption_failures", "secret_decryption_failures",
        "Callback secret decryption failures detected",
    )
    _threshold_rule(
        alerts, callbacks["sqlite_busy_errors"],
        thresholds.warn_sqlite_busy_errors,
        thresholds.crit_sqlite_busy_errors,
        "sqlite_busy_warning", "sqlite_busy_critical",
        "SQLite busy/locking errors exceed configured thresholds",
    )
    _threshold_rule(
        alerts, storage["wal_bytes"],
        thresholds.warn_wal_bytes,
        thresholds.crit_wal_bytes,
        "wal_bytes_warning", "wal_bytes_critical",
        "SQLite WAL size exceeds configured thresholds",
    )


def _check_degraded_reasons(
    alerts: list[dict[str, str]],
    snapshot: dict[str, Any],
) -> None:
    if snapshot.get("status") != "degraded":
        return
    reasons = snapshot.get("reasons")
    for reason in reasons if isinstance(reasons, list) else []:
        rule_id = _DEGRADED_REASON_RULE_MAP.get(reason)
        if rule_id and rule_id not in alert_ids(alerts):
            alerts.append(_alert(
                rule_id, "critical",
                "Server readiness reports a degraded Events condition",
            ))
    if not any(a["severity"] == "critical" for a in alerts):
        alerts.append(_alert(
            "server_degraded", "critical",
            "Server reports degraded readiness",
        ))


def evaluate_readyz_snapshot(
    snapshot: dict[str, Any],
    *,
    now: float | None = None,
    thresholds: AlertThresholds | None = None,
    require_events_enabled: bool = False,
    http_status: int | None = 200,
) -> dict[str, Any]:
    """Evaluate all rules and return a bounded, secret-free report."""
    thresholds = thresholds or AlertThresholds()
    _validate_thresholds(thresholds)
    now = time.time() if now is None else now
    alerts: list[dict[str, str]] = []

    if not isinstance(snapshot, dict):
        snapshot = {"error_category": "InvalidPayload"}

    error_category = snapshot.get("error_category")
    if error_category is not None:
        alerts.append(_alert(
            "probe_error", "critical", "Unable to obtain a valid readiness snapshot"
        ))
        safe_error = _category(error_category) or "other"
        return _report(alerts, {}, http_status, safe_error)

    events = snapshot.get("events")
    if not isinstance(events, dict):
        events = {}
    summary = _summary(events)
    _check_http_status(alerts, http_status)

    if events.get("snapshot") == "unavailable":
        alerts.append(_alert(
            "snapshot_unavailable", "critical",
            "The server could not produce an Events health snapshot",
        ))
        return _report(alerts, summary, http_status)

    if events.get("enabled") is False:
        if require_events_enabled:
            alerts.append(_alert(
                "events_disabled_required", "critical",
                "Events are disabled but were explicitly required",
            ))
        if snapshot.get("status") == "degraded":
            alerts.append(_alert(
                "server_degraded", "critical",
                "The server reports degraded readiness",
            ))
        return _report(alerts, summary, http_status)

    if events.get("enabled") is not True:
        alerts.append(_alert(
            "probe_error", "critical", "Readiness payload has no valid Events state"
        ))
        return _report(alerts, summary, http_status)

    if not _required_events_metrics_valid(events):
        alerts.append(_alert(
            "probe_error", "critical",
            "Readiness payload contains missing or invalid Events metrics",
        ))
        return _report(alerts, summary, http_status)

    _check_dispatcher_and_outbox_rules(
        alerts, summary["dispatcher"], summary["outbox"], now, thresholds,
    )
    _check_callback_and_storage_rules(
        alerts, summary["callbacks"], summary["storage"], thresholds,
    )
    _check_degraded_reasons(alerts, snapshot)

    return _report(alerts, summary, http_status)


def alert_ids(alerts: list[dict[str, str]]) -> set[str]:
    return {item["rule_id"] for item in alerts}


def _report(
    alerts: list[dict[str, str]],
    summary: dict[str, Any],
    http_status: int | None,
    error_category: str | None = None,
) -> dict[str, Any]:
    severity = (
        "critical" if any(a["severity"] == "critical" for a in alerts)
        else "warning" if any(a["severity"] == "warning" for a in alerts)
        else "ok"
    )
    report: dict[str, Any] = {
        "status": severity,
        "exit_code": SEVERITY_CODE[severity],
        "http_status": http_status,
        "summary": summary,
        "alerts": alerts,
    }
    if error_category:
        report["error_category"] = error_category
    return report


def format_text_report(report: dict[str, Any]) -> str:
    lines = [
        "MCP Events health: " + str(report.get("status", "critical")),
        "Exit code: " + str(report.get("exit_code", 2)),
        "HTTP status: " + (
            str(report["http_status"])
            if report.get("http_status") is not None else "unavailable"
        ),
    ]
    if report.get("error_category"):
        lines.append("Error category: " + str(report["error_category"]))
    summary = report.get("summary", {})
    if summary:
        lines.append(
            "Events enabled: " + str(summary.get("enabled", False)).lower()
        )
        for section in ("dispatcher", "outbox", "callbacks", "storage"):
            values = summary.get(section, {})
            if values:
                lines.append(section + ": " + ", ".join(
                    f"{key}={value}" for key, value in values.items()
                ))
    for alert in report.get("alerts", []):
        lines.append(
            f"{alert['severity'].upper()} {alert['rule_id']}: "
            f"{alert['message']} [{alert['runbook_ref']}]"
        )
    if not report.get("alerts"):
        lines.append("No active alerts.")
    return "\n".join(lines)


def _threshold_arguments(parser: argparse.ArgumentParser) -> None:
    defaults = AlertThresholds()
    for field in dataclasses.fields(defaults):
        parser.add_argument(
            "--" + field.name.replace("_", "-"),
            type=float if isinstance(getattr(defaults, field.name), float)
            else int,
            default=getattr(defaults, field.name),
            help=f"Alert threshold (default: {getattr(defaults, field.name)})",
        )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Secret-free MCP Events /readyz health probe"
    )
    parser.add_argument(
        "--url", default="http://127.0.0.1:8791/readyz",
        help="Readiness endpoint URL",
    )
    parser.add_argument(
        "--snapshot-file", default=None,
        help="Read a JSON snapshot from a file or stdin (-), without HTTP",
    )
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--now", type=float, default=None)
    parser.add_argument("--format", choices=("json", "text"), default="json")
    parser.add_argument("--require-events-enabled", action="store_true")
    _threshold_arguments(parser)
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and greater than zero")
    if args.now is not None and not math.isfinite(args.now):
        parser.error("--now must be finite")
    return args


def _load_snapshot_from_file(snapshot_file: str) -> dict[str, Any]:
    try:
        if snapshot_file == "-":
            raw = sys.stdin.read()
        else:
            with open(snapshot_file, "r", encoding="utf-8") as handle:
                raw = handle.read()
        snapshot = json.loads(raw)
        if not isinstance(snapshot, dict):
            return {"error_category": "InvalidPayload"}
        return snapshot
    except Exception as exc:
        return {"error_category": type(exc).__name__}


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
        values = {
            field.name: getattr(args, field.name)
            for field in dataclasses.fields(AlertThresholds)
        }
        thresholds = AlertThresholds(**values)
        _validate_thresholds(thresholds)
    except (ValueError, SystemExit) as exc:
        if isinstance(exc, SystemExit):
            return int(exc.code)
        print(str(exc), file=sys.stderr)
        return 2

    if args.snapshot_file is not None:
        snapshot = _load_snapshot_from_file(args.snapshot_file)
        http_status = None
    else:
        snapshot, http_status = probe_readyz_url(args.url, args.timeout)

    report = evaluate_readyz_snapshot(
        snapshot,
        now=args.now,
        thresholds=thresholds,
        require_events_enabled=args.require_events_enabled,
        http_status=http_status,
    )
    if args.format == "json":
        print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    else:
        print(format_text_report(report))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
