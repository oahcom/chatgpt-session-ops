"""One-hop session wakeup protocol and DECISION_RECEIPT_V1 validation."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

SCHEMA_VERSION = "wakeup-state.v1"
DECISION_RECEIPT_V1 = "DECISION_RECEIPT_V1"
MAX_CHAIN_DEPTH = 4
DELIVERY_TIMEOUT_SECONDS = 120
RECEIPT_TTL_SECONDS = 900
MAX_ATTEMPTS = 5
RETRY_BACKOFF_SECONDS = (5, 15, 45, 135, 300)
WORK_ITEM_HOURLY_QUOTA = 12
WORK_ITEM_DAILY_QUOTA = 40
GLOBAL_HOURLY_QUOTA = 120
ALLOWED_DECISIONS = frozenset({"CONTINUE", "RETRY", "BLOCK", "FINISH", "ESCALATE"})
STATE_FIELDS = frozenset({
    "schema_version", "wakeup_id", "event_id", "causation_id",
    "event_type", "source_event_type", "created_at", "work_item",
    "execution", "github", "memory", "routing", "decision",
})
RECEIPT_FIELDS = frozenset({
    "wakeup_id", "event_id", "work_item_id", "decision", "reason",
    "next_role", "result_ref", "expected_state",
})


def _canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    )


def idempotency_key(
    source: str, source_event_id: str, work_item_id: str, event_type: str
) -> str:
    if not all(isinstance(v, str) and v for v in (
        source, source_event_id, work_item_id, event_type
    )):
        raise ValueError("idempotency identity fields must be non-empty strings")
    material = "\n".join((source, source_event_id, work_item_id, event_type))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def normalize_event_type(source_event_type: str) -> str:
    mapping = {
        "execution.completed": "job.terminal",
        "execution.failed": "job.terminal",
        "execution.unknown": "execution.unknown",
        "check_suite.completed": "pr.check_completed",
        "review.completed": "review.submitted",
        "chatgpt.job.completed": "job.terminal",
        "chatgpt.job.failed": "job.terminal",
        "chatgpt.job.cancelled": "job.terminal",
        "chatgpt.work_item.completed": "job.terminal",
        "chatgpt.work_item.cancelled": "job.terminal",
    }
    if source_event_type not in mapping:
        raise ValueError("unsupported source event type")
    return mapping[source_event_type]


def build_wakeup_state(
    *,
    wakeup_id: str,
    event_id: str,
    causation_id: str,
    event_type: str,
    source_event_type: str,
    created_at: str,
    work_item: Mapping[str, Any],
    execution: Mapping[str, Any],
    github: Mapping[str, Any],
    memory: Mapping[str, Any],
    routing: Mapping[str, Any],
    decision: Mapping[str, Any],
) -> dict[str, Any]:
    for name, value in (
        ("wakeup_id", wakeup_id), ("event_id", event_id),
        ("causation_id", causation_id), ("event_type", event_type),
        ("source_event_type", source_event_type), ("created_at", created_at),
    ):
        if not isinstance(value, str) or not value:
            raise ValueError(name + " must be a non-empty string")
    try:
        datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("created_at must be an ISO-8601 timestamp") from exc
    if not isinstance(work_item, Mapping) or not isinstance(work_item.get("work_item_id"), str):
        raise ValueError("work_item.work_item_id is required")
    for name, value in (
        ("execution", execution), ("github", github),
        ("memory", memory), ("routing", routing), ("decision", decision),
    ):
        if not isinstance(value, Mapping):
            raise ValueError(name + " must be an object")
    depth = routing.get("chain_depth", 0)
    if type(depth) is not int or not 0 <= depth <= MAX_CHAIN_DEPTH:
        raise ValueError("chain_depth exceeds the one-hop limit")
    result = {
        "schema_version": SCHEMA_VERSION,
        "wakeup_id": wakeup_id,
        "event_id": event_id,
        "causation_id": causation_id,
        "event_type": event_type,
        "source_event_type": source_event_type,
        "created_at": created_at,
        "work_item": dict(work_item),
        "execution": dict(execution),
        "github": dict(github),
        "memory": dict(memory),
        "routing": dict(routing),
        "decision": dict(decision),
    }
    _canonical(result)
    return result


def validate_wakeup_state(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != STATE_FIELDS:
        raise ValueError("wakeup-state.v1 fields do not match schema")
    if value.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported wakeup schema version")
    if not isinstance(value.get("routing"), dict):
        raise ValueError("routing must be an object")
    depth = value["routing"].get("chain_depth", 0)
    if type(depth) is not int or not 0 <= depth <= MAX_CHAIN_DEPTH:
        raise ValueError("chain_depth exceeds the one-hop limit")
    if not isinstance(value.get("work_item"), dict) or not value["work_item"].get("work_item_id"):
        raise ValueError("work_item_id is required")
    _canonical(value)
    return value


def build_transport_input(
    payload: Mapping[str, Any],
    *,
    work_item_id: str,
    account: str,
    target_role: str,
) -> dict[str, Any]:
    state = validate_wakeup_state(dict(payload))
    if not isinstance(work_item_id, str) or not work_item_id:
        raise ValueError("work_item_id is required")
    if state["work_item"]["work_item_id"] != work_item_id:
        raise ValueError("work_item_id does not match wakeup state")
    if not isinstance(account, str) or not account:
        raise ValueError("account is required")
    if not isinstance(target_role, str) or not target_role:
        raise ValueError("target_role is required")
    message = _canonical(state)
    return {
        "account": account,
        "new_session": True,
        "message": message,
        "event_id": state["event_id"],
        "work_item_id": work_item_id,
        "target_role": target_role,
        "wakeup_id": state["wakeup_id"],
    }


def parse_decision_receipt(
    value: Any,
    *,
    expected_wakeup_id: str,
    expected_event_id: str,
    expected_work_item_id: str,
) -> dict[str, Any]:
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("receipt is not UTF-8") from exc
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise ValueError("receipt is not valid JSON") from exc
    if not isinstance(value, dict) or set(value) != RECEIPT_FIELDS:
        raise ValueError("DECISION_RECEIPT_V1 fields do not match schema")
    if value.get("wakeup_id") != expected_wakeup_id:
        raise ValueError("receipt wakeup_id does not match request")
    if value.get("event_id") != expected_event_id:
        raise ValueError("receipt event_id does not match request")
    if value.get("work_item_id") != expected_work_item_id:
        raise ValueError("receipt work_item_id does not match request")
    if value.get("decision") not in ALLOWED_DECISIONS:
        raise ValueError("receipt decision is invalid")
    for field in ("reason", "next_role", "result_ref", "expected_state"):
        item = value[field]
        if item is not None and not isinstance(item, str):
            raise ValueError("receipt %s must be a string or null" % field)
    if not isinstance(value["reason"], str) or not value["reason"]:
        raise ValueError("receipt reason is required")
    if value["decision"] in ("CONTINUE", "RETRY", "ESCALATE"):
        if not isinstance(value["next_role"], str) or not value["next_role"]:
            raise ValueError("receipt next_role is required for this decision")
    elif value["next_role"] is not None:
        raise ValueError("receipt next_role must be null for terminal decisions")
    _canonical(value)
    return value


def _run_session_transport(transport_input: Mapping[str, Any]) -> Any:
    command = [
        sys.executable, "scripts/chatgpt_send.py", "--new",
        "--account", str(transport_input["account"]),
    ]
    completed = subprocess.run(
        command,
        input=_canonical(dict(transport_input)),
        text=True,
        capture_output=True,
        timeout=DELIVERY_TIMEOUT_SECONDS,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError("session wakeup transport failed")
    return completed.stdout


def send_session_wakeup(
    payload: Mapping[str, Any],
    *,
    work_item_id: str,
    account: str,
    target_role: str,
    transport: Callable[[Mapping[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    state = validate_wakeup_state(dict(payload))
    transport_input = build_transport_input(
        state,
        work_item_id=work_item_id,
        account=account,
        target_role=target_role,
    )
    response = (transport or _run_session_transport)(transport_input)
    return parse_decision_receipt(
        response,
        expected_wakeup_id=state["wakeup_id"],
        expected_event_id=state["event_id"],
        expected_work_item_id=work_item_id,
    )
