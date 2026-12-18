"""Tests for immutable reply_archives provenance durability and symlink safety."""
import hashlib
import json
import os
import stat
from pathlib import Path
from unittest import mock

import pytest

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


def test_durable_reply_archive_and_sync_receipt_fields(tmp_path):
    ad, rd = tmp_path / "accounts", tmp_path / "runtime"
    (ad / "acct1").mkdir(parents=True)
    (ad / "acct1" / "cookies.json").write_text("[]", encoding="utf-8")
    rd.mkdir()
    c = ChatGPTDirectClient(
        tmp_path / "work.sqlite3", repository_root=Path.cwd(),
        accounts_dir=ad, runtime_dir=rd, execution_mode="all",
    )
    try:
        reply_text = "Verdict: APPROVE\nSHA256-proof-payload"
        apath, sha = c._write_reply_archive("cgj_test_123", reply_text)
        assert apath is not None
        p = Path(apath)
        assert p.is_file() and stat.S_IMODE(p.stat().st_mode) == 0o600
        assert hashlib.sha256(p.read_bytes()).hexdigest() == sha

        # Verify sync job completion (e.g. gemini_bridge) persists durable receipt + archive_path
        with c._db_lock, c._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_jobs(job_id,tenant_id,principal_id,operation,idempotency_key,status,"
                "requested_account,created_at,payload_hash,arguments_json) VALUES(?,?,?,?,?,'queued','auto',?,'h','{}')",
                ("cgj_sync_gem", "t1", "p1", "session.send", "ik-1", "2026-12-10T00:00:00Z"),
            )
            conn.commit()
        fake_res = {
            "conversation_id": "11111111-1111-4111-8111-111111111111",
            "account": "gemini",
            "provider": "gemini",
            "_harvest_reply": reply_text,
        }
        with mock.patch.object(c, "_run_operation", return_value=fake_res), mock.patch.object(c, "_persist_harvest_memory"):
            c._execute_job("cgj_sync_gem")
        with c._connect() as conn:
            row = conn.execute("SELECT status, result_json FROM chatgpt_jobs WHERE job_id='cgj_sync_gem'").fetchone()
        assert row["status"] == "succeeded"
        res = json.loads(row["result_json"])
        assert res["reply_state"] == "captured" and res["receipt_durable"] is True
        assert res["archive_durable"] is True
        assert res["reply_source"] == "gemini_bridge" and res["response_chars"] == len(reply_text)
        assert res["reply_sha256"] == sha and res["archive_sha256"] == sha
        assert Path(res["archive_path"]).read_text(encoding="utf-8") == reply_text

        # Symlink attack on reply_archives directory fails closed via O_NOFOLLOW
        decoy = tmp_path / "decoy"
        decoy.mkdir()
        sym_rd = tmp_path / "sym_runtime"
        sym_rd.mkdir()
        os.symlink(decoy, sym_rd / "reply_archives")
        c.runtime_dir = sym_rd
        with pytest.raises(OSError):
            c._write_reply_archive("cgj_sym", "secret")
    finally:
        c.stop()


def test_write_reply_archive_create_once_immutability_and_concurrent_writers(tmp_path):
    import concurrent.futures
    from src.session_ops.direct_client_pkg.common import SessionOpsError

    ad, rd = tmp_path / "accounts", tmp_path / "runtime"
    (ad / "acct1").mkdir(parents=True)
    (ad / "acct1" / "cookies.json").write_text("[]", encoding="utf-8")
    rd.mkdir()
    c = ChatGPTDirectClient(
        tmp_path / "work.sqlite3", repository_root=Path.cwd(),
        accounts_dir=ad, runtime_dir=rd, execution_mode="all",
    )
    try:
        # 1. Idempotent retry with identical reply succeeds and preserves inode.
        first_reply = "VERDICT: APPROVE\nfirst"
        fsync_fds = []
        real_fsync = os.fsync

        def _spy_fsync(fd):
            fsync_fds.append(fd)
            real_fsync(fd)

        with mock.patch("os.fsync", side_effect=_spy_fsync):
            path1, sha1 = c._write_reply_archive("cgj_immut_1", first_reply)
        assert path1 is not None
        assert len(fsync_fds) >= 3  # parent runtime_dir + file fd + archive dir_fd
        ino1 = Path(path1).stat().st_ino

        dup_fsync_fds = []
        with mock.patch("os.fsync", side_effect=lambda fd: (dup_fsync_fds.append(fd), real_fsync(fd))):
            path_dup, sha_dup = c._write_reply_archive("cgj_immut_1", first_reply)
        assert path_dup == path1 and sha_dup == sha1
        assert Path(path1).stat().st_ino == ino1
        assert len(dup_fsync_fds) >= 2  # existing file fd + archive dir_fd

        # 2. Conflicting rewrite with different content fails closed without mutating archive.
        with pytest.raises(SessionOpsError) as exc_info:
            c._write_reply_archive("cgj_immut_1", "VERDICT: REJECT\nreplacement")
        assert exc_info.value.code == "CONFLICT"
        assert hashlib.sha256(Path(path1).read_bytes()).hexdigest() == sha1
        assert [f.name for f in Path(path1).parent.iterdir() if f.name.endswith(".tmp")] == []

        # 3. Concurrent writers for the same job_id: first wins, losers fail closed.
        replies = [f"VERDICT: APPROVE worker-{i}" for i in range(8)]
        ok_results = []
        conflicts = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(c._write_reply_archive, "cgj_race_1", r) for r in replies]
            for f in futs:
                try:
                    ok_results.append(f.result())
                except SessionOpsError as exc:
                    conflicts.append(exc)
        assert len(ok_results) == 1
        assert len(conflicts) == 7
        assert all(e.code == "CONFLICT" for e in conflicts)
        win_path, win_sha = ok_results[0]
        assert win_path is not None
        assert hashlib.sha256(Path(win_path).read_bytes()).hexdigest() == win_sha
    finally:
        c.stop()
