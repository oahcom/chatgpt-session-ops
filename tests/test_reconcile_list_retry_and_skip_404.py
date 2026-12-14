"""Unit tests for session.create reconciliation list-incomplete retry and 404 candidate skipping."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.chatgpt_send import (
    ChatGPTAPIModelsReplyMixin,
    WorkItemSubmitEvidenceError,
    reconcile_session_create,
)

CONV_DELETED = "6b157d14-ee38-83e8-8141-b09f58c3c188"
CONV_VALID = "6b157d14-ee38-83e8-8141-b09f58c3c199"
USER_MSG_ID = "11111111-1111-4111-8111-111111111111"
ASST_MSG_ID = "22222222-2222-4222-8222-222222222222"
PROMPT_TEXT = "Verify reconcile list retry and skip 404 behavior"
REPLY_TEXT = "Verified terminal assistant reply."
SUBMITTED_AT = "2026-12-14T04:00:00Z"


def _make_mapping_body(prompt: str = PROMPT_TEXT, reply: str = REPLY_TEXT) -> str:
    return json.dumps(
        {
            "conversation_id": CONV_VALID,
            "mapping": {
                "root": {"id": "root", "parent": None, "children": [USER_MSG_ID]},
                USER_MSG_ID: {
                    "id": USER_MSG_ID,
                    "parent": "root",
                    "children": [ASST_MSG_ID],
                    "message": {
                        "id": USER_MSG_ID,
                        "author": {"role": "user"},
                        "content": {"content_type": "text", "parts": [prompt]},
                    },
                },
                ASST_MSG_ID: {
                    "id": ASST_MSG_ID,
                    "parent": USER_MSG_ID,
                    "children": [],
                    "message": {
                        "id": ASST_MSG_ID,
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "content": {"content_type": "text", "parts": [reply]},
                    },
                },
            }
        }
    )


class _FakeAPI:
    def __init__(self, tmp_path: Path, list_responses=None, get_responses=None, account: str = "acct1"):
        self.tmp_path = tmp_path
        self.base_dir = str(tmp_path)
        self.account = account
        self._list_responses = list(list_responses or [])
        self._get_responses = dict(get_responses or {})
        self.list_calls = 0
        self.get_calls: list[str] = []
        self.last_failure_retry_after = None

    def list_conversations(self, **kwargs):
        self.list_calls += 1
        idx = min(self.list_calls - 1, len(self._list_responses) - 1)
        return self._list_responses[idx]

    def req(self, method: str, url: str, **kwargs):
        assert method == "GET"
        conv_id = url.rsplit("/", 1)[-1]
        self.get_calls.append(conv_id)
        resp = self._get_responses[conv_id]
        if callable(resp):
            return resp()
        return resp

    def harvest_mapping_checked(self, raw_body: str):
        data = json.loads(raw_body)
        for node in data.get("mapping", {}).values():
            msg = node.get("message") or {}
            if (msg.get("author") or {}).get("role") == "assistant":
                parts = (msg.get("content") or {}).get("parts") or []
                return ("".join(parts), True)
        return ("", False)

    save_reply = ChatGPTAPIModelsReplyMixin.save_reply


def _call_reconcile(api: _FakeAPI, tmp_path: Path, *, conversation_id=None):
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text(PROMPT_TEXT, encoding="utf-8")
    kwargs = {
        "prompt_file": str(prompt_file),
        "prompt_text": PROMPT_TEXT,
        "user_message_id": USER_MSG_ID,
        "submitted_at": SUBMITTED_AT,
        "conversation_id": conversation_id,
        "candidate_pacing_seconds": 0.0,
    }
    if "prompt_sha256" in ['api', 'prompt_file', 'prompt_text', 'user_message_id', 'submitted_at', 'conversation_id', 'archive_key', 'retry_429', 'max_probe_seconds', 'candidate_pacing_seconds', 'lease_guard']:
        kwargs["prompt_sha256"] = hashlib.sha256(PROMPT_TEXT.encode("utf-8")).hexdigest()
    with patch("time.sleep", return_value=None):
        return reconcile_session_create(api, **kwargs)


def test_list_status_200_with_detail_retries_and_succeeds(tmp_path: Path, caplog):
    api = _FakeAPI(
        tmp_path,
        list_responses=[
            ([{"id": CONV_VALID, "updated": SUBMITTED_AT}], 200, "page_limit_reached"),
            ([{"id": CONV_VALID, "updated": SUBMITTED_AT}], 200, ""),
        ],
        get_responses={CONV_VALID: (200, _make_mapping_body())},
    )
    with caplog.at_level(logging.WARNING):
        result = _call_reconcile(api, tmp_path)

    assert api.list_calls == 2
    assert result["conversation_id"] == CONV_VALID
    assert result["reply_state"] == "captured"
    assert "session_create_reconcile_list_incomplete_retry" in caplog.text


def test_list_status_200_with_detail_exhausted_fails_closed(tmp_path: Path):
    api = _FakeAPI(
        tmp_path,
        list_responses=[
            ([{"id": CONV_VALID, "updated": SUBMITTED_AT}], 200, "truncated_timeout"),
        ],
        get_responses={},
    )
    with pytest.raises(WorkItemSubmitEvidenceError) as exc_info:
        _call_reconcile(api, tmp_path)

    assert api.list_calls == 4
    assert exc_info.value.code == "OUTCOME_UNKNOWN"
    assert "conversation list is incomplete" in str(exc_info.value)
    assert exc_info.value.status == 200


def test_candidate_404_is_skipped_and_next_candidate_succeeds(tmp_path: Path, caplog):
    api = _FakeAPI(
        tmp_path,
        list_responses=[
            (
                [
                    {"id": CONV_DELETED, "updated": SUBMITTED_AT},
                    {"id": CONV_VALID, "updated": SUBMITTED_AT},
                ],
                200,
                "",
            )
        ],
        get_responses={
            CONV_DELETED: (404, '{"detail":"Not found"}'),
            CONV_VALID: (200, _make_mapping_body()),
        },
    )
    with caplog.at_level(logging.WARNING):
        result = _call_reconcile(api, tmp_path)

    assert api.get_calls == [CONV_DELETED, CONV_VALID]
    assert result["conversation_id"] == CONV_VALID
    assert result["reply_state"] == "captured"
    assert "session_create_reconcile_skip_deleted_candidate" in caplog.text


def test_candidate_non_404_error_still_fails_closed(tmp_path: Path):
    api = _FakeAPI(
        tmp_path,
        list_responses=[
            (
                [
                    {"id": CONV_DELETED, "updated": SUBMITTED_AT},
                    {"id": CONV_VALID, "updated": SUBMITTED_AT},
                ],
                200,
                "",
            )
        ],
        get_responses={
            CONV_DELETED: (502, "bad gateway"),
            CONV_VALID: (200, _make_mapping_body()),
        },
    )
    with pytest.raises(WorkItemSubmitEvidenceError) as exc_info:
        _call_reconcile(api, tmp_path)

    assert exc_info.value.code == "OUTCOME_UNKNOWN"
    assert "candidate conversation GET failed" in str(exc_info.value)
    assert exc_info.value.status == 502


def test_pinned_conversation_id_404_still_fails_closed(tmp_path: Path):
    api = _FakeAPI(
        tmp_path,
        list_responses=[],
        get_responses={CONV_DELETED: (404, '{"detail":"Not found"}')},
    )
    with pytest.raises(WorkItemSubmitEvidenceError) as exc_info:
        _call_reconcile(api, tmp_path, conversation_id=CONV_DELETED)

    assert exc_info.value.code == "OUTCOME_UNKNOWN"
    assert "candidate conversation GET failed" in str(exc_info.value)
    assert exc_info.value.status == 404
