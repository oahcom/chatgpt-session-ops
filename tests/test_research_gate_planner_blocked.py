import unittest

from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.wakeup import (
    TransportFailure,
    build_wakeup_state,
    parse_decision_receipt,
    send_session_wakeup,
)


class PlannerBlockedResearchGateTests(unittest.TestCase):
    def test_researcher_planner_dispatch_and_receipt_reject_deep_blocked(self):
        gate = {"classification": "DEEP_RESEARCH", "decision_status": "BLOCKED"}
        receipt = {
            "wakeup_id": "wu", "event_id": "evt", "work_item_id": "wi",
            "decision": "CONTINUE", "reason": "continue",
            "next_role": "Planner", "result_ref": None, "expected_state": None,
        }
        kwargs = {
            "expected_wakeup_id": "wu", "expected_event_id": "evt",
            "expected_work_item_id": "wi", "target_role": "Planner",
            "current_role": "Researcher", "research_gate": gate,
        }
        with self.assertRaisesRegex(ValueError, "DEEP_RESEARCH"):
            parse_decision_receipt(receipt, **kwargs)
        with self.assertRaisesRegex(ValueError, "DEEP_RESEARCH"):
            parse_decision_receipt(
                receipt, expected_wakeup_id="wu", expected_event_id="evt",
                expected_work_item_id="wi", target_role="Planner",
                research_gate=gate,
            )

        payload = build_wakeup_state(
            wakeup_id="wu", event_id="evt", causation_id="evt",
            event_type="chatgpt.work_item.completed",
            source_event_type="chatgpt.work_item.completed",
            created_at="2026-01-01T00:00:00Z",
            work_item={"work_item_id": "wi"}, execution={}, github={},
            memory={}, routing={
                "target_role": "Planner", "current_role": "Researcher",
                "chain_depth": 1,
            }, decision={},
        )
        calls = []
        with self.assertRaisesRegex(TransportFailure, "DEEP_RESEARCH"):
            send_session_wakeup(
                payload, work_item_id="wi", account="acct",
                target_role="Planner",
                transport=lambda request: calls.append(request),
                research_gate=gate,
            )
        self.assertEqual(calls, [])

    def test_planner_resume_gate_rejects_deep_blocked_and_accepts_ready(self):
        predicate = MCPEventsStore._research_gate_present_for_planner
        self.assertFalse(predicate({
            "classification": "DEEP_RESEARCH", "decision_status": "BLOCKED",
        }))
        self.assertTrue(predicate({
            "classification": "DEEP_RESEARCH", "decision_status": "READY",
        }))
        self.assertTrue(predicate({
            "classification": "LIGHT_RESEARCH", "decision_status": "READY",
        }))


if __name__ == "__main__":
    unittest.main()
