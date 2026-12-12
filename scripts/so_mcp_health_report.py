#!/usr/bin/env python3
"""Read-only operational health report for session-ops.

Python 3.11+, standard library only.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


DEFAULT_DB = "/var/lib/so-mcp/work-items.sqlite3"


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def json_object(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(value) if value else {}
        return result if isinstance(result, dict) else {}
    except (TypeError, ValueError):
        return {}


def table_exists(db: sqlite3.Connection, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone() is not None


def columns(db: sqlite3.Connection, table: str) -> set[str]:
    if not table_exists(db, table):
        return set()
    return {
        row[1] for row in db.execute(
            'PRAGMA table_info("%s")' % table
        )
    }


def read_rows(db: sqlite3.Connection, table: str) -> list[dict]:
    if not table_exists(db, table):
        return []
    return [
        dict(row)
        for row in db.execute('SELECT * FROM "%s"' % table)
    ]


def load_rotation(path: str | None) -> list[dict]:
    if not path:
        return []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    if isinstance(data, dict) and any(
        key in data
        for key in ("order", "unavailable", "operator_disabled")
    ):
        return _parse_structured_rotation(data)
    return _parse_legacy_rotation(data)


def _parse_structured_rotation(data: dict) -> list[dict]:
    result: list[dict] = []
    order = data.get("order", [])
    if isinstance(order, list):
        result.extend(
            {"account": account, "in_rotation_order": True}
            for account in order
            if isinstance(account, str) and account
        )

    unavailable = data.get("unavailable", {})
    if isinstance(unavailable, dict):
        for account, value in unavailable.items():
            if not isinstance(account, str) or not account:
                continue
            entry = dict(value) if isinstance(value, dict) else {"reason": str(value)}
            entry.update({"account": account, "unavailable": True})
            result.append(entry)

    operator_disabled = data.get("operator_disabled", [])
    if isinstance(operator_disabled, list):
        result.extend(
            {"account": account, "operator_disabled": True}
            for account in operator_disabled
            if isinstance(account, str) and account
        )
    return result


def _parse_legacy_rotation(data: Any) -> list[dict]:
    entries = data.get("accounts", data) if isinstance(data, dict) else data
    if isinstance(entries, dict):
        return [
            {"account": account, **value}
            for account, value in entries.items()
            if isinstance(value, dict)
        ]
    if isinstance(entries, list):
        return [value for value in entries if isinstance(value, dict)]
    return []


def _classify_status(status: str) -> str:
    if status in ("succeeded", "completed", "success"):
        return "success"
    if status in ("failed", "error"):
        return "failure"
    return "other"


def _resolve_job_account(
    job: dict,
    operation: str,
    owner_by_conversation: dict[Any, Any],
) -> Any:
    account = job.get("resolved_account")
    if not account and operation == "session.send":
        account = owner_by_conversation.get(job.get("conversation_id"))
    if not account:
        account = job.get("requested_account")
    return account


def _record_job_error(
    errors: dict[str, dict],
    dependency: dict[str, dict],
    job: dict,
    operation: str,
) -> None:
    code = json_object(job.get("error_json")).get("code")
    if not code:
        return
    errors.setdefault(code, {})
    errors[code]["total"] = errors[code].get("total", 0) + 1
    errors[code][operation] = errors[code].get(operation, 0) + 1
    if code == "DEPENDENCY_UNAVAILABLE" and operation in dependency:
        submitted = bool(job.get("submitted_at"))
        bucket = "pre_submit" if not submitted and not job.get("outcome_unknown") else "post_submit"
        dependency[operation][bucket] += 1


def _aggregate_jobs(
    jobs: list[dict],
    owner_by_conversation: dict[Any, Any],
) -> tuple[dict[str, int], dict[str, dict], dict[str, dict], dict[str, dict], dict[str, dict]]:
    operations: dict[str, dict] = {}
    errors: dict[str, dict] = {}
    account_stats: dict[str, dict] = {}
    dependency = {
        "session.create": {"pre_submit": 0, "post_submit": 0},
        "session.send": {"pre_submit": 0, "post_submit": 0},
    }
    overall = {"success": 0, "failure": 0, "other": 0}

    for job in jobs:
        operation = job.get("operation") or "unknown"
        status = job.get("status") or "unknown"
        operations.setdefault(operation, {})
        operations[operation][status] = operations[operation].get(status, 0) + 1
        _record_job_error(errors, dependency, job, operation)

        bucket = _classify_status(status)
        overall[bucket] += 1

        account = _resolve_job_account(job, operation, owner_by_conversation)
        if not account or account == "auto":
            continue
        stats = account_stats.setdefault(
            account, {"success": 0, "failure": 0, "other": 0}
        )
        stats[bucket] += 1

    for stats in account_stats.values():
        total = stats["success"] + stats["failure"]
        stats["total"] = total + stats["other"]
        stats["success_rate"] = (
            round(stats["success"] / total * 100, 2)
            if total else None
        )
    return overall, operations, errors, dependency, account_stats


def _collect_account_health(
    health: list[dict],
    jobs: list[dict],
    rotations: list[dict],
) -> tuple[dict[str, dict], set, set]:
    refresh = set()
    disabled = set()
    health_details: dict[str, dict] = {}

    for item in health:
        account = item.get("account")
        state = item.get("state")
        if not account:
            continue
        health_details[account] = {"state": state, "reason": item.get("reason")}
        if state == "auth_unavailable":
            refresh.add(account)
        elif state == "operator_disabled":
            disabled.add(account)

    for job in jobs:
        if json_object(job.get("error_json")).get("code") != "UNAUTHENTICATED":
            continue
        account = job.get("resolved_account") or job.get("requested_account")
        if account and account != "auto":
            refresh.add(account)

    rotation_401 = set()
    for item in rotations:
        account = item.get("account") or item.get("name")
        if not account:
            continue
        reason = str(item.get("reason", ""))
        state = str(item.get("state", ""))
        if item.get("operator_disabled"):
            disabled.add(account)
        if "401" in reason or state in ("auth_unavailable", "unauthorized"):
            rotation_401.add(account)

    refresh.update(rotation_401)
    refresh.difference_update(disabled)
    return health_details, refresh, disabled


def _collect_healthy_accounts(
    account_stats: dict[str, dict],
    health_details: dict[str, dict],
    rotations: list[dict],
    refresh: set,
    disabled: set,
) -> list[str]:
    known_accounts = (
        set(account_stats)
        | set(health_details)
        | {
            str(x.get("account") or x.get("name"))
            for x in rotations
            if x.get("account") or x.get("name")
        }
    )
    return sorted(
        account for account in known_accounts
        if account not in refresh
        and account not in disabled
        and health_details.get(account, {}).get("state")
        not in ("cooldown_persistence_failed", "unavailable")
    )


def build_report(
    db: sqlite3.Connection,
    *,
    hours: float,
    rotation_file: str | None = None,
) -> dict:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours) if hours else None

    jobs = read_rows(db, "chatgpt_jobs")
    owners = read_rows(db, "chatgpt_session_owners")
    health = read_rows(db, "chatgpt_account_health")
    rotations = load_rotation(rotation_file)

    owner_by_conversation = {
        item.get("conversation_id"): item.get("account")
        for item in owners
        if item.get("conversation_id") and item.get("account")
    }

    def in_window(job: dict) -> bool:
        if cutoff is None:
            return True
        created = parse_time(job.get("created_at"))
        return created is not None and created >= cutoff

    jobs = [job for job in jobs if in_window(job)]
    overall, operations, errors, dependency, account_stats = _aggregate_jobs(
        jobs, owner_by_conversation
    )
    health_details, refresh, disabled = _collect_account_health(
        health, jobs, rotations
    )
    healthy = _collect_healthy_accounts(
        account_stats, health_details, rotations, refresh, disabled
    )

    return {
        "generated_at": now.isoformat(),
        "window_hours": hours,
        "database": str(getattr(db, "_report_path", "")),
        "overall": {
            "total": len(jobs),
            "success": overall["success"],
            "failure": overall["failure"],
            "other": overall["other"],
        },
        "operations": operations,
        "dependency_unavailable": dependency,
        "accounts": account_stats,
        "errors": errors,
        "credential_refresh": sorted(refresh),
        "operator_disabled": sorted(disabled),
        "healthy_accounts": healthy,
        "account_health": health_details,
    }


def connect_read_only(path: str) -> sqlite3.Connection:
    absolute = Path(path).expanduser().resolve()
    uri = absolute.as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=5.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def render_text(report: dict) -> str:
    lines = [
        "Session Ops Health Report",
        "Generated: " + report["generated_at"],
        "Window: " + (
            "all time" if report["window_hours"] == 0
            else str(report["window_hours"]) + " hours"
        ),
        "",
        "OVERALL",
    ]

    for key, value in report["overall"].items():
        lines.append("  %s: %s" % (key, value))

    lines.extend(["", "DEPENDENCY_UNAVAILABLE"])
    for operation, values in report["dependency_unavailable"].items():
        lines.append(
            "  %s: pre-submit=%d post-submit=%d" % (
                operation, values["pre_submit"], values["post_submit"]
            )
        )

    lines.extend(["", "PER-ACCOUNT SUCCESS RATE"])
    for account, values in sorted(report["accounts"].items()):
        rate = values["success_rate"]
        rate_text = "N/A" if rate is None else "%.2f%%" % rate
        lines.append(
            "  %s: %s (%d success / %d failure; total=%d)" % (
                account, rate_text, values["success"],
                values["failure"], values["total"]
            )
        )

    lines.extend(["", "ERROR BREAKDOWN"])
    for code, values in sorted(report["errors"].items()):
        operation_text = ", ".join(
            "%s=%s" % (key, value)
            for key, value in sorted(values.items())
            if key != "total"
        )
        lines.append(
            "  %s: total=%d (%s)" % (
                code, values["total"], operation_text
            )
        )

    lines.extend([
        "",
        "ACCOUNTS NEEDING CREDENTIAL REFRESH: "
        + (", ".join(report["credential_refresh"]) or "none"),
        "OPERATOR DISABLED: "
        + (", ".join(report["operator_disabled"]) or "none"),
        "HEALTHY / NOT QUARANTINED: "
        + (", ".join(report["healthy_accounts"]) or "none"),
    ])
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--rotation-file")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.hours < 0:
        parser.error("--hours must be >= 0 (0 means all-time)")

    try:
        db = connect_read_only(args.db)
        try:
            report = build_report(
                db,
                hours=args.hours,
                rotation_file=args.rotation_file,
            )
            report["database"] = str(Path(args.db).expanduser().resolve())
        finally:
            db.close()
    except (sqlite3.Error, OSError) as exc:
        parser.exit(2, "health report error: %s\n" % exc)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
