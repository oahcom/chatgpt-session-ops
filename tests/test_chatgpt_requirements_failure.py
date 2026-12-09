"""Requirements preflight failures must preserve status and POST certainty."""
from __future__ import annotations

import json
import sqlite3
import pytest
from unittest import mock

from scripts import chatgpt_send as sender
from tests.test_chatgpt_direct_client import make_client


class RequirementsFailureAPI:
    account = "acct1"
    is_anon = False

    def __init__(self, status, body="", *, failure_status=None, retry_after=5):
        self.status = status
        self.body = body
        self.failure_status = failure_status
        self.last_status = 0
        self.last_body = ""
        self.last_headers = {}
        self.last_requirements_failure = None
        self.send_calls = 0
        self.repair_calls = 0
        self.requirements_calls = 0
        self.retry_after = retry_after
        self.retry_after_calls = 0

    def requirements(self):
        self.requirements_calls += 1
        self.last_status = self.status
        self.last_body = self.body
        self.last_headers = {}
        self.last_requirements_failure = {
            "status": self.failure_status if self.failure_status is not None else self.status,
            "kind": "http_status",
        }
        return None, None

    def classify_failure(self, status, body):
        if status == 0 or (body or "").startswith("EXC"):
            return "proxy"
        if status == 401:
            return "auth"
        if status == 429:
            return "ratelimit"
        if status == 403 and ("Unusual activity" in (body or "") or (body or "").lstrip().startswith("<html")):
            return "risk"
        return "other"

    def repair_proxy(self):
        self.repair_calls += 1

    def _retry_after(self, default, body=None):
        self.retry_after_calls += 1
        return self.retry_after

    def send(self, *args, **kwargs):
        self.send_calls += 1
        raise AssertionError("conversation POST must not run after requirements failure")


def test_worker_send_does_not_sleep_on_conversation_history_429():
    class StopBeforePost(Exception):
        pass

    class TailRateLimitedAPI:
        account = "acct1"
        is_anon = False

        def __init__(self):
            self.tail_calls = 0
            self.parent_message_id = "not-called"

        def live_tail_once(self, conv_id, timeout=90):
            self.tail_calls += 1
            return None, None, 429, '{"message":"rate limited"}'

        def live_tail(self, *args, **kwargs):
            raise AssertionError("durable worker must not call the sleeping live_tail retry path")

        def classify_failure(self, status, body):
            return "ratelimit"

        def cached_tail(self, conv_id):
            return None

        def requirements(self):
            return "requirements-token", "proof-token"

        def send(self, conv_id, text, parent_message_id, *args, **kwargs):
            self.parent_message_id = parent_message_id
            raise StopBeforePost()

    api = TailRateLimitedAPI()
    with mock.patch.object(sender.time, "sleep") as sleep:
        try:
            sender._send_prompt_impl(
                api, "existing-conversation", "prompt.md",
                new_chat=False, thinking=False, text="prompt",
            )
        except StopBeforePost:
            pass
        else:
            raise AssertionError("test send sentinel did not fire")

    assert api.tail_calls == 1
    assert api.parent_message_id is None
    sleep.assert_not_called()


def test_requirements_retains_authoritative_http_status():
    api = object.__new__(sender.ChatGPTAPI)
    api.req = mock.Mock(return_value=(429, "rate limited"))

    assert api.requirements() == (None, None)
    assert api.last_requirements_failure == {"status": 429, "kind": "http_status"}


def test_requirements_invalid_200_body_is_not_reported_as_success():
    api = object.__new__(sender.ChatGPTAPI)
    api.req = mock.Mock(return_value=(200, "{}"))

    assert api.requirements() == (None, None)
    assert api.last_requirements_failure == {"status": 502, "kind": "missing_token"}


def test_requirements_failures_are_known_pre_post_failures():
    cases = [
        (401, "unauthorized", 401),
        (403, "Unusual activity", 403),
        (429, "rate limited", 429),
        (503, "upstream unavailable", 503),
        (0, "proxy connection failed", 0),
        (200, "invalid body", 502),
    ]
    for status, body, expected in cases:
        with mock.patch.object(sender.time, "sleep") as sleep:
            api = RequirementsFailureAPI(
                status, body, failure_status=expected
            )
            result = sender._send_prompt_impl(
                api, None, "prompt.md", new_chat=True, thinking=False, text="prompt"
            )
        assert result == (expected, None, None), (status, result)
        assert api.last_failure_stage == "requirements"
        assert api.last_failure_submitted is False
        assert api.last_failure_status == expected
        assert api.send_calls == 0
        if status == 0:
            assert api.repair_calls == 1
            assert api.requirements_calls == 2
            sleep.assert_called_once_with(3)
        else:
            assert api.requirements_calls == 1
            # In particular, a 429 Retry-After of many hours must not occupy
            # the sole durable job worker; the caller rotates immediately.
            sleep.assert_not_called()




