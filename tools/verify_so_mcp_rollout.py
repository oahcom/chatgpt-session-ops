#!/usr/bin/env python3
"""Fail-Closed rollout verifier for so-mcp cgroup drain and Gemini receipts."""

from __future__ import annotations

import argparse, hashlib, json, math, os, re, sqlite3, stat, subprocess, sys, time, urllib.error, urllib.parse, urllib.request, uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

EXIT_CGROUP_DRAIN_FAILED = 21
EXIT_RECEIPT_AUDIT_FAILED = 22

_RESTART_TIMEOUT_RANGE = (1.0, 300.0)
_PROBE_TIMEOUT_RANGE = (10, 600)
_WINDOW_MINUTES_RANGE = (1, 1440)
_STALE_JOB_SECONDS_RANGE = (30, 86400)
_MIN_FINALIZED_RECEIPTS_RANGE = (0, 100000)


def _bounded_int(value, *, name, limits):
  if isinstance(value, bool):
    raise ValueError(f"{name} must be an integer in {limits[0]}..{limits[1]}")
  if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
    raise ValueError(f"{name} must be an integer in {limits[0]}..{limits[1]}")
  try:
    parsed = int(value)
  except (TypeError, ValueError, OverflowError) as exc:
    raise ValueError(f"{name} must be an integer in {limits[0]}..{limits[1]}") from exc
  if not limits[0] <= parsed <= limits[1]:
    raise ValueError(f"{name} must be in {limits[0]}..{limits[1]}")
  return parsed


def _bounded_float(value, *, name, limits):
  try:
    parsed = float(value)
  except (TypeError, ValueError, OverflowError) as exc:
    raise ValueError(f"{name} must be finite and in {limits[0]}..{limits[1]}") from exc
  if not math.isfinite(parsed) or not limits[0] <= parsed <= limits[1]:
    raise ValueError(f"{name} must be finite and in {limits[0]}..{limits[1]}")
  return parsed


def _int_arg(name, limits):
  def parse(value):
    try:
      return _bounded_int(value, name=name, limits=limits)
    except ValueError as exc:
      raise argparse.ArgumentTypeError(str(exc)) from exc
  return parse


def _float_arg(name, limits):
  def parse(value):
    try:
      return _bounded_float(value, name=name, limits=limits)
    except ValueError as exc:
      raise argparse.ArgumentTypeError(str(exc)) from exc
  return parse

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


def _systemctl_show(unit: str):
  proc = subprocess.run(["systemctl", "show", "-p", "MainPID,ControlGroup", "--value", unit], capture_output=True, text=True, check=True)
  lines = [ln.strip() for ln in proc.stdout.splitlines()]
  if len(lines) < 2 or not lines[0].isdigit():
    raise RuntimeError(f"unexpected systemctl show output for {unit}: {proc.stdout!r}")
  return int(lines[0]), lines[1]


def _validate_cg_rel(cg_rel: str):
  rel = cg_rel.strip().lstrip("/")
  parts = Path(rel).parts
  if not rel or rel == "/" or not parts or any(p in ("..", ".") for p in parts):
    return None
  return rel


class _NoRedirect(urllib.request.HTTPRedirectHandler):
  def redirect_request(self, req, fp, code, msg, headers, newurl):
    raise urllib.error.HTTPError(req.full_url, code, "redirect rejected", headers, fp)


def _fetch_readyz(readyz_url: str, *, timeout_sec: float = 5.0):
  if urllib.parse.urlsplit(readyz_url).scheme not in ("http", "https"):
    raise ValueError("readyz_url must use http or https")
  opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
  with opener.open(readyz_url, timeout=timeout_sec) as resp:
    parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
  if not isinstance(parsed, dict):
    raise RuntimeError("readyz returned non-object JSON")
  return parsed


