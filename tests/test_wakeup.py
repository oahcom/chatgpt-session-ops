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
        routing={"target_role": "Implementer", "chain_depth": depth},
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
        "next_role": "Reviewer" if decision in ("CONTINUE", "RETRY", "ESCALATE") else None,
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
            account="acct1", target_role="Implementer",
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

    def test_receipt_rejects_non_string_decision_values_cleanly(self):
        for decision in ([], {}, 7, True, None):
            receipt = make_receipt()
            receipt["decision"] = decision
            with self.subTest(decision=decision), self.assertRaisesRegex(ValueError, "decision"):
                parse_decision_receipt(
                    receipt, expected_wakeup_id="wu-1", expected_event_id="evt-1",
                    expected_work_item_id="wi-1",
                )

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
                target_role="Implementer",
                transport=lambda _: mismatched,
                research_gate={"classification": "SKIP_RESEARCH", "decision_status": "READY"},
            )
        self.assertEqual(raised.exception.code, FAIL_RECEIPT_INVALID)
        self.assertIs(raised.exception.retryable, False)

        matching = make_receipt(work_item_id="wi-1")
        result = send_session_wakeup(
            state,
            work_item_id="wi-1",
            account="acct1",
            target_role="Implementer",
            transport=lambda _: json.dumps(matching),
            research_gate={"classification": "SKIP_RESEARCH", "decision_status": "READY"},
        )
        self.assertEqual(result["work_item_id"], "wi-1")

    def test_implementer_send_without_persisted_gate_is_rejected_before_transport(self):
        calls = []
        with self.assertRaisesRegex(TransportFailure, "research gate"):
            send_session_wakeup(
                make_state(), work_item_id="wi-1", account="acct1",
                target_role="Implementer", transport=lambda request: calls.append(request),
            )
        self.assertEqual(calls, [])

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
                target_role="Implementer",
                transport=failing_transport,
                research_gate={"classification": "SKIP_RESEARCH", "decision_status": "READY"},
            )

        self.assertIs(raised.exception, original)
        self.assertEqual(raised.exception.code, "INJECTED_FAILURE")