@pytest.mark.skipif(
    not hasattr(sender.os, "O_NOFOLLOW") or not hasattr(sender.os, "O_DIRECTORY"),
    reason="deterministic evidence archives require secure dir_fd support",
)
def test_session_create_reply_archive_is_complete_and_idempotent(tmp_path, monkeypatch):
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    api._require_secure_reply_archive = True
    api._last_reply_text = None
    monkeypatch.setenv("CHATGPT_REPLY_MAX_CHARS", "3")

    conversation_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    archive_key = "b" * 32
    first = api.save_reply(
        conversation_id, "prompt.txt", "complete reply", archive_key=archive_key
    )
    second = api.save_reply(
        conversation_id, "prompt.txt", "complete reply", archive_key=archive_key
    )

    assert first == second
    assert list((tmp_path / "replies").glob("reply-aaaaaaaa-create-*.md")) == [
        tmp_path / "replies" / ("reply-aaaaaaaa-create-" + archive_key + ".md")
    ]
    assert (tmp_path / "replies" / ("reply-aaaaaaaa-create-" + archive_key + ".md")).read_text(
        encoding="utf-8"
    ) == "# reply for aaaaaaaa (prompt prompt.txt)\n\ncomplete reply\n"


def test_attempt_create_persists_create_callbacks_with_pinned_account_and_message_id():
    api = RequirementsFailureAPI(200)
    state = {"failures": {}, "unavailable": {}}
    attempts = []
    events = []

    def fake_send_prompt(_api, *_args, **kwargs):
        message_id = _api.last_user_message_id
        assert kwargs["before_post"] is not None
        assert kwargs["on_submitted"] is not None
        kwargs["before_post"](message_id)
        kwargs["on_submitted"](message_id, 200, {"x-test": "accepted"})
        return 200, "reply.md", "conversation-id"

    context = {
        "before_post": lambda account, message_id: events.append(("before", account, message_id)),
        "on_submitted": lambda account, message_id, status, headers: events.append(
            ("submitted", account, message_id, status, headers)
        ),
    }
    with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
            mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt):
        status, conv = sender._attempt_create(
            state, "acct1", "prompt.md", attempts, work_item_context=context
        )

    assert status == 200
    assert conv == "conversation-id"
    assert len(events) == 2
    assert events[0][0:2] == ("before", "acct1")
    assert events[1][0:2] == ("submitted", "acct1")
    assert events[0][2] == events[1][2]
    assert sender.uuid.UUID(events[0][2]).version == 4
    assert events[1][3:] == (200, {"x-test": "accepted"})