def _poll_cgroup_drain(*, unit, old_pid, old_pids, cg_rel, readyz_url, timeout_sec, cgroup_root, proc_root, systemctl_show_fn, readyz_fn, sleep_fn):
  timeout_sec = _bounded_float(timeout_sec, name="restart_timeout_sec", limits=_RESTART_TIMEOUT_RANGE)
  deadline = time.monotonic() + timeout_sec
  lingering, new_pid = [], 0
  while time.monotonic() < deadline:
    cur = read_cgroup_pids(cg_rel, cgroup_root=cgroup_root)
    lingering = sorted(p for p in old_pids if p in cur or pid_exists(p, proc_root=proc_root))
    try:
      new_pid, _ = systemctl_show_fn(unit)
    except Exception:
      new_pid = 0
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


def check_busy_restart_cgroup_drain(
  *, unit: str = "so-mcp-worker.service", readyz_url: str = "http://127.0.0.1:8791/readyz?require_worker=1",
  timeout_sec: float = 35.0, cgroup_root: str = "/sys/fs/cgroup", proc_root: str = "/proc",
  systemctl_show_fn=_systemctl_show, restart_fn=None, readyz_fn=_fetch_readyz, sleep_fn=time.sleep,
):
  timeout_sec = _bounded_float(timeout_sec, name="restart_timeout_sec", limits=_RESTART_TIMEOUT_RANGE)
  try:
    old_pid, cg_rel = systemctl_show_fn(unit)
  except Exception as exc:
    return {"ok": False, "error": "systemctl_show_failed", "detail": str(exc)[:200]}
  rel = _validate_cg_rel(cg_rel)
  if rel is None:
    return {"ok": False, "error": "invalid_control_group", "old_main_pid": old_pid, "control_group": cg_rel}
  cg_file = Path(cgroup_root) / rel / "cgroup.procs"
  if old_pid <= 0 or not cg_file.is_file():
    return {"ok": False, "error": "pre_restart_worker_or_cgroup_missing", "old_main_pid": old_pid, "cgroup_procs_file": str(cg_file)}
  old_pids = read_cgroup_pids(rel, cgroup_root=cgroup_root)
  if old_pid not in old_pids:
    return {"ok": False, "error": "pre_restart_main_pid_not_in_cgroup", "old_main_pid": old_pid, "observed_cgroup_pids": sorted(old_pids)}
  try:
    if restart_fn is not None:
      restart_fn(unit)
    else:
      subprocess.run(["systemctl", "restart", unit], check=True)
  except Exception as exc:
    return {"ok": False, "error": "restart_failed", "old_main_pid": old_pid, "detail": str(exc)[:200]}
  return _poll_cgroup_drain(unit=unit, old_pid=old_pid, old_pids=old_pids, cg_rel=rel, readyz_url=readyz_url, timeout_sec=timeout_sec, cgroup_root=cgroup_root, proc_root=proc_root, systemctl_show_fn=systemctl_show_fn, readyz_fn=readyz_fn, sleep_fn=sleep_fn)


def _sha256_file(path: Path):
  h, n = hashlib.sha256(), 0
  with path.open("rb") as fh:
    while chunk := fh.read(65536):
      n += len(chunk)
      h.update(chunk)
  return h.hexdigest(), n


def _connect_ro(db_path: Path):
  conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
  conn.row_factory = sqlite3.Row
  return conn


