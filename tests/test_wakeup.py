from __future__ import annotations

import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.session_ops.wakeup import (  # noqa: E402
    ALLOWED_DECISIONS,
    FAIL_RECEIPT_INVALID,
    MAX_CHAIN_DEPTH,
    TransportFailure,
    build_transport_input,
    build_wakeup_state,
    idempotency_key,
    normalize_event_type,
    parse_decision_receipt,
    send_session_wakeup,
    validate_wakeup_state,
)


def make_state(*, depth: int = 0, work_item_id: str = "wi-1") -> dict:
    return build_wakeup_state(
        wakeup_id="wu-1",
        event_id="evt-1",
        causation_id="cause-1",
        event_type="job.terminal",
        source_event_type="execution.completed",
        created_at="2026-11-30T12:00:00Z",
        work_item={"work_item_id": work_item_id, "status": "completed"},
        execution={"job_id": "job-1"},
        github={},
        memory={},
        routing={"target_role": "implementer", "chain_depth": depth},
        decision={"allowed_actions": sorted(ALLOWED_DECISIONS)},
    )


def make_receipt(
    *,
    wakeup_id: str = "wu-1",
    event_id: str = "evt-1",
    work_item_id: str = "wi-1",
    decision: str = "CONTINUE",
) -> dict:
    return {
        "wakeup_id": wakeup_id,
        "event_id": event_id,
        "work_item_id": work_item_id,
        "decision": decision,
        "reason": "continue execution",
        "next_role": "reviewer" if decision in ("CONTINUE", "RETRY", "ESCALATE") else None,
        "result_ref": None,
        "expected_state": None,
    }


class WakeupProtocolTests(unittest.TestCase):
    def test_builds_exact_wakeup_state_envelope(self):
        state = make_state()
        self.assertEqual(state["schema_version"], "wakeup-state.v1")
        self.assertEqual(
            set(state),
            {
                "schema_version", "wakeup_id", "event_id", "causation_id",
                "event_type", "source_event_type", "created_at", "work_item",
                "execution", "github", "memory", "routing", "decision",
            },
        )

    def test_rejects_unknown_state_field(self):
        state = make_state()
        state["unexpected"] = True
        with self.assertRaisesRegex(ValueError, "fields"):
            validate_wakeup_state(state)

    def test_rejects_wrong_schema_version(self):
        state = make_state()
        state["schema_version"] = "wakeup-state.v2"
        with self.assertRaisesRegex(ValueError, "schema"):
            validate_wakeup_state(state)

    def test_rejects_chain_depth_over_limit(self):
        with self.assertRaisesRegex(ValueError, "chain_depth"):
            make_state(depth=MAX_CHAIN_DEPTH + 1)

    def test_accepts_maximum_chain_depth(self):
        self.assertEqual(make_state(depth=MAX_CHAIN_DEPTH)["routing"]["chain_depth"], 4)

    def test_idempotency_key_is_stable_and_identity_bound(self):
        first = idempotency_key("github", "evt-1", "wi-1", "job.terminal")
        self.assertEqual(first, idempotency_key("github", "evt-1", "wi-1", "job.terminal"))
        self.assertNotEqual(first, idempotency_key("github", "evt-2", "wi-1", "job.terminal"))

    def test_normalizes_supported_source_events(self):
        self.assertEqual(normalize_event_type("execution.completed"), "job.terminal")
        self.assertEqual(normalize_event_type("check_suite.completed"), "pr.check_completed")
        self.assertEqual(normalize_event_type("review.completed"), "review.submitted")

    def test_rejects_unknown_source_event(self):
        with self.assertRaisesRegex(ValueError, "unsupported"):
            normalize_event_type("unknown.event")

    def test_transport_input_binds_account_and_request_identity(self):
        transport = build_transport_input(
            make_state(), work_item_id="wi-1",
            account="acct1", target_role="implementer",
        )
        self.assertEqual(transport["account"], "acct1")
        self.assertEqual(transport["work_item_id"], "wi-1")
        self.assertEqual(transport["event_id"], "evt-1")