def test_reconcile_session_create_is_get_only_and_binds_exact_prompt_and_terminal_child(tmp_path):
    conversation_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    user_message_id = "123e4567-e89b-42d3-a456-426614174000"
    assistant_message_id = "123e4567-e89b-42d3-a456-426614174002"
    submitted_at = "2026-11-29T17:31:00Z"
    submitted_epoch = sender.datetime.fromisoformat(submitted_at.replace("Z", "+00:00")).timestamp()
    mapping = {
        "conversation_id": conversation_id,
        "mapping": {
            "root": {"id": "root", "parent": None, "message": None},
            "user": {
                "id": user_message_id, "parent": "root",
                "message": {
                    "id": user_message_id, "author": {"role": "user"},
                    "content": {"content_type": "text", "parts": ["ping"]},
                    "create_time": submitted_epoch + 1,
                },
            },
            "assistant": {
                "id": assistant_message_id, "parent": user_message_id,
                "message": {
                    "id": assistant_message_id, "author": {"role": "assistant"},
                    "content": {"content_type": "text", "parts": ["pong"]},
                    "create_time": submitted_epoch + 2,
                    "status": "finished_successfully", "end_turn": True, "recipient": "all",
                },
            },
        },
    }

    class FakeAPI:
        account = "acct1"

        def __init__(self):
            self.gets = []
            self.saved = []
            self._last_reply_text = None

        def list_conversations(self, page_size, max_pages, **_timeouts):
            assert page_size == 100 and max_pages == 5
            return ([{"id": conversation_id, "updated": submitted_epoch + 3}], 200, "")

        def req(self, method, url, timeout, **_timeouts):
            self.gets.append((method, url))
            return 200, sender.json.dumps(mapping)

        def harvest_mapping_checked(self, raw_body):
            return "pong", True

        def save_reply(self, conv_id, prompt_label, reply, *, archive_key=None):
            self.saved.append((conv_id, prompt_label, reply, archive_key))
            return str(tmp_path / "reply.md")

    api = FakeAPI()
    prompt_file = tmp_path / "prompt.md"
    archive_key = "c" * 32
    with mock.patch.object(
        sender, "_read_work_item_reply_archive",
        return_value={"archive_path": str(tmp_path / "reply.md"), "archive_sha256": "a" * 64, "archive_size": 10},
    ):
        result = sender.reconcile_session_create(
            api, prompt_file, "ping", user_message_id, submitted_at, archive_key=archive_key
        )
    assert result["conversation_id"] == conversation_id
    assert result["account"] == "acct1"
    assert api.gets == [("GET", sender.API_BASE + "/backend-api/conversation/" + conversation_id)]
    assert api.saved == [(conversation_id, "prompt.md", "pong", archive_key)]

    try:
        with mock.patch.object(
            sender, "_read_work_item_reply_archive",
            return_value={"archive_path": str(tmp_path / "reply.md"), "archive_sha256": "a" * 64, "archive_size": 10},
        ):
            sender.reconcile_session_create(
                FakeAPI(), prompt_file, "different prompt", user_message_id, submitted_at,
                conversation_id=conversation_id,
            )
    except sender.WorkItemSubmitEvidenceError as exc:
        assert exc.code == "OUTCOME_UNKNOWN"
    else:
        raise AssertionError("mismatched prompt was incorrectly reconciled")


def test_attempt_create_cools_account_for_requirements_429():
    api = RequirementsFailureAPI(429, "rate limited")
    state = {"failures": {}, "unavailable": {}}
    attempts = []

    def fake_mutate(fn):
        fn(state)
        return state

    def fake_send_prompt(*args, **kwargs):
        api.last_failure_stage = "requirements"
        api.last_failure_submitted = False
        return 429, None, None

    with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
            mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt), \
            mock.patch.object(sender, "mutate_rotation", side_effect=fake_mutate):
        status, conv = sender._attempt_create(state, "acct1", "prompt.md", attempts)

    assert status == 429
    assert conv is None
    assert state["failures"]["acct1"] == 1
    assert "429" in state["unavailable"]["acct1"]["reason"]
    assert state["unavailable"]["acct1"]["ttl"] == 5
    assert attempts[0]["stage"] == "requirements"
    assert attempts[0]["submitted"] is False


def test_requirements_429_retry_after_survives_full_preflight_and_rotation_path():
    api = RequirementsFailureAPI(429, "rate limited", retry_after=75)
    state = {"failures": {}, "unavailable": {}}
    attempts = []

    def actual_send_prompt(_api, _conv_id, prompt_file, **kwargs):
        return sender._send_prompt_impl(
            _api, None, prompt_file, new_chat=True,
            thinking=kwargs.get("thinking"), text="prompt",
        )

    def fake_mutate(mutator):
        mutator(state)
        return state

    with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
            mock.patch.object(sender, "send_prompt", side_effect=actual_send_prompt), \
            mock.patch.object(sender, "mutate_rotation", side_effect=fake_mutate):
        status, conv = sender._attempt_create(state, "acct1", "prompt.md", attempts)

    assert (status, conv) == (429, None)
    assert api.last_failure_retry_after == 75
    assert api.retry_after_calls == 1
    assert state["unavailable"]["acct1"]["ttl"] == 75
    assert attempts[0]["stage"] == "requirements"
    assert attempts[0]["submitted"] is False
    assert api.send_calls == 0