def audit_business_cycle_receipts(
  db_path: Path, *, window_minutes: int = 60, stale_job_seconds: int = 600,
  allow_full_fallback: bool = False, min_finalized_receipts: int = 1,
  journal_lines=None, unit: str = "so-mcp-worker.service",
):
  window_minutes = _bounded_int(window_minutes, name="window_minutes", limits=_WINDOW_MINUTES_RANGE)
  stale_job_seconds = _bounded_int(stale_job_seconds, name="stale_job_seconds", limits=_STALE_JOB_SECONDS_RANGE)
  min_finalized_receipts = _bounded_int(min_finalized_receipts, name="min_finalized_receipts", limits=_MIN_FINALIZED_RECEIPTS_RANGE)
  iss, nts = [], []
  if not db_path.is_file():
    return {"ok": False, "issues": [f"database missing: {db_path}"]}
  now = datetime.now(timezone.utc)
  since = (now - timedelta(minutes=max(1, int(window_minutes)))).strftime("%Y-%m-%dT%H:%M:%SZ")
  cut = (now - timedelta(seconds=max(30, int(stale_job_seconds)))).strftime("%Y-%m-%dT%H:%M:%SZ")
  conn = _connect_ro(db_path)
  try:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "channel_dispatch_receipts" not in tables:
      return {"ok": False, "issues": ["channel_dispatch_receipts table missing"]}
    recs = conn.execute("SELECT * FROM channel_dispatch_receipts WHERE created_at >= ? ORDER BY created_at DESC", (since,)).fetchall()
    fin = [r for r in recs if r["state"] == "FINALIZED"]
    min_req = min_finalized_receipts
    if not recs:
      iss.append(f"no receipts in {window_minutes}m; zero-traffic audit is not healthy")
    elif len(fin) < min_req:
      iss.append(f"only {len(fin)} FINALIZED receipts in {window_minutes}m (min={min_req})")
    elif not fin:
      iss.append(f"{len(recs)} receipts in {window_minutes}m but 0 FINALIZED")
    bad = [r for r in recs if r["state"] in ("OUTCOME_UNKNOWN", "NOT_SUBMITTED")]
    if bad:
      iss.append(f"{len(bad)} OUTCOME_UNKNOWN/NOT_SUBMITTED: {', '.join(r['receipt_id'] for r in bad[:5])}")
    stuck = conn.execute("SELECT receipt_id FROM channel_dispatch_receipts WHERE state IN ('PREPARED','POST_STARTED','SUBMITTED') AND created_at <= ?", (cut,)).fetchall()
    if stuck:
      iss.append(f"{len(stuck)} stuck in-flight receipts: {', '.join(r['receipt_id'] for r in stuck[:5])}")
    for rec in fin:
      if any(not str(rec[k] or "").strip() for k in ("conversation_id", "archive_path", "archive_sha256")):
        iss.append(f"incomplete FINALIZED {rec['receipt_id']}")
        continue
      arch = Path(rec["archive_path"])
      if not arch.is_file():
        iss.append(f"missing archive for {rec['receipt_id']}: {arch}")
        continue
      sha, sz = _sha256_file(arch)
      if sz <= 0 or sha != rec["archive_sha256"] or sz != int(rec["archive_size"] or 0):
        iss.append(f"archive digest/size mismatch for {rec['receipt_id']}")
    gf = {r["job_id"] for r in recs if r["routing_policy"] == "gemini_first"}
    if gf and not allow_full_fallback:
      fb = {r["job_id"] for r in recs if r["routing_policy"] == "gemini_first" and r["fallback_from_provider"] == "gemini"}
      if len(fb) == len(gf):
        iss.append(f"100% silent fallback to ChatGPT ({len(fb)}/{len(gf)})")
    if "chatgpt_jobs" not in tables:
      nts.append("chatgpt_jobs table missing; stale Gemini jobs treated as 0")
    else:
      job_cols = {r[1] for r in conn.execute("PRAGMA table_info(chatgpt_jobs)").fetchall()}
      if "target_channel" not in job_cols:
        nts.append("chatgpt_jobs.target_channel missing; stale Gemini jobs treated as 0")
      else:
        stale = conn.execute("SELECT job_id FROM chatgpt_jobs WHERE status IN ('queued','running') AND target_channel IN ('gemini','gemini_first') AND created_at <= ?", (cut,)).fetchall()
        if stale:
          iss.append(f"{len(stale)} stale Gemini jobs >{stale_job_seconds}s: {', '.join(r['job_id'] for r in stale[:5])}")
  finally:
    conn.close()
  if journal_lines is None:
    try:
      proc = subprocess.run(["journalctl", "-u", unit, "--since", f"-{int(window_minutes)} min", "--no-pager"], capture_output=True, text=True, check=False)
      lines = proc.stdout.splitlines() if proc.returncode == 0 else []
      if proc.returncode != 0:
        iss.append(f"journalctl failed rc={proc.returncode}: {(proc.stderr or '').strip()[:200]}")
    except OSError as exc:
      iss.append(f"journalctl unavailable: {exc}")
      lines = []
  else:
    lines = list(journal_lines)
  for ln in lines:
    if any(p.search(ln) for p in _FATAL_LOG_PATTERNS):
      iss.append(f"fatal worker log: {ln[:200]}")
  return {"ok": not iss, "window_minutes": window_minutes, "finalized_count": len(fin), "issues": iss, "notes": nts}


