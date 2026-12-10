"""Focused regression tests for TurnReceiptVerifier aligned to chatgpt_jobs."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from src.session_ops.hardening import (
    ReceiptVerificationResult,
    TurnReceiptVerifier,
    canonicalize_receipt_prompt_text,
    compute_receipt_prompt_sha256,
    utc_now_iso,
)

TENANT, PRINCIPAL = "tenant-prod", "principal-worker-1"

_DDL = (
    "CREATE TABLE IF NOT EXISTS chatgpt_jobs ("
    "job_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL, "
    "operation TEXT NOT NULL, idempotency_key TEXT NOT NULL, "
    "status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed')), "
    "conversation_id TEXT, requested_account TEXT, resolved_account TEXT, prompt_path TEXT, "
    "created_at TEXT NOT NULL, started_at TEXT, completed_at TEXT, result_json TEXT, error_json TEXT, "
    "outcome_unknown INTEGER NOT NULL DEFAULT 0, "
    "terminal_version INTEGER NOT NULL DEFAULT 0 CHECK(terminal_version >= 0), "
    "arguments_json TEXT NOT NULL DEFAULT '{}', "
    "UNIQUE(tenant_id, principal_id, operation, idempotency_key));"
)


def _open_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def _seed(
    conn: sqlite3.Connection, jid: str, *, tenant: str = TENANT,
    conv: str = "conv-1", prompt: str | None = "Analyze PR.", args_json: str | None = None,
) -> str | None:
    ph = compute_receipt_prompt_sha256(prompt) if prompt is not None else None
    aj = args_json if args_json is not None else json.dumps({"prompt_sha256": ph})
    conn.execute(
        "INSERT INTO chatgpt_jobs (job_id, tenant_id, principal_id, operation, idempotency_key, "
        "status, conversation_id, created_at, outcome_unknown, terminal_version, arguments_json) "
        "VALUES (?, ?, ?, 'chatgpt.session.send', ?, 'queued', ?, '2026-12-10T00:00:00Z', 0, 0, ?)",
        (jid, tenant, PRINCIPAL, f"idem-{jid}", conv, aj),
    )
    return ph


class _BrokenRollbackConn:
    in_transaction = False

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> object:
        if sql == "BEGIN IMMEDIATE":
            self.in_transaction = True
            return self
        if sql == "ROLLBACK":
            raise sqlite3.OperationalError("simulated rollback failure")
        raise RuntimeError("primary query failure")


class TestTurnReceiptVerifier(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "tr.db"
        conn = _open_db(self.db_path)
        conn.executescript(_DDL)
        conn.close()
        self.verifier = TurnReceiptVerifier()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_table_validation_canonicalize_and_utc(self) -> None:
        for bad in ("chatgpt_jobs; DROP TABLE chatgpt_jobs", "1invalid", "", "a-b"):
            with self.assertRaises(ValueError):
                TurnReceiptVerifier(table_name=bad)
        nfd, nfc = "  \tCafe\u0301:\r\nL1\rL2\r\n  ", "Caf\u00e9:\nL1\nL2"
        self.assertEqual(canonicalize_receipt_prompt_text(nfd), nfc)
        self.assertEqual(compute_receipt_prompt_sha256(nfd), compute_receipt_prompt_sha256(nfc))
        with self.assertRaises(ValueError):
            compute_receipt_prompt_sha256("bad \ud800 prompt")
        with self.assertRaises(ValueError):
            canonicalize_receipt_prompt_text(123)  # type: ignore[arg-type]
        self.assertEqual(utc_now_iso(datetime(2026, 12, 10, 5, 30, 0)), "2026-12-10T05:30:00Z")

    def test_verify_commit_nfc_normalized_receipt(self) -> None:
        conn = _open_db(self.db_path)
        try:
            exp = _seed(conn, "j-norm", conv="c-norm", prompt="\n  Re\u0301sume\u0301:\r\n- A\r- B  \r\n")
            turns = [{"role": "user", "content": "R\u00e9sum\u00e9:\n- A\n- B"}, {"role": "assistant", "content": "Audit passed."}]
            now = datetime(2026, 12, 10, 6, 0, 0, tzinfo=timezone.utc)
            res = self.verifier.verify_and_commit_receipt(conn, TENANT, "c-norm", "j-norm", turns, now=now)
            self.assertIsInstance(res, ReceiptVerificationResult)
            self.assertTrue(res.ok and res.receipt_durable)
            self.assertEqual((res.status, res.terminal_version, res.reply_text), ("succeeded", 1, "Audit passed."))
            self.assertEqual((res.expected_prompt_sha256, res.observed_prompt_sha256), (exp, exp))
            row = conn.execute(
                "SELECT status, completed_at, result_json, error_json, terminal_version FROM chatgpt_jobs WHERE job_id='j-norm'"
            ).fetchone()
            self.assertEqual((row["status"], row["completed_at"], row["terminal_version"]), ("succeeded", "2026-12-10T06:00:00Z", 1))
            self.assertIsNone(row["error_json"])
            self.assertEqual(json.loads(row["result_json"])["reply_text"], "Audit passed.")
        finally:
            conn.close()

    def test_dual_view_provenance_and_tamper_rejection(self) -> None:
        conn = _open_db(self.db_path)
        try:
            raw = "<badge>Clean</badge> reply"
            sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            _seed(conn, "j-dv", conv="c-dv", prompt="Dual")
            ok = self.verifier.verify_and_commit_receipt(
                conn, TENANT, "c-dv", "j-dv",
                [{"role": "user", "content": "Dual"}, {"role": "assistant", "display_text": "Clean", "raw_text": raw, "raw_sha256": sha}],
            )
            self.assertTrue(ok.ok and ok.receipt_durable)
            stored = json.loads(conn.execute("SELECT result_json FROM chatgpt_jobs WHERE job_id='j-dv'").fetchone()["result_json"])
            self.assertEqual((stored["reply_text"], stored["raw_text"], stored["raw_sha256"]), ("Clean", raw, sha))

            cases = [
                ("mm", {"display_text": "R", "raw_text": "raw", "raw_sha256": "0" * 64}, "RAW_SHA256_MISMATCH"),
                ("fmt", {"display_text": "R", "raw_text": "raw", "raw_sha256": "bad"}, "RAW_SHA256_INVALID"),
                ("emp", {"display_text": "R", "raw_sha256": ""}, "RAW_SHA256_INVALID"),
                ("ish", {"display_text": "R", "raw_sha256": 123}, "RAW_SHA256_INVALID"),
                ("itx", {"display_text": "R", "raw_text": 456, "raw_sha256": "a" * 64}, "RAW_TEXT_INVALID"),
                ("sho", {"display_text": "R", "raw_sha256": "b" * 64}, "RAW_PROVENANCE_INCOMPLETE"),
                ("txo", {"display_text": "R", "raw_text": "only"}, "RAW_PROVENANCE_INCOMPLETE"),
                ("sur", {"display_text": "R", "raw_text": "bad \ud800", "raw_sha256": "c" * 64}, "INVALID_UTF8_SURROGATE"),
            ]
            for suf, msg, code in cases:
                _seed(conn, f"j-{suf}", conv=f"c-{suf}", prompt="P")
                r = self.verifier.verify_and_commit_receipt(
                    conn, TENANT, f"c-{suf}", f"j-{suf}", [{"role": "user", "content": "P"}, {"role": "assistant", **msg}]
                )
                self.assertEqual((r.ok, r.receipt_durable, r.error_code, r.terminal_version), (False, False, code, 1), suf)
        finally:
            conn.close()

    def test_mismatch_orphan_missing_reply_and_replay_fencing(self) -> None:
        conn = _open_db(self.db_path)
        try:
            _seed(conn, "j-h", conv="c-h", prompt="Orig")
            hijack = self.verifier.verify_and_commit_receipt(
                conn, TENANT, "c-h", "j-h",
                [{"role": "user", "content": "Orig"}, {"role": "assistant", "content": "R1"}, {"role": "user", "content": "Hijack"}, {"role": "assistant", "content": "R2"}],
            )
            self.assertEqual((hijack.ok, hijack.error_code, hijack.terminal_version), (False, "TURN_MISMATCH", 1))

            replay = self.verifier.verify_and_commit_receipt(
                conn, TENANT, "c-h", "j-h", [{"role": "user", "content": "Orig"}, {"role": "assistant", "content": "R1"}]
            )
            self.assertEqual((replay.ok, replay.error_code, replay.status, replay.terminal_version), (False, "JOB_ALREADY_TERMINAL", "failed", 1))

            for jid, cid, p, turns, code in (
                ("j-o", "c-o", "Exp", [{"role": "assistant", "content": "O"}], "TURN_MISMATCH"),
                ("j-e", "c-e", "Wait", [{"role": "user", "content": "Wait"}], "MISSING_ASSISTANT_REPLY"),
                ("j-w", "c-w", "Ws", [{"role": "user", "content": "Ws"}, {"role": "assistant", "content": " \n\t "}], "MISSING_ASSISTANT_REPLY"),
            ):
                _seed(conn, jid, conv=cid, prompt=p)
                self.assertEqual(self.verifier.verify_and_commit_receipt(conn, TENANT, cid, jid, turns).error_code, code)
                row = conn.execute("SELECT error_json FROM chatgpt_jobs WHERE job_id=?", (jid,)).fetchone()
                assert json.loads(row["error_json"])["code"] == code
        finally:
            conn.close()

    def test_isolation_and_fail_closed_extreme_inputs(self) -> None:
        conn = _open_db(self.db_path)
        try:
            _seed(conn, "j-iso", tenant="ta", conv="ca", prompt="Sec")
            turns = [{"role": "user", "content": "Sec"}, {"role": "assistant", "content": "Rep"}]
            for tid, cid, jid in (("tb", "ca", "j-iso"), ("ta", "cb", "j-iso"), ("ta", "ca", "j-no"), ("ta\ud800", "ca", "j-iso"), ("", "ca", "j-iso")):
                r = self.verifier.verify_and_commit_receipt(conn, tid, cid, jid, turns)
                self.assertEqual((r.ok, r.error_code, r.terminal_version), (False, "JOB_NOT_FOUND", None))

            deep, huge = "[" * 1500 + "0" + "]" * 1500, '{"n":' + ("9" * 6000) + "}"
            for suf, raw_args in (("deep", deep), ("huge", huge), ("leg", '{"legacy":true}')):
                _seed(conn, f"j-{suf}", conv=f"c-{suf}", prompt=None, args_json=raw_args)
                r = self.verifier.verify_and_commit_receipt(
                    conn, TENANT, f"c-{suf}", f"j-{suf}", [{"role": "user", "content": "P"}, {"role": "assistant", "content": "A"}]
                )
                self.assertEqual((r.ok, r.error_code, r.terminal_version), (False, "MISSING_PROMPT_SHA256", 1), suf)

            for suf, bad_turns in (
                ("su", [{"role": "user", "content": "bad \ud800"}, {"role": "assistant", "content": "ok"}]),
                ("sa", [{"role": "user", "content": "Good"}, {"role": "assistant", "content": "bad \ud800"}]),
            ):
                _seed(conn, f"j-{suf}", conv=f"c-{suf}", prompt="Good")
                self.assertEqual(
                    self.verifier.verify_and_commit_receipt(conn, TENANT, f"c-{suf}", f"j-{suf}", bad_turns).error_code,
                    "INVALID_UTF8_SURROGATE",
                )

            _seed(conn, "j-bt", conv="c-bt", prompt="Good")
            bt = self.verifier.verify_and_commit_receipt(
                conn, TENANT, "c-bt", "j-bt", [None, 123, {"role": 99, "content": 45}]  # type: ignore[list-item]
            )
            self.assertEqual(bt.error_code, "TURN_MISMATCH")
        finally:
            conn.close()

    def test_row_factory_none_nested_tx_rollback_and_concurrency(self) -> None:
        conn = _open_db(self.db_path)
        conn.row_factory = None
        try:
            _seed(conn, "j-raw", conv="c-raw", prompt="Raw")
            r = self.verifier.verify_and_commit_receipt(
                conn, TENANT, "c-raw", "j-raw", [{"role": "user", "content": "Raw"}, {"role": "assistant", "content": "OK"}]
            )
            self.assertTrue(r.ok and r.receipt_durable)
            conn.execute("BEGIN")
            with self.assertRaises(sqlite3.OperationalError):
                self.verifier.verify_and_commit_receipt(conn, TENANT, "c-raw", "j-raw", [])
            conn.execute("ROLLBACK")
        finally:
            conn.close()

        with self.assertRaisesRegex(RuntimeError, "primary query failure"):
            self.verifier.verify_and_commit_receipt(_BrokenRollbackConn(), TENANT, "c-rb", "j-rb", [])  # type: ignore[arg-type]

        seed = _open_db(self.db_path)
        try:
            _seed(seed, "j-race", conv="c-race", prompt="Race")
        finally:
            seed.close()

        barrier, outcomes, lock = threading.Barrier(6), [], threading.Lock()

        def worker(idx: int) -> None:
            c = _open_db(self.db_path)
            try:
                barrier.wait()
                res = self.verifier.verify_and_commit_receipt(
                    c, TENANT, "c-race", "j-race", [{"role": "user", "content": "Race"}, {"role": "assistant", "content": f"R{idx}"}]
                )
                with lock:
                    outcomes.append(res)
            finally:
                c.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sum(1 for o in outcomes if o.ok), 1)
        self.assertTrue(all(o.error_code == "JOB_ALREADY_TERMINAL" for o in outcomes if not o.ok))
        check = _open_db(self.db_path)
        try:
            row = check.execute("SELECT status, terminal_version FROM chatgpt_jobs WHERE job_id='j-race'").fetchone()
            self.assertEqual((row["status"], row["terminal_version"]), ("succeeded", 1))
        finally:
            check.close()


if __name__ == "__main__":
    unittest.main()