def test_requirements_403_is_recorded_without_post_403_cooldown_or_unavailability():
    api = RequirementsFailureAPI(403, "permission denied")
    state = {"failures": {}, "unavailable": {}}
    attempts = []

    def fake_send_prompt(*_args, **_kwargs):
        api.last_send_certainty = "NOT_SUBMITTED"
        api.last_failure_stage = "requirements"
        api.last_failure_submitted = False
        api.last_failure_status = 403
        return 403, None, None

    with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
            mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt), \
            mock.patch.object(sender, "mark_unavailable", side_effect=AssertionError("requirements 403 must not use POST-403 mark_unavailable")):
        status, conv = sender._attempt_create(state, "acct1", "prompt.md", attempts)

    assert (status, conv) == (403, None)
    assert state["unavailable"] == {}
    assert attempts[0]["stage"] == "requirements"
    assert attempts[0]["submitted"] is False
    assert attempts[0]["failure_kind"] == "REQUIREMENTS_PREFLIGHT_403"
    assert api.send_calls == 0


def test_requirements_403_rotates_to_next_distinct_candidate_without_retrying_first():
    state = {
        "cursor": 0, "unavailable": {}, "operator_disabled": [],
        "failures": {}, "created": {},
    }
    apis = {
        name: RequirementsFailureAPI(403, "permission denied")
        for name in ("acct1", "acct2")
    }
    for name, api in apis.items():
        api.account = name
    attempted = []
    result = {}

    def fake_send_prompt(api, *_args, **_kwargs):
        attempted.append(api.account)
        api.last_send_certainty = "NOT_SUBMITTED"
        api.last_failure_stage = "requirements"
        api.last_failure_submitted = False
        api.last_failure_status = 403
        return 403, None, None

    with mock.patch.object(sender, "load_rotation", return_value=state), \
            mock.patch.object(sender, "purge_expired", return_value=False), \
            mock.patch.object(sender, "_rotation_primary", return_value=("acct1", "acct2")), \
            mock.patch.object(sender, "rotation_plan", return_value=["acct1", "acct2"]), \
            mock.patch.object(sender, "is_unavailable", return_value=False), \
            mock.patch.object(sender, "ChatGPTAPI", side_effect=lambda account: apis[account]), \
            mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt), \
            mock.patch.object(sender, "mark_unavailable", side_effect=AssertionError("requirements 403 must not cool account")):
        code = sender.create_chat_rotating(
            "prompt.md", account="auto", work_item_context={"job_id": "job-1"},
            result_out=result,
        )

    assert code == 1
    assert attempted == ["acct1", "acct2"]
    assert [item["account"] for item in result["attempts"]] == ["acct1", "acct2"]
    assert all(item["failure_kind"] == "REQUIREMENTS_PREFLIGHT_403" for item in result["attempts"])
    assert result["outcomes"] == {"acct1": 403, "acct2": 403}
    assert state["unavailable"] == {}


def test_requirements_403_terminates_when_no_other_candidate_exists():
    state = {
        "cursor": 0, "unavailable": {}, "operator_disabled": [],
        "failures": {}, "created": {},
    }
    api = RequirementsFailureAPI(403, "permission denied")
    attempted = []
    result = {}

    def fake_send_prompt(_api, *_args, **_kwargs):
        attempted.append(_api.account)
        _api.last_send_certainty = "NOT_SUBMITTED"
        _api.last_failure_stage = "requirements"
        _api.last_failure_submitted = False
        _api.last_failure_status = 403
        return 403, None, None

    with mock.patch.object(sender, "load_rotation", return_value=state), \
            mock.patch.object(sender, "purge_expired", return_value=False), \
            mock.patch.object(sender, "_rotation_primary", return_value=("acct1",)), \
            mock.patch.object(sender, "rotation_plan", return_value=["acct1"]), \
            mock.patch.object(sender, "is_unavailable", return_value=False), \
            mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
            mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt), \
            mock.patch.object(sender, "mark_unavailable", side_effect=AssertionError("requirements 403 must not cool account")):
        code = sender.create_chat_rotating(
            "prompt.md", account="auto", work_item_context={"job_id": "job-1"},
            result_out=result,
        )

    assert code == 1
    assert attempted == ["acct1"]
    assert result["terminal_cause"] == "ANON_FALLBACK_BLOCKED"
    assert result["outcomes"] == {"acct1": 403}
    assert len(result["attempts"]) == 1
    assert result["attempts"][0]["failure_kind"] == "REQUIREMENTS_PREFLIGHT_403"
    assert result["attempts"][0]["submitted"] is False
    assert state["unavailable"] == {}