def _verify_probe_euid_matches_db_owner(db_path: Path, *, geteuid_fn=None):
  getter = geteuid_fn or getattr(os, "geteuid", None)
  if getter is None:
    return None
  cur_uid = int(getter())
  abs_p = Path(os.path.abspath(os.path.expanduser(os.fspath(db_path))))
  res_parent = abs_p.parent.resolve()
  res_p = res_parent / abs_p.name
  for t in (abs_p.parent, res_parent, abs_p, res_p):
    if not os.path.lexists(t):
      if t in (abs_p, res_p):
        continue
      return {"ok": False, "error": "db_parent_missing", "path": str(t)}
    st = os.lstat(t)
    if stat.S_ISLNK(st.st_mode):
      return {"ok": False, "error": "symlink_not_allowed", "path": str(t)}
    if st.st_uid != cur_uid:
      return {"ok": False, "error": "euid_mismatch", "current_euid": cur_uid, "expected_uid": st.st_uid, "path": str(t)}
  return None


def _has_gemini_runtime_capability(client):
  if getattr(client, "_gemini_router", None) is not None:
    return True
  cfg = getattr(client, "_gemini_config", None)
  return cfg is not None and bool(getattr(cfg, "enabled", False))


def run_probe_verification(db_path: Path, *, timeout_sec: int = 120, geteuid_fn=None):
  timeout_sec = _bounded_int(timeout_sec, name="probe_timeout_sec", limits=_PROBE_TIMEOUT_RANGE)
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
    job_id = client.enqueue(principal_id="so-mcp-rollout-verifier", tenant_id="so-mcp", operation="session.create", arguments={"account": "auto", "provider": "gemini", "routing_policy": "gemini_only", "idempotent_read_only": True, "prompt": f"Reply with the exact token {nonce} only."}, idempotency_key=str(uuid.uuid4()))["job_id"]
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


def _emit(summary, rc):
  print(json.dumps(summary, ensure_ascii=False, indent=2))
  return rc


def main(argv=None):
  p = argparse.ArgumentParser(description="Verify so-mcp rollout cgroup drain and Gemini receipts.")
  p.add_argument("--db", default="/var/lib/so-mcp/work-items.sqlite3")
  p.add_argument("--unit", default="so-mcp-worker.service")
  p.add_argument("--readyz-url", default="http://127.0.0.1:8791/readyz?require_worker=1")
  p.add_argument("--check-cgroup-restart", action="store_true")
  p.add_argument("--restart-timeout-sec", type=_float_arg("restart_timeout_sec", _RESTART_TIMEOUT_RANGE), default=os.environ.get("SO_MCP_ROLLOUT_RESTART_TIMEOUT_SEC", "35"))
  p.add_argument("--mode", choices=("none", "probe", "audit"), default="audit")
  p.add_argument("--window-minutes", type=_int_arg("window_minutes", _WINDOW_MINUTES_RANGE), default=os.environ.get("SO_MCP_ROLLOUT_WINDOW_MINUTES", "60"))
  p.add_argument("--stale-job-seconds", type=_int_arg("stale_job_seconds", _STALE_JOB_SECONDS_RANGE), default=os.environ.get("SO_MCP_ROLLOUT_STALE_JOB_SECONDS", "600"))
  p.add_argument("--allow-full-fallback", action="store_true")
  p.add_argument("--min-finalized-receipts", type=_int_arg("min_finalized_receipts", _MIN_FINALIZED_RECEIPTS_RANGE), default=os.environ.get("SO_MCP_ROLLOUT_MIN_FINALIZED_RECEIPTS", "1"))
  p.add_argument("--probe-timeout-sec", type=_int_arg("probe_timeout_sec", _PROBE_TIMEOUT_RANGE), default=os.environ.get("SO_MCP_ROLLOUT_PROBE_TIMEOUT_SEC", "120"))
  a = p.parse_args(argv)
  summary = {"ok": True}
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
