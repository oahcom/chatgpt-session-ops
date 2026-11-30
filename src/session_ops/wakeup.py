"""One-hop session wakeup protocol and DECISION_RECEIPT_V1 validation."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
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

NEW_CONV_RE = re.compile(
    r"^NEW_CONV ([0-9a-fA-F-]{36}) account=(\S+)$", re.MULTILINE
)
SAVED_REPLY_RE = re.compile(
    r"^saved reply -> (.+) \((\d+) chars\)$", re.MULTILINE
)
SEND_STATUS_RE = re.compile(r"^SEND .+ -> (\d{3})\b", re.MULTILINE)

class TransportFailure(Exception):
    """Classified transport failure; retryable controls delivery disposition."""

    def __init__(self, code: str, message: str, retryable: bool):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


FAIL_AUTH_INVALID = "AUTH_INVALID"
FAIL_POW_RISK = "POW_RISK"
FAIL_RATE_LIMIT = "RATE_LIMIT"
FAIL_CONTENT_TOO_LARGE = "CONTENT_TOO_LARGE"
FAIL_TIMEOUT = "TIMEOUT"
FAIL_ARCHIVE_MISSING = "ARCHIVE_MISSING"
FAIL_RECEIPT_INVALID = "RECEIPT_INVALID"
FAIL_TRUNCATED = "TRUNCATED"
FAIL_IN_FLIGHT = "IN_FLIGHT"
FAIL_NOT_SENT = "NOT_SENT"
FAIL_UNKNOWN = "UNKNOWN"

def _canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    )


def idempotency_key(source, source_event_id, work_item_id, event_type):
    if not all(isinstance(v, str) and v for v in (
        source, source_event_id, work_item_id, event_type
    )):
        raise ValueError("idempotency identity fields must be non-empty strings")
    return hashlib.sha256(
        "\n".join((source, source_event_id, work_item_id, event_type)).encode("utf-8")
    ).hexdigest()


def normalize_event_type(source_event_type):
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
    *, wakeup_id, event_id, causation_id, event_type, source_event_type,
    created_at, work_item, execution, github, memory, routing, decision,
):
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
    if not isinstance(work_item, Mapping) or not isinstance(
        work_item.get("work_item_id"), str
    ):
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


def validate_wakeup_state(value):
    if not isinstance(value, dict) or set(value) != STATE_FIELDS:
        raise ValueError("wakeup-state.v1 fields do not match schema")
    if value.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported wakeup schema version")
    if not isinstance(value.get("routing"), dict):
        raise ValueError("routing must be an object")
    depth = value["routing"].get("chain_depth", 0)
    if type(depth) is not int or not 0 <= depth <= MAX_CHAIN_DEPTH:
        raise ValueError("chain_depth exceeds the one-hop limit")
    if not isinstance(value.get("work_item"), dict) or not value["work_item"].get(
        "work_item_id"
    ):
        raise ValueError("work_item_id is required")
    _canonical(value)
    return value


def build_transport_input(payload, *, work_item_id, account, target_role):
    state = validate_wakeup_state(dict(payload))
    if not isinstance(work_item_id, str) or not work_item_id:
        raise ValueError("work_item_id is required")
    if state["work_item"]["work_item_id"] != work_item_id:
        raise ValueError("work_item_id does not match wakeup state")
    if not isinstance(account, str) or not account:
        raise ValueError("account is required")
    if not isinstance(target_role, str) or not target_role:
        raise ValueError("target_role is required")
    return {
        "account": account,
        "new_session": True,
        "message": _canonical(state),
        "event_id": state["event_id"],
        "work_item_id": work_item_id,
        "target_role": target_role,
        "wakeup_id": state["wakeup_id"],
    }


def parse_decision_receipt(
    value, *, expected_wakeup_id, expected_event_id, expected_work_item_id,
):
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
        if value[field] is not None and not isinstance(value[field], str):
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


def classify_send_failure(stdout, returncode, verdict=None):
    """Map CLI evidence to an explicit delivery disposition."""
    status_match = SEND_STATUS_RE.search(stdout)
    status = int(status_match.group(1)) if status_match else None

    if status == 401:
        return TransportFailure(FAIL_AUTH_INVALID, "account authentication expired", False)
    if status == 403:
        return TransportFailure(FAIL_POW_RISK, "PoW or risk rejection", True)
    if status == 429:
        return TransportFailure(FAIL_RATE_LIMIT, "account rate limited", True)
    if status == 413:
        return TransportFailure(FAIL_CONTENT_TOO_LARGE, "request content too large", False)

    if verdict == "TRUNCATED" or "SEND_TRUNCATED" in stdout:
        return TransportFailure(FAIL_TRUNCATED, "send response was truncated", True)
    if verdict == "IN_FLIGHT":
        return TransportFailure(FAIL_IN_FLIGHT, "send remains in flight", True)
    if verdict == "NOT_SENT":
        return TransportFailure(FAIL_NOT_SENT, "send was not submitted", True)
    if status == 200 and returncode == 0:
        return None
    return TransportFailure(FAIL_UNKNOWN, "session transport failed", True)


def _run_session_transport(
    transport_input, *, runner=subprocess.run, reply_reader=None,
    artifact_dir: str | Path | None = None,
):
    """Send one prompt through the real CLI and read its archived assistant reply."""
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts" / "chatgpt_send.py"
    prompt_dir = root / "scripts"
    replies_dir = prompt_dir / "replies"

    message = str(transport_input["message"]).replace("\r\n", "\n").replace("\r", "\n")
    if not message.endswith("\n"):
        message += "\n"

    if artifact_dir is None:
        temp_context = tempfile.TemporaryDirectory(prefix="session-wakeup-")
        temp_dir = Path(temp_context.name)
    else:
        temp_dir = Path(artifact_dir)
        temp_dir.mkdir(parents=True, exist_ok=True)
        temp_context = None
    try:
        prompt = temp_dir / "wakeup.txt"
        log = temp_dir / "send.log"
        prompt.write_bytes(message.encode("utf-8"))

        command = [
            sys.executable, str(script),
            "--account", str(transport_input["account"]),
            "--new", str(prompt),
        ]
        try:
            completed = runner(
                command, cwd=str(root), text=True,
                capture_output=True, timeout=DELIVERY_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            output = exc.stdout or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", "replace")
            raise TransportFailure(
                FAIL_TIMEOUT, "session send exceeded transport timeout", True
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise TransportFailure(FAIL_UNKNOWN, "cannot start session CLI", True) from exc

        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        log.write_text(stdout + "\n" + stderr, encoding="utf-8", newline="\n")

        verdict = None
        try:
            checked = runner(
                [
                    sys.executable, str(script),
                    "--check-send-log", str(log),
                    "--prompt", str(prompt),
                ],
                cwd=str(root), text=True, capture_output=True,
                timeout=30, check=False,
            )
            check_text = (checked.stdout or "") + "\n" + (checked.stderr or "")
            if isinstance(check_text, bytes):
                check_text = check_text.decode("utf-8", "replace")
            match = re.search(
                r'"verdict"\s*:\s*"(SENT|TRUNCATED|IN_FLIGHT|NOT_SENT)"',
                check_text,
            )
            if match:
                verdict = match.group(1)
        except (OSError, subprocess.SubprocessError):
            pass

        failure = classify_send_failure(stdout, completed.returncode, verdict)
        if failure is not None:
            raise failure

        conv_match = NEW_CONV_RE.search(stdout)
        if conv_match is None:
            raise TransportFailure(
                FAIL_ARCHIVE_MISSING, "successful send has no NEW_CONV identity", True
            )
        conversation_id = conv_match.group(1)

        saved_match = SAVED_REPLY_RE.search(stdout)
        if saved_match is None:
            raise TransportFailure(
                FAIL_ARCHIVE_MISSING, "successful send has no saved reply", True
            )

        relative = Path(saved_match.group(1))
        if relative.is_absolute() or ".." in relative.parts:
            raise TransportFailure(
                FAIL_ARCHIVE_MISSING, "saved reply path is not trusted", False
            )
        reply_path = replies_dir / relative.name

        try:
            if reply_reader is None:
                reply = reply_path.read_bytes()
            else:
                reply = reply_reader(reply_path)
        except (OSError, FileNotFoundError) as exc:
            raise TransportFailure(
                FAIL_ARCHIVE_MISSING, "saved reply file is missing", True
            ) from exc

        return conversation_id, reply
    finally:
        if temp_context is not None:
            temp_context.cleanup()


def send_session_wakeup(
    payload, *, work_item_id, account, target_role,
    transport: Callable[[Mapping[str, Any]], Any] | None = None,
    runner=subprocess.run, reply_reader=None,
    artifact_dir: str | Path | None = None,
):
    state = validate_wakeup_state(dict(payload))
    request = build_transport_input(
        state, work_item_id=work_item_id,
        account=account, target_role=target_role,
    )

    if transport is not None:
        response = transport(request)
    else:
        _conversation_id, response = _run_session_transport(
            request, runner=runner, reply_reader=reply_reader,
            artifact_dir=artifact_dir,
        )

    try:
        return parse_decision_receipt(
            response,
            expected_wakeup_id=state["wakeup_id"],
            expected_event_id=state["event_id"],
            expected_work_item_id=work_item_id,
        )
    except (ValueError, TypeError) as exc:
        raise TransportFailure(
            FAIL_RECEIPT_INVALID, "assistant reply has no valid matching decision receipt", False
        ) from exc