def test_conversation_post_403_keeps_existing_cooldown_behavior():
    api = RequirementsFailureAPI(403, "conversation forbidden")
    api.last_send_certainty = "NOT_SUBMITTED"
    state = {"failures": {}, "unavailable": {}}
    attempts = []

    def fake_send_prompt(*_args, **_kwargs):
        api.last_failure_stage = "conversation_post"
        return 403, None, None

    def fake_mutate(mutator):
        mutator(state)
        return state

    with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
            mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt), \
            mock.patch.object(sender, "mutate_rotation", side_effect=fake_mutate):
        status, conv = sender._attempt_create(state, "acct1", "prompt.md", attempts)

    assert (status, conv) == (403, None)
    assert state["unavailable"]["acct1"]["ttl"] == sender.COOLDOWN_403


def test_attempt_create_stops_on_pre_post_dependency_failure_without_account_cooldown():
    api = RequirementsFailureAPI(503, "upstream unavailable")
    state = {"failures": {}, "unavailable": {}}
    attempts = []

    def fake_send_prompt(*args, **kwargs):
        api.last_failure_stage = "requirements"
        api.last_failure_submitted = False
        return 503, None, None

    with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
            mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt):
        status, conv = sender._attempt_create(state, "acct1", "prompt.md", attempts)

    assert status == "PRE_SUBMIT_DEPENDENCY_UNAVAILABLE"
    assert conv is None
    assert state["unavailable"] == {}
    assert attempts[0]["stage"] == "requirements"
    assert attempts[0]["submitted"] is False


def test_requirements_rejects_invalid_pow_challenges_before_solving():
    bodies = [
        '{"token":"valid-token"}',
        '{"token":"valid-token","proofofwork":null}',
        '{"token":"valid-token","proofofwork":{}}',
        '{"token":"valid-token","proofofwork":{"seed":"","difficulty":"07a120"}}',
        '{"token":"valid-token","proofofwork":{"seed":"seed","difficulty":""}}',
        '{"token":"valid-token","proofofwork":{"seed":7,"difficulty":"07a120"}}',
        '{"token":"valid-token","proofofwork":{"seed":"seed","difficulty":7}}',
        '{"token":"valid-token","proofofwork":{"seed":"seed","difficulty":"not-hex"}}',
    ]
    for body in bodies:
        api = object.__new__(sender.ChatGPTAPI)
        api.req = mock.Mock(return_value=(200, body))
        with mock.patch.object(sender, "solve") as solve:
            assert api.requirements() == (None, None), body
            solve.assert_not_called()
        assert api.last_requirements_failure == {
            "status": 502, "kind": "invalid_pow_challenge"
        }


def test_real_requirements_parser_blocks_conversation_post_for_invalid_pow():
    api = object.__new__(sender.ChatGPTAPI)
    api.account = "acct1"
    api.is_anon = False
    api.last_status = 0
    api.last_body = ""
    api.last_headers = {}
    api.req = mock.Mock(return_value=(
        200,
        '{"token":"valid-token","proofofwork":{"seed":"seed","difficulty":""}}',
    ))
    api.classify_failure = mock.Mock(return_value="dependency")
    api.repair_proxy = mock.Mock()
    api.send = mock.Mock(side_effect=AssertionError("conversation POST must not run"))

    result = sender._send_prompt_impl(
        api, None, "prompt.md", new_chat=True, thinking=False, text="prompt"
    )

    assert result == (502, None, None)
    assert api.last_failure_stage == "requirements"
    assert api.last_failure_submitted is False
    assert api.last_failure_status == 502
    api.send.assert_not_called()
    api.repair_proxy.assert_not_called()


def test_requirements_solves_only_a_valid_pow_challenge():
    api = object.__new__(sender.ChatGPTAPI)
    api.req = mock.Mock(return_value=(
        200,
        '{"token":"valid-token","proofofwork":{"seed":"seed-value","difficulty":"07a120"}}',
    ))
    with mock.patch.object(sender, "solve", return_value="valid-proof") as solve:
        assert api.requirements() == ("valid-token", "valid-proof")
    solve.assert_called_once_with("seed-value", "07a120")
    assert api.last_requirements_failure is None


