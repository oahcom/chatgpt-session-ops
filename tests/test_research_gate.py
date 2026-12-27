from __future__ import annotations

import unittest
import tempfile
import hashlib
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from src.session_ops.authority import (
    Principal, PrincipalRecord, SecureWorkItemStore, StaticPrincipalDirectory,
)
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.wakeup import TransportFailure, build_wakeup_state, send_session_wakeup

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

    def test_non_mapping_brief_fails_closed_without_crashing(self):
        self.assertEqual(
            validate_research_artifacts(
                "LIGHT_RESEARCH", evidence_dossier=None, research_brief="not-a-mapping",
                scope_hash="a" * 64, work_item_id="wi-x",
            ),
            ("BLOCKED", None, "{}"),
        )
        self.assertEqual(
            validate_research_artifacts(
                "DEEP_RESEARCH", evidence_dossier={}, research_brief=123,
                scope_hash="a" * 64, work_item_id="wi-x",
            ),
            ("BLOCKED", None, "{}"),
        )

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

    def test_implementer_handoff_rejects_missing_gate_for_all_classifications(self):
        with self.assertRaisesRegex(ValueError, "ShouldResearch"):
            parse_decision_receipt(self._receipt(), expected_wakeup_id="wu", expected_event_id="evt",
                expected_work_item_id="wi", target_role="Implementer", current_role="Coordinator")
        for classification in ("SKIP_RESEARCH", "LIGHT_RESEARCH", "DEEP_RESEARCH"):
            with self.assertRaisesRegex(ValueError, "not READY"):
                parse_decision_receipt(self._receipt(), expected_wakeup_id="wu", expected_event_id="evt",
                    expected_work_item_id="wi", target_role="Implementer", current_role="Planner",
                    research_gate={"classification": classification, "decision_status": "BLOCKED"})

    def test_coordinator_planner_requires_should_research_and_researcher_path(self):
        receipt = dict(self._receipt(), next_role="Planner")
        kwargs = dict(expected_wakeup_id="wu", expected_event_id="evt", expected_work_item_id="wi",
                      target_role="Planner", current_role="Coordinator")
        with self.assertRaisesRegex(ValueError, "ShouldResearch"):
            parse_decision_receipt(receipt, **kwargs)
        with self.assertRaisesRegex(ValueError, "Researcher path"):
            parse_decision_receipt(receipt, **kwargs,
                research_gate={"classification": "DEEP_RESEARCH", "decision_status": "BLOCKED"})
        with self.assertRaisesRegex(ValueError, "ShouldResearch"):
            parse_decision_receipt(receipt, **dict(kwargs, current_role="Researcher"))
        with self.assertRaisesRegex(ValueError, "Researcher path"):
            parse_decision_receipt(receipt, **dict(kwargs, current_role="Researcher"),
                research_gate={"classification": "DEEP_RESEARCH", "decision_status": "BLOCKED"})
        result = parse_decision_receipt(receipt, **dict(kwargs, current_role="Researcher"),
            research_gate={"classification": "DEEP_RESEARCH", "decision_status": "READY"})
        self.assertEqual(result["next_role"], "Planner")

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

    def _current_scope(self):
        return self.authority.get_current_research_scope(self.work_item.work_item_id)

    def _skip_decision(self, scope=None):
        return classify_research(
            scores=ZERO, scope=self._current_scope() if scope is None else scope,
            skip_conditions=ALL_SKIP,
            skip_justification="verified mechanical change with callers checked",
        )

    def test_coordinator_to_planner_send_requires_persisted_should_research(self):
        calls = []
        payload = build_wakeup_state(
            wakeup_id="wu-planner", event_id="evt-planner", causation_id="evt-planner",
            event_type="chatgpt.work_item.completed", source_event_type="chatgpt.work_item.completed",
            created_at="2026-01-01T00:00:00Z", work_item={"work_item_id": self.work_item.work_item_id},
            execution={}, github={}, memory={},
            routing={"target_role": "Planner", "current_role": "Coordinator", "chain_depth": 1}, decision={},
        )
        with self.assertRaisesRegex(TransportFailure, "ShouldResearch"):
            send_session_wakeup(payload, work_item_id=self.work_item.work_item_id,
                account="acct", target_role="Planner", transport=lambda request: calls.append(request))
        with self.assertRaisesRegex(TransportFailure, "Researcher path"):
            send_session_wakeup(payload, work_item_id=self.work_item.work_item_id,
                account="acct", target_role="Planner", transport=lambda request: calls.append(request),
                research_gate={"classification": "DEEP_RESEARCH", "decision_status": "BLOCKED"})
        researcher_payload = build_wakeup_state(
            wakeup_id="wu-researcher", event_id="evt-researcher", causation_id="evt-researcher",
            event_type="chatgpt.work_item.completed", source_event_type="chatgpt.work_item.completed",
            created_at="2026-01-01T00:00:00Z", work_item={"work_item_id": self.work_item.work_item_id},
            execution={}, github={}, memory={},
            routing={"target_role": "Planner", "current_role": "Researcher", "chain_depth": 1}, decision={},
        )
        with self.assertRaisesRegex(TransportFailure, "ShouldResearch"):
            send_session_wakeup(researcher_payload, work_item_id=self.work_item.work_item_id,
                account="acct", target_role="Planner", transport=lambda request: calls.append(request))
        self.assertEqual(calls, [])

    def test_scope_change_persistently_upgrades_skip_ready_to_deep_blocked(self):
        initial_scope = self._current_scope()
        changed_scope = {"work_item": initial_scope["work_item"], "spec": {"version": 2, "scope": "expanded"}}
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

    def test_save_gate_rejects_decision_scoped_to_non_authoritative_work_item_scope(self):
        decision = classify_research(scores=ZERO, scope={"forged_scope": "not the persisted WorkItem"},
            skip_conditions=ALL_SKIP, skip_justification="mechanical single module with verified callers")
        saved = self.authority.save_research_gate(self.work_item.work_item_id, decision)
        self.assertEqual((saved["classification"], saved["decision_status"]), ("DEEP_RESEARCH", "BLOCKED"))
        self.assertIn("scope_mismatch_on_save", saved["override_reasons_json"])
        self.assertIsNone(saved["skip_justification"])

    def test_scope_change_on_gate_resave_is_transactionally_blocked(self):
        old_scope = self._current_scope()
        new_scope = {"work_item": old_scope["work_item"], "spec": {"version": 2, "scope": "changed"}}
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
            scores=dict.fromkeys(DIMENSIONS, 5), scope=self._current_scope()
        )
        saved = self.authority.save_research_gate(self.work_item.work_item_id, decision)
        self.assertEqual((saved["classification"], saved["decision_status"]), ("DEEP_RESEARCH", "BLOCKED"))
        events = MCPEventsStore(str(self.db), encryption_key=b"r" * 32)
        gate = events._load_research_gate(self.work_item.work_item_id)
        self.assertEqual(gate["decision_status"], "BLOCKED")
        calls = []
        payload = build_wakeup_state(
            wakeup_id="wu", event_id="evt", causation_id="evt",
            event_type="chatgpt.work_item.completed",
            source_event_type="chatgpt.work_item.completed", created_at="2026-01-01T00:00:00Z",
            work_item={"work_item_id": self.work_item.work_item_id},
            execution={}, github={}, memory={},
            routing={"target_role": "Implementer", "chain_depth": 1}, decision={},
        )
        with self.assertRaisesRegex(TransportFailure, "not READY"):
            send_session_wakeup(
                payload, work_item_id=self.work_item.work_item_id, account="acct",
                target_role="Implementer", transport=lambda request: calls.append(request),
                research_gate=gate,
            )
        self.assertEqual(calls, [])

    def test_persisted_gate_scope_is_bound_to_latest_work_item_spec(self):
        initial_scope = self._current_scope()
        decision = classify_research(scores=ZERO, scope=initial_scope, skip_conditions=ALL_SKIP,
                                     skip_justification="verified mechanical change and all callers")
        saved = self.authority.save_research_gate(self.work_item.work_item_id, decision)
        self.assertEqual(saved["decision_status"], "READY")
        self.authority.create_work_item_spec(
            Principal("tenant", "alice"), self.work_item.work_item_id,
            objective="Changed objective", scope="Expanded source and interface scope",
            non_goals=["none"], acceptance_criteria=["works"], priority="p2",
            knowledge_commit="abc123", knowledge_digest="a" * 64,
        )
        events = MCPEventsStore(str(self.db), encryption_key=b"s" * 32)
        with events._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            gate = events._load_research_gate(self.work_item.work_item_id, conn=conn)
        self.assertEqual((gate["classification"], gate["decision_status"]), ("DEEP_RESEARCH", "BLOCKED"))
        persisted = self.authority.get_research_gate(self.work_item.work_item_id)
        self.assertEqual(persisted["decision_status"], "BLOCKED")

    def test_invalid_legacy_id_fails_closed_at_receipt_resume_and_reconcile_boundaries(self):
        events = MCPEventsStore(str(self.db), encryption_key=b"u" * 32)
        now = int(events.clock())
        base = {
            "receipt_json": {"wakeup_id": "wu", "event_id": "evt", "work_item_id": "wi-legacy-invalid",
                "decision": "FINISH", "reason": "done", "next_role": None,
                "result_ref": None, "expected_state": "completed"},
            "receipt_expires_at": now + 100, "created_at": now - 10,
            "work_item_id": "wi-legacy-invalid", "target_role": "Implementer",
            "wakeup_event_id": "wu", "event_id": "evt", "chain_depth": 1,
            "dispatch_state": "OUTCOME_UNKNOWN", "session_id": "123e4567-e89b-12d3-a456-426614174000",
            "account": "acct",
        }
        with patch.object(events, "get_wakeup_hop", return_value=base):
            with self.assertRaisesRegex(ValueError, "research gate"):
                events.get_wakeup_hop_receipt("hop")
        completed = SimpleNamespace(returncode=0, stdout=__import__("json").dumps(base["receipt_json"]))
        with patch.object(events, "get_wakeup_hop", return_value=base):
            self.assertIsNone(events.reconcile_wakeup_hop("hop", runner=lambda *a, **k: completed))
        self.assertFalse(events._prior_hop_research_gate_valid(base, now))

    def test_invalid_legacy_work_item_id_does_not_exempt_implementer_resume(self):
        events = MCPEventsStore(str(self.db), encryption_key=b"t" * 32)
        self.assertIsNone(events._load_research_gate("wi-legacy-invalid"))
        self.assertFalse(events._research_gate_ready_for_implementer(None))

    def test_persistence_rejects_tampered_score_and_missing_skip_proof(self):
        from dataclasses import replace
        valid = self._skip_decision()
        with self.assertRaisesRegex(ResearchGateError, "weighted dimension arithmetic"):
            self.authority.save_research_gate(self.work_item.work_item_id, replace(valid, score=99))
        with self.assertRaisesRegex(ResearchGateError, "classification is inconsistent"):
            self.authority.save_research_gate(self.work_item.work_item_id, replace(valid, skip_conditions={}))
        with self.assertRaisesRegex(ResearchGateError, "override reasons"):
            self.authority.save_research_gate(self.work_item.work_item_id, replace(valid, override_reasons=(DEEP_OVERRIDES["cross_repository"],)))
        with self.assertRaisesRegex(ResearchGateError, "classification is inconsistent"):
            self.authority.save_research_gate(self.work_item.work_item_id, replace(valid, skip_justification="tiny"))

    def test_deep_artifacts_bind_research_id_score_scope_and_dossier_digest(self):
        import json
        from src.session_ops.research_gate import validate_research_artifacts
        scope = self._current_scope()
        decision = classify_research(scores=dict.fromkeys(DIMENSIONS, 5), scope=scope)
        dossier = {"dossier_id": "d-1", **{k: ["verified evidence anchor"] for k in (
            "repository_baselines", "source_anchors", "definitions_callers_dependencies",
            "schema_invariants", "cross_repo_frozen_compatibility",
            "failure_modes_semantic_conflicts", "ranked_options_tradeoffs", "falsifiable_criteria")}}
        dossier["digest"] = hashlib.sha256(json.dumps(dossier, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        brief = {
            "research_id": decision.research_id, "work_item_id": self.work_item.work_item_id,
            "classification": "DEEP_RESEARCH", "score": decision.score,
            "scope_hash": decision.scope_digest,
            "evidence_dossier_ref": f"dossier:{dossier['dossier_id']}:{dossier['digest']}",
            "authority_compatibility_findings": {"status": "compatible", "findings": ["authority boundaries preserved"]},
            "semantic_conflicts": [], "ranked_options_recommendation": [
                {"rank": 1, "option": "Option A", "rationale": "satisfies constraints", "tradeoffs": ["small implementation cost"]}],
            "open_questions": [], "status": "READY",
        }
        self.assertEqual(validate_research_artifacts("DEEP_RESEARCH", evidence_dossier=dossier,
            research_brief=brief, scope_hash=decision.scope_digest,
            work_item_id=self.work_item.work_item_id, decision=decision)[0], "READY")
        persisted = self.authority.save_research_gate(self.work_item.work_item_id, decision,
            evidence_dossier=dossier, research_brief=brief)
        self.assertEqual((persisted["decision_status"], persisted["evidence_dossier_ref"]),
                         ("READY", brief["evidence_dossier_ref"]))
        tampered_briefs = [
            dict(brief, score=decision.score + 1),
            dict(brief, research_id="other"),
            dict(brief, scope_hash="0" * 64),
            dict(brief, evidence_dossier_ref="dossier:other"),
            dict(brief, authority_compatibility_findings={"status": "unknown", "findings": []}),
            dict(brief, ranked_options_recommendation=[{"rank": 1, "option": "x", "rationale": "", "tradeoffs": []}]),
        ]
        for tampered in tampered_briefs:
            self.assertEqual(validate_research_artifacts("DEEP_RESEARCH", evidence_dossier=dossier,
                research_brief=tampered, scope_hash=decision.scope_digest,
                work_item_id=self.work_item.work_item_id, decision=decision)[0], "BLOCKED")

    def test_capability_issue_and_verify_contract(self):
        from src.session_ops.capability import CapabilityAuthoritySnapshot, CapabilityError, issue_capability, verify_capability
        key, now, wi = b"k" * 32, 1_900_000_000, self.work_item.work_item_id
        snap = lambda pid, sid, scope, active=True, prelink=False: CapabilityAuthoritySnapshot(
            principal_id=pid, tenant_id="tenant-1", work_item_id=wi, session_id=sid,
            scope=scope, session_link_active=active, pre_link_session_create=prelink)
        worker_cap = issue_capability(snap("realm:worker-1", "sess-1", "write"), key, ttl_seconds=300, now=now)
        self.assertEqual((worker_cap["role"], worker_cap["operations"], worker_cap["expires_at"]),
                         ("Worker", ["memory.store", "memory.retrieve"], now + 300))
        self.assertEqual((worker_cap["max_spawn_depth"], worker_cap["current_spawn_depth"]), (0, 0))
        verify_capability(worker_cap, key, now=now)
        reviewer_cap = issue_capability(snap("realm:reviewer-1", "sess-pre", "read", False, True),
                                        key, allow_cross_session_retrieve=True, now=now)
        self.assertEqual((reviewer_cap["role"], reviewer_cap["operations"]),
                         ("Reviewer", ["memory.retrieve", "memory.retrieve_cross_session"]))
        verify_capability(reviewer_cap, key, now=now)
        for fn, code in (
            (lambda: issue_capability(snap("realm:worker-1", "sess-pre", "write", False, True), key, now=now), "CAPABILITY_OPERATION_DENIED"),
            (lambda: verify_capability(dict(worker_cap, role="Reviewer"), key, now=now), "CAPABILITY_INVALID"),
            (lambda: verify_capability(worker_cap, key, now=worker_cap["expires_at"]), "CAPABILITY_EXPIRED"),
        ):
            with self.assertRaises(CapabilityError) as err: fn()
            self.assertEqual(err.exception.code, code)


if __name__ == "__main__": unittest.main()
