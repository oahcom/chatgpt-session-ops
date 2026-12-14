#!/usr/bin/env python3
"""Read-only SO MCP ChatGPT job latency report. Python 3.11+."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB = "/var/lib/so-mcp/work-items.sqlite3"
PHASES = ("queue", "submit", "harvest", "total")


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _duration(start: Any, end: Any) -> float | None:
    start_dt = _parse_timestamp(start)
    end_dt = _parse_timestamp(end)
    if start_dt is None or end_dt is None:
        return None
    seconds = (end_dt - start_dt).total_seconds()
    return round(seconds, 3) if seconds >= 0 else None


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    lower = math.floor(position)
    upper = math.ceil(position)
    fraction = position - lower
    result = ordered[lower] * (1 - fraction) + ordered[upper] * fraction
    return round(result, 3)


def _stats(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50": _percentile(values, 0.50),
        "p90": _percentile(values, 0.90),
        "max": round(max(values), 3) if values else None,
    }


def _connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path).expanduser().resolve()
    uri = path.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _load_jobs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(chatgpt_jobs)")
    }
    required = {
        "job_id", "status", "created_at", "started_at",
        "submitted_at", "completed_at", "harvest_attempts",
    }
    missing = sorted(required - columns)
    if missing:
        raise RuntimeError(
            "chatgpt_jobs missing columns: " + ", ".join(missing)
        )

    optional = {
        "phase", "operation", "resolved_account", "error_json"
    }
    selected = sorted(required | (columns & optional))
    return conn.execute(
        "SELECT " + ", ".join(selected)
        + " FROM chatgpt_jobs ORDER BY created_at"
    ).fetchall()


def _normalize_now(now: datetime | None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _optional_row_value(job: sqlite3.Row, key: str) -> Any:
    return job[key] if key in job.keys() else None


def _record_job_latencies(
    job: sqlite3.Row,
    created: datetime,
    status: str,
    attempts: int,
    bucket: dict[str, list[float]],
) -> None:
    started = job["started_at"]
    submitted = job["submitted_at"]
    completed = job["completed_at"]
    created_iso = created.isoformat()

    # Queue: creation until execution starts.
    queue_seconds = _duration(created_iso, started)
    if queue_seconds is not None:
        bucket["queue"].append(queue_seconds)

    # Submit: execution start until submission acknowledgement.
    submit_end = submitted
    if not submit_end and attempts == 0 and status == "succeeded":
        submit_end = completed
    submit_seconds = _duration(started, submit_end)
    if submit_seconds is not None:
        bucket["submit"].append(submit_seconds)

    # Harvest: submission acknowledgement until terminal completion.
    if attempts > 0:
        harvest_seconds = _duration(submitted, completed)
        if harvest_seconds is not None:
            bucket["harvest"].append(harvest_seconds)

    # Total: only successfully completed jobs.
    if status == "succeeded":
        total_seconds = _duration(created_iso, completed)
        if total_seconds is not None:
            bucket["total"].append(total_seconds)


def _resolve_age_origin(
    job: sqlite3.Row,
    created: datetime,
) -> tuple[datetime, str]:
    started_dt = _parse_timestamp(job["started_at"])
    if started_dt is not None:
        return started_dt, "started_at"
    submitted_dt = _parse_timestamp(job["submitted_at"])
    if submitted_dt is not None:
        return submitted_dt, "submitted_at"
    return created, "created_at"


def _build_stuck_job_entry(
    job: sqlite3.Row,
    created: datetime,
    status: str,
    attempts: int,
    current: datetime,
    stuck_seconds: float,
) -> dict[str, Any] | None:
    if status not in ("running", "queued"):
        return None
    age_origin, origin_name = _resolve_age_origin(job, created)
    age_seconds = (current - age_origin).total_seconds()
    if age_seconds < stuck_seconds:
        return None
    return {
        "job_id": job["job_id"],
        "status": status,
        "phase": _optional_row_value(job, "phase"),
        "operation": _optional_row_value(job, "operation"),
        "account": _optional_row_value(job, "resolved_account"),
        "age_seconds": round(age_seconds, 3),
        "age_origin": origin_name,
        "harvest_attempts": attempts,
    }


def _validate_report_bounds(
    hours: float | None,
    stuck_seconds: float,
) -> None:
    if hours is not None and (not math.isfinite(hours) or hours <= 0):
        raise ValueError("hours must be a finite number greater than zero")
    if not math.isfinite(stuck_seconds) or stuck_seconds < 0:
        raise ValueError("stuck_seconds must be a finite non-negative number")


def build_latency_report(
    db_path: str | Path,
    *,
    hours: float | None = None,
    stuck_seconds: float = 300,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable report using read-only SQLite access."""
    _validate_report_bounds(hours, stuck_seconds)

    current = _normalize_now(now)
    cutoff = current - timedelta(hours=hours) if hours is not None else None

    buckets: dict[str, dict[str, list[float]]] = defaultdict(
        lambda: {phase: [] for phase in PHASES}
    )
    attempts_histogram: dict[tuple[int, str], int] = defaultdict(int)
    stuck_jobs: list[dict[str, Any]] = []
    job_count = 0
    succeeded_count = 0

    with _connect_readonly(db_path) as conn:
        jobs = _load_jobs(conn)

    for job in jobs:
        created = _parse_timestamp(job["created_at"])
        if created is None or (cutoff is not None and created < cutoff):
            continue

        job_count += 1
        hour = created.strftime("%Y-%m-%dT%H:00:00Z")
        status = str(job["status"] or "unknown")
        attempts = max(0, int(job["harvest_attempts"] or 0))
        attempts_histogram[(attempts, status)] += 1

        _record_job_latencies(job, created, status, attempts, buckets[hour])
        if status == "succeeded":
            succeeded_count += 1

        stuck_entry = _build_stuck_job_entry(
            job, created, status, attempts, current, stuck_seconds
        )
        if stuck_entry is not None:
            stuck_jobs.append(stuck_entry)

    hourly = {
        hour: {
            phase: _stats(buckets[hour][phase])
            for phase in PHASES
        }
        for hour in sorted(buckets)
    }

    histogram = [
        {
            "attempts": attempts,
            "status": status,
            "count": count,
        }
        for (attempts, status), count in sorted(attempts_histogram.items())
    ]

    stuck_jobs.sort(
        key=lambda item: item["age_seconds"],
        reverse=True,
    )

    return {
        "database": str(Path(db_path).expanduser()),
        "generated_at": current.isoformat().replace("+00:00", "Z"),
        "filter": {
            "hours": hours,
            "stuck_seconds": stuck_seconds,
        },
        "summary": {
            "jobs": job_count,
            "succeeded": succeeded_count,
            "stuck": len(stuck_jobs),
        },
        "hourly": hourly,
        "harvest_attempts": histogram,
        "stuck_jobs": stuck_jobs,
    }