def test_requirements_normalizes_uppercase_pow_difficulty():
    api = object.__new__(sender.ChatGPTAPI)
    api.req = mock.Mock(return_value=(
        200,
        '{"token":"valid-token","proofofwork":{"seed":"seed-value","difficulty":"07A120"}}',
    ))
    with mock.patch.object(sender, "solve", return_value="valid-proof") as solve:
        assert api.requirements() == ("valid-token", "valid-proof")
    solve.assert_called_once_with("seed-value", "07a120")
    assert api.last_requirements_failure is None


def test_attempt_create_stops_when_429_cooldown_persistence_fails():
    api = RequirementsFailureAPI(429, "rate limited")
    state = {"failures": {}, "unavailable": {}}
    attempts = []

    def fake_send_prompt(*args, **kwargs):
        api.last_failure_stage = "requirements"
        api.last_failure_submitted = False
        return 429, None, None

    with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
            mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt), \
            mock.patch.object(sender, "mutate_rotation", side_effect=OSError("disk unavailable")):
        status, conv = sender._attempt_create(state, "acct1", "prompt.md", attempts)

    assert status == "COOLDOWN_PERSISTENCE_FAILED"
    assert conv is None
    assert attempts[0]["stage"] == "requirements"
    assert attempts[0]["submitted"] is False
    assert attempts[0]["status"] == "COOLDOWN_PERSISTENCE_FAILED"
    assert attempts[0]["cooldown_persisted"] is False
    assert sender.LAST_CREATE_FAILURE["account"] == "acct1"
    assert sender.LAST_CREATE_FAILURE["status"] == 429
    assert sender.LAST_CREATE_FAILURE["submitted"] is False
    assert sender.LAST_CREATE_FAILURE["cooldown_seconds"] == 5


def test_create_rotation_stops_on_429_cooldown_persistence_failure():
    state = {
        "cursor": 0,
        "unavailable": {},
        "operator_disabled": [],
        "failures": {},
        "created": {},
    }
    with mock.patch.object(sender, "load_rotation", return_value=state), \
            mock.patch.object(sender, "purge_expired", return_value=False), \
            mock.patch.object(sender, "_rotation_primary", return_value=("acct1", "acct2")), \
            mock.patch.object(sender, "rotation_plan", return_value=["acct1", "acct2"]), \
            mock.patch.object(sender, "is_unavailable", return_value=False), \
            mock.patch.object(
                sender, "_attempt_create",
                return_value=("COOLDOWN_PERSISTENCE_FAILED", None),
            ) as attempt:
        code = sender.create_chat_rotating("prompt.md", account="auto")
    assert code == 5
    attempt.assert_called_once()


def test_create_rotation_stops_with_dependency_exit_code_before_anonymous_fallback():
    state = {
        "cursor": 0,
        "unavailable": {},
        "operator_disabled": [],
        "failures": {},
        "created": {},
    }
    attempts = []
    with mock.patch.object(sender, "load_rotation", return_value=state), \
            mock.patch.object(sender, "purge_expired", return_value=False), \
            mock.patch.object(sender, "_rotation_primary", return_value=("acct1", "acct2")), \
            mock.patch.object(sender, "rotation_plan", return_value=["acct1", "acct2"]), \
            mock.patch.object(sender, "is_unavailable", return_value=False), \
            mock.patch.object(
                sender, "_attempt_create",
                return_value=("PRE_SUBMIT_DEPENDENCY_UNAVAILABLE", None),
            ) as attempt:
        with mock.patch.object(sender, "time") as fake_time:
            fake_time.sleep = lambda *_: None
            code = sender.create_chat_rotating("prompt.md", account="auto", work_item_context={"job_id": "job-1"})

    assert code == 4
    attempt.assert_called_once()


def test_list_conversations_stops_pagination_at_min_updated_epoch():
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.account = "acct1"
    calls = []

    def fake_req(method, url, **_kwargs):
        calls.append(url)
        if "offset=0" in url:
            # Page 1 has a pinned old conversation at index 0 plus recent items;
            # page_max_epoch is still >= cutoff so page 2 MUST be fetched.
            items = [{"id": "00000000-0000-4000-8000-999999999999", "title": "pinned", "update_time": 1600000000}]
            items += [
                {"id": f"00000000-0000-4000-8000-{i:012d}", "title": f"c{i}", "update_time": 1700000000 - i * 2}
                for i in range(1, 100)
            ]
            return 200, json.dumps({"items": items})
        if "offset=100" in url:
            # Page 2 has only items older than cutoff (plus bool/NaN noise) -> stops here.
            items = [
                {"id": "00000000-0000-4000-8000-888888888888", "title": "bool_noise", "update_time": True},
                {"id": "00000000-0000-4000-8000-777777777777", "title": "old_target", "update_time": 1700000000 - 900},
            ] + [
                {"id": f"00000000-0000-4000-8000-{100 + i:012d}", "title": f"o{i}", "update_time": 1700000000 - 1000 - i}
                for i in range(98)
            ]
            return 200, json.dumps({"items": items})
        raise AssertionError("Should not fetch page 3 once page 2 max_epoch < min_updated_epoch")

    api.req = fake_req
    convs, status, detail = api.list_conversations(
        page_size=100, max_pages=100, min_updated_epoch=1700000000 - 600
    )
    assert status == 200
    assert detail == ""
    assert len(convs) == 200
    assert len(calls) == 2


