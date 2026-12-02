from __future__ import annotations

import unittest
import tempfile
import hashlib
from pathlib import Path
from src.session_ops.authority import (
    Principal, PrincipalRecord, SecureWorkItemStore, StaticPrincipalDirectory,
)
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.wakeup import TransportFailure, send_session_wakeup

from src.session_ops.research_gate import (
    DEEP_OVERRIDES, DIMENSIONS, ResearchGateError, classify_research,
    validate_research_artifacts,
)
from src.session_ops.wakeup import parse_decision_receipt

ZERO = dict.fromkeys(DIMENSIONS, 0)
ALL_SKIP = {
    "mechanical_trivial": True, "single_module": True,
    "zero_schema_authority_cross_repo": True, "no_concurrency_semantics": True,
    "contracts_symbols_callers_verified": True, "no_unresolved_assumptions": True,
}

class ClassificationTests(unittest.TestCase):
    def test_verified_mechanical_single_module_is_skip(self):
        d = classify_research(scores=ZERO, scope={"files": ["one.py"]}, skip_conditions=ALL_SKIP, skip_justification="verified symbols and callers")
        self.assertEqual((d.classification, d.score), ("SKIP_RESEARCH", 0))

    def test_missing_skip_proof_upgrades_to_light(self):
        self.assertEqual(classify_research(scores=ZERO, scope={}).classification, "LIGHT_RESEARCH")

    def test_localized_uncertainty_is_light(self):
        scores = dict(ZERO, uncertainty=5)
        self.assertEqual(classify_research(scores=scores, scope={}).classification, "LIGHT_RESEARCH")

    def test_cross_repository_override_is_deep(self):
        self.assertEqual(classify_research(scores=ZERO, scope={}, overrides={"cross_repository": True}).classification, "DEEP_RESEARCH")

    def test_frozen_contract_override_is_deep(self):
        self.assertEqual(classify_research(scores=ZERO, scope={}, overrides={"frozen_contract_v2_3": True}).classification, "DEEP_RESEARCH")

    def test_ambiguous_difficulty_override_is_deep(self):
        self.assertEqual(classify_research(scores=ZERO, scope={}, overrides={"ambiguous_difficulty_or_uncertainty": True}).classification, "DEEP_RESEARCH")

    def test_high_score_is_deep(self):
        self.assertEqual(classify_research(scores=dict.fromkeys(DIMENSIONS, 5), scope={}).classification, "DEEP_RESEARCH")

    def test_bad_score_shape_and_range_rejected(self):
        with self.assertRaises(ResearchGateError): classify_research(scores={"difficulty": 1}, scope={})
        with self.assertRaises(ResearchGateError): classify_research(scores=dict(ZERO, difficulty=True), scope={})

    def test_incomplete_dossier_blocks_deep(self):
        status, ref, _ = validate_research_artifacts("DEEP_RESEARCH", evidence_dossier={}, research_brief={"status": "READY"}, scope_hash="a"*64, work_item_id="wi-x")
        self.assertEqual((status, ref), ("BLOCKED", None))

    def test_conflicting_semantics_blocks_deep(self):
        dossier = {k: ["verified"] for k in ("repository_baselines", "source_anchors", "definitions_callers_dependencies", "schema_invariants", "cross_repo_frozen_compatibility", "failure_modes_semantic_conflicts", "ranked_options_tradeoffs", "falsifiable_criteria")}
        brief = {"research_id":"r1", "work_item_id":"wi-x", "classification":"DEEP_RESEARCH", "score":55, "evidence_dossier_ref":"dossier:r1", "authority_compatibility_findings":"ok", "semantic_conflicts":["conflict"], "ranked_options_recommendation":"option A", "open_questions":[], "status":"READY"}
        self.assertEqual(validate_research_artifacts("DEEP_RESEARCH", evidence_dossier=dossier, research_brief=brief, scope_hash="a"*64, work_item_id="wi-x")[0], "BLOCKED")

class WakeupGateTests(unittest.TestCase):
    def _receipt(self):
        return {"wakeup_id":"wu", "event_id":"evt", "work_item_id":"wi", "decision":"CONTINUE", "reason":"next", "next_role":"Reviewer", "result_ref":None, "expected_state":None}

    def test_deep_blocked_rejects_implementer_handoff(self):
        with self.assertRaisesRegex(ValueError, "not READY"):
            parse_decision_receipt(self._receipt(), expected_wakeup_id="wu", expected_event_id="evt", expected_work_item_id="wi", target_role="Implementer", current_role="Planner", research_gate={"classification":"DEEP_RESEARCH", "decision_status":"BLOCKED"})

    def test_deep_ready_allows_implementer_handoff_validation(self):
        result = parse_decision_receipt(self._receipt(), expected_wakeup_id="wu", expected_event_id="evt", expected_work_item_id="wi", target_role="Implementer", current_role="Planner", research_gate={"classification":"DEEP_RESEARCH", "decision_status":"READY"})
        self.assertEqual(result["decision"], "CONTINUE")

    def test_scope_digest_changes_on_scope_expansion(self):
        from src.session_ops.research_gate import scope_digest
        self.assertNotEqual(scope_digest({"files":["a.py"]}), scope_digest({"files":["a.py","b.py"], "cross_repo":True}))


class PersistedGateAndBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "shared.sqlite3"
        directory = StaticPrincipalDirectory([PrincipalRecord("alice", "tenant")])
        self.authority = SecureWorkItemStore(self.db, principal_directory=directory)
        self.authority.initialize()
        self.work_item = self.authority.create_work_item(Principal("tenant", "alice"))

    def _skip_decision(self, scope):
        return classify_research(
            scores=ZERO, scope=scope, skip_conditions=ALL_SKIP,
            skip_justification="verified mechanical change",
        )

    def test_scope_change_persistently_upgrades_skip_ready_to_deep_blocked(self):
        initial_scope = {"files": ["one.py"]}
        changed_scope = {"files": ["one.py", "two.py"]}
        saved = self.authority.save_research_gate(
            self.work_item.work_item_id, self._skip_decision(initial_scope)
        )
        self.assertEqual((saved["classification"], saved["decision_status"]), ("SKIP_RESEARCH", "READY"))

        observed = self.authority.get_research_gate(
            self.work_item.work_item_id, current_scope=changed_scope
        )
        self.assertEqual((observed["classification"], observed["decision_status"]), ("DEEP_RESEARCH", "BLOCKED"))
        persisted = self.authority.get_research_gate(self.work_item.work_item_id)
        self.assertEqual((persisted["classification"], persisted["decision_status"]), ("DEEP_RESEARCH", "BLOCKED"))
        self.assertIsNone(persisted["evidence_dossier_ref"])
        self.assertIsNone(persisted["research_brief"])
        self.assertIn("scope_changed", persisted["override_reasons"])

    def test_scope_change_on_gate_resave_is_transactionally_blocked(self):
        old_scope = {"files": ["before.py"]}
        new_scope = {"files": ["after.py"]}
        first = self.authority.save_research_gate(
            self.work_item.work_item_id, self._skip_decision(old_scope)
        )
        self.assertEqual(first["decision_status"], "READY")
        second = self.authority.save_research_gate(
            self.work_item.work_item_id, self._skip_decision(new_scope)
        )
        self.assertEqual((second["classification"], second["decision_status"]), ("DEEP_RESEARCH", "BLOCKED"))
        self.assertIn("scope_changed", second["override_reasons_json"])
        durable = self.authority.get_research_gate(self.work_item.work_item_id)
        self.assertEqual((durable["classification"], durable["decision_status"]), ("DEEP_RESEARCH", "BLOCKED"))

    def test_resume_gate_predicate_rejects_deep_blocked(self):
        self.assertFalse(MCPEventsStore._research_gate_ready_for_implementer({
            "classification": "DEEP_RESEARCH", "decision_status": "BLOCKED",
        }))
        self.assertTrue(MCPEventsStore._research_gate_ready_for_implementer({
            "classification": "DEEP_RESEARCH", "decision_status": "READY",
        }))

    def test_mcp_events_loads_persisted_deep_blocked_gate_and_send_cannot_omit_it(self):
        decision = classify_research(
            scores=dict.fromkeys(DIMENSIONS, 5), scope={"files": ["a.py"]}
        )
        saved = self.authority.save_research_gate(self.work_item.work_item_id, decision)
        self.assertEqual((saved["classification"], saved["decision_status"]), ("DEEP_RESEARCH", "BLOCKED"))
        events = MCPEventsStore(str(self.db), encryption_key=b"r" * 32)
        gate = events._load_research_gate(self.work_item.work_item_id)
        self.assertEqual(gate["decision_status"], "BLOCKED")
        calls = []
        payload = {
            "schema_version": 1, "wakeup_id": "wu", "event_id": "evt",
            "causation_id": "evt", "event_type": "chatgpt.work_item.completed",
            "source_event_type": "chatgpt.work_item.completed", "created_at": "2026-01-01T00:00:00Z",
            "work_item": {"work_item_id": self.work_item.work_item_id},
            "execution": {}, "github": {}, "memory": {},
            "routing": {"target_role": "Implementer", "chain_depth": 1}, "decision": {},
        }
        with self.assertRaisesRegex(TransportFailure, "not READY"):
            send_session_wakeup(
                payload, work_item_id=self.work_item.work_item_id, account="acct",
                target_role="Implementer", transport=lambda request: calls.append(request),
                research_gate=gate,
            )
        self.assertEqual(calls, [])

    def test_capability_closed_worker_reviewer_file_is_unchanged(self):
        capability = Path(__file__).resolve().parents[1] / "src/session_ops/capability.py"
        self.assertEqual(
            hashlib.sha256(capability.read_bytes()).hexdigest(),
            "9fa9fd6cb009e378e45a695a6b7962c8fb83e0087197f6a481b919e64e7ac405",
        )
        content = capability.read_text(encoding="utf-8")
        self.assertIn("Worker", content)
        self.assertIn("Reviewer", content)


if __name__ == "__main__": unittest.main()
