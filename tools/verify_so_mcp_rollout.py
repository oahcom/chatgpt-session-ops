#!/usr/bin/env python3
"""Deployment and rollout acceptance verifier for so-mcp Gemini channel.

Enforces two Fail-Closed gates (exits non-zero on any failure):
  1. Busy-restart cgroup drain assertion (exit 21):
     Snapshots old PIDs in the systemd cgroup before restarting
     so-mcp-worker.service, asserts every old PID disappears from cgroup.procs
     and /proc/<pid> within timeout, and confirms the new worker heartbeat is
     ready via /readyz?require_worker=1.
  2. Business-cycle output & receipt verification (exit 22):
     - --mode probe: submits a lightweight read-only Gemini probe via gateway
       mode, verifies nonce in reply, FINALIZED channel_dispatch_receipts, and
       archive SHA-256 match.
       NOTE: sqlite_security.py enforces DB/parent owner UID == current euid.
       Run --check-cgroup-restart --mode none as root, and run --mode probe
       separately as the DB owner user (e.g. so-mcp with umask 0077).
     - --mode audit: inspects recent work-items.sqlite3 receipts and journald
       logs for >= 1 complete FINALIZED record, zero stale queued/running jobs,
       no unexpected 100% silent ChatGPT fallback, and zero fatal tracebacks.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

EXIT_CGROUP_DRAIN_FAILED = 21
EXIT_RECEIPT_AUDIT_FAILED = 22

_FATAL_LOG_PATTERNS = (
    re.compile(r"Traceback \(most recent call last\):"),
    re.compile(r"\bDB_SCHEMA_ERROR\b"),
    re.compile(r"\bOut of memory\b|\boom-kill\b", re.IGNORECASE),
    re.compile(r"\bGeminiConfigError\b"),
)


def read_cgroup_pids(cgroup_rel_path: str, *, cgroup_root: str = "/sys/fs/cgroup") -> set[int]:
    rel = cgroup_rel_path.lstrip("/")
    procs_file = Path(cgroup_root) / rel / "cgroup.procs"
    if not procs_file.is_file():
        return set()
    pids: set[int] = set()
    for line in procs_file.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if text.isdigit():
            pids.add(int(text))
    return pids


def pid_exists(pid: int, *, proc_root: str = "/proc") -> bool:
    return (Path(proc_root) / str(pid)).exists()


def _systemctl_show(unit: str) -> tuple[int, str]:
    proc = subprocess.run(
        ["systemctl", "show", "-p", "MainPID,ControlGroup", "--value", unit],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"unexpected systemctl show output for {unit}: {proc.stdout!r}")
    main_pid = int(lines[0])
    cgroup = lines[1]
    return main_pid, cgroup


def _fetch_readyz(readyz_url: str, *, timeout_sec: float = 5.0) -> dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(readyz_url, timeout=timeout_sec) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise RuntimeError("readyz returned non-object JSON")
    return parsed


def check_busy_restart_cgroup_drain(
    *,
    unit: str = "so-mcp-worker.service",
    readyz_url: str = "http://127.0.0.1:8791/readyz?require_worker=1",
    timeout_sec: float = 35.0,
    cgroup_root: str = "/sys/fs/cgroup",
    proc_root: str = "/proc",
    systemctl_show_fn: Callable[[str], tuple[int, str]] = _systemctl_show,
    restart_fn: Callable[[str], None] | None = None,
    readyz_fn: Callable[[str], dict[str, Any]] = _fetch_readyz,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    old_main_pid, cgroup_rel = systemctl_show_fn(unit)
    cgroup_procs_file = Path(cgroup_root) / cgroup_rel.lstrip("/") / "cgroup.procs"
    if old_main_pid <= 0 or not cgroup_procs_file.is_file():
        return {
            "ok": False,
            "error": "pre_restart_worker_or_cgroup_missing",
            "old_main_pid": old_main_pid,
            "cgroup_procs_file": str(cgroup_procs_file),
        }
    old_pids = read_cgroup_pids(cgroup_rel, cgroup_root=cgroup_root)
    if old_main_pid not in old_pids:
        return {
            "ok": False,
            "error": "pre_restart_main_pid_not_in_cgroup",
            "old_main_pid": old_main_pid,
            "observed_cgroup_pids": sorted(old_pids),
        }

    if restart_fn is not None:
        restart_fn(unit)
    else:
        subprocess.run(["systemctl", "restart", unit], check=True)

    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    last_lingering: list[int] = []
    new_main_pid = 0
    while time.monotonic() < deadline:
        current_cgroup_pids = read_cgroup_pids(cgroup_rel, cgroup_root=cgroup_root)
        lingering = sorted(
            pid for pid in old_pids
            if pid in current_cgroup_pids or pid_exists(pid, proc_root=proc_root)
        )
        last_lingering = lingering
        new_main_pid, _ = systemctl_show_fn(unit)
        if not lingering and new_main_pid > 0 and new_main_pid != old_main_pid:
            try:
                ready = readyz_fn(readyz_url)
                worker_info = (ready.get("events") or {}).get("worker") or ready.get("worker") or {}
                if (
                    ready.get("status") == "ready"
                    and worker_info.get("present") is True
                    and worker_info.get("stale") is False
                    and int(worker_info.get("pid") or 0) == new_main_pid
                ):
                    return {
                        "ok": True,
                        "old_main_pid": old_main_pid,
                        "new_main_pid": new_main_pid,
                        "drained_pids": sorted(old_pids),
                    }
            except Exception:
                pass
        sleep_fn(0.5)

    return {
        "ok": False,
        "error": "busy_restart_cgroup_drain_failed",
        "old_main_pid": old_main_pid,
        "new_main_pid": new_main_pid,
        "lingering_pids": last_lingering,
    }


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total += len(chunk)
            digest.update(chunk)
    return digest.hexdigest(), total


def audit_business_cycle_receipts(
    db_path: Path,
    *,
    window_minutes: int = 60,
    stale_job_seconds: int = 600,
    allow_full_fallback: bool = False,
    journal_lines: Sequence[str] | None = None,
    unit: str = "so-mcp-worker.service",
) -> dict[str, Any]:
    issues: list[str] = []
    if not db_path.is_file():
        return {"ok": False, "issues": [f"database missing: {db_path}"]}

    since_dt = datetime.now(timezone.utc) - timedelta(minutes=max(1, int(window_minutes)))
    since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=max(30, int(stale_job_seconds)))
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "channel_dispatch_receipts" not in tables:
            return {"ok": False, "issues": ["channel_dispatch_receipts table missing"]}

        receipts = conn.execute(
            """SELECT * FROM channel_dispatch_receipts
               WHERE created_at >= ?
               ORDER BY created_at DESC""",
            (since_iso,),
        ).fetchall()

        finalized = [r for r in receipts if r["state"] == "FINALIZED"]
        if not finalized:
            issues.append(f"no FINALIZED channel_dispatch_receipts in last {window_minutes}m")

        for rec in finalized:
            if not rec["conversation_id"] or not rec["archive_path"] or not rec["archive_sha256"]:
                issues.append(f"incomplete FINALIZED receipt {rec['receipt_id']}")
                continue
            arch = Path(rec["archive_path"])
            if not arch.is_file():
                issues.append(f"missing archive file for receipt {rec['receipt_id']}: {arch}")
                continue
            actual_sha, actual_size = _sha256_file(arch)
            if actual_sha != rec["archive_sha256"] or actual_size != int(rec["archive_size"] or 0):
                issues.append(f"archive digest/size mismatch for receipt {rec['receipt_id']}")

        gemini_first_jobs = {
            r["job_id"] for r in receipts if r["routing_policy"] == "gemini_first"
        }
        if gemini_first_jobs and not allow_full_fallback:
            fallback_jobs = {
                r["job_id"]
                for r in receipts
                if r["routing_policy"] == "gemini_first"
                and r["fallback_from_provider"] == "gemini"
            }
            if len(fallback_jobs) == len(gemini_first_jobs):
                issues.append(
                    f"100% silent fallback to ChatGPT detected ({len(fallback_jobs)}/{len(gemini_first_jobs)} gemini_first jobs)"
                )

        stale_jobs = conn.execute(
            """SELECT job_id, status, created_at FROM chatgpt_jobs
               WHERE status IN ('queued','running') AND created_at <= ?""",
            (stale_cutoff,),
        ).fetchall()
        if stale_jobs:
            ids = ", ".join(r["job_id"] for r in stale_jobs[:5])
            issues.append(f"{len(stale_jobs)} stale queued/running jobs older than {stale_job_seconds}s: {ids}")
    finally:
        conn.close()

    if journal_lines is None:
        try:
            proc = subprocess.run(
                ["journalctl", "-u", unit, "--since", f"-{int(window_minutes)} min", "--no-pager"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                issues.append(
                    f"journalctl failed with rc={proc.returncode}: {(proc.stderr or '').strip()[:200]}"
                )
                lines = []
            else:
                lines = proc.stdout.splitlines()
        except OSError as exc:
            issues.append(f"journalctl unavailable: {exc}")
            lines = []
    else:
        lines = list(journal_lines)

    for line in lines:
        for pattern in _FATAL_LOG_PATTERNS:
            if pattern.search(line):
                issues.append(f"fatal worker log pattern matched: {line[:200]}")
                break

    return {
        "ok": not issues,
        "window_minutes": window_minutes,
        "finalized_count": len(finalized) if "finalized" in locals() else 0,
        "issues": issues,
    }


def _verify_probe_euid_matches_db_owner(
    db_path: Path,
    *,
    geteuid_fn: Callable[[], int] | None = None,
) -> dict[str, Any] | None:
    """Fail-Closed check that current euid matches DB and parent directory owner."""
    euid_getter = geteuid_fn or getattr(os, "geteuid", None)
    if euid_getter is None:
        return None
    current_euid = int(euid_getter())
    abs_path = Path(os.path.abspath(os.path.expanduser(os.fspath(db_path))))
    parent = abs_path.parent
    if not parent.exists():
        return {"ok": False, "error": "db_parent_missing", "path": str(parent)}
    for target in (parent, abs_path):
        if target == abs_path and not target.exists():
            continue
        st = os.lstat(target)
        if st.st_uid != current_euid:
            return {
                "ok": False,
                "error": "euid_mismatch",
                "current_euid": current_euid,
                "expected_uid": st.st_uid,
                "path": str(target),
                "hint": (
                    "Run --check-cgroup-restart --mode none as root, and run "
                    "--mode probe separately as the DB owner user (e.g. so-mcp) with umask 0077."
                ),
            }
    return None


def run_probe_verification(
    db_path: Path,
    *,
    timeout_sec: int = 120,
    geteuid_fn: Callable[[], int] | None = None,
) -> dict[str, Any]:
    """Submit a live read-only Gemini nonce probe via gateway mode and verify receipt + archive."""
    if hasattr(os, "umask"):
        os.umask(0o077)
    euid_err = _verify_probe_euid_matches_db_owner(db_path, geteuid_fn=geteuid_fn)
    if euid_err is not None:
        return euid_err
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

    nonce = f"probe-{uuid.uuid4().hex[:12]}"
    client = ChatGPTDirectClient.from_env(str(db_path), execution_mode="gateway")
    sub = client.enqueue(
        principal_id="so-mcp-rollout-verifier",
        tenant_id="so-mcp",
        operation="session.create",
        arguments={
            "account": "auto",
            "provider": "gemini",
            "routing_policy": "gemini_only",
            "idempotent_read_only": True,
            "prompt": f"Reply with the exact token {nonce} only.",
        },
        idempotency_key=str(uuid.uuid4()),
    )
    job_id = sub["job_id"]
    deadline = time.monotonic() + max(10, int(timeout_sec))
    job: dict[str, Any] = {}
    while time.monotonic() < deadline:
        job = client.get_job(
            principal_id="so-mcp-rollout-verifier",
            tenant_id="so-mcp",
            job_id=job_id,
        )
        if job.get("status") in ("succeeded", "failed"):
            break
        time.sleep(1.0)
    if job.get("status") != "succeeded":
        return {"ok": False, "job_id": job_id, "error": f"probe job status={job.get('status')}", "detail": job.get("error")}

    res = job.get("result") or {}
    arch_path = Path(str(res.get("archive_path") or ""))
    if not arch_path.is_file():
        return {"ok": False, "job_id": job_id, "error": f"missing archive_path {arch_path}"}
    actual_sha, actual_size = _sha256_file(arch_path)
    if actual_sha != res.get("archive_sha256") or actual_size <= 0:
        return {"ok": False, "job_id": job_id, "error": "archive sha256 mismatch or empty"}
    reply_text = arch_path.read_text(encoding="utf-8", errors="replace")
    if nonce not in reply_text:
        return {"ok": False, "job_id": job_id, "error": f"probe nonce {nonce} missing from reply"}
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rec = conn.execute(
            "SELECT receipt_id, state, conversation_id, archive_path, archive_sha256, archive_size "
            "FROM channel_dispatch_receipts WHERE job_id=? AND state='FINALIZED' LIMIT 1",
            (job_id,),
        ).fetchone()
    finally:
        conn.close()
    if (
        rec is None
        or rec["archive_sha256"] != actual_sha
        or int(rec["archive_size"] or 0) != actual_size
        or not rec["conversation_id"]
    ):
        return {"ok": False, "job_id": job_id, "error": "missing or mismatched FINALIZED channel_dispatch_receipts row"}
    return {
        "ok": True,
        "job_id": job_id,
        "receipt_id": rec["receipt_id"],
        "node_url": res.get("node_url"),
        "archive_path": str(arch_path),
        "archive_size": actual_size,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify so-mcp rollout cgroup drain and Gemini receipts.")
    parser.add_argument("--db", default="/var/lib/so-mcp/work-items.sqlite3")
    parser.add_argument("--unit", default="so-mcp-worker.service")
    parser.add_argument("--readyz-url", default="http://127.0.0.1:8791/readyz?require_worker=1")
    parser.add_argument("--check-cgroup-restart", action="store_true")
    parser.add_argument("--restart-timeout-sec", type=float, default=35.0)
    parser.add_argument("--mode", choices=("none", "probe", "audit"), default="audit")
    parser.add_argument("--window-minutes", type=int, default=60)
    parser.add_argument("--stale-job-seconds", type=int, default=600)
    parser.add_argument("--allow-full-fallback", action="store_true")
    parser.add_argument("--probe-timeout-sec", type=int, default=120)
    args = parser.parse_args(argv)

    summary: dict[str, Any] = {"ok": True}
    if args.check_cgroup_restart and args.mode == "probe":
        euid_err = _verify_probe_euid_matches_db_owner(Path(args.db))
        if euid_err is not None:
            summary["ok"] = False
            summary["probe"] = euid_err
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return EXIT_RECEIPT_AUDIT_FAILED

    if args.check_cgroup_restart:
        drain = check_busy_restart_cgroup_drain(
            unit=args.unit,
            readyz_url=args.readyz_url,
            timeout_sec=args.restart_timeout_sec,
        )
        summary["cgroup_restart"] = drain
        if not drain.get("ok"):
            summary["ok"] = False
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return EXIT_CGROUP_DRAIN_FAILED

    if args.mode == "probe":
        probe = run_probe_verification(Path(args.db), timeout_sec=args.probe_timeout_sec)
        summary["probe"] = probe
        if not probe.get("ok"):
            summary["ok"] = False
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return EXIT_RECEIPT_AUDIT_FAILED
    elif args.mode == "audit":
        audit = audit_business_cycle_receipts(
            Path(args.db),
            window_minutes=args.window_minutes,
            stale_job_seconds=args.stale_job_seconds,
            allow_full_fallback=args.allow_full_fallback,
            unit=args.unit,
        )
        summary["audit"] = audit
        if not audit.get("ok"):
            summary["ok"] = False
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return EXIT_RECEIPT_AUDIT_FAILED

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
