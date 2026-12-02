"""Additive, persisted Research-First stage gate for WorkItems.

Research readiness is workflow evidence only; it never grants SO authority.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

DIMENSIONS = ("difficulty", "uncertainty", "authority_impact", "cross_repository_impact", "security_data_integrity_risk", "concurrency_state_machine_complexity")
WEIGHTS = dict(zip(DIMENSIONS, (4, 4, 5, 3, 5, 3)))
CLASSIFICATIONS = ("SKIP_RESEARCH", "LIGHT_RESEARCH", "DEEP_RESEARCH")
DEEP_OVERRIDES = {
    "frozen_contract_v2_3": "Frozen Contract v2.3 boundary impact",
    "authority_or_lifecycle": "authority or lifecycle impact",
    "cross_repository": "cross-repository impact",
    "schema_or_transaction": "schema, migration, trigger, or transaction impact",
    "security_or_provenance": "security, provenance, or trust-boundary impact",
    "concurrency_or_state_machine": "concurrency, replay, deduplication, or state-machine impact",
    "semantic_conflict": "conflicting specifications or semantics",
    "ambiguous_difficulty_or_uncertainty": "ambiguous difficulty or uncertainty",
}

class ResearchGateError(ValueError):
    pass

@dataclass(frozen=True)
class ResearchDecision:
    classification: str
    score: int
    scores: dict[str, int]
    override_reasons: tuple[str, ...]
    scope_digest: str
    skip_justification: str | None
    skip_conditions: dict[str, bool]
    override_flags: dict[str, bool]

    @property
    def research_id(self) -> str:
        identity = {
            "classification": self.classification,
            "score": self.score,
            "scores": self.scores,
            "override_reasons": list(self.override_reasons),
            "scope_digest": self.scope_digest,
            "skip_conditions": self.skip_conditions,
            "skip_justification": self.skip_justification,
            "override_flags": self.override_flags,
        }
        encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        return "research_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def scope_digest(scope: Any) -> str:
    try:
        encoded = json.dumps(scope, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ResearchGateError("scope must be canonical JSON data") from exc
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def classify_research(*, scores: Mapping[str, int], scope: Any, overrides: Mapping[str, bool] | None = None, skip_conditions: Mapping[str, bool] | None = None, skip_justification: str | None = None) -> ResearchDecision:
    if type(scores) is not dict or set(scores) != set(DIMENSIONS):
        raise ResearchGateError("all six research dimensions are required")
    clean = {}
    for key in DIMENSIONS:
        value = scores[key]
        if type(value) is not int or not 0 <= value <= 5:
            raise ResearchGateError("research dimension scores must be integers from 0 to 5")
        clean[key] = value
    score = sum(clean[k] * WEIGHTS[k] for k in DIMENSIONS)
    active = overrides or {}
    if type(active) is not dict or set(active) - set(DEEP_OVERRIDES) or any(type(v) is not bool for v in active.values()):
        raise ResearchGateError("override flags are malformed")
    reasons = tuple(DEEP_OVERRIDES[k] for k in DEEP_OVERRIDES if active.get(k, False))
    if reasons or score >= 45:
        classification = "DEEP_RESEARCH"
    elif score >= 20:
        classification = "LIGHT_RESEARCH"
    else:
        conditions = skip_conditions or {}
        required = {"mechanical_trivial", "single_module", "zero_schema_authority_cross_repo", "no_concurrency_semantics", "contracts_symbols_callers_verified", "no_unresolved_assumptions"}
        if type(conditions) is not dict or set(conditions) != required or any(v is not True for v in conditions.values()) or type(skip_justification) is not str or not skip_justification.strip():
            classification = "LIGHT_RESEARCH"
        else:
            classification = "SKIP_RESEARCH"
    return ResearchDecision(
        classification, score, clean, reasons, scope_digest(scope),
        skip_justification if classification == "SKIP_RESEARCH" else None,
        dict(skip_conditions or {}), dict(active),
    )


def validate_research_decision(decision: ResearchDecision) -> None:
    """Recompute every derived field at the persistence trust boundary."""
    if type(decision) is not ResearchDecision:
        raise ResearchGateError("research decision must be a ResearchDecision")
    if type(decision.scores) is not dict or set(decision.scores) != set(DIMENSIONS):
        raise ResearchGateError("all six research dimension scores are required")
    if any(type(decision.scores[key]) is not int or not 0 <= decision.scores[key] <= 5 for key in DIMENSIONS):
        raise ResearchGateError("research dimension scores must be integers from 0 to 5")
    expected_score = sum(decision.scores[key] * WEIGHTS[key] for key in DIMENSIONS)
    if type(decision.score) is not int or decision.score != expected_score:
        raise ResearchGateError("research score does not match weighted dimension arithmetic")
    if type(decision.override_flags) is not dict or set(decision.override_flags) - set(DEEP_OVERRIDES) or any(type(v) is not bool for v in decision.override_flags.values()):
        raise ResearchGateError("research override flags are malformed")
    expected_reasons = tuple(DEEP_OVERRIDES[key] for key in DEEP_OVERRIDES if decision.override_flags.get(key, False))
    if type(decision.override_reasons) is not tuple or decision.override_reasons != expected_reasons:
        raise ResearchGateError("research override reasons do not match the asserted override flags")
    required_skip = {
        "mechanical_trivial", "single_module", "zero_schema_authority_cross_repo",
        "no_concurrency_semantics", "contracts_symbols_callers_verified",
        "no_unresolved_assumptions",
    }
    if type(decision.skip_conditions) is not dict or set(decision.skip_conditions) - required_skip or any(type(v) is not bool for v in decision.skip_conditions.values()):
        raise ResearchGateError("skip condition evidence is malformed")
    all_skip = set(decision.skip_conditions) == required_skip and all(decision.skip_conditions.values())
    if decision.override_reasons or expected_score >= 45:
        expected_classification = "DEEP_RESEARCH"
    elif expected_score >= 20:
        expected_classification = "LIGHT_RESEARCH"
    elif all_skip and type(decision.skip_justification) is str and len(decision.skip_justification.strip()) >= 12:
        expected_classification = "SKIP_RESEARCH"
    else:
        expected_classification = "LIGHT_RESEARCH"
    if decision.classification != expected_classification:
        raise ResearchGateError("research classification is inconsistent with scores, overrides, or skip proof")
    if expected_classification == "SKIP_RESEARCH" and (not all_skip or type(decision.skip_justification) is not str or len(decision.skip_justification.strip()) < 12):
        raise ResearchGateError("SKIP_RESEARCH requires all six conditions and concrete justification")
    if expected_classification != "SKIP_RESEARCH" and decision.skip_justification is not None:
        raise ResearchGateError("skip justification is only valid for SKIP_RESEARCH")
    if type(decision.scope_digest) is not str or len(decision.scope_digest) != 64 or any(c not in "0123456789abcdef" for c in decision.scope_digest):
        raise ResearchGateError("scope digest must be a lowercase SHA-256 digest")


def validate_research_artifacts(classification: str, *, evidence_dossier: Mapping[str, Any] | None, research_brief: Mapping[str, Any] | None, scope_hash: str, work_item_id: str, decision: ResearchDecision | None = None) -> tuple[str, str | None, str | None]:
    if classification not in CLASSIFICATIONS:
        raise ResearchGateError("unknown research classification")
    if classification == "SKIP_RESEARCH":
        return "READY", None, json.dumps({"status": "READY", "justification": "skip conditions verified"}, sort_keys=True)
    if classification == "LIGHT_RESEARCH":
        if not isinstance(research_brief, Mapping) or not research_brief.get("bounded_evidence_summary"):
            return "BLOCKED", None, json.dumps(dict(research_brief or {}), sort_keys=True)
        return "READY", None, json.dumps(dict(research_brief), sort_keys=True)
    dossier_fields = {"repository_baselines", "source_anchors", "definitions_callers_dependencies", "schema_invariants", "cross_repo_frozen_compatibility", "failure_modes_semantic_conflicts", "ranked_options_tradeoffs", "falsifiable_criteria"}
    if not isinstance(evidence_dossier, Mapping) or dossier_fields - set(evidence_dossier):
        return "BLOCKED", None, json.dumps(dict(research_brief or {}), sort_keys=True)
    if any(not _substantive(evidence_dossier.get(k)) for k in dossier_fields):
        return "BLOCKED", None, json.dumps(dict(research_brief or {}), sort_keys=True)
    if not isinstance(research_brief, Mapping) or decision is None:
        return "BLOCKED", None, None
    required = {"research_id", "work_item_id", "classification", "score", "scope_hash", "evidence_dossier_ref", "authority_compatibility_findings", "semantic_conflicts", "ranked_options_recommendation", "open_questions", "status"}
    if required - set(research_brief) or research_brief.get("work_item_id") != work_item_id or research_brief.get("classification") != classification or research_brief.get("status") != "READY" or research_brief.get("semantic_conflicts") or research_brief.get("open_questions"):
        return "BLOCKED", None, json.dumps(dict(research_brief), sort_keys=True)
    if (scope_hash != decision.scope_digest or type(research_brief.get("score")) is not int
            or research_brief.get("score") != decision.score
            or type(research_brief.get("research_id")) is not str
            or research_brief.get("research_id") != decision.research_id
            or type(research_brief.get("scope_hash")) is not str
            or research_brief.get("scope_hash") != scope_hash):
        return "BLOCKED", None, json.dumps(dict(research_brief), sort_keys=True)
    authority_findings = research_brief.get("authority_compatibility_findings")
    if not isinstance(authority_findings, Mapping) or authority_findings.get("status") not in {"compatible", "verified"} or not _substantive(authority_findings.get("findings")):
        return "BLOCKED", None, json.dumps(dict(research_brief), sort_keys=True)
    recommendation = research_brief.get("ranked_options_recommendation")
    if not isinstance(recommendation, list) or not recommendation:
        return "BLOCKED", None, json.dumps(dict(research_brief), sort_keys=True)
    for rank, option in enumerate(recommendation, 1):
        if not isinstance(option, Mapping) or type(option.get("rank")) is not int or option.get("rank") != rank or not _substantive(option.get("option")) or not _substantive(option.get("rationale")) or not _substantive(option.get("tradeoffs")):
            return "BLOCKED", None, json.dumps(dict(research_brief), sort_keys=True)
    dossier_id = evidence_dossier.get("dossier_id")
    dossier_digest = evidence_dossier.get("digest")
    if type(dossier_id) is not str or not _substantive(dossier_id) or type(dossier_digest) is not str or len(dossier_digest) != 64 or any(c not in "0123456789abcdef" for c in dossier_digest):
        return "BLOCKED", None, json.dumps(dict(research_brief), sort_keys=True)
    digest_payload = {key: value for key, value in evidence_dossier.items() if key != "digest"}
    actual_digest = hashlib.sha256(json.dumps(digest_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
    if actual_digest != dossier_digest:
        return "BLOCKED", None, json.dumps(dict(research_brief), sort_keys=True)
    ref = research_brief.get("evidence_dossier_ref")
    expected_ref = f"dossier:{dossier_id}:{dossier_digest}"
    if ref != expected_ref:
        return "BLOCKED", None, json.dumps(dict(research_brief), sort_keys=True)
    return "READY", ref, json.dumps(dict(research_brief), sort_keys=True)


def _substantive(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip()) and len(value.strip()) >= 3
    if isinstance(value, Mapping):
        return bool(value) and all(_substantive(k) and _substantive(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return bool(value) and all(_substantive(item) for item in value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return True
    return False
