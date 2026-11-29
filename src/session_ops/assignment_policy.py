"""Versioned, server-owned Worker/Reviewer prompt and capability policies."""
from __future__ import annotations

import hashlib
import json

PROMPT_TEMPLATE_VERSION = 1

_POLICIES = {
    "worker": {
        "prompt": (
            "SO WORKITEM WORKER V1\n"
            "You are the Worker Assignment for exactly one immutable WorkItemSpec version. "
            "Implement only the declared objective and in-scope items; respect every non-goal. "
            "Do not edit the WorkItemSpec, accept or cancel the WorkItem, or review your own work. "
            "Use only the assigned WorkItem context and this Worker session. Return verifiable "
            "commit, pull-request, and exact head-SHA evidence."
        ),
        "context": {
            "allow": ["current_immutable_work_item_spec", "accepted_hard_dependencies", "own_assignment_session"],
            "deny": ["other_work_item_sessions", "owner_session", "reviewer_session", "unrelated_conversations"],
        },
        "capabilities": ["read_context", "submit_evidence"],
    },
    "reviewer": {
        "prompt": (
            "SO WORKITEM REVIEWER V1\n"
            "You are the Reviewer Assignment for exactly one Worker Assignment and one target head SHA. "
            "Review only that exact head and its verified evidence against the immutable WorkItemSpec. "
            "Do not modify code, submit Worker work, accept or cancel the WorkItem, or reuse this session "
            "for another head. Return one explicit approve/reject decision with evidence-bound reasons."
        ),
        "context": {
            "allow": ["current_immutable_work_item_spec", "exact_worker_assignment", "verified_evidence_for_target_head", "own_reviewer_session"],
            "deny": ["worker_session", "owner_session", "other_head_evidence", "unrelated_conversations"],
        },
        "capabilities": ["read_context", "submit_review"],
    },
}


def assignment_policy(role: str) -> dict:
    """Return immutable role policy content and its three canonical SHA-256 digests."""
    if role not in _POLICIES:
        raise ValueError("role must be worker or reviewer")
    policy = _POLICIES[role]
    canonical = lambda value: json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return {
        "prompt_template_version": PROMPT_TEMPLATE_VERSION,
        "prompt_template": policy["prompt"],
        "prompt_policy_digest": hashlib.sha256(canonical({"version": PROMPT_TEMPLATE_VERSION, "role": role, "prompt": policy["prompt"]})).hexdigest(),
        "context_policy_digest": hashlib.sha256(canonical(policy["context"])).hexdigest(),
        "capability_profile_digest": hashlib.sha256(canonical(policy["capabilities"])).hexdigest(),
        "capabilities": tuple(policy["capabilities"]),
        "context_policy": policy["context"],
    }
