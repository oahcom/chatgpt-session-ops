#!/usr/bin/env python3
"""Fail-Closed rollout verifier for so-mcp cgroup drain and Gemini receipts."""

from __future__ import annotations

import argparse, hashlib, json, os, re, sqlite3, subprocess, sys, time, urllib.error, urllib.parse, urllib.request, uuid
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
    p = Path(cgroup_root) / cgroup_rel_path.lstrip("/") / "cgroup.procs"
    if not p.is_file():
        return set()
    return {int(s) for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if (s := ln.strip()).isdigit()}


def pid_exists(pid: int, *, proc_root: str = "/proc") -> bool:
    return (Path(proc_root) / str(pid)).exists()


def _systemctl_show(unit: str) -> tuple[int, str]:
    proc = subprocess.run(["systemctl", "show", "-p", "MainPID,ControlGroup", "--value", unit], capture_output=True, text=True, check=True)
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"unexpected systemctl show output for {unit}: {proc.stdout!r}")
    return int(lines[0]), lines[1]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect rejected", headers, fp)


def _fetch_readyz(readyz_url: str, *, timeout_sec: float = 5.0) -> dict[str, Any]:
    if urllib.parse.urlsplit(readyz_url).scheme not in ("http", "https"):
        raise ValueError("readyz_url must use http or https")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(readyz_url, timeout=timeout_sec) as resp:
        parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not isinstance(parsed, dict):
        raise RuntimeError("readyz returned non-object JSON")
    return parsed