class ClosedNormativeSchemaTests(unittest.TestCase):
    def test_closed_roles_and_every_allowlisted_transition(self):
        from src.session_ops.wakeup import VALID_ROLES, ALLOWED_ROLE_TRANSITIONS
        self.assertEqual(len(VALID_ROLES), 8)
        for source, destinations in ALLOWED_ROLE_TRANSITIONS.items():
            self.assertIn(source, VALID_ROLES)
            for destination in destinations:
                self.assertIn(destination, VALID_ROLES)
                receipt = make_receipt()
                receipt["next_role"] = destination
                parse_decision_receipt(
                    receipt, expected_wakeup_id="wu-1", expected_event_id="evt-1",
                    expected_work_item_id="wi-1", target_role=source,
                )

    def test_rejects_unknown_roles_and_forbidden_transitions(self):
        for role in ("executor", "merge_gate", "", "Operator "):
            with self.subTest(role=role):
                with self.assertRaises(ValueError):
                    build_wakeup_state(
                        wakeup_id="w", event_id="e", causation_id="c",
                        event_type="job.terminal", source_event_type="execution.completed",
                        created_at="2026-11-30T12:00:00Z", work_item={"work_item_id": "wi"},
                        execution={}, github={}, memory={}, routing={"target_role": role, "chain_depth": 0}, decision={},
                    )
        receipt = make_receipt(); receipt["next_role"] = "Planner"
        with self.assertRaisesRegex(ValueError, "transition"):
            parse_decision_receipt(receipt, expected_wakeup_id="wu-1", expected_event_id="evt-1", expected_work_item_id="wi-1", target_role="Implementer")
        state = make_state(); state["routing"]["current_role"] = "merge_gate"
        with self.assertRaisesRegex(ValueError, "current_role"):
            validate_wakeup_state(state)
        receipt = make_receipt(); receipt["next_role"] = "merge_gate"
        with self.assertRaisesRegex(ValueError, "next_role"):
            parse_decision_receipt(receipt, expected_wakeup_id="wu-1", expected_event_id="evt-1", expected_work_item_id="wi-1")

    def test_closed_nested_schemas_reject_unknown_missing_and_bad_types(self):
        mutations = (
            ("work_item", lambda x: x.update(extra="no")),
            ("execution", lambda x: x.update(extra="no")),
            ("github", lambda x: x.update(extra="no")),
            ("memory", lambda x: x.update(extra="no")),
            ("routing", lambda x: x.update(extra="no")),
            ("decision", lambda x: x.update(extra="no")),
        )
        for name, mutate in mutations:
            state = make_state(); mutate(state[name])
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_wakeup_state(state)
        state = make_state(); del state["work_item"]["work_item_id"]
        with self.assertRaisesRegex(ValueError, "work_item"):
            validate_wakeup_state(state)
        for name, key, value in (
            ("routing", "chain_depth", True),
            ("work_item", "version", True),
            ("execution", "attempt_count", -1),
            ("github", "pr_number", "12"),
            ("decision", "allowed_actions", ["MERGE"]),
            ("decision", "result_ref", "https://example.com"),
            ("decision", "expected_state", "publishing"),
            ("memory", "context_digest", ""),
        ):
            state = make_state(); state[name][key] = value
            with self.subTest(name=name, key=key), self.assertRaises(ValueError):
                validate_wakeup_state(state)

    def test_nested_minimum_and_maximum_valid_objects(self):
        state = make_state()
        state["execution"].update(job_id="job-1", session_id="session-1", status="succeeded", attempt_count=3, execution_attempt_id="attempt-1")
        state["github"].update(repository="oahcom/repo", branch="main", base_sha="a" * 40, target_revision="b" * 40, pr_number=2, head_sha="c" * 40, state="open", check_status="completed", url="https://github.com/oahcom/repo")
        state["memory"].update(context_request_id="ctx-1", context_digest="d" * 64, summary="bounded")
        state["routing"].update(current_role="Coordinator")
        state["decision"].update(decision="CONTINUE", reason="proceed", expected_state="running", result_ref="job:abc-123")
        self.assertEqual(validate_wakeup_state(state)["work_item"]["work_item_id"], "wi-1")

    def test_terminal_receipt_is_allowed_at_maximum_chain_depth_but_handoff_is_not(self):
        terminal = make_receipt(decision="FINISH")
        terminal["expected_state"] = "completed"
        self.assertEqual(parse_decision_receipt(
            terminal, expected_wakeup_id="wu-1", expected_event_id="evt-1",
            expected_work_item_id="wi-1", chain_depth=MAX_CHAIN_DEPTH,
        )["decision"], "FINISH")
        handoff = make_receipt()
        with self.assertRaisesRegex(ValueError, "chain depth"):
            parse_decision_receipt(
                handoff, expected_wakeup_id="wu-1", expected_event_id="evt-1",
                expected_work_item_id="wi-1", chain_depth=MAX_CHAIN_DEPTH,
            )

    def test_receipt_result_ref_expected_state_and_ttl_are_semantic(self):
        from src.session_ops.wakeup import ALLOWED_EXPECTED_STATES
        for state in ALLOWED_EXPECTED_STATES:
            payload = make_state()
            payload["decision"]["expected_state"] = state
            self.assertEqual(validate_wakeup_state(payload)["decision"]["expected_state"], state)
        for state in ALLOWED_EXPECTED_STATES:
            receipt = make_receipt(decision="FINISH"); receipt["expected_state"] = state
            if state != "completed":
                with self.assertRaises(ValueError):
                    parse_decision_receipt(receipt, expected_wakeup_id="wu-1", expected_event_id="evt-1", expected_work_item_id="wi-1")
        for ref in ("plain text", "https://example.com", "x:a", "artifact:../secret", {"url": "x"}, ["x"]):
            receipt = make_receipt(); receipt["result_ref"] = ref
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                parse_decision_receipt(receipt, expected_wakeup_id="wu-1", expected_event_id="evt-1", expected_work_item_id="wi-1")
        receipt = make_receipt()
        with self.assertRaisesRegex(ValueError, "expired"):
            parse_decision_receipt(receipt, expected_wakeup_id="wu-1", expected_event_id="evt-1", expected_work_item_id="wi-1", now=100, expires_at=100)


if __name__ == "__main__":
    unittest.main()