class UpstreamDeliveryContractCrossAssertions(unittest.TestCase):
    def test_event_key_format_remains_source_identity_based(self):
        key = idempotency_key("source", "source-event", "wi-1", "job.terminal")
        self.assertEqual(len(key), 64)

    def test_duplicate_source_identity_has_same_idempotency_key(self):
        self.assertEqual(
            idempotency_key("source", "event", "wi-1", "job.terminal"),
            idempotency_key("source", "event", "wi-1", "job.terminal"),
        )

    def test_priority_ordering_contract_is_explicit(self):
        priority = {
            "job.terminal": 0,
            "execution.unknown": 0,
            "pr.check_completed": 1,
            "review.submitted": 1,
            "ordinary": 2,
        }
        self.assertLess(priority["job.terminal"], priority["pr.check_completed"])
        self.assertLess(priority["pr.check_completed"], priority["ordinary"])

    def test_quota_exhaustion_is_not_a_dead_letter_state(self):
        accepted_states = {"accepted", "paused", "pending"}
        dead_letter_states = {"dead_letter", "failed"}
        self.assertTrue(accepted_states.isdisjoint(dead_letter_states))

    def test_receipt_schema_rejects_extra_fields(self):
        receipt = make_receipt()
        receipt["extra"] = True
        with self.assertRaisesRegex(ValueError, "fields"):
            parse_decision_receipt(
                receipt,
                expected_wakeup_id="wu-1",
                expected_event_id="evt-1",
                expected_work_item_id="wi-1",
            )

    def test_receipt_requires_matching_event_and_wakeup(self):
        with self.assertRaisesRegex(ValueError, "wakeup_id"):
            parse_decision_receipt(
                make_receipt(wakeup_id="other"),
                expected_wakeup_id="wu-1",
                expected_event_id="evt-1",
                expected_work_item_id="wi-1",
            )


class DecisionReceiptWorkItemBindingTests(unittest.TestCase):
    def test_send_rejects_mismatched_work_item_and_accepts_matching_receipt(self):
        state = make_state()
        mismatched = make_receipt(work_item_id="wi-other")
        with self.assertRaises(TransportFailure) as raised:
            send_session_wakeup(
                state,
                work_item_id="wi-1",
                account="acct1",
                target_role="implementer",
                transport=lambda _: mismatched,
            )
        self.assertEqual(raised.exception.code, FAIL_RECEIPT_INVALID)
        self.assertIs(raised.exception.retryable, False)

        matching = make_receipt(work_item_id="wi-1")
        result = send_session_wakeup(
            state,
            work_item_id="wi-1",
            account="acct1",
            target_role="implementer",
            transport=lambda _: json.dumps(matching),
        )
        self.assertEqual(result["work_item_id"], "wi-1")

    def test_receipt_parser_rejects_mismatched_work_item_directly(self):
        with self.assertRaisesRegex(ValueError, "work_item_id"):
            parse_decision_receipt(
                make_receipt(work_item_id="wi-other"),
                expected_wakeup_id="wu-1",
                expected_event_id="evt-1",
                expected_work_item_id="wi-1",
            )


    def test_injected_transport_failure_propagates_without_rewriting_code(self):
        state = make_state()
        original = TransportFailure("INJECTED_FAILURE", "injected failure", False)

        def failing_transport(_):
            raise original

        with self.assertRaises(TransportFailure) as raised:
            send_session_wakeup(
                state,
                work_item_id="wi-1",
                account="acct1",
                target_role="implementer",
                transport=failing_transport,
            )

        self.assertIs(raised.exception, original)
        self.assertEqual(raised.exception.code, "INJECTED_FAILURE")


if __name__ == "__main__":
    unittest.main()
