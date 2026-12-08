from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops import mcp_events, wakeup


KEY = b"k" * 32
AUTH = SimpleNamespace(
    principal=SimpleNamespace(tenant_id="tenant-test", principal_id="principal-test")
)


class SessionDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = str(Path(self.temp.name) / "events.sqlite3")
        self.now = [1_800_000_000]
        self.store = mcp_events.MCPEventsStore(
            self.database, encryption_key=KEY, clock=lambda: self.now[0]
        )
        # These historical delivery fixtures use deliberately noncanonical IDs
        # and do not create WorkItems. Explicitly stub the persisted gate reader
        # so they model a valid READY gate without creating a production bypass.
        self._gate_reader = patch.object(
            mcp_events.MCPEventsStore, "_load_research_gate",
            autospec=True,
            return_value={"classification": "SKIP_RESEARCH", "decision_status": "READY"},
        )
        self._gate_reader.start()
        self.addCleanup(self._gate_reader.stop)

    def _subscribe(self):
        result = self.store.subscribe(AUTH, {
            "name": "chatgpt.work_item.completed",
            "arguments": {},
            "delivery": {
                "mode": "session",
                "account": "test-account",
                "target_role": "Implementer",
            },
        })
        return result["id"]

    def _event(self, event_id, work_item_id, *, chain_depth=0, created_at=None):
        created_at = self.now[0] if created_at is None else created_at
        with self.store._db() as db:
            db.execute(
                """INSERT INTO event_outbox
                   (event_id,event_key,tenant_id,principal_id,name,data_json,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    event_id, "test:" + event_id, "tenant-test", "principal-test",
                    "chatgpt.work_item.completed",
                    json.dumps({
                        "work_item_id": work_item_id,
                        "status": "completed",
                        "summary": "test",
                        "job_id": "job-" + event_id,
                        "execution": {"job_id": "job-" + event_id, "execution_attempt_id": "attempt-" + event_id},
                        "chain_depth": chain_depth,
                    }),
                    created_at,
                ),
            )
            db.execute(
                """INSERT OR IGNORE INTO event_deliveries
                   (event_id,subscription_id,status,generation)
                   SELECT ?,id,'pending',generation FROM event_subscriptions WHERE id=?""",
                (event_id, self.subscription_id),
            )

    def _rows(self):
        with self.store._db() as db:
            return db.execute(
                """SELECT d.*, i.state AS inflight_state
                   FROM event_deliveries d
                   LEFT JOIN session_wakeup_inflight i
                     ON i.event_id=d.event_id AND i.subscription_id=d.subscription_id
                   ORDER BY d.event_id"""
            ).fetchall()

    def _fake_success(self, calls):
        def fake(payload, *, work_item_id, account, target_role, **kwargs):
            calls.append((payload["event_id"], work_item_id, account, target_role))
            return {
                "wakeup_id": payload["wakeup_id"],
                "event_id": payload["event_id"],
                "work_item_id": work_item_id,
                "decision": "FINISH",
                "reason": "test receipt",
                "next_role": None,
                "result_ref": None,
                "expected_state": "completed",
            }
        return fake

    def test_duplicate_event_wakes_once(self):
        self.subscription_id = self._subscribe()
        self._event("evt-duplicate", "wi-duplicate")
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
            self.store._deliver_pending_locked()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._rows()[0]["status"], "delivered")
        with self.store._db() as db:
            hop = db.execute("SELECT * FROM so_wakeup_hops WHERE event_id='evt-duplicate'").fetchone()
        self.assertIsNotNone(hop)
        self.assertEqual(hop["dispatch_state"], "SENT")
        self.assertEqual(hop["job_id"], "job-evt-duplicate")
        self.assertEqual(hop["execution_attempt_id"], "attempt-evt-duplicate")
        self.assertTrue(hop["idempotency_key"])
        self.assertEqual(len(hop["idempotency_key"]), 64)
        self.assertEqual(hop["causation_id"], "evt-duplicate")
        self.assertIsNotNone(hop["receipt_json"])
        self.assertGreater(hop["receipt_expires_at"], hop["created_at"])
        self.assertEqual(hop["receipt_expires_at"], self.now[0] + wakeup.DEFAULT_WAKEUP_RECEIPT_TTL_SECONDS)
        self.assertEqual(self.store.get_wakeup_hop_receipt(hop["hop_id"])["decision"], "FINISH")
        self.store = mcp_events.MCPEventsStore(self.database, encryption_key=KEY, clock=lambda: self.now[0])
        self.assertEqual(self.store.get_wakeup_hop_receipt(hop["hop_id"])["decision"], "FINISH")

    def test_out_of_order_events_do_not_execute_out_of_order(self):
        self.subscription_id = self._subscribe()
        self._event("evt-first", "wi-ordered", created_at=self.now[0])
        self._event("evt-second", "wi-ordered", created_at=self.now[0] + 1)
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked(limit=1)
            self.assertEqual([item[0] for item in calls], ["evt-first"])
            with self.store._db() as db:
                db.execute(
                    """UPDATE so_wakeup_hops SET
                       session_create_state='RECONCILED', session_send_state='RECONCILED',
                       execution_state='COMPLETED', so_lease_state='NO_STALE_WRITER',
                       scheduler_lease_state='NO_STALE_WRITER', publication_state='NOT_APPLICABLE',
                       ci_state='NOT_APPLICABLE', github_reconciliation_state='NOT_APPLICABLE',
                       expected_work_item_version=7, work_item_version_verified=1, work_item_eligible=1, objective_digest='sha256:objective',
                       fresh_authority_available=1, eligibility_hold=0,
                       reconciliation_state='RECONCILED',
                       terminal_disposition='COMPLETED_AND_RECONCILED',
                       terminal_reason='verified by independent reconciliation', terminal_evidence_json='{"evidence_ref":"sha256:evidence"}'
                       WHERE event_id='evt-first'"""
                )
            self.store._deliver_pending_locked(limit=1)
        self.assertEqual([item[0] for item in calls], ["evt-first", "evt-second"])

    def test_quota_exhaustion_pauses_and_is_observable(self):
        self.subscription_id = self._subscribe()
        self._event("evt-quota", "wi-quota")

        def quota(*args, **kwargs):
            raise wakeup.TransportFailure(wakeup.FAIL_RATE_LIMIT, "quota", True)

        with patch.object(wakeup, "send_session_wakeup", quota):
            self.store._deliver_pending_locked()

        row = self._rows()[0]
        self.assertEqual(row["status"], "pending")
        self.assertGreater(row["next_attempt_at"], self.now[0])
        self.assertEqual(row["last_status"], 429)

    def test_chain_depth_four_rejects_derivation(self):
        self.subscription_id = self._subscribe()
        self._event("evt-depth-four", "wi-depth-four", chain_depth=4)
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
        row = self._rows()[0]
        self.assertEqual(row["status"], "dead")
        self.assertEqual(calls, [])
        with self.store._db() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM event_deliveries WHERE event_id='evt-depth-four'"
                ).fetchone()[0],
                1,
            )

    def test_retry_limit_enters_dead_and_cannot_be_revived(self):
        self.subscription_id = self._subscribe()
        self._event("evt-retry-limit", "wi-retry-limit")
        with self.store._db() as db:
            db.execute(
                """UPDATE event_deliveries SET attempts=5, status='pending'
                   WHERE event_id='evt-retry-limit' AND subscription_id=?""",
                (self.subscription_id,),
            )
        calls = []

        def transient(*args, **kwargs):
            calls.append(1)
            raise wakeup.TransportFailure(wakeup.FAIL_UNKNOWN, "temporary", True)

        with patch.object(wakeup, "send_session_wakeup", transient):
            self.store._deliver_pending_locked()
        row = self._rows()[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(calls, [])
        with patch.object(wakeup, "send_session_wakeup", transient):
            self.store._deliver_pending_locked()
        self.assertEqual(calls, [])

    def test_crash_recovers_from_outbox(self):
        self.subscription_id = self._subscribe()
        self._event("evt-crash-recovery", "wi-crash")
        with self.store._db() as db:
            db.execute(
                """UPDATE event_deliveries SET status='sending', lease_until=?
                   WHERE event_id='evt-crash-recovery' AND subscription_id=?""",
                (self.now[0] - 1, self.subscription_id),
            )

        # A prepared intent is recoverable: no send was started, and the
        # outbox/delivery row remains the sole source of work.
        self.store = mcp_events.MCPEventsStore(
            self.database, encryption_key=KEY, clock=lambda: self.now[0]
        )
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._rows()[0]["status"], "delivered")


    def test_timeout_unknown_is_durable_and_never_posts_again_after_restart(self):
        self.subscription_id = self._subscribe()
        self._event("evt-unknown-timeout", "wi-unknown")
        calls = []

        def accepted_then_timeout(*args, **kwargs):
            calls.append(1)
            raise wakeup.TransportFailure(
                wakeup.FAIL_OUTCOME_UNKNOWN, "remote may have accepted",
                False, delivery_status="OUTCOME_UNKNOWN",
                stdout="NEW_CONV 123e4567-e89b-12d3-a456-426614174000 account=test-account\npartial",
            )

        with patch.object(wakeup, "send_session_wakeup", accepted_then_timeout):
            self.store._deliver_pending_locked()
        self.assertEqual(len(calls), 1)
        row = self._rows()[0]
        self.assertEqual(row["inflight_state"], "uncertain")
        with self.store._db() as db:
            hop = db.execute("SELECT * FROM so_wakeup_hops WHERE event_id='evt-unknown-timeout'").fetchone()
        self.assertEqual(hop["dispatch_state"], "OUTCOME_UNKNOWN")
        self.assertEqual(hop["attempt_count"], 1)
        self.assertEqual(hop["job_id"], "job-evt-unknown-timeout")
        self.assertEqual(hop["session_id"], "123e4567-e89b-12d3-a456-426614174000")

        # Simulate service restart and expiration of the delivery lease.
        self.now[0] += mcp_events.DELIVERY_LEASE_SECONDS + 1
        self.store = mcp_events.MCPEventsStore(
            self.database, encryption_key=KEY, clock=lambda: self.now[0]
        )
        with patch.object(wakeup, "send_session_wakeup", accepted_then_timeout):
            self.store._deliver_pending_locked()
            self.store._deliver_pending_locked()
        self.assertEqual(len(calls), 1, "OUTCOME_UNKNOWN must never cause a second --new POST")
        self.assertEqual(self._rows()[0]["inflight_state"], "uncertain")

    def test_sent_but_unlinked_is_never_reposted(self):
        self.subscription_id = self._subscribe()
        self._event("evt-sent-link-error", "wi-link-error")
        calls = []

        def sent_without_link(*args, **kwargs):
            calls.append(1)
            raise wakeup.TransportFailure(
                wakeup.FAIL_SENT_LINK_ERROR, "sent but reply archive missing",
                False, delivery_status="SENT_WITH_LINK_ERROR",
                stdout="NEW_CONV 123e4567-e89b-12d3-a456-426614174000 account=test-account",
            )

        with patch.object(wakeup, "send_session_wakeup", sent_without_link):
            self.store._deliver_pending_locked()
            self.store._deliver_pending_locked()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._rows()[0]["inflight_state"], "dead")
        with self.store._db() as db:
            hop = dict(db.execute("SELECT * FROM so_wakeup_hops WHERE event_id='evt-sent-link-error'").fetchone())
        receipt = {
            "wakeup_id": hop["wakeup_event_id"], "event_id": hop["event_id"],
            "work_item_id": hop["work_item_id"], "decision": "FINISH",
            "reason": "tail recovered", "next_role": None,
            "result_ref": None, "expected_state": "completed",
        }
        def tail_runner(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(receipt), stderr="")
        self.assertEqual(self.store.reconcile_wakeup_hop(hop["hop_id"], runner=tail_runner), receipt)
        self.assertEqual(self.store.get_wakeup_hop(hop["hop_id"])["dispatch_state"], "SENT")
        self.assertEqual(len(calls), 1)


    def test_unclassified_failure_is_ambiguous_and_never_reposted(self):
        self.subscription_id = self._subscribe()
        self._event("evt-unclassified", "wi-unclassified")
        calls = []

        def unclassified(*args, **kwargs):
            calls.append(1)
            raise wakeup.TransportFailure(wakeup.FAIL_UNKNOWN, "unclassified", True)

        with patch.object(wakeup, "send_session_wakeup", unclassified):
            self.store._deliver_pending_locked()
            self.store._deliver_pending_locked()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._rows()[0]["inflight_state"], "uncertain")


    def test_hop_receipt_expiry_fails_closed_and_hop_is_retained(self):
        self.subscription_id = self._subscribe()
        self._event("evt-expired-receipt", "wi-expired")
        with patch.object(wakeup, "send_session_wakeup", self._fake_success([])):
            self.store._deliver_pending_locked()
        with self.store._db() as db:
            hop = db.execute("SELECT * FROM so_wakeup_hops WHERE event_id='evt-expired-receipt'").fetchone()
        self.now[0] = hop["receipt_expires_at"] + 1
        with self.assertRaisesRegex(ValueError, "expired"):
            self.store.get_wakeup_hop_receipt(hop["hop_id"])
        self.assertIsNotNone(self.store.get_wakeup_hop(hop["hop_id"]))

    def test_unknown_hop_blocks_new_work_item_hop_after_restart(self):
        self.subscription_id = self._subscribe()
        self._event("evt-first-unknown", "wi-single-flight")
        self._event("evt-second-blocked", "wi-single-flight")
        calls = []
        def uncertain(*args, **kwargs):
            calls.append(1)
            raise wakeup.TransportFailure(wakeup.FAIL_OUTCOME_UNKNOWN, "uncertain", False, delivery_status="OUTCOME_UNKNOWN")
        with patch.object(wakeup, "send_session_wakeup", uncertain):
            self.store._deliver_pending_locked(limit=1)
        self.store = mcp_events.MCPEventsStore(self.database, encryption_key=KEY, clock=lambda: self.now[0])
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked(limit=2)
        self.assertEqual(len(calls), 1)
        with self.store._db() as db:
            rows = db.execute("SELECT dispatch_state FROM so_wakeup_hops WHERE work_item_id='wi-single-flight'").fetchall()
        self.assertIn("OUTCOME_UNKNOWN", [row["dispatch_state"] for row in rows])

    def test_hop_count_quota_rejects_seventeenth_hop(self):
        self.subscription_id = self._subscribe()
        self._event("evt-hop-limit", "wi-hop-limit")
        with self.store._db() as db:
            for i in range(16):
                db.execute(
                    """INSERT INTO so_wakeup_hops
                       (hop_id,wakeup_event_id,event_id,causation_id,idempotency_key,work_item_id,target_role,account,dispatch_state,
                        session_create_state,session_send_state,execution_state,so_lease_state,scheduler_lease_state,
                        publication_state,ci_state,github_reconciliation_state,expected_work_item_version,work_item_version_verified,work_item_eligible,
                        objective_digest,fresh_authority_available,eligibility_hold,reconciliation_state,
                        terminal_reason,terminal_evidence_json,receipt_json,receipt_expires_at,created_at,updated_at,terminal_disposition)
                       VALUES(?,?,?,?,?,?,?,?,'SENT','RECONCILED','RECONCILED','COMPLETED','NO_STALE_WRITER','NO_STALE_WRITER',
                        'NOT_APPLICABLE','NOT_APPLICABLE','NOT_APPLICABLE',7,1,1,'sha256:objective',1,0,'RECONCILED',
                        'reconciled','{"evidence_ref":"sha256:evidence"}',?,?,?, ?, 'COMPLETED_AND_RECONCILED')""",
                    ("hop-%02d" % i, "wake-%02d" % i, "event-%02d" % i,
                     "cause-%02d" % i, "idem-hop-%02d" % i, "wi-hop-limit", "Implementer", "test-account",
                     json.dumps({"wakeup_id": "wake-%02d" % i, "event_id": "event-%02d" % i, "work_item_id": "wi-hop-limit", "decision": "FINISH", "reason": "reconciled", "next_role": None, "result_ref": None, "expected_state": "completed"}),
                     self.now[0] + 86400, self.now[0] - 100 + i, self.now[0] - 100 + i),
                )
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
        self.assertEqual(calls, [])
        for _ in range(6):
            self.now[0] += 3601
            with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
                self.store._deliver_pending_locked()
        self.assertEqual(calls, [])
        self.assertEqual(self._rows()[0]["status"], "pending")
        self.assertEqual(self._rows()[0]["attempts"], 0)
        with self.store._db() as db:
            count = db.execute("SELECT count(*) FROM so_wakeup_hops WHERE work_item_id='wi-hop-limit'").fetchone()[0]
            current = db.execute("SELECT 1 FROM so_wakeup_hops WHERE event_id='evt-hop-limit'").fetchone()
        self.assertEqual(count, 16)
        self.assertIsNone(current)

    def test_four_consecutive_nonprogress_hops_block_next_hop(self):
        self.subscription_id = self._subscribe()
        self._event("evt-nonprogress", "wi-nonprogress")
        with self.store._db() as db:
            dispositions = ("FAILED_EXECUTION", "EVIDENCE_REJECTED", "MANUAL_REVIEW_REQUIRED", "PUBLICATION_RECONCILIATION_BLOCKED")
            for i, disposition in enumerate(dispositions):
                wake_id, event_id = "np-wake-%d" % i, "np-event-%d" % i
                receipt = json.dumps({"wakeup_id": wake_id, "event_id": event_id,
                    "work_item_id": "wi-nonprogress", "decision": "FINISH", "reason": "reconciled",
                    "next_role": None, "result_ref": None, "expected_state": "completed"})
                db.execute("INSERT INTO so_wakeup_hops (hop_id,wakeup_event_id,event_id,causation_id,idempotency_key,work_item_id,target_role,account,dispatch_state,session_create_state,session_send_state,execution_state,so_lease_state,scheduler_lease_state,publication_state,ci_state,github_reconciliation_state,expected_work_item_version,work_item_version_verified,work_item_eligible,objective_digest,fresh_authority_available,eligibility_hold,reconciliation_state,terminal_reason,terminal_evidence_json,receipt_json,receipt_expires_at,created_at,updated_at,terminal_disposition) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    "np-hop-%d" % i, wake_id, event_id, "np-cause-%d" % i, "np-idem-%d" % i,
                    "wi-nonprogress", "Implementer", "test-account", "FAILED_FINAL", "RECONCILED", "RECONCILED",
                    "SAFE_TERMINATED", "NO_STALE_WRITER", "NO_STALE_WRITER", "NOT_APPLICABLE", "NOT_APPLICABLE",
                    "NOT_APPLICABLE", 7, 1, 1, "sha256:objective", 1, 0, "RECONCILED", "reconciled",
                    '{"evidence_ref":"sha256:evidence"}', receipt, self.now[0] + 86400,
                    self.now[0] - 100 + i, self.now[0] - 100 + i, disposition))
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
        self.assertEqual(calls, [])


    def test_terminal_reconciliation_checkpoints_are_immutable_after_disposition(self):
        self.subscription_id = self._subscribe()
        self._event("evt-terminal-immutable", "wi-terminal-immutable")
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
        with self.store._db() as db:
            db.execute(
                """UPDATE so_wakeup_hops SET
                   session_create_state='RECONCILED', session_send_state='RECONCILED',
                   execution_state='SAFE_TERMINATED', so_lease_state='NO_STALE_WRITER',
                   scheduler_lease_state='NO_STALE_WRITER', publication_state='BLOCKED',
                   ci_state='NOT_APPLICABLE', github_reconciliation_state='NOT_APPLICABLE',
                   expected_work_item_version=1, work_item_version_verified=1, work_item_eligible=0,
                   objective_digest='sha256:objective', fresh_authority_available=0, eligibility_hold=1,
                   reconciliation_state='RECONCILED', terminal_disposition='PUBLICATION_RECONCILIATION_BLOCKED',
                   terminal_reason='publication held',
                   terminal_evidence_json='{"evidence_ref":"sha256:evidence"}'
                   WHERE event_id='evt-terminal-immutable'"""
            )
            hop = db.execute("SELECT hop_id FROM so_wakeup_hops WHERE event_id='evt-terminal-immutable'").fetchone()
            mutations = {
                "execution_state": "COMPLETED",
                "so_lease_state": "STALE_WRITER",
                "scheduler_lease_state": "STALE_WRITER",
                "publication_state": "NOT_APPLICABLE",
                "ci_state": "RECONCILED",
                "github_reconciliation_state": "RECONCILED",
                "expected_work_item_version": 2,
                "work_item_version_verified": 0,
                "work_item_eligible": 1,
                "objective_digest": "sha256:substituted",
                "fresh_authority_available": 1,
                "eligibility_hold": 0,
                "reconciliation_state": "PENDING",
                "terminal_disposition": "FAILED_EXECUTION",
                "terminal_reason": "rewritten",
                "terminal_evidence_json": '{"evidence_ref":"sha256:substituted"}',
            }
            for column, value in mutations.items():
                with self.subTest(column=column), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(
                        "UPDATE so_wakeup_hops SET " + column + "=? WHERE hop_id=?",
                        (value, hop["hop_id"]),
                    )
            # In particular, a terminal held Hop cannot be made eligible by
            # changing its checkpoint after the terminal decision.
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(
                    "UPDATE so_wakeup_hops SET work_item_eligible=1 WHERE hop_id=?",
                    (hop["hop_id"],),
                )
        self._event("evt-after-terminal-checkpoint", "wi-terminal-immutable")
        followup_calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(followup_calls)):
            self.store._deliver_pending_locked()
        self.assertEqual(followup_calls, [])

    def test_terminal_disposition_requires_complete_reconciliation(self):
        self.subscription_id = self._subscribe()
        self._event("evt-terminal-guard", "wi-terminal-guard")
        with patch.object(wakeup, "send_session_wakeup", self._fake_success([])):
            self.store._deliver_pending_locked()
        with self.store._db() as db:
            hop = db.execute("SELECT hop_id FROM so_wakeup_hops WHERE event_id='evt-terminal-guard'").fetchone()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "complete authoritative reconciliation"):
                db.execute("UPDATE so_wakeup_hops SET terminal_disposition='COMPLETED_AND_RECONCILED' WHERE hop_id=?", (hop["hop_id"],))

    def test_unknown_hop_reconciles_original_session_via_read_only_tail(self):
        self.subscription_id = self._subscribe()
        self._event("evt-tail-recovery", "wi-tail-recovery")
        posts = []
        def uncertain(*args, **kwargs):
            posts.append(1)
            raise wakeup.TransportFailure(
                wakeup.FAIL_OUTCOME_UNKNOWN, "timeout after session creation", False,
                delivery_status="OUTCOME_UNKNOWN",
                stdout="NEW_CONV 123e4567-e89b-12d3-a456-426614174000 account=test-account",
            )
        with patch.object(wakeup, "send_session_wakeup", uncertain):
            self.store._deliver_pending_locked()
        with self.store._db() as db:
            hop = dict(db.execute("SELECT * FROM so_wakeup_hops WHERE event_id='evt-tail-recovery'").fetchone())
        receipt = {
            "wakeup_id": hop["wakeup_event_id"], "event_id": hop["event_id"],
            "work_item_id": hop["work_item_id"], "decision": "FINISH",
            "reason": "recovered original reply", "next_role": None,
            "result_ref": "job:result-123", "expected_state": "completed",
        }
        calls = []
        def tail_runner(command, **kwargs):
            calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, stdout="tail:\n" + json.dumps(receipt), stderr="")
        recovered = self.store.reconcile_wakeup_hop(hop["hop_id"], runner=tail_runner)
        self.assertEqual(recovered, receipt)
        self.assertEqual(posts, [1])
        self.assertEqual(calls[0][-2:], ["--tail", "123e4567-e89b-12d3-a456-426614174000"])
        self.assertEqual(calls[0][-3], "test-account")
        persisted = self.store.get_wakeup_hop(hop["hop_id"])
        self.assertEqual(persisted["dispatch_state"], "SENT")
        self.assertEqual(persisted["session_id"], "123e4567-e89b-12d3-a456-426614174000")
        self.assertEqual(self.store.reconcile_wakeup_hop(hop["hop_id"], runner=tail_runner), receipt)
        self.assertEqual(len(calls), 1)
        self.assertEqual(posts, [1])

    def test_crash_after_dispatch_claim_recovers_unknown_without_second_post(self):
        self.subscription_id = self._subscribe()
        self._event("evt-crash-after-claim", "wi-crash-after-claim")
        calls = []
        def process_crash(*args, **kwargs):
            calls.append(1)
            raise KeyboardInterrupt("simulated parent termination after dispatch claim")
        with patch.object(wakeup, "send_session_wakeup", process_crash):
            with self.assertRaises(KeyboardInterrupt):
                self.store._deliver_pending_locked()
        with self.store._db() as db:
            before = db.execute("SELECT dispatch_state FROM so_wakeup_hops WHERE event_id='evt-crash-after-claim'").fetchone()
        self.assertEqual(before["dispatch_state"], "DISPATCHING")
        self.store = mcp_events.MCPEventsStore(self.database, encryption_key=KEY, clock=lambda: self.now[0])
        with self.store._db() as db:
            after = db.execute("SELECT dispatch_state FROM so_wakeup_hops WHERE event_id='evt-crash-after-claim'").fetchone()
        self.assertEqual(after["dispatch_state"], "OUTCOME_UNKNOWN")
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
        self.assertEqual(calls, [1])

    def test_five_confirmed_not_sent_attempts_exhaust_hop_without_replay(self):
        self.subscription_id = self._subscribe()
        self._event("evt-max-hop-attempts", "wi-max-hop-attempts")
        calls = []
        def not_sent(*args, **kwargs):
            calls.append(1)
            raise wakeup.TransportFailure(wakeup.FAIL_NOT_SENT, "confirmed not sent", True,
                                           delivery_status="CONFIRMED_NOT_SENT")
        with patch.object(wakeup, "send_session_wakeup", not_sent):
            for backoff in wakeup.RETRY_BACKOFF_SECONDS:
                self.store._deliver_pending_locked()
                self.now[0] += backoff + 1
        self.assertEqual(len(calls), wakeup.MAX_ATTEMPTS)
        with self.store._db() as db:
            hop = db.execute("SELECT dispatch_state,attempt_count FROM so_wakeup_hops WHERE event_id='evt-max-hop-attempts'").fetchone()
        self.assertEqual(hop["dispatch_state"], "FAILED_FINAL")
        self.assertEqual(hop["attempt_count"], wakeup.MAX_ATTEMPTS)

    def test_expired_prior_receipt_cannot_authorize_a_new_hop(self):
        self.subscription_id = self._subscribe()
        self._event("evt-expired-prior", "wi-expired-prior")
        self._event("evt-after-expired-prior", "wi-expired-prior")
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked(limit=1)
            with self.store._db() as db:
                prior_expiry = db.execute("SELECT receipt_expires_at FROM so_wakeup_hops WHERE event_id='evt-expired-prior'").fetchone()["receipt_expires_at"]
                db.execute(
                    """UPDATE so_wakeup_hops SET
                       session_create_state='RECONCILED', session_send_state='RECONCILED',
                       execution_state='COMPLETED', so_lease_state='NO_STALE_WRITER',
                       scheduler_lease_state='NO_STALE_WRITER', publication_state='NOT_APPLICABLE',
                       ci_state='NOT_APPLICABLE', github_reconciliation_state='NOT_APPLICABLE',
                       expected_work_item_version=1, work_item_version_verified=1, work_item_eligible=1,
                       objective_digest='sha256:objective', fresh_authority_available=1, eligibility_hold=0,
                       reconciliation_state='RECONCILED',
                       terminal_disposition='COMPLETED_AND_RECONCILED',
                       terminal_reason='reconciled', terminal_evidence_json='{"evidence_ref":"sha256:evidence"}'
                       WHERE event_id='evt-expired-prior'"""
                )
            self.now[0] = prior_expiry + 1
            self.store._deliver_pending_locked(limit=1)
        self.assertEqual([call[0] for call in calls], ["evt-expired-prior"])

    def test_publication_reconciliation_blocked_hop_never_authorizes_next_hop(self):
        self.subscription_id = self._subscribe()
        self._event("evt-publication-blocked", "wi-publication-blocked")
        receipt = json.dumps({"wakeup_id": "blocked-wake", "event_id": "blocked-event",
            "work_item_id": "wi-publication-blocked", "decision": "FINISH", "reason": "held",
            "next_role": None, "result_ref": None, "expected_state": "completed"})
        with self.store._db() as db:
            db.execute("INSERT INTO so_wakeup_hops (hop_id,wakeup_event_id,event_id,causation_id,idempotency_key,work_item_id,target_role,account,dispatch_state,session_create_state,session_send_state,execution_state,so_lease_state,scheduler_lease_state,publication_state,ci_state,github_reconciliation_state,expected_work_item_version,work_item_version_verified,work_item_eligible,objective_digest,fresh_authority_available,eligibility_hold,reconciliation_state,terminal_reason,terminal_evidence_json,receipt_json,receipt_expires_at,created_at,updated_at,terminal_disposition) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                "blocked-hop", "blocked-wake", "blocked-event", "blocked-cause", "blocked-idem",
                "wi-publication-blocked", "Implementer", "test-account", "FAILED_FINAL", "RECONCILED", "RECONCILED",
                "SAFE_TERMINATED", "NO_STALE_WRITER", "NO_STALE_WRITER", "BLOCKED", "NOT_APPLICABLE",
                "NOT_APPLICABLE", 1, 1, 0, "sha256:objective", 0, 1, "RECONCILED",
                "publication reconciliation held", '{"evidence_ref":"sha256:evidence"}', receipt,
                self.now[0] + 86400, self.now[0] - 10, self.now[0] - 10,
                "PUBLICATION_RECONCILIATION_BLOCKED"))
        self._event("evt-after-publication-block", "wi-publication-blocked")
        calls = []
        with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
            self.store._deliver_pending_locked()
        self.assertEqual(calls, [])


    def test_hop_identity_and_dispatch_state_are_immutable(self):
        self.subscription_id = self._subscribe()
        self._event("evt-hop-immutability", "wi-hop-immutability")
        with patch.object(wakeup, "send_session_wakeup", self._fake_success([])):
            self.store._deliver_pending_locked()
        with self.store._db() as db:
            hop = db.execute("SELECT hop_id FROM so_wakeup_hops WHERE event_id='evt-hop-immutability'").fetchone()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "dispatch-state transition"):
                db.execute("UPDATE so_wakeup_hops SET dispatch_state='DISPATCHING' WHERE hop_id=?", (hop["hop_id"],))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "identity/checkpoint"):
                db.execute("UPDATE so_wakeup_hops SET work_item_id='wi-replaced' WHERE hop_id=?", (hop["hop_id"],))

    def test_expired_sending_lease_preserves_inflight_session_states_without_replay(self):
        self.subscription_id = self._subscribe()
        for inflight_state in ("sending", "uncertain", "accepted"):
            with self.subTest(inflight_state=inflight_state):
                ev_id = f"evt-expired-{inflight_state}"
                self._event(ev_id, f"wi-expired-{inflight_state}")
                with self.store._db() as db:
                    db.execute(
                        "UPDATE event_deliveries SET status='sending', attempts=1, lease_until=?, lease_token='tok-keep' "
                        "WHERE event_id=? AND subscription_id=?",
                        (self.now[0] - 10, ev_id, self.subscription_id),
                    )
                    db.execute(
                        "INSERT INTO session_wakeup_inflight (event_id, subscription_id, wakeup_id, state, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (ev_id, self.subscription_id, f"wk-{inflight_state}", inflight_state, self.now[0] - 20, self.now[0] - 10),
                    )
                calls = []
                with patch.object(wakeup, "send_session_wakeup", self._fake_success(calls)):
                    self.store._deliver_pending_locked()
                self.assertEqual(calls, [])
                with self.store._db() as db:
                    row = db.execute(
                        "SELECT status, lease_token FROM event_deliveries WHERE event_id=? AND subscription_id=?",
                        (ev_id, self.subscription_id),
                    ).fetchone()
                self.assertEqual(row["status"], "sending")
                self.assertEqual(row["lease_token"], "tok-keep")


if __name__ == "__main__":
    unittest.main()