def format_report(report: dict[str, Any]) -> str:
    """Format a report for terminal output."""
    summary = report["summary"]
    lines = [
        "SO MCP ChatGPT latency report",
        f"Database: {report['database']}",
        f"Generated: {report['generated_at']}",
        (
            f"Jobs: {summary['jobs']}  "
            f"Succeeded: {summary['succeeded']}  "
            f"Stuck: {summary['stuck']}"
        ),
        "",
        "Hourly latency (seconds): p50 / p90 / max / count",
    ]

    for hour, phases in report["hourly"].items():
        lines.append(hour)
        for phase in PHASES:
            stats = phases[phase]
            if stats["count"] == 0:
                continue
            lines.append(
                f"  {phase:<8} "
                f"{stats['p50']:.3f} / "
                f"{stats['p90']:.3f} / "
                f"{stats['max']:.3f} / "
                f"{stats['count']}"
            )

    lines.extend(["", "Harvest attempts: attempts / status / count"])
    for item in report["harvest_attempts"]:
        lines.append(
            f"  {item['attempts']} / {item['status']} / {item['count']}"
        )

    lines.extend(["", "Stuck jobs"])
    if not report["stuck_jobs"]:
        lines.append("  none")
    else:
        for item in report["stuck_jobs"]:
            lines.append(
                f"  {item['job_id']} "
                f"status={item['status']} "
                f"phase={item['phase']} "
                f"age={item['age_seconds']:.1f}s "
                f"origin={item['age_origin']} "
                f"attempts={item['harvest_attempts']}"
            )

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only SO MCP ChatGPT job latency report"
    )
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--hours", type=float, default=None)
    parser.add_argument("--stuck-seconds", type=float, default=300)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    try:
        report = build_latency_report(
            args.db,
            hours=args.hours,
            stuck_seconds=args.stuck_seconds,
        )
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
