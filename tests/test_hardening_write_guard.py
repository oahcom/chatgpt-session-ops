"""Regression tests for SessionWriteGuard and TurnReceiptVerifier aligned to chatgpt_jobs."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.session_ops.hardening.write_guard import (
    SessionWriteGuard,
    TurnReceiptVerifier,
    canonicalize_prompt_text,
    compute_prompt_sha256,
)
from tests._hardening_test_helpers import init_test_jobs_schema, open_test_sqlite

DEFAULT_TENANT = "tenant-prod"
DEFAULT_PRINCIPAL = "principal-worker-1"


class _BrokenRollbackConn:
    """Test double that fails inside a transaction and also fails on ROLLBACK."""

    in_transaction = False

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> object:
        if sql == "BEGIN IMMEDIATE":
            self.in_transaction = True
            return self
        if sql == "ROLLBACK":
            raise sqlite3.OperationalError("simulated rollback failure")
        raise RuntimeError("primary query failure")


class TestSessionWriteGuardAndReceiptVerifier(unittest.TestCase):
    """Verify atomic single-in-flight exclusion, idempotency, terminal_version, and SHA-256 binding."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "so_guard.db"
        conn = open_test_sqlite(self.db_path)
        init_test_jobs_schema(conn)
        conn.close()
        self.guard = SessionWriteGuard()
        self.verifier = TurnReceiptVerifier()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_production_chatgpt_jobs_schema_contract_and_table_validation(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(chatgpt_jobs)").fetchall()]
            self.assertEqual(
                cols,
                [
                    "job_id",
                    "tenant_id",
                    "principal_id",
                    "operation",
                    "idempotency_key",
                    "status",
                    "conversation_id",
                    "requested_account",
                    "resolved_account",
                    "prompt_path",
                    "created_at",
                    "started_at",
                    "completed_at",
                    "result_json",
                    "error_json",
                    "outcome_unknown",
                    "terminal_version",
                    "arguments_json",
                ],
            )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO chatgpt_jobs (job_id, tenant_id, principal_id, operation, "
                    "idempotency_key, status, created_at) "
                    "VALUES ('bad-status', 't1', 'p1', 'op', 'k1', 'cancelled', '2026-12-09T00:00:00Z')"
                )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO chatgpt_jobs (job_id, tenant_id, principal_id, operation, "
                    "idempotency_key, status, created_at, terminal_version) "
                    "VALUES ('bad-tv', 't1', 'p1', 'op', 'k2', 'queued', '2026-12-09T00:00:00Z', -1)"
                )
        finally:
            conn.close()

        with self.assertRaises(ValueError):
            SessionWriteGuard(table_name="chatgpt_jobs; DROP TABLE chatgpt_jobs")
        with self.assertRaises(ValueError):
            TurnReceiptVerifier(table_name="1invalid")

    def test_canonicalize_prompt_text_nfc_newlines_and_whitespace(self) -> None:
        nfd_prompt = "  \tCafe\u0301 review:\r\nline 1\rline 2\r\n  "
        nfc_prompt = "Caf\u00e9 review:\nline 1\nline 2"
        self.assertEqual(canonicalize_prompt_text(nfd_prompt), nfc_prompt)
        self.assertEqual(compute_prompt_sha256(nfd_prompt), compute_prompt_sha256(nfc_prompt))

    def test_verifier_accepts_upstream_nfc_and_newline_normalization(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            raw_prompt = "\n  Re\u0301sume\u0301 audit:\r\n- check A\r- check B  \r\n"
            dec = self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-norm", "job-norm", raw_prompt, "idem-norm"
            )
            self.assertTrue(dec.ok)
            turns = [
                {"role": "user", "content": "R\u00e9sum\u00e9 audit:\n- check A\n- check B"},
                {"role": "assistant", "content": "Audit passed with 0 blockers."},
            ]
            res = self.verifier.verify_and_commit_receipt(
                conn, DEFAULT_TENANT, "conv-norm", "job-norm", turns
            )
            self.assertTrue(res.ok and res.receipt_durable)
            self.assertEqual(res.status, "succeeded")
            self.assertEqual(res.terminal_version, 1)
            self.assertEqual(res.expected_prompt_sha256, res.observed_prompt_sha256)
        finally:
            conn.close()

    def test_normal_send_and_matching_receipt_commit(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            prompt = "Analyze PR #42 diff and list P0 risks.\r\n"
            send_res = self.guard.acquire_send(
                conn,
                DEFAULT_TENANT,
                DEFAULT_PRINCIPAL,
                "conv-1",
                "job-1",
                prompt,
                "idem-1",
                requested_account="acct-a",
                resolved_account="acct-a-resolved",
                prompt_path="/tmp/p1.txt",
                arguments={"mode": "strict"},
            )
            self.assertTrue(send_res.ok)
            self.assertFalse(send_res.idempotent_replay)
            self.assertFalse(send_res.has_unresolved_outcome_unknown)
            self.assertEqual(send_res.prompt_sha256, compute_prompt_sha256(prompt))

            row_q = conn.execute(
                "SELECT status, requested_account, resolved_account, prompt_path, "
                "outcome_unknown, terminal_version, arguments_json "
                "FROM chatgpt_jobs WHERE job_id = ?",
                ("job-1",),
            ).fetchone()
            self.assertEqual(row_q["status"], "queued")
            self.assertEqual(row_q["requested_account"], "acct-a")
            self.assertEqual(row_q["resolved_account"], "acct-a-resolved")
            self.assertEqual(row_q["prompt_path"], "/tmp/p1.txt")
            self.assertEqual((row_q["outcome_unknown"], row_q["terminal_version"]), (0, 0))
            stored_args = json.loads(row_q["arguments_json"])
            self.assertEqual(stored_args["mode"], "strict")
            self.assertEqual(stored_args["prompt_sha256"], send_res.prompt_sha256)

            turns = [
                {"role": "user", "content": "Analyze PR #42 diff and list P0 risks."},
                {"role": "assistant", "content": "Found 0 P0 blockers; ready to merge."},
            ]
            res = self.verifier.verify_and_commit_receipt(
                conn, DEFAULT_TENANT, "conv-1", "job-1", turns
            )
            self.assertTrue(res.ok and res.receipt_durable)
            self.assertEqual(res.reply_text, "Found 0 P0 blockers; ready to merge.")
            self.assertEqual(res.terminal_version, 1)

            row_s = conn.execute(
                "SELECT status, completed_at, result_json, error_json, terminal_version "
                "FROM chatgpt_jobs WHERE job_id = ?",
                ("job-1",),
            ).fetchone()
            self.assertEqual(row_s["status"], "succeeded")
            self.assertIsNotNone(row_s["completed_at"])
            self.assertIsNone(row_s["error_json"])
            self.assertEqual(row_s["terminal_version"], 1)
            parsed_res = json.loads(row_s["result_json"])
            self.assertTrue(parsed_res["receipt_durable"])
            self.assertEqual(parsed_res["reply_text"], "Found 0 P0 blockers; ready to merge.")

            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-1", "job-2", "Second task", "idem-2"
                ).ok
            )
        finally:
            conn.close()

    def test_stale_lease_recovery_and_late_worker_fencing(self) -> None:
        guard = SessionWriteGuard(stale_lease_seconds=60)
        base = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        conn = open_test_sqlite(self.db_path)
        try:
            self.assertTrue(guard.acquire_send(
                conn, "tenant-lease", DEFAULT_PRINCIPAL, "conv-live", "job-live",
                "Prompt", "idem-live", now=base,
            ).ok)
            busy = guard.acquire_send(
                conn, "tenant-lease", DEFAULT_PRINCIPAL, "conv-live", "job-live-2",
                "Prompt 2", "idem-live-2", now=base + timedelta(seconds=59),
            )
            self.assertFalse(busy.ok)
            self.assertEqual(busy.error_code, "SESSION_BUSY")

            # A stale queued lease is atomically failed before the replacement send.
            recovered = guard.acquire_send(
                conn, "tenant-lease", DEFAULT_PRINCIPAL, "conv-live", "job-new",
                "Prompt 3", "idem-new", now=base + timedelta(seconds=61),
            )
            self.assertTrue(recovered.ok)
            old = conn.execute(
                "SELECT status, terminal_version, error_json FROM chatgpt_jobs WHERE job_id = 'job-live'"
            ).fetchone()
            self.assertEqual((old["status"], old["terminal_version"]), ("failed", 1))
            self.assertEqual(json.loads(old["error_json"])["error_code"], "STALE_JOB_LEASE_EXPIRED")

            # Running leases use started_at rather than the older created_at.
            self.assertTrue(guard.acquire_send(
                conn, "tenant-lease", DEFAULT_PRINCIPAL, "conv-running", "job-running",
                "Running prompt", "idem-running", now=base,
            ).ok)
            conn.execute(
                "UPDATE chatgpt_jobs SET status = 'running', started_at = ? WHERE job_id = 'job-running'",
                ((base + timedelta(seconds=50)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
            )
            running_busy = guard.acquire_send(
                conn, "tenant-lease", DEFAULT_PRINCIPAL, "conv-running", "job-running-2",
                "Running prompt 2", "idem-running-2", now=base + timedelta(seconds=109),
            )
            self.assertEqual(running_busy.error_code, "SESSION_BUSY")
            running_recovered = guard.acquire_send(
                conn, "tenant-lease", DEFAULT_PRINCIPAL, "conv-running", "job-running-3",
                "Running prompt 3", "idem-running-3", now=base + timedelta(seconds=111),
            )
            self.assertTrue(running_recovered.ok)

            # Both a late successful receipt and a late timeout callback are fenced.
            late = self.verifier.verify_and_commit_receipt(
                conn, "tenant-lease", "conv-live", "job-live",
                [
                    {"role": "user", "content": "Prompt"},
                    {"role": "assistant", "content": "Late reply"},
                ], now=base + timedelta(seconds=62),
            )
            self.assertFalse(late.ok)
            self.assertEqual(late.error_code, "JOB_ALREADY_TERMINAL")
            self.assertFalse(guard.mark_job_failed(conn, "job-live", "LATE_TIMEOUT", tenant_id="tenant-lease"))
            final = conn.execute(
                "SELECT status, terminal_version FROM chatgpt_jobs WHERE job_id = 'job-live'"
            ).fetchone()
            self.assertEqual((final["status"], final["terminal_version"]), ("failed", 1))
        finally:
            conn.close()

    def test_concurrent_stale_lease_recovery_admits_at_most_one_send(self) -> None:
        guard = SessionWriteGuard(stale_lease_seconds=30)
        base = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        seed = open_test_sqlite(self.db_path)
        try:
            self.assertTrue(guard.acquire_send(
                seed, "tenant-race-lease", DEFAULT_PRINCIPAL, "conv-race-lease",
                "job-stale", "Prompt", "idem-stale", now=base,
            ).ok)
        finally:
            seed.close()

        barrier = threading.Barrier(6)
        results: list[bool] = []
        lock = threading.Lock()

        def worker(index: int) -> None:
            conn = open_test_sqlite(self.db_path)
            try:
                barrier.wait()
                decision = guard.acquire_send(
                    conn, "tenant-race-lease", DEFAULT_PRINCIPAL, "conv-race-lease",
                    f"job-race-{index}", "Prompt", f"idem-race-{index}",
                    now=base + timedelta(seconds=60),
                )
                with lock:
                    results.append(decision.ok)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(results), 1, results)
        check = open_test_sqlite(self.db_path)
        try:
            active = check.execute(
                "SELECT COUNT(*) FROM chatgpt_jobs WHERE tenant_id = ? AND conversation_id = ? "
                "AND status IN ('queued', 'running')",
                ("tenant-race-lease", "conv-race-lease"),
            ).fetchone()[0]
            self.assertEqual(active, 1)
            stale = check.execute(
                "SELECT status, terminal_version FROM chatgpt_jobs WHERE job_id = 'job-stale'"
            ).fetchone()
            self.assertEqual((stale["status"], stale["terminal_version"]), ("failed", 1))
        finally:
            check.close()

    def test_rejects_second_send_on_queued_or_running_and_isolates_tenants(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            self.assertTrue(
                self.guard.acquire_send(
                    conn, "tenant-a", DEFAULT_PRINCIPAL, "conv-busy", "job-a", "Prompt A", "idem-a"
                ).ok
            )
            second = self.guard.acquire_send(
                conn, "tenant-a", DEFAULT_PRINCIPAL, "conv-busy", "job-b", "Prompt B", "idem-b"
            )
            self.assertFalse(second.ok)
            self.assertEqual(second.error_code, "SESSION_BUSY")
            self.assertTrue(second.retryable)
            self.assertEqual(second.unresolved_job_count, 1)
            self.assertEqual(second.active_job_ids, ("job-a",))

            # Transition job-a to running; must still block tenant-a on conv-busy
            conn.execute("UPDATE chatgpt_jobs SET status = 'running' WHERE job_id = 'job-a'")
            third = self.guard.acquire_send(
                conn, "tenant-a", DEFAULT_PRINCIPAL, "conv-busy", "job-c", "Prompt C", "idem-c"
            )
            self.assertFalse(third.ok)
            self.assertEqual(third.error_code, "SESSION_BUSY")
            self.assertEqual(third.active_job_ids, ("job-a",))

            # Different tenant with the same conversation_id must NOT be blocked
            other_tenant = self.guard.acquire_send(
                conn, "tenant-b", DEFAULT_PRINCIPAL, "conv-busy", "job-tb", "Prompt TB", "idem-tb"
            )
            self.assertTrue(other_tenant.ok)
            cnt_a = conn.execute(
                "SELECT COUNT(*) FROM chatgpt_jobs WHERE tenant_id = ? AND conversation_id = ?",
                ("tenant-a", "conv-busy"),
            ).fetchone()[0]
            self.assertEqual(cnt_a, 1)
        finally:
            conn.close()

    def test_idempotency_key_replay_and_conflict_detection(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            first = self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-idem", "job-i1", "Same prompt", "idem-key-1"
            )
            self.assertTrue(first.ok)
            self.assertFalse(first.idempotent_replay)

            # Replaying same (tenant_id, principal_id, operation, idempotency_key) while queued succeeds
            replay = self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-idem", "job-i2", "Same prompt", "idem-key-1"
            )
            self.assertTrue(replay.ok)
            self.assertTrue(replay.idempotent_replay)
            self.assertEqual(replay.job_id, "job-i1")
            self.assertEqual(replay.prompt_sha256, first.prompt_sha256)

            # Reusing same idempotency_key with different prompt or conversation fails closed
            diff_prompt = self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-idem", "job-i3", "Different prompt", "idem-key-1"
            )
            self.assertFalse(diff_prompt.ok)
            self.assertEqual(diff_prompt.error_code, "IDEMPOTENCY_KEY_CONFLICT")
            self.assertFalse(diff_prompt.retryable)

            diff_conv = self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-other", "job-i4", "Same prompt", "idem-key-1"
            )
            self.assertFalse(diff_conv.ok)
            self.assertEqual(diff_conv.error_code, "IDEMPOTENCY_KEY_CONFLICT")

            cnt = conn.execute("SELECT COUNT(*) FROM chatgpt_jobs").fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            conn.close()

    def test_concurrent_send_race_allows_exactly_one_winner(self) -> None:
        barrier = threading.Barrier(8)
        results, lock = [], threading.Lock()

        def worker(idx: int) -> None:
            conn = open_test_sqlite(self.db_path)
            try:
                barrier.wait()
                dec = self.guard.acquire_send(
                    conn,
                    DEFAULT_TENANT,
                    DEFAULT_PRINCIPAL,
                    "conv-race",
                    f"job-{idx}",
                    f"Prompt {idx}",
                    f"idem-{idx}",
                )
                with lock:
                    results.append(dec)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sum(1 for r in results if r.ok), 1)
        busy = [r for r in results if not r.ok]
        self.assertEqual(len(busy), 7)
        self.assertTrue(all(r.error_code == "SESSION_BUSY" and r.retryable for r in busy))

    def test_concurrent_same_idempotency_key_race_inserts_once_and_replays_seven(self) -> None:
        barrier = threading.Barrier(8)
        results, lock = [], threading.Lock()

        def worker(idx: int) -> None:
            conn = open_test_sqlite(self.db_path)
            try:
                barrier.wait()
                dec = self.guard.acquire_send(
                    conn,
                    DEFAULT_TENANT,
                    DEFAULT_PRINCIPAL,
                    "conv-idem-race",
                    f"job-idem-{idx}",
                    "Identical retry prompt",
                    "idem-shared-key",
                )
                with lock:
                    results.append(dec)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertTrue(all(r.ok for r in results))
        winner_ids = {r.job_id for r in results}
        self.assertEqual(len(winner_ids), 1)
        self.assertEqual(sum(1 for r in results if not r.idempotent_replay), 1)
        self.assertEqual(sum(1 for r in results if r.idempotent_replay), 7)

    def test_outcome_unknown_does_not_deadlock_by_default_and_supports_opt_in_block(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-unk", "job-unk-1", "Prompt 1", "idem-u1"
                ).ok
            )
            self.assertTrue(
                self.guard.mark_job_failed(
                    conn,
                    "job-unk-1",
                    "DISPATCH_TIMEOUT_UNKNOWN",
                    tenant_id=DEFAULT_TENANT,
                    outcome_unknown=True,
                )
            )
            row = conn.execute(
                "SELECT status, outcome_unknown, terminal_version, error_json "
                "FROM chatgpt_jobs WHERE job_id = ?",
                ("job-unk-1",),
            ).fetchone()
            self.assertEqual((row["status"], row["outcome_unknown"], row["terminal_version"]), ("failed", 1, 1))
            self.assertTrue(json.loads(row["error_json"])["outcome_unknown"])

            # Opt-in strict policy blocks cleanly without inserting a row
            blocked = self.guard.acquire_send(
                conn,
                DEFAULT_TENANT,
                DEFAULT_PRINCIPAL,
                "conv-unk",
                "job-unk-blocked",
                "Prompt 2",
                "idem-u2",
                block_on_outcome_unknown=True,
            )
            self.assertFalse(blocked.ok)
            self.assertEqual(blocked.error_code, "OUTCOME_UNKNOWN_BLOCKED")
            self.assertFalse(blocked.retryable)
            self.assertTrue(blocked.has_unresolved_outcome_unknown)
            self.assertEqual(blocked.outcome_unknown_job_ids, ("job-unk-1",))

            # Default policy does NOT deadlock, but explicitly surfaces has_unresolved_outcome_unknown=True
            allowed = self.guard.acquire_send(
                conn,
                DEFAULT_TENANT,
                DEFAULT_PRINCIPAL,
                "conv-unk",
                "job-unk-2",
                "Prompt 2",
                "idem-u3",
            )
            self.assertTrue(allowed.ok)
            self.assertEqual(allowed.job_id, "job-unk-2")
            self.assertTrue(allowed.has_unresolved_outcome_unknown)
            self.assertEqual(allowed.outcome_unknown_job_ids, ("job-unk-1",))
        finally:
            conn.close()

    def test_external_hijack_orphan_and_missing_assistant_failures(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-hijack", "job-orig", "Original prompt", "idem-h1"
            )
            res = self.verifier.verify_and_commit_receipt(
                conn,
                DEFAULT_TENANT,
                "conv-hijack",
                "job-orig",
                [
                    {"role": "user", "content": "Original prompt"},
                    {"role": "assistant", "content": "Original reply"},
                    {"role": "user", "content": "Hijacked prompt"},
                    {"role": "assistant", "content": "Hijacked reply"},
                ],
            )
            self.assertFalse(res.ok or res.receipt_durable)
            self.assertEqual(res.error_code, "TURN_MISMATCH")
            self.assertEqual(res.terminal_version, 1)

            self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-orphan", "job-o1", "Expected prompt", "idem-o1"
            )
            orphan = self.verifier.verify_and_commit_receipt(
                conn, DEFAULT_TENANT, "conv-orphan", "job-o1", [{"role": "assistant", "content": "Orphan"}]
            )
            self.assertEqual(orphan.error_code, "TURN_MISMATCH")

            self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-empty", "job-e1", "Prompt expecting reply", "idem-e1"
            )
            empty = self.verifier.verify_and_commit_receipt(
                conn, DEFAULT_TENANT, "conv-empty", "job-e1", [{"role": "user", "content": "Prompt expecting reply"}]
            )
            self.assertEqual(empty.error_code, "MISSING_ASSISTANT_REPLY")
            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-empty", "job-e2", "Retry", "idem-e2"
                ).ok
            )
        finally:
            conn.close()

    def test_mark_job_failed_terminal_guard_protects_durable_succeeded_receipt(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-ok", "job-ok", "Durable prompt", "idem-ok"
            )
            turns = [
                {"role": "user", "content": "Durable prompt"},
                {"role": "assistant", "content": "Durable reply"},
            ]
            verified = self.verifier.verify_and_commit_receipt(
                conn, DEFAULT_TENANT, "conv-ok", "job-ok", turns
            )
            self.assertTrue(verified.ok)
            self.assertEqual(verified.terminal_version, 1)

            # Late timeout callback must NOT overwrite succeeded durable receipt or bump terminal_version
            self.assertFalse(self.guard.mark_job_failed(conn, "job-ok", "LATE_TIMEOUT"))
            row = conn.execute(
                "SELECT status, result_json, error_json, outcome_unknown, terminal_version "
                "FROM chatgpt_jobs WHERE job_id = ?",
                ("job-ok",),
            ).fetchone()
            self.assertEqual(row["status"], "succeeded")
            self.assertIsNone(row["error_json"])
            self.assertEqual((row["outcome_unknown"], row["terminal_version"]), (0, 1))
            self.assertEqual(json.loads(row["result_json"])["reply_text"], "Durable reply")

            # Active job transitions once, second call returns False; missing job returns False
            self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-term", "job-t1", "Prompt T1", "idem-t1"
            )
            self.assertTrue(self.guard.mark_job_failed(conn, "job-t1", "UPSTREAM_TIMEOUT"))
            self.assertFalse(self.guard.mark_job_failed(conn, "job-t1", "SECOND_TIMEOUT"))
            self.assertFalse(self.guard.mark_job_failed(conn, "job-missing", "ERR"))

            reverify = self.verifier.verify_and_commit_receipt(
                conn,
                DEFAULT_TENANT,
                "conv-term",
                "job-t1",
                [{"role": "user", "content": "Prompt T1"}, {"role": "assistant", "content": "Late"}],
            )
            self.assertEqual(reverify.error_code, "JOB_ALREADY_TERMINAL")
            self.assertEqual(reverify.terminal_version, 1)
            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-term", "job-t2", "Prompt T2", "idem-t2"
                ).ok
            )
        finally:
            conn.close()

    def test_lone_surrogate_fail_closed_in_acquire_and_verify(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            with self.assertRaises(ValueError):
                compute_prompt_sha256("bad \ud800 prompt")

            bad_send = self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-surr", "job-s0", "bad \ud800 prompt", "idem-s0"
            )
            self.assertFalse(bad_send.ok)
            self.assertEqual(bad_send.error_code, "INVALID_UTF8_SURROGATE")
            self.assertFalse(bad_send.retryable)

            bad_args = self.guard.acquire_send(
                conn,
                DEFAULT_TENANT,
                DEFAULT_PRINCIPAL,
                "conv-surr",
                "job-s0b",
                "Good prompt",
                "idem-s0b",
                arguments={"note": "bad \ud800 arg"},
            )
            self.assertFalse(bad_args.ok)
            self.assertEqual(bad_args.error_code, "INVALID_UTF8_SURROGATE")

            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-surr", "job-s1", "Good prompt", "idem-s1"
                ).ok
            )
            bad_user = self.verifier.verify_and_commit_receipt(
                conn,
                DEFAULT_TENANT,
                "conv-surr",
                "job-s1",
                [
                    {"role": "user", "content": "bad \ud800 user"},
                    {"role": "assistant", "content": "ok reply"},
                ],
            )
            self.assertFalse(bad_user.ok or bad_user.receipt_durable)
            self.assertEqual(bad_user.error_code, "INVALID_UTF8_SURROGATE")

            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-surr", "job-s2", "Good prompt", "idem-s2"
                ).ok
            )
            bad_asst = self.verifier.verify_and_commit_receipt(
                conn,
                DEFAULT_TENANT,
                "conv-surr",
                "job-s2",
                [
                    {"role": "user", "content": "Good prompt"},
                    {"role": "assistant", "content": "bad \ud800 reply"},
                ],
            )
            self.assertFalse(bad_asst.ok or bad_asst.receipt_durable)
            self.assertEqual(bad_asst.error_code, "INVALID_UTF8_SURROGATE")
        finally:
            conn.close()

    def test_default_row_factory_none_nested_tx_and_rollback_protection(self) -> None:
        conn = open_test_sqlite(self.db_path)
        conn.row_factory = None
        try:
            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-raw", "job-r1", "Raw tuple", "idem-r1"
                ).ok
            )
            busy = self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-raw", "job-r2", "Blocked", "idem-r2"
            )
            self.assertEqual(busy.error_code, "SESSION_BUSY")
            self.assertEqual(busy.active_job_ids, ("job-r1",))
            res = self.verifier.verify_and_commit_receipt(
                conn,
                DEFAULT_TENANT,
                "conv-raw",
                "job-r1",
                [
                    {"role": "user", "content": "Raw tuple"},
                    {"role": "assistant", "content": "Works with row_factory=None"},
                ],
            )
            self.assertTrue(res.ok and res.receipt_durable)

            # Active caller transaction must raise OperationalError before BEGIN IMMEDIATE
            conn.execute("BEGIN")
            with self.assertRaises(sqlite3.OperationalError):
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-tx", "job-tx1", "Nested", "idem-tx1"
                )
            with self.assertRaises(sqlite3.OperationalError):
                self.guard.mark_job_failed(conn, "job-r1", "NESTED")
            with self.assertRaises(sqlite3.OperationalError):
                self.verifier.verify_and_commit_receipt(
                    conn, DEFAULT_TENANT, "conv-tx", "job-tx1", []
                )
            conn.execute("ROLLBACK")
        finally:
            conn.close()

        # Rollback failure must not mask the original exception
        with self.assertRaisesRegex(RuntimeError, "primary query failure"):
            self.guard.acquire_send(
                _BrokenRollbackConn(),  # type: ignore[arg-type]
                DEFAULT_TENANT,
                DEFAULT_PRINCIPAL,
                "conv-rb",
                "job-rb",
                "Prompt",
                "idem-rb",
            )

    def test_verify_cross_tenant_and_cross_conversation_returns_job_not_found(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            self.assertTrue(
                self.guard.acquire_send(
                    conn, "tenant-a", DEFAULT_PRINCIPAL, "conv-a", "job-iso-1", "Secret prompt", "idem-iso-1"
                ).ok
            )
            turns = [
                {"role": "user", "content": "Secret prompt"},
                {"role": "assistant", "content": "Secret reply"},
            ]
            wrong_tenant = self.verifier.verify_and_commit_receipt(
                conn, "tenant-b", "conv-a", "job-iso-1", turns
            )
            self.assertFalse(wrong_tenant.ok or wrong_tenant.receipt_durable)
            self.assertEqual(wrong_tenant.error_code, "JOB_NOT_FOUND")
            self.assertIsNone(wrong_tenant.terminal_version)

            wrong_conv = self.verifier.verify_and_commit_receipt(
                conn, "tenant-a", "conv-other", "job-iso-1", turns
            )
            self.assertFalse(wrong_conv.ok or wrong_conv.receipt_durable)
            self.assertEqual(wrong_conv.error_code, "JOB_NOT_FOUND")
            self.assertIsNone(wrong_conv.terminal_version)

            missing = self.verifier.verify_and_commit_receipt(
                conn, "tenant-a", "conv-a", "job-missing", turns
            )
            self.assertEqual(missing.error_code, "JOB_NOT_FOUND")

            row = conn.execute(
                "SELECT status, terminal_version, result_json, error_json FROM chatgpt_jobs WHERE job_id = ?",
                ("job-iso-1",),
            ).fetchone()
            self.assertEqual((row["status"], row["terminal_version"]), ("queued", 0))
            self.assertIsNone(row["result_json"])
            self.assertIsNone(row["error_json"])
        finally:
            conn.close()

    def test_mark_job_failed_tenant_isolation_and_input_validation(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            self.assertTrue(
                self.guard.acquire_send(
                    conn, "tenant-a", DEFAULT_PRINCIPAL, "conv-mf", "job-mf-1", "Prompt MF", "idem-mf-1"
                ).ok
            )
            for bad_job_id, bad_code in (("", "ERR"), ("   ", "ERR"), ("job-mf-1", ""), ("job-mf-1", " \t ")):
                with self.assertRaises(ValueError):
                    self.guard.mark_job_failed(conn, bad_job_id, bad_code, tenant_id="tenant-a")

            # Wrong tenant must NOT modify another tenant's job
            self.assertFalse(
                self.guard.mark_job_failed(conn, "job-mf-1", "CROSS_TENANT_ERR", tenant_id="tenant-b")
            )
            row_before = conn.execute(
                "SELECT status, terminal_version, error_json FROM chatgpt_jobs WHERE job_id = ?",
                ("job-mf-1",),
            ).fetchone()
            self.assertEqual((row_before["status"], row_before["terminal_version"]), ("queued", 0))
            self.assertIsNone(row_before["error_json"])

            # Matching tenant succeeds
            self.assertTrue(
                self.guard.mark_job_failed(conn, "job-mf-1", "OWN_TENANT_ERR", tenant_id="tenant-a")
            )
            row_after = conn.execute(
                "SELECT status, terminal_version FROM chatgpt_jobs WHERE job_id = ?",
                ("job-mf-1",),
            ).fetchone()
            self.assertEqual((row_after["status"], row_after["terminal_version"]), ("failed", 1))
        finally:
            conn.close()

    def test_legacy_row_without_prompt_sha256_replay_and_missing_hash_verify(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            conn.execute(
                "INSERT INTO chatgpt_jobs ("
                "job_id, tenant_id, principal_id, operation, idempotency_key, "
                "status, conversation_id, created_at, outcome_unknown, terminal_version, arguments_json"
                ") VALUES (?, ?, ?, ?, ?, 'queued', ?, '2026-12-09T00:00:00Z', 0, 0, ?)",
                (
                    "job-legacy-1",
                    DEFAULT_TENANT,
                    DEFAULT_PRINCIPAL,
                    "chatgpt.session.send",
                    "idem-legacy-1",
                    "conv-legacy",
                    json.dumps({"legacy": True}),
                ),
            )
            conn.commit()

            # P2-1: Idempotent replay of legacy row must preserve prompt_sha256=None
            replay = self.guard.acquire_send(
                conn,
                DEFAULT_TENANT,
                DEFAULT_PRINCIPAL,
                "conv-legacy",
                "job-legacy-new",
                "Some prompt",
                "idem-legacy-1",
            )
            self.assertTrue(replay.ok)
            self.assertTrue(replay.idempotent_replay)
            self.assertEqual(replay.job_id, "job-legacy-1")
            self.assertIsNone(replay.prompt_sha256)

            # P1-3: Verifying a legacy row without prompt_sha256 must fail with MISSING_PROMPT_SHA256
            res = self.verifier.verify_and_commit_receipt(
                conn,
                DEFAULT_TENANT,
                "conv-legacy",
                "job-legacy-1",
                [
                    {"role": "user", "content": "Some prompt"},
                    {"role": "assistant", "content": "Some reply"},
                ],
            )
            self.assertFalse(res.ok or res.receipt_durable)
            self.assertEqual(res.status, "failed")
            self.assertEqual(res.error_code, "MISSING_PROMPT_SHA256")
            self.assertIsNone(res.expected_prompt_sha256)
            self.assertEqual(res.terminal_version, 1)
        finally:
            conn.close()

    def test_mark_job_failed_sanitizes_surrogate_and_unserializable_details_releasing_lock(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-san", "job-san-1", "Prompt S", "idem-san-1"
                ).ok
            )
            cyclic: dict[str, object] = {"label": "bad \ud800 text"}
            cyclic["self"] = cyclic
            nasty_details = {
                "raw": "surrogate \ud800 value",
                "nested": [object(), {"bad_key_\ud800": {"a", "b"}}],
                "cyclic": cyclic,
            }
            self.assertTrue(
                self.guard.mark_job_failed(
                    conn,
                    "job-san-1",
                    "UPSTREAM_ERROR",
                    tenant_id=DEFAULT_TENANT,
                    error_details=nasty_details,
                )
            )
            row = conn.execute(
                "SELECT status, terminal_version, error_json FROM chatgpt_jobs WHERE job_id = ?",
                ("job-san-1",),
            ).fetchone()
            self.assertEqual((row["status"], row["terminal_version"]), ("failed", 1))
            row["error_json"].encode("utf-8")
            parsed = json.loads(row["error_json"])
            self.assertTrue(parsed["error_details_sanitized"])
            self.assertEqual(parsed["error_code"], "UPSTREAM_ERROR")
            self.assertFalse(parsed["receipt_durable"])
            self.assertEqual(parsed["raw"], "surrogate ? value")
            self.assertEqual(parsed["cyclic"]["self"], "<circular>")

            # Session lock must be released after degraded mark_job_failed
            next_send = self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-san", "job-san-2", "Next prompt", "idem-san-2"
            )
            self.assertTrue(next_send.ok)
            self.assertEqual(next_send.job_id, "job-san-2")
        finally:
            conn.close()

    def test_concurrent_verify_and_mark_failed_enforce_single_terminal_winner(self) -> None:
        for rnd in range(10):
            conv_id = f"conv-term-race-{rnd}"
            job_id = f"job-term-race-{rnd}"
            prompt = f"Terminal race prompt {rnd}"
            setup_conn = open_test_sqlite(self.db_path)
            try:
                self.assertTrue(
                    self.guard.acquire_send(
                        setup_conn,
                        DEFAULT_TENANT,
                        DEFAULT_PRINCIPAL,
                        conv_id,
                        job_id,
                        prompt,
                        f"idem-term-race-{rnd}",
                    ).ok
                )
            finally:
                setup_conn.close()

            barrier = threading.Barrier(4)
            outcomes: list[tuple[str, bool]] = []
            lock = threading.Lock()

            def run_verify() -> None:
                c = open_test_sqlite(self.db_path)
                try:
                    barrier.wait()
                    r = self.verifier.verify_and_commit_receipt(
                        c,
                        DEFAULT_TENANT,
                        conv_id,
                        job_id,
                        [
                            {"role": "user", "content": prompt},
                            {"role": "assistant", "content": f"Verified reply {rnd}"},
                        ],
                    )
                    with lock:
                        outcomes.append(("succeeded", r.ok))
                finally:
                    c.close()

            def run_fail(idx: int) -> None:
                c = open_test_sqlite(self.db_path)
                try:
                    barrier.wait()
                    won = self.guard.mark_job_failed(
                        c, job_id, f"TIMEOUT_{idx}", tenant_id=DEFAULT_TENANT
                    )
                    with lock:
                        outcomes.append(("failed", won))
                finally:
                    c.close()

            threads = [
                threading.Thread(target=run_verify),
                *[threading.Thread(target=run_fail, args=(i,)) for i in range(3)],
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            winners = [kind for kind, won in outcomes if won]
            self.assertEqual(len(winners), 1, f"round {rnd} winners={outcomes}")
            check_conn = open_test_sqlite(self.db_path)
            try:
                row = check_conn.execute(
                    "SELECT status, terminal_version FROM chatgpt_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                self.assertEqual(row["status"], winners[0])
                self.assertEqual(row["terminal_version"], 1)
            finally:
                check_conn.close()

    def test_acquire_validation_surrogate_vs_json_error_and_dual_view_result_json(self) -> None:
        conn = open_test_sqlite(self.db_path)
        try:
            # P1-2: Whitespace-only required identifiers raise ValueError
            base_kwargs = dict(
                tenant_id=DEFAULT_TENANT,
                principal_id=DEFAULT_PRINCIPAL,
                conversation_id="conv-val",
                job_id="job-val",
                prompt="Valid prompt",
                idempotency_key="idem-val",
                operation="chatgpt.session.send",
            )
            for field in ("tenant_id", "principal_id", "conversation_id", "job_id", "idempotency_key", "operation"):
                bad = dict(base_kwargs)
                bad[field] = "   "
                with self.assertRaises(ValueError):
                    self.guard.acquire_send(conn, **bad)

            # P1-2: Circular reference in arguments must raise ValueError, NOT INVALID_UTF8_SURROGATE
            circ: dict[str, object] = {}
            circ["self"] = circ
            with self.assertRaises(ValueError):
                self.guard.acquire_send(conn, **base_kwargs, arguments={"loop": circ})

            # P1-2: Lone surrogate in any string param (including optional fields) returns INVALID_UTF8_SURROGATE
            for extra in (
                {"tenant_id": "bad-\ud800-tenant"},
                {"requested_account": "acct-\ud800"},
                {"resolved_account": "resolved-\ud800"},
                {"prompt_path": "/tmp/bad-\ud800.txt"},
            ):
                params = dict(base_kwargs)
                params.update(extra)
                dec = self.guard.acquire_send(conn, **params)
                self.assertFalse(dec.ok)
                self.assertEqual(dec.error_code, "INVALID_UTF8_SURROGATE")

            # P2-3: Dual-view raw_sha256 and optional raw_text preserved in result_json
            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-dv1", "job-dv1", "Dual prompt", "idem-dv1"
                ).ok
            )
            dv_res = self.verifier.verify_and_commit_receipt(
                conn,
                DEFAULT_TENANT,
                "conv-dv1",
                "job-dv1",
                [
                    {"role": "user", "content": "Dual prompt"},
                    {
                        "role": "assistant",
                        "display_text": "Clean reply",
                        "raw_text": "<badge>Clean</badge> reply",
                        "raw_sha256": hashlib.sha256(b"<badge>Clean</badge> reply").hexdigest(),
                    },
                ],
            )
            self.assertTrue(dv_res.ok and dv_res.receipt_durable)
            row_dv1 = conn.execute(
                "SELECT result_json FROM chatgpt_jobs WHERE job_id = ?", ("job-dv1",)
            ).fetchone()
            parsed_dv1 = json.loads(row_dv1["result_json"])
            self.assertEqual(parsed_dv1["reply_text"], "Clean reply")
            self.assertEqual(parsed_dv1["raw_sha256"], hashlib.sha256(b"<badge>Clean</badge> reply").hexdigest())
            self.assertEqual(parsed_dv1["raw_text"], "<badge>Clean</badge> reply")

            # P1-2: a syntactically valid but incorrect digest fails closed.
            self.assertTrue(self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-dv-mismatch", "job-dv-mismatch",
                "Digest prompt", "idem-dv-mismatch",
            ).ok)
            mismatch = self.verifier.verify_and_commit_receipt(
                conn, DEFAULT_TENANT, "conv-dv-mismatch", "job-dv-mismatch",
                [
                    {"role": "user", "content": "Digest prompt"},
                    {"role": "assistant", "display_text": "Reply", "raw_text": "raw reply", "raw_sha256": "0" * 64},
                ],
            )
            self.assertFalse(mismatch.ok)
            self.assertEqual(mismatch.error_code, "RAW_SHA256_MISMATCH")

            # P1-2: malformed digests (including an explicitly empty value) fail closed.
            for suffix, bad_digest in (("format", "not-a-sha"), ("empty", ""), ("type", 123)):
                conv = f"conv-dv-{suffix}"
                job = f"job-dv-{suffix}"
                self.assertTrue(self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, conv, job,
                    "Digest prompt", f"idem-dv-{suffix}",
                ).ok)
                malformed = self.verifier.verify_and_commit_receipt(
                    conn, DEFAULT_TENANT, conv, job,
                    [
                        {"role": "user", "content": "Digest prompt"},
                        {"role": "assistant", "display_text": "Reply", "raw_sha256": bad_digest},
                    ],
                )
                self.assertFalse(malformed.ok)
                self.assertEqual(malformed.error_code, "RAW_SHA256_INVALID")

            # Missing dual-view metadata remains optional for legacy harvested turns.
            self.assertTrue(self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-dv-missing", "job-dv-missing",
                "No raw metadata", "idem-dv-missing",
            ).ok)
            missing = self.verifier.verify_and_commit_receipt(
                conn, DEFAULT_TENANT, "conv-dv-missing", "job-dv-missing",
                [
                    {"role": "user", "content": "No raw metadata"},
                    {"role": "assistant", "display_text": "Legacy reply"},
                ],
            )
            self.assertTrue(missing.ok)

            # P1: raw_sha256 without raw_text is incomplete provenance and fails closed.
            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-dv2", "job-dv2", "Dual prompt 2", "idem-dv2"
                ).ok
            )
            dv_res2 = self.verifier.verify_and_commit_receipt(
                conn,
                DEFAULT_TENANT,
                "conv-dv2",
                "job-dv2",
                [
                    {"role": "user", "content": "Dual prompt 2"},
                    {"role": "assistant", "display_text": "Clean reply 2", "raw_sha256": "b" * 64},
                ],
            )
            self.assertFalse(dv_res2.ok or dv_res2.receipt_durable)
            self.assertEqual(dv_res2.error_code, "RAW_PROVENANCE_INCOMPLETE")

            # P1: raw_text without raw_sha256 is equally incomplete and fails closed.
            self.assertTrue(self.guard.acquire_send(
                conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-dv-text-only", "job-dv-text-only",
                "Dual prompt text-only", "idem-dv-text-only",
            ).ok)
            text_only = self.verifier.verify_and_commit_receipt(
                conn, DEFAULT_TENANT, "conv-dv-text-only", "job-dv-text-only",
                [
                    {"role": "user", "content": "Dual prompt text-only"},
                    {"role": "assistant", "display_text": "Clean reply", "raw_text": "unhashed raw text"},
                ],
            )
            self.assertFalse(text_only.ok or text_only.receipt_durable)
            self.assertEqual(text_only.error_code, "RAW_PROVENANCE_INCOMPLETE")

            # P2-3: Lone surrogate inside raw_text fails closed with INVALID_UTF8_SURROGATE
            self.assertTrue(
                self.guard.acquire_send(
                    conn, DEFAULT_TENANT, DEFAULT_PRINCIPAL, "conv-dv3", "job-dv3", "Dual prompt 3", "idem-dv3"
                ).ok
            )
            dv_bad = self.verifier.verify_and_commit_receipt(
                conn,
                DEFAULT_TENANT,
                "conv-dv3",
                "job-dv3",
                [
                    {"role": "user", "content": "Dual prompt 3"},
                    {
                        "role": "assistant",
                        "display_text": "Clean reply 3",
                        "raw_text": "bad \ud800 raw",
                        "raw_sha256": "c" * 64,
                    },
                ],
            )
            self.assertFalse(dv_bad.ok or dv_bad.receipt_durable)
            self.assertEqual(dv_bad.error_code, "INVALID_UTF8_SURROGATE")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