def test_parse_utc_epoch_rejects_bool_nan_inf_and_handles_naive_iso():
    import math
    assert sender.parse_utc_epoch(None) is None
    assert sender.parse_utc_epoch(True) is None
    assert sender.parse_utc_epoch(False) is None
    assert sender.parse_utc_epoch(0) is None
    assert sender.parse_utc_epoch(0.0) is None
    assert sender.parse_utc_epoch(-10.0) is None
    assert sender.parse_utc_epoch(float("nan")) is None
    assert sender.parse_utc_epoch(float("inf")) is None
    assert sender.parse_utc_epoch(float("-inf")) is None
    assert sender.parse_utc_epoch(1700000000000) == 1700000000.0
    assert sender.parse_utc_epoch("2026-12-05T10:00:00Z") == sender.parse_utc_epoch("2026-12-05T10:00:00")


def test_extract_conversation_id_from_sse_parses_first_frame():
    sse = 'data: {"conversation_id": "6B13E573-4530-83EC-B44C-F10798153BCD", "message": {}}\n\n'
    assert sender._extract_conversation_id_from_sse(sse) == "6b13e573-4530-83ec-b44c-f10798153bcd"
    assert sender._extract_conversation_id_from_sse("") is None


@pytest.mark.parametrize(
    ("failure_stage", "submitted"),
    (("requirements", False), ("conversation", True)),
)
def test_work_item_create_429_callback_persists_submit_lane_without_rotation_quarantine(
    tmp_path, failure_stage, submitted,
):
    client = make_client(tmp_path / "direct-client")
    api = RequirementsFailureAPI(429, "rate limited", retry_after=75)
    state = {"failures": {}, "unavailable": {}}
    attempts = []

    def fake_send_prompt(*args, **kwargs):
        api.last_failure_stage = failure_stage
        api.last_failure_submitted = submitted
        return 429, None, None

    def fake_mutate(fn):
        fn(state)
        return state

    try:
        with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
                mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt), \
                mock.patch.object(sender, "mutate_rotation", side_effect=fake_mutate):
            status, conv = sender._attempt_create(
                state, "acct1", "prompt.md", attempts,
                work_item_context={
                    "on_rate_limited": lambda account, seconds: client._cooldown_bound_account_after_429(
                        account, cooldown_seconds=seconds, scope="submit"
                    )
                },
            )
        assert (status, conv) == (429, None)
        assert attempts[0]["cooldown_persisted"] is True
        assert state["unavailable"] == {}
        assert client._get_submit_cooldown_until("acct1") > 0
        assert client._get_harvest_cooldown_until("acct1") <= 0
        with client._connect() as conn:
            assert conn.execute(
                "SELECT 1 FROM chatgpt_submit_account_cooldowns WHERE account='acct1'"
            ).fetchone() is not None
            assert conn.execute(
                "SELECT 1 FROM chatgpt_account_cooldowns WHERE account='acct1'"
            ).fetchone() is None
    finally:
        client.stop()


def test_explicit_cli_429_helper_persists_submit_cooldown(tmp_path):
    database = tmp_path / "cli-work-item.sqlite3"

    class Store:
        def _connect(self):
            return sqlite3.connect(database)

    assert sender._persist_cli_submit_cooldown(Store(), "acct1", 75) is True
    assert sender._persist_cli_submit_cooldown(database, "acct2", 75) is True
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            "SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account='acct1'"
        ).fetchone()
        path_row = conn.execute(
            "SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account='acct2'"
        ).fetchone()
    assert row is not None and row[0]
    assert path_row is not None and path_row[0]