def check_busy_restart_cgroup_drain(
    *, unit: str = "so-mcp-worker.service", readyz_url: str = "http://127.0.0.1:8791/readyz?require_worker=1",
    timeout_sec: float = 35.0, cgroup_root: str = "/sys/fs/cgroup", proc_root: str = "/proc",
    systemctl_show_fn: Callable[[str], tuple[int, str]] = _systemctl_show,
    restart_fn: Callable[[str], None] | None = None,
    readyz_fn: Callable[[str], dict[str, Any]] = _fetch_readyz,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    old_pid, cg_rel = systemctl_show_fn(unit)
    cg_file = Path(cgroup_root) / cg_rel.lstrip("/") / "cgroup.procs"
    if old_pid <= 0 or not cg_file.is_file():
        return {"ok": False, "error": "pre_restart_worker_or_cgroup_missing", "old_main_pid": old_pid, "cgroup_procs_file": str(cg_file)}
    old_pids = read_cgroup_pids(cg_rel, cgroup_root=cgroup_root)
    if old_pid not in old_pids:
        return {"ok": False, "error": "pre_restart_main_pid_not_in_cgroup", "old_main_pid": old_pid, "observed_cgroup_pids": sorted(old_pids)}
    restart_fn(unit) if restart_fn is not None else subprocess.run(["systemctl", "restart", unit], check=True)
    deadline, lingering, new_pid = time.monotonic() + max(1.0, float(timeout_sec)), [], 0
    while time.monotonic() < deadline:
        cur = read_cgroup_pids(cg_rel, cgroup_root=cgroup_root)
        lingering = sorted(p for p in old_pids if p in cur or pid_exists(p, proc_root=proc_root))
        new_pid, _ = systemctl_show_fn(unit)
        if not lingering and new_pid > 0 and new_pid != old_pid:
            try:
                ready = readyz_fn(readyz_url)
                w = (ready.get("events") or {}).get("worker") or ready.get("worker") or {}
                if ready.get("status") == "ready" and w.get("present") is True and w.get("stale") is False and int(w.get("pid") or 0) == new_pid:
                    return {"ok": True, "old_main_pid": old_pid, "new_main_pid": new_pid, "drained_pids": sorted(old_pids)}
            except Exception:
                pass
        sleep_fn(0.5)
    return {"ok": False, "error": "busy_restart_cgroup_drain_failed", "old_main_pid": old_pid, "new_main_pid": new_pid, "lingering_pids": lingering}


def _sha256_file(path: Path) -> tuple[str, int]:
    digest, total = hashlib.sha256(), 0
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            total += len(chunk)
            digest.update(chunk)
    return digest.hexdigest(), total


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def audit_business_cycle_receipts(
    db_path: Path, *, window_minutes: int = 60, stale_job_seconds: int = 600,
    allow_full_fallback: bool = False, min_finalized_receipts: int = 0,
    journal_lines: Sequence[str] | None = None, unit: str = "so-mcp-worker.service",
) -> dict[str, Any]:
    issues: list[str] = []
    notes: list[str] = []
    if not db_path.is_file():
        return {"ok": False, "issues": [f"database missing: {db_path}"]}
    now_utc = datetime.now(timezone.utc)
    since_iso = (now_utc - timedelta(minutes=max(1, int(window_minutes)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_cutoff = (now_utc - timedelta(seconds=max(30, int(stale_job_seconds)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = _connect_ro(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "channel_dispatch_receipts" not in tables:
            return {"ok": False, "issues": ["channel_dispatch_receipts table missing"]}
        receipts = conn.execute("SELECT * FROM channel_dispatch_receipts WHERE created_at >= ? ORDER BY created_at DESC", (since_iso,)).fetchall()
        finalized = [r for r in receipts if r["state"] == "FINALIZED"]
        min_req = max(0, int(min_finalized_receipts))
        if len(finalized) < min_req:
            issues.append(f"only {len(finalized)} FINALIZED receipts in {window_minutes}m (min={min_req})")
        elif receipts and not finalized:
            issues.append(f"{len(receipts)} receipts in {window_minutes}m but 0 FINALIZED")
        bad = [r for r in receipts if r["state"] in ("OUTCOME_UNKNOWN", "NOT_SUBMITTED")]
        if bad:
            issues.append(f"{len(bad)} OUTCOME_UNKNOWN/NOT_SUBMITTED: {', '.join(r['receipt_id'] for r in bad[:5])}")
        stuck = conn.execute(
            "SELECT receipt_id FROM channel_dispatch_receipts WHERE state IN ('PREPARED','POST_STARTED','SUBMITTED') AND created_at <= ?",
            (stale_cutoff,),
        ).fetchall()
        if stuck:
            issues.append(f"{len(stuck)} stuck in-flight receipts: {', '.join(r['receipt_id'] for r in stuck[:5])}")
        for rec in finalized:
            if any(not str(rec[k] or "").strip() for k in ("conversation_id", "archive_path", "archive_sha256")):
                issues.append(f"incomplete FINALIZED {rec['receipt_id']}")
                continue
            arch = Path(rec["archive_path"])
            if not arch.is_file():
                issues.append(f"missing archive for {rec['receipt_id']}: {arch}")
                continue
            sha, sz = _sha256_file(arch)
            if sha != rec["archive_sha256"] or sz != int(rec["archive_size"] or 0):
                issues.append(f"archive digest/size mismatch for {rec['receipt_id']}")
        gf = {r["job_id"] for r in receipts if r["routing_policy"] == "gemini_first"}
        if gf and not allow_full_fallback:
            fb = {r["job_id"] for r in receipts if r["routing_policy"] == "gemini_first" and r["fallback_from_provider"] == "gemini"}
            if len(fb) == len(gf):
                issues.append(f"100% silent fallback to ChatGPT ({len(fb)}/{len(gf)})")
        if "chatgpt_jobs" not in tables:
            notes.append("chatgpt_jobs table missing; stale Gemini jobs treated as 0")
        else:
            job_cols = {r[1] for r in conn.execute("PRAGMA table_info(chatgpt_jobs)").fetchall()}
            if "target_channel" not in job_cols:
                notes.append("chatgpt_jobs.target_channel missing; stale Gemini jobs treated as 0")
            else:
                stale = conn.execute(
                    "SELECT job_id FROM chatgpt_jobs WHERE status IN ('queued','running') AND target_channel IN ('gemini','gemini_first') AND created_at <= ?",
                    (stale_cutoff,),
                ).fetchall()
                if stale:
                    issues.append(f"{len(stale)} stale Gemini jobs >{stale_job_seconds}s: {', '.join(r['job_id'] for r in stale[:5])}")
    finally:
        conn.close()
    if journal_lines is None:
        try:
            proc = subprocess.run(["journalctl", "-u", unit, "--since", f"-{int(window_minutes)} min", "--no-pager"], capture_output=True, text=True, check=False)
            lines = proc.stdout.splitlines() if proc.returncode == 0 else []
            if proc.returncode != 0:
                issues.append(f"journalctl failed rc={proc.returncode}: {(proc.stderr or '').strip()[:200]}")
        except OSError as exc:
            issues.append(f"journalctl unavailable: {exc}")
            lines = []
    else:
        lines = list(journal_lines)
    for ln in lines:
        if any(p.search(ln) for p in _FATAL_LOG_PATTERNS):
            issues.append(f"fatal worker log: {ln[:200]}")
    return {"ok": not issues, "window_minutes": window_minutes, "finalized_count": len(finalized), "issues": issues, "notes": notes}


def _verify_probe_euid_matches_db_owner(db_path: Path, *, geteuid_fn: Callable[[], int] | None = None) -> dict[str, Any] | None:
    getter = geteuid_fn or getattr(os, "geteuid", None)
    if getter is None:
        return None
    cur_uid = int(getter())
    abs_p = Path(os.path.abspath(os.path.expanduser(os.fspath(db_path))))
    if not abs_p.parent.exists():
        return {"ok": False, "error": "db_parent_missing", "path": str(abs_p.parent)}
    for t in (abs_p.parent, abs_p):
        if t == abs_p and not t.exists():
            continue
        st = os.lstat(t)
        if st.st_uid != cur_uid:
            return {"ok": False, "error": "euid_mismatch", "current_euid": cur_uid, "expected_uid": st.st_uid, "path": str(t)}
    return None


def _has_gemini_runtime_capability(client: Any) -> bool:
    if getattr(client, "_gemini_router", None) is not None:
        return True
    cfg = getattr(client, "_gemini_config", None)
    return cfg is not None and bool(getattr(cfg, "enabled", False))


def run_probe_verification(db_path: Path, *, timeout_sec: int = 120, geteuid_fn: Callable[[], int] | None = None) -> dict[str, Any]:
    if hasattr(os, "umask"):
        os.umask(0o077)
    if err := _verify_probe_euid_matches_db_owner(db_path, geteuid_fn=geteuid_fn):
        return err
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

    nonce = f"probe-{uuid.uuid4().hex[:12]}"
    client = ChatGPTDirectClient.from_env(str(db_path), execution_mode="gateway")
    try:
        if not _has_gemini_runtime_capability(client):
            return {"ok": False, "error": "gemini_runtime_not_enabled"}
        job_id = client.enqueue(
            principal_id="so-mcp-rollout-verifier", tenant_id="so-mcp", operation="session.create",
            arguments={"account": "auto", "provider": "gemini", "routing_policy": "gemini_only", "idempotent_read_only": True, "prompt": f"Reply with the exact token {nonce} only."},
            idempotency_key=str(uuid.uuid4()),
        )["job_id"]
        deadline, job = time.monotonic() + max(10, int(timeout_sec)), {}
        while time.monotonic() < deadline:
            job = client.get_job(principal_id="so-mcp-rollout-verifier", tenant_id="so-mcp", job_id=job_id)
            if job.get("status") in ("succeeded", "failed"):
                break
            time.sleep(1.0)
        if job.get("status") != "succeeded":
            return {"ok": False, "job_id": job_id, "error": f"probe job status={job.get('status')}", "detail": job.get("error")}
        res = job.get("result") or {}
        arch = Path(str(res.get("archive_path") or ""))
        if not arch.is_file():
            return {"ok": False, "job_id": job_id, "error": f"missing archive_path {arch}"}
        sha, sz = _sha256_file(arch)
        if sha != res.get("archive_sha256") or sz <= 0:
            return {"ok": False, "job_id": job_id, "error": "archive sha256 mismatch or empty"}
        if nonce not in arch.read_text(encoding="utf-8", errors="replace"):
            return {"ok": False, "job_id": job_id, "error": f"probe nonce {nonce} missing from reply"}
        conn = _connect_ro(db_path)
        try:
            rec = conn.execute("SELECT receipt_id, conversation_id, archive_path, archive_sha256, archive_size FROM channel_dispatch_receipts WHERE job_id=? AND state='FINALIZED' LIMIT 1", (job_id,)).fetchone()
        finally:
            conn.close()
        if rec is None or any(not str(rec[k] or "").strip() for k in ("conversation_id", "archive_path", "archive_sha256")) or rec["archive_sha256"] != sha or int(rec["archive_size"] or 0) != sz:
            return {"ok": False, "job_id": job_id, "error": "missing or mismatched FINALIZED receipt"}
        return {"ok": True, "job_id": job_id, "receipt_id": rec["receipt_id"], "node_url": res.get("node_url"), "archive_path": str(arch), "archive_size": sz}
    finally:
        getattr(client, "stop", lambda: None)()


def _emit(summary: dict[str, Any], rc: int) -> int:
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return rc


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Verify so-mcp rollout cgroup drain and Gemini receipts.")
    p.add_argument("--db", default="/var/lib/so-mcp/work-items.sqlite3")
    p.add_argument("--unit", default="so-mcp-worker.service")
    p.add_argument("--readyz-url", default="http://127.0.0.1:8791/readyz?require_worker=1")
    p.add_argument("--check-cgroup-restart", action="store_true")
    p.add_argument("--restart-timeout-sec", type=float, default=35.0)
    p.add_argument("--mode", choices=("none", "probe", "audit"), default="audit")
    p.add_argument("--window-minutes", type=int, default=60)
    p.add_argument("--stale-job-seconds", type=int, default=600)
    p.add_argument("--allow-full-fallback", action="store_true")
    p.add_argument("--min-finalized-receipts", type=int, default=0)
    p.add_argument("--probe-timeout-sec", type=int, default=120)
    a = p.parse_args(argv)
    summary: dict[str, Any] = {"ok": True}
    if a.check_cgroup_restart and a.mode == "probe":
        if err := _verify_probe_euid_matches_db_owner(Path(a.db)):
            return _emit({"ok": False, "probe": err}, EXIT_RECEIPT_AUDIT_FAILED)
    if a.check_cgroup_restart:
        drain = check_busy_restart_cgroup_drain(unit=a.unit, readyz_url=a.readyz_url, timeout_sec=a.restart_timeout_sec)
        summary["cgroup_restart"] = drain
        if not drain.get("ok"):
            summary["ok"] = False
            return _emit(summary, EXIT_CGROUP_DRAIN_FAILED)
    if a.mode == "probe":
        res = run_probe_verification(Path(a.db), timeout_sec=a.probe_timeout_sec)
    elif a.mode == "audit":
        res = audit_business_cycle_receipts(Path(a.db), window_minutes=a.window_minutes, stale_job_seconds=a.stale_job_seconds, allow_full_fallback=a.allow_full_fallback, min_finalized_receipts=a.min_finalized_receipts, unit=a.unit)
    else:
        return _emit(summary, 0)
    summary[a.mode] = res
    if not res.get("ok"):
        summary["ok"] = False
        return _emit(summary, EXIT_RECEIPT_AUDIT_FAILED)
    return _emit(summary, 0)


if __name__ == "__main__":
    raise SystemExit(main())
