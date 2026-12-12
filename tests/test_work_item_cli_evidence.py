"""No-network tests for the preallocated WorkItem CLI evidence boundary."""

from __future__ import annotations

import concurrent.futures
import json
import os
import stat
import threading
import uuid
from datetime import datetime as RealDateTime
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import chatgpt_send as sender


def _mapping(user_id, assistant_id, prompt, reply, conversation_id):
    return json.dumps(
        {
            "conversation_id": conversation_id,
            "mapping": {
                "user-node": {
                    "parent": None,
                    "message": {
                        "id": user_id,
                        "author": {"role": "user"},
                        "content": {"content_type": "text", "parts": [prompt]},
                        "create_time": 1.0,
                    }
                },
                "assistant-node": {
                    "parent": user_id,
                    "message": {
                        "id": assistant_id,
                        "author": {"role": "assistant"},
                        "content": {"content_type": "text", "parts": [reply]},
                        "create_time": 2.0,
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                    }
                },
            }
        }
    )


def _runtime(tmp_path, monkeypatch, *, archive_text=None, mapping_text=None, get_status=200):
    attempt_id = "att_" + str(uuid.uuid4())
    work_item_id = "wi_" + str(uuid.uuid4())
    conv_id = str(uuid.uuid4())
    session_link_id = "sl_" + str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    assistant_id = str(uuid.uuid4())
    prompt = "the exact immutable prompt"
    reply = "the complete assistant reply"
    prompt_file = str(tmp_path / "prompt.txt")
    replies_dir = tmp_path / "replies"
    replies_dir.mkdir(mode=0o700)
    archive_path = replies_dir / ("reply-%s-120000.md" % sender.id8(conv_id))
    exact_archive = (
        "# reply for %s (prompt %s)\n\n%s\n"
        % (sender.id8(conv_id), os.path.basename(prompt_file), reply)
    )
    archive_path.write_text(
        exact_archive if archive_text is None else archive_text,
        encoding="utf-8",
    )
    archive_path.chmod(0o600)

    body = mapping_text or _mapping(user_id, assistant_id, prompt, reply, conv_id)
    api = SimpleNamespace(
        is_anon=False,
        account="acct1",
        base_dir=str(tmp_path),
        last_send_certainty="SUBMITTED",
        last_user_message_id=user_id,
        _last_reply_text=None,
        req=lambda _method, _url, **_kwargs: (get_status, body),
        harvest_mapping_checked=sender.ChatGPTAPI.harvest_mapping_checked,
    )
    observed = {}

    def fake_send(
        _api, _conv, _prompt_file, _new_chat, _thinking, **kwargs
    ):
        observed.update(kwargs)
        user_message_id = kwargs.get("_user_message_id") or user_id
        callback = kwargs.get("_before_post_callback")
        if callback is not None:
            callback(user_message_id)
        submitted_callback = kwargs.get("_on_submitted_callback")
        if submitted_callback is not None:
            submitted_callback(user_message_id, 200, {})
        observed["prompt_label"] = _prompt_file
        observed["new_chat"] = _new_chat
        observed["certainty_before_post"] = _api.last_send_certainty
        _api._last_reply_text = reply
        _api.last_user_message_id = user_message_id
        _api.last_send_certainty = "SUBMITTED"
        return 200, str(archive_path), sender.ConvRef(
            _conv or conv_id, reply_complete=True, send_truncated=False
        )

    monkeypatch.setattr(sender, "_send_prompt_impl", fake_send)
    monkeypatch.setattr(sender, "log_begin", lambda *_args, **_kwargs: ("turn-1", None))
    def fake_log_end(*args, **_kwargs):
        observed["log_end_target"] = args[3]

    monkeypatch.setattr(sender, "log_end", fake_log_end)
    args = (api, attempt_id, work_item_id, conv_id, session_link_id, prompt_file, prompt)
    return args, observed, {
        "attempt_id": attempt_id,
        "work_item_id": work_item_id,
        "conversation_id": conv_id,
        "session_link_id": session_link_id,
        "user_message_id": user_id,
        "assistant_message_id": assistant_id,
        "prompt": prompt,
        "prompt_file": prompt_file,
        "reply": reply,
        "archive_path": archive_path,
    }


def test_execute_work_item_submit_returns_verified_evidence_for_preallocated_attempt(
    tmp_path, monkeypatch
):
    args, observed, expected = _runtime(tmp_path, monkeypatch)
    checkpoints = []

    evidence = sender.execute_work_item_submit(*args, before_post=lambda _message_id: checkpoints.append("POST_STARTED"))

    assert checkpoints == ["POST_STARTED"]
    assert observed["_before_post_callback"] is not None
    assert observed["_allow_403_retry"] is False
    assert observed["_landing_attempt_id"] == expected["attempt_id"]
    assert observed["_landing_work_item_id"] == expected["work_item_id"]
    assert observed["prompt_label"] == os.path.basename(expected["prompt_file"])
    assert "_landing_store" not in observed
    assert observed["new_chat"] is False
    assert observed["certainty_before_post"] == "NOT_SUBMITTED"
    assert observed["log_end_target"] == expected["conversation_id"]
    assert evidence["evidence_version"] == 1
    assert evidence["attempt_operation"] == "work_item.submit.v1"
    assert evidence["remote_operation"] == "session.send"
    assert evidence["attempt_id"] == expected["attempt_id"]
    assert evidence["work_item_id"] == expected["work_item_id"]
    assert evidence["target_conversation_id"] == expected["conversation_id"]
    assert evidence["conversation_id"] == expected["conversation_id"]
    assert evidence["session_link_id"] == expected["session_link_id"]
    assert evidence["account"] == "acct1"
    assert evidence["http_status"] == 200
    assert evidence["send_certainty"] == "SUBMITTED"
    assert evidence["user_message_id"] == expected["user_message_id"]
    assert evidence["assistant_message_id"] == expected["assistant_message_id"]
    assert evidence["reply_complete"] is True
    assert evidence["prompt_chars"] == len(expected["prompt"])
    assert evidence["prompt_sha256"] == sender.hashlib.sha256(
        expected["prompt"].encode("utf-8")
    ).hexdigest()
    assert evidence["reply_sha256"] == sender.hashlib.sha256(
        expected["reply"].encode("utf-8")
    ).hexdigest()
    assert evidence["archive_sha256"] == sender.hashlib.sha256(
        expected["archive_path"].read_bytes()
    ).hexdigest()
    assert expected["archive_path"].exists()
    assert evidence["archive_size"] == expected["archive_path"].stat().st_size


def test_chatgpt_send_uses_stable_message_id_and_persists_at_response_headers():
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.is_anon = False
    api.cookie = ""
    api.token = ""
    events = []
    expected_message_id = str(uuid.uuid4())

    def fake_req(_method, _url, body, _headers, timeout=120, **kwargs):
        assert body["messages"][0]["id"] == expected_message_id
        events.append("headers")
        callback = kwargs.get("on_response_headers")
        assert callable(callback)
        callback(200, {"x-request-id": "req-1"})
        events.append("sse_read_complete")
        return 200, "complete"

    api.req = fake_req
    accepted = []
    status, response = api.send(
        "conversation-id", "prompt", "parent-id", "requirements", "proof",
        user_message_id=expected_message_id,
        on_submitted=lambda message_id, http_status, headers: accepted.append(
            (message_id, http_status, headers)
        ),
    )
    assert (status, response) == (200, "complete")
    assert api.last_user_message_id == expected_message_id
    assert api.last_send_certainty == "SUBMITTED"
    assert accepted == [(expected_message_id, 200, {"x-request-id": "req-1"})]
    assert events == ["headers", "sse_read_complete"]


def test_chatgpt_send_can_return_at_durable_http_200_handoff_without_reading_sse():
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.is_anon = False
    api.cookie = ""
    api.token = ""
    user_id = str(uuid.uuid4())
    events = []

    def fake_req(_method, _url, body, _headers, timeout=120, **kwargs):
        assert body["messages"][0]["id"] == user_id
        assert kwargs["return_after_headers"] is True
        events.append("headers")
        kwargs["on_response_headers"](200, {"x-request-id": "accepted"})
        return 200, ""

    api.req = fake_req
    accepted = []
    status, response = api.send(
        "conversation-id", "prompt", "parent-id", "requirements", "proof",
        user_message_id=user_id,
        on_submitted=lambda message_id, http_status, _headers: accepted.append((message_id, http_status)),
        return_after_submitted=True,
    )
    assert (status, response) == (200, "")
    assert api.last_send_certainty == "SUBMITTED"
    assert accepted == [(user_id, 200)]
    assert events == ["headers"]


def test_reconcile_work_item_submit_uses_get_only_and_builds_verified_archive(tmp_path):
    conv_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    assistant_id = str(uuid.uuid4())
    prompt = "durable prompt"
    reply = "verified assistant reply"
    body = _mapping(user_id, assistant_id, prompt, reply, conv_id)
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.account = "acct1"
    api.base_dir = str(tmp_path)
    api.is_anon = False
    api.req = lambda method, url, **kwargs: (
        (200, body) if method == "GET" and url.endswith("/" + conv_id)
        else (_ for _ in ()).throw(AssertionError("reconciliation must not POST"))
    )
    api.harvest_mapping_checked = sender.ChatGPTAPI.harvest_mapping_checked
    evidence = sender.reconcile_work_item_submit(
        api,
        "att_" + str(uuid.uuid4()),
        "wi_" + str(uuid.uuid4()),
        conv_id,
        "sl_" + str(uuid.uuid4()),
        str(tmp_path / "prompt.txt"),
        prompt,
        user_id,
        200,
    )
    assert evidence["send_certainty"] == "SUBMITTED"
    assert evidence["http_status"] == 200
    assert evidence["user_message_id"] == user_id
    assert evidence["assistant_message_id"] == assistant_id
    assert evidence["reply_sha256"] == sender.hashlib.sha256(reply.encode()).hexdigest()
    assert evidence["reply_complete"] is True
    assert evidence["archive_size"] > 0
    assert Path(evidence["archive_path"]).read_text(encoding="utf-8") == (
        "# reply for %s (prompt prompt.txt)\n\n%s\n" % (sender.id8(conv_id), reply)
    )


def test_reconcile_work_item_submit_rejects_partial_assistant_message(tmp_path):
    conv_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    assistant_id = str(uuid.uuid4())
    body = json.loads(_mapping(user_id, assistant_id, "prompt", "partial reply", conv_id))
    body["mapping"]["assistant-node"]["message"]["status"] = "in_progress"
    body["mapping"]["assistant-node"]["message"]["end_turn"] = False
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.account = "acct1"
    api.base_dir = str(tmp_path)
    api.is_anon = False
    api.req = lambda method, url, **kwargs: (200, json.dumps(body))
    api.harvest_mapping_checked = sender.ChatGPTAPI.harvest_mapping_checked
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.reconcile_work_item_submit(
            api,
            "att_" + str(uuid.uuid4()),
            "wi_" + str(uuid.uuid4()),
            conv_id,
            "sl_" + str(uuid.uuid4()),
            str(tmp_path / "prompt.txt"),
            "prompt",
            user_id,
            200,
        )
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert not (tmp_path / "replies").exists()


def test_reconcile_work_item_submit_fails_closed_when_message_is_not_in_get_mapping(tmp_path):
    conv_id = str(uuid.uuid4())
    body = _mapping(str(uuid.uuid4()), str(uuid.uuid4()), "different prompt", "reply", conv_id)
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.account = "acct1"
    api.base_dir = str(tmp_path)
    api.is_anon = False
    api.req = lambda method, url, **kwargs: (200, body)
    api.harvest_mapping_checked = sender.ChatGPTAPI.harvest_mapping_checked
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.reconcile_work_item_submit(
            api,
            "att_" + str(uuid.uuid4()),
            "wi_" + str(uuid.uuid4()),
            conv_id,
            "sl_" + str(uuid.uuid4()),
            str(tmp_path / "prompt.txt"),
            "expected prompt",
            str(uuid.uuid4()),
            200,
        )
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert not (tmp_path / "replies").exists()


def test_chatgpt_conversation_post_429_is_ambiguous_not_definitively_rejected():
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.req = lambda *_args, **_kwargs: (429, "rate limited")
    status, _response = api.send(
        "conversation-id", "prompt", "parent-id", "requirements", "proof"
    )
    assert status == 429
    assert api.last_send_certainty == "UNKNOWN"


def test_execute_work_item_submit_preserves_ambiguous_post_429_status(
    tmp_path, monkeypatch
):
    args, _observed, _expected = _runtime(tmp_path, monkeypatch)
    checkpoints = []

    def ambiguous_post(*_args, **kwargs):
        kwargs["_before_post_callback"](kwargs["_user_message_id"])
        raise sender.RemoteSendOutcomeUnknown(
            "conversation POST returned ambiguous HTTP 429", status=429
        )

    monkeypatch.setattr(sender, "_send_prompt_impl", ambiguous_post)
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(
            *args,
            before_post=lambda _message_id: checkpoints.append("POST_STARTED"),
        )

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True
    assert exc.value.status == 429
    assert checkpoints == ["POST_STARTED"]


def test_execute_work_item_submit_preserves_definitive_429_status_before_post(
    tmp_path, monkeypatch
):
    args, _observed, _expected = _runtime(tmp_path, monkeypatch)
    checkpoints = []
    monkeypatch.setattr(
        sender,
        "_send_prompt_impl",
        lambda *_args, **_kwargs: (429, None, None),
    )

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(
            *args,
            before_post=lambda _message_id: checkpoints.append("POST_STARTED"),
        )

    assert exc.value.code == "NOT_SUBMITTED"
    assert exc.value.status == 429
    assert exc.value.outcome_unknown is False
    assert checkpoints == []


def test_work_item_send_does_not_retry_explicit_403_after_post_started(monkeypatch):
    calls = {"send": 0, "warm": 0, "checkpoint": 0}

    class FakeAPI:
        account = "acct1"
        is_anon = False
        last_truncated = False
        last_partial_path = None

        def live_tail(self, *_args, **_kwargs):
            return "parent-message", "{}"

        def requirements(self):
            return "requirements-token", "proof-token"

        def send(self, *_args, **_kwargs):
            calls["send"] += 1
            self.last_send_certainty = "NOT_SUBMITTED"
            return 403, "Unusual activity"

        def warm_cookies(self):
            calls["warm"] += 1

    api = FakeAPI()
    result = sender._send_prompt_impl(
        api,
        str(uuid.uuid4()),
        "prompt.txt",
        thinking=False,
        text="immutable work item prompt",
        _before_post_callback=lambda: calls.update(checkpoint=calls["checkpoint"] + 1),
        _allow_403_retry=False,
    )

    assert result == (403, None, None)
    assert calls == {"send": 1, "warm": 0, "checkpoint": 1}


def test_execute_work_item_create_uses_new_chat_and_returns_actual_session_id(
    tmp_path, monkeypatch
):
    args, observed, expected = _runtime(tmp_path, monkeypatch)
    args = (args[0], args[1], args[2], None, *args[4:])

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, operation="session.create")

    assert exc.value.code == "NOT_SUBMITTED"
    assert exc.value.outcome_unknown is False
    assert observed == {}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"archive_text": "truncated archive"},
        {"get_status": 503},
        {"mapping_text": "not-json"},
    ],
)
def test_execute_work_item_submit_fails_closed_without_complete_evidence(
    tmp_path, monkeypatch, kwargs
):
    args, _observed, _expected = _runtime(tmp_path, monkeypatch, **kwargs)

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_execute_work_item_submit_requires_durable_post_checkpoint(tmp_path, monkeypatch):
    args, observed, _expected = _runtime(tmp_path, monkeypatch)
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args)
    assert exc.value.code == "NOT_SUBMITTED"
    assert exc.value.outcome_unknown is False
    assert observed == {}


def test_execute_work_item_submit_fails_closed_without_secure_archive_platform(tmp_path, monkeypatch):
    args, observed, _expected = _runtime(tmp_path, monkeypatch)
    monkeypatch.delattr(sender.os, "O_NOFOLLOW", raising=False)
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: observed.update(post=True))
    assert exc.value.code == "NOT_SUBMITTED"
    assert exc.value.outcome_unknown is False
    assert observed == {}


def test_execute_work_item_submit_requires_assistant_to_follow_its_exact_user_message(
    tmp_path, monkeypatch
):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    body = json.loads(_mapping(
        expected["user_message_id"],
        expected["assistant_message_id"],
        expected["prompt"],
        expected["reply"],
        expected["conversation_id"],
    ))
    body["mapping"]["assistant-node"]["parent"] = str(uuid.uuid4())
    args[0].req = lambda _method, _url, **_kwargs: (200, json.dumps(body))
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


@pytest.mark.parametrize("identity", [None, str(uuid.uuid4())])
def test_execute_work_item_submit_rejects_missing_or_mismatched_mapping_conversation(
    tmp_path, monkeypatch, identity
):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    body = json.loads(_mapping(
        expected["user_message_id"],
        expected["assistant_message_id"],
        expected["prompt"],
        expected["reply"],
        expected["conversation_id"],
    ))
    if identity is None:
        body.pop("conversation_id")
    else:
        body["conversation_id"] = identity
    args[0].req = lambda _method, _url, **_kwargs: (200, json.dumps(body))

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_execute_work_item_submit_rejects_invalid_attempt_before_send(tmp_path, monkeypatch):
    args, observed, _expected = _runtime(tmp_path, monkeypatch)
    args = (args[0], "att_not-a-uuid", *args[2:])

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "NOT_SUBMITTED"
    assert exc.value.outcome_unknown is False
    assert observed == {}


def test_chatgpt_api_send_exposes_the_exact_user_message_id():
    api = object.__new__(sender.ChatGPTAPI)
    captured = {}

    def fake_req(method, url, body, headers, timeout=None):
        captured.update(body)
        return 200, "SSE"

    api.req = fake_req
    status, _response = api.send(
        str(uuid.uuid4()), "prompt", None, "requirements-token", "proof-token"
    )

    assert status == 200
    assert api.last_user_message_id == captured["messages"][0]["id"]
    assert str(uuid.UUID(api.last_user_message_id)) == api.last_user_message_id


def test_save_reply_creates_owner_only_archive_and_directory(tmp_path, capsys):
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    conv_id = str(uuid.uuid4())

    archive_path = api.save_reply(conv_id, "prompt.txt", "complete reply")

    assert archive_path
    assert stat.S_IMODE((tmp_path / "replies").stat().st_mode) == 0o700
    assert stat.S_IMODE(Path(archive_path).stat().st_mode) == 0o600
    assert Path(archive_path).read_text(encoding="utf-8") == (
        "# reply for %s (prompt prompt.txt)\n\ncomplete reply\n" % sender.id8(conv_id)
    )
    assert "saved reply" in capsys.readouterr().out


@pytest.mark.parametrize("runtime_env", ["CHATGPT_RUNTIME_DIR", "CHATGPT_SESSION_OPS_RUNTIME_DIR"])
def test_save_reply_uses_runtime_root_with_read_only_auth_dir(
    tmp_path, monkeypatch, capsys, runtime_env
):
    auth_dir = tmp_path / "readonly-auth"
    credentials = auth_dir / "accounts" / "acct7"
    credentials.mkdir(parents=True)
    (credentials / "cookies.json").write_text("[]", encoding="utf-8")
    (credentials / "access_token.txt").write_text("token", encoding="utf-8")
    for path in (credentials / "cookies.json", credentials / "access_token.txt"):
        path.chmod(0o400)
    credentials.chmod(0o500)
    (auth_dir / "accounts").chmod(0o500)
    (auth_dir).chmod(0o500)

    runtime = tmp_path / "writable-runtime"
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(auth_dir))
    monkeypatch.setattr(sender, "AUTH_BASE", None)
    monkeypatch.setenv(runtime_env, str(runtime))
    other_runtime_env = (
        "CHATGPT_SESSION_OPS_RUNTIME_DIR"
        if runtime_env == "CHATGPT_RUNTIME_DIR"
        else "CHATGPT_RUNTIME_DIR"
    )
    monkeypatch.delenv(other_runtime_env, raising=False)
    monkeypatch.setattr(sender, "resolve_proxy_info", lambda **_kwargs: {"source": "test"})
    monkeypatch.setattr(sender, "require_proxy", lambda **_kwargs: "http://127.0.0.1:7897")
    monkeypatch.setattr(sender, "build_opener_for", lambda *_args: object())

    try:
        api = sender.ChatGPTAPI(account="acct7")
        assert Path(api.base_dir) == runtime / "accounts" / "acct7"
        archive_path = api.save_reply(str(uuid.uuid4()), "prompt.txt", "runtime reply")

        assert Path(archive_path).is_file()
        assert Path(archive_path).parent == runtime / "accounts" / "acct7" / "replies"
        assert not (auth_dir / "accounts" / "acct7" / "replies").exists()
        assert stat.S_IMODE(auth_dir.stat().st_mode) == 0o500
        output = capsys.readouterr().out
        assert "saved reply -> replies/" in output
        assert "runtime reply" not in output
    finally:
        credentials.chmod(0o700)
        (auth_dir / "accounts").chmod(0o700)
        auth_dir.chmod(0o700)


def test_save_reply_without_runtime_env_keeps_auth_root_compatibility(
    tmp_path, monkeypatch, capsys
):
    auth_dir = tmp_path / "legacy-auth"
    credentials = auth_dir / "accounts" / "acct7"
    credentials.mkdir(parents=True)
    (credentials / "cookies.json").write_text("[]", encoding="utf-8")
    (credentials / "access_token.txt").write_text("token", encoding="utf-8")
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(auth_dir))
    monkeypatch.setattr(sender, "AUTH_BASE", None)
    monkeypatch.delenv("CHATGPT_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("CHATGPT_SESSION_OPS_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(sender, "resolve_proxy_info", lambda **_kwargs: {"source": "test"})
    monkeypatch.setattr(sender, "require_proxy", lambda **_kwargs: "http://127.0.0.1:7897")
    monkeypatch.setattr(sender, "build_opener_for", lambda *_args: object())

    api = sender.ChatGPTAPI(account="acct7")
    archive_path = api.save_reply(str(uuid.uuid4()), "prompt.txt", "legacy reply")

    assert Path(archive_path).parent == credentials / "replies"
    assert "saved reply -> replies/" in capsys.readouterr().out


def _init_nologin_api(monkeypatch, *, auth_base, base, runtime=None, session_runtime=None):
    monkeypatch.setattr(sender, "AUTH_BASE", auth_base)
    monkeypatch.setattr(sender, "BASE", base)
    monkeypatch.delenv("CHATGPT_AUTH_DIR", raising=False)
    monkeypatch.setattr(sender, "resolve_proxy_info", lambda **_kwargs: {"source": "test"})
    monkeypatch.setattr(sender, "require_proxy", lambda **_kwargs: "http://127.0.0.1:7897")
    monkeypatch.setattr(sender, "build_opener_for", lambda *_args: object())
    if runtime is None:
        monkeypatch.delenv("CHATGPT_RUNTIME_DIR", raising=False)
    else:
        monkeypatch.setenv("CHATGPT_RUNTIME_DIR", runtime)
    if session_runtime is None:
        monkeypatch.delenv("CHATGPT_SESSION_OPS_RUNTIME_DIR", raising=False)
    else:
        monkeypatch.setenv("CHATGPT_SESSION_OPS_RUNTIME_DIR", session_runtime)
    return sender.ChatGPTAPI(account="nologin")


def test_auth_base_separation_precedes_runtime_environment(monkeypatch, tmp_path):
    auth_base = tmp_path / "auth-vault"
    base = tmp_path / "adapter-runtime"
    api = _init_nologin_api(
        monkeypatch,
        auth_base=str(auth_base),
        base=str(base),
        runtime=str(tmp_path / "polluting-runtime"),
        session_runtime=str(tmp_path / "polluting-session-runtime"),
    )
    assert Path(api.base_dir) == base / "accounts" / "nologin"


def test_chatgpt_runtime_dir_precedes_session_runtime_dir(monkeypatch, tmp_path):
    runtime = tmp_path / "primary-runtime"
    api = _init_nologin_api(
        monkeypatch,
        auth_base=None,
        base=str(tmp_path / "base"),
        runtime=f"  {runtime}  ",
        session_runtime=str(tmp_path / "fallback-runtime"),
    )
    assert Path(api.base_dir) == runtime / "accounts" / "nologin"


def test_blank_chatgpt_runtime_dir_falls_back_to_session_runtime_dir(monkeypatch, tmp_path):
    runtime = tmp_path / "session-runtime"
    api = _init_nologin_api(
        monkeypatch,
        auth_base=None,
        base=str(tmp_path / "base"),
        runtime="   ",
        session_runtime=str(runtime),
    )
    assert Path(api.base_dir) == runtime / "accounts" / "nologin"


def test_blank_runtime_environment_values_fall_back_to_default(monkeypatch, tmp_path):
    base = tmp_path / "base"
    api = _init_nologin_api(
        monkeypatch,
        auth_base=None,
        base=str(base),
        runtime="   ",
        session_runtime="  \t ",
    )
    assert Path(api.base_dir) == base / "accounts" / "nologin"


def test_save_reply_concurrent_writers_never_overwrite_evidence(tmp_path, monkeypatch):
    class FixedDateTime(RealDateTime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 29, 12, 34, 56, tzinfo=tz)

    monkeypatch.setattr(sender, "datetime", FixedDateTime)
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    conv_id = str(uuid.uuid4())
    count = 16
    barrier = threading.Barrier(count)

    def save(index):
        barrier.wait(timeout=5)
        return api.save_reply(conv_id, "prompt.txt", "unique reply %d" % index)

    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
        paths = list(pool.map(save, range(count)))

    assert len(set(paths)) == count
    contents = {Path(path).read_text(encoding="utf-8") for path in paths}
    assert contents == {
        "# reply for %s (prompt prompt.txt)\n\nunique reply %d\n" % (sender.id8(conv_id), index)
        for index in range(count)
    }
    assert all(stat.S_IMODE(Path(path).stat().st_mode) == 0o600 for path in paths)


def test_save_reply_directory_replacement_cannot_redirect_archive_write(tmp_path, monkeypatch):
    replies_dir = tmp_path / "replies"
    replies_dir.mkdir(mode=0o700)
    moved_dir = tmp_path / "replies-original"
    attacker_dir = tmp_path / "attacker"
    attacker_dir.mkdir(mode=0o700)
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    original_create = sender._atomic_create_exclusive_at

    def replace_path_after_open(directory_fd, filename, content):
        replies_dir.rename(moved_dir)
        replies_dir.symlink_to(attacker_dir, target_is_directory=True)
        return original_create(directory_fd, filename, content)

    monkeypatch.setattr(sender, "_atomic_create_exclusive_at", replace_path_after_open)
    with pytest.raises(OSError, match="directory changed during creation"):
        api.save_reply(str(uuid.uuid4()), "prompt.txt", "must stay in original directory")

    archived = list(moved_dir.glob("reply-*.md"))
    assert len(archived) == 1
    assert archived[0].read_text(encoding="utf-8").endswith("must stay in original directory\n")
    assert list(attacker_dir.iterdir()) == []


def test_legacy_direct_work_item_cli_is_disabled_before_any_send(tmp_path, monkeypatch, capsys):
    work_item_id = "wi_" + str(uuid.uuid4())
    monkeypatch.setattr(
        sender.sys,
        "argv",
        [
            "chatgpt_send.py",
            "--work-item", work_item_id,
            "--principal", "principal-test",
            "--tenant", "tenant-test",
            "--db", str(tmp_path / "must-not-be-created.sqlite3"),
            "--new", str(tmp_path / "prompt.txt"),
        ],
    )

    result = sender.main()

    output = json.loads(capsys.readouterr().out)
    assert result == 2
    assert output["code"] == "WORK_ITEM_SUBMIT_DISABLED"
    assert not (tmp_path / "must-not-be-created.sqlite3").exists()


def test_execute_work_item_submit_rejects_non_child_assistant_message(tmp_path, monkeypatch):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    body = json.loads(
        _mapping(
            expected["user_message_id"],
            expected["assistant_message_id"],
            expected["prompt"],
            expected["reply"],
            expected["conversation_id"],
        )
    )
    body["mapping"]["assistant-node"]["parent"] = str(uuid.uuid4())
    args[0].req = lambda _method, _url, **_kwargs: (200, json.dumps(body))

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_execute_work_item_submit_rejects_symlinked_reply_archive(tmp_path, monkeypatch):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    archive_path = expected["archive_path"]
    archive_path.unlink()
    target = tmp_path / "external-reply.txt"
    target.write_text("external content", encoding="utf-8")
    target.chmod(0o600)
    archive_path.symlink_to(target)

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_mapping_get_transport_reset_is_outcome_unknown(tmp_path, monkeypatch):
    args, _observed, _expected = _runtime(tmp_path, monkeypatch)

    def reset(*_args, **_kwargs):
        raise ConnectionResetError("mapping GET reset")

    args[0].req = reset
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_non_string_assistant_message_id_is_rejected(tmp_path, monkeypatch):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    args[0].req = lambda *_args, **_kwargs: (
        200,
        _mapping(expected["user_message_id"], 123, expected["prompt"], expected["reply"], expected["conversation_id"]),
    )
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_fifo_reply_archive_is_rejected_without_blocking(tmp_path, monkeypatch):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    archive_path = expected["archive_path"]
    archive_path.unlink()
    os.mkfifo(archive_path, 0o600)
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_work_item_reply_archive_fails_closed_without_secure_dirfd_support(tmp_path, monkeypatch):
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    api._require_secure_reply_archive = True
    monkeypatch.setattr(sender.os, "supports_dir_fd", set())

    with pytest.raises(OSError, match="requires dir_fd/O_NOFOLLOW"):
        api.save_reply(str(uuid.uuid4()), "prompt.txt", "reply")
    assert not (tmp_path / "replies").exists()


def test_execute_work_item_submit_does_not_post_without_secure_dirfd_support(
    tmp_path, monkeypatch
):
    args, observed, _expected = _runtime(tmp_path, monkeypatch)
    post_started = []
    monkeypatch.setattr(sender.os, "supports_dir_fd", set())

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(
            *args, before_post=lambda _message_id: post_started.append(True)
        )

    assert exc.value.code == "NOT_SUBMITTED"
    assert exc.value.outcome_unknown is False
    assert post_started == []
    assert observed == {}


def test_reply_archive_reopen_uses_nonblocking_and_rejects_fifo(tmp_path, monkeypatch):
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    original_create = sender._atomic_create_exclusive_at
    original_open = os.open
    archive_names = set()

    def replace_with_fifo(directory_fd, filename, text):
        identity = original_create(directory_fd, filename, text)
        archive_names.add(filename)
        os.unlink(filename, dir_fd=directory_fd)
        os.mkfifo(filename, dir_fd=directory_fd)
        return identity

    def assert_nonblocking_open(path, flags, *args, **kwargs):
        if path in archive_names and kwargs.get("dir_fd") is not None:
            assert flags & os.O_NONBLOCK
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(sender, "_atomic_create_exclusive_at", replace_with_fifo)
    monkeypatch.setattr(sender.os, "open", assert_nonblocking_open)
    monkeypatch.setattr(
        sender.os, "supports_dir_fd", set(os.supports_dir_fd) | {assert_nonblocking_open}
    )
    with pytest.raises(OSError, match="unexpected type"):
        api.save_reply(str(uuid.uuid4()), "prompt.txt", "reply")


def test_reply_archive_regular_file_replacement_is_rejected_by_inode(tmp_path, monkeypatch):
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    original_create = sender._atomic_create_exclusive_at

    def replace_with_regular_file(directory_fd, filename, text):
        # Keep the original inode pinned so the replacement cannot reuse it.
        identity = original_create(directory_fd, filename, text)
        replacement_name = filename + ".replacement"
        replacement_fd = os.open(
            replacement_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=directory_fd,
        )
        with os.fdopen(replacement_fd, "w", encoding="utf-8") as replacement:
            replacement.write("attacker-controlled replacement")
        original_identity = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
        replacement_identity = os.stat(replacement_name, dir_fd=directory_fd, follow_symlinks=False)
        assert (original_identity.st_dev, original_identity.st_ino) != (
            replacement_identity.st_dev, replacement_identity.st_ino
        )
        os.unlink(filename, dir_fd=directory_fd)
        os.rename(
            replacement_name, filename, src_dir_fd=directory_fd, dst_dir_fd=directory_fd
        )
        return identity

    monkeypatch.setattr(sender, "_atomic_create_exclusive_at", replace_with_regular_file)
    with pytest.raises(OSError, match="identity"):
        api.save_reply(str(uuid.uuid4()), "prompt.txt", "trusted reply")


def test_exclusive_archive_fstat_failure_closes_fd_without_unlinking_replacement(tmp_path, monkeypatch):
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    name = "reply-fstat-failure.md"
    original_open = os.open
    original_fstat = os.fstat
    original_unlink = os.unlink
    created_fds = []

    def replace_then_fail(fd):
        if not created_fds:
            created_fds.append(fd)
            original_unlink(name, dir_fd=directory_fd)
            replacement_fd = original_open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd
            )
            os.close(replacement_fd)
            raise OSError("simulated fstat failure")
        return original_fstat(fd)

    monkeypatch.setattr(sender.os, "fstat", replace_then_fail)
    with pytest.raises(OSError, match="simulated fstat failure"):
        sender._atomic_create_exclusive_at(directory_fd, name, "payload")
    monkeypatch.setattr(sender.os, "fstat", original_fstat)

    with pytest.raises(OSError):
        original_fstat(created_fds[0])
    replacement = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    assert stat.S_ISREG(replacement.st_mode)
    assert replacement.st_size == 0
    original_unlink(name, dir_fd=directory_fd)
    os.close(directory_fd)


@pytest.mark.parametrize("status", [200, 201, 204])
def test_chatgpt_send_success_http_status_sets_submitted(status):
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.req = lambda *_args, **_kwargs: (status, "ok")
    returned_status, _ = api.send("conversation-id", "prompt", "parent-id", "req", "proof")
    assert returned_status == status
    assert api.last_send_certainty == "SUBMITTED"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 422])
def test_chatgpt_send_explicit_rejection_http_status_sets_not_submitted(status):
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.req = lambda *_args, **_kwargs: (status, "rejected")
    returned_status, _ = api.send("conversation-id", "prompt", "parent-id", "req", "proof")
    assert returned_status == status
    assert api.last_send_certainty == "NOT_SUBMITTED"


@pytest.mark.parametrize("status", [429, 500, 418, 0])
def test_chatgpt_send_other_http_status_remains_unknown(status):
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.req = lambda *_args, **_kwargs: (status, "uncertain")
    returned_status, _ = api.send("conversation-id", "prompt", "parent-id", "req", "proof")
    assert returned_status == status
    assert api.last_send_certainty == "UNKNOWN"


def test_chatgpt_send_network_or_response_parse_exception_remains_unknown():
    for failure in (OSError("socket reset"), ValueError("response parse failed")):
        api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)

        def fail_request(*_args, _failure=failure, **_kwargs):
            raise _failure

        api.req = fail_request
        with pytest.raises(type(failure)):
            api.send("conversation-id", "prompt", "parent-id", "req", "proof")
        assert api.last_send_certainty == "UNKNOWN"


def test_post_started_callback_failure_never_calls_conversation_post():
    calls = []

    class FakeAPI:
        is_anon = False
        account = "acct1"

        def requirements(self):
            return "requirements", "proof"

        def send(self, *_args, **_kwargs):
            calls.append("POST")
            return 200, "{}"

    api = FakeAPI()

    def fail_checkpoint():
        calls.append("callback")
        raise RuntimeError("receipt checkpoint failed")

    with pytest.raises(RuntimeError, match="receipt checkpoint failed"):
        sender._send_prompt_impl(
            api, None, "prompt.md", new_chat=True, thinking=False,
            text="prompt", _before_post_callback=fail_checkpoint,
        )
    assert calls == ["callback"]
    assert api.last_send_certainty == "NOT_SUBMITTED"
    assert api.last_send_stage == "conversation_post"


def test_post_started_callback_success_sets_unknown_before_send():
    observed = []

    class FakeAPI:
        is_anon = False
        account = "acct1"

        def requirements(self):
            return "requirements", "proof"

        def send(self, *_args, **_kwargs):
            observed.append(self.last_send_certainty)
            self.last_send_certainty = "NOT_SUBMITTED"
            return 403, "permission denied"

    api = FakeAPI()
    result = sender._send_prompt_impl(
        api, None, "prompt.md", new_chat=True, thinking=False,
        text="prompt", _before_post_callback=lambda: observed.append("POST_STARTED"),
    )
    assert observed == ["POST_STARTED", "UNKNOWN"]
    assert result[0] == 403
    assert api.last_send_certainty == "NOT_SUBMITTED"


def test_chatgpt_send_sets_unknown_before_invoking_request():
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    observed = []

    def inspect_request(*_args, **_kwargs):
        observed.append(api.last_send_certainty)
        return 500, "server error"

    api.req = inspect_request
    api.send("conversation-id", "prompt", "parent-id", "req", "proof")
    assert observed == ["UNKNOWN"]
    assert api.last_send_certainty == "UNKNOWN"


def test_execute_work_item_submit_rejects_account_drift_after_send(tmp_path, monkeypatch):
    args, _observed, _expected = _runtime(tmp_path, monkeypatch)
    api = args[0]
    original_req = api.req

    def drifting_req(method, url, **kwargs):
        api.account = "acct2"
        return original_req(method, url, **kwargs)

    api.req = drifting_req
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True
    assert "account changed" in str(exc.value)


def test_execute_work_item_submit_return_after_submitted_short_circuits_without_log_end(
    tmp_path, monkeypatch
):
    args, observed, expected = _runtime(tmp_path, monkeypatch)
    api = args[0]
    req_calls = []
    api.req = lambda *a, **kw: req_calls.append((a, kw)) or (200, "{}")

    result = sender.execute_work_item_submit(
        *args,
        before_post=lambda _message_id: None,
        return_after_submitted=True,
    )

    assert result == {
        "_reconcile_pending": True,
        "user_message_id": expected["user_message_id"],
        "http_status": 200,
    }
    assert "log_end_target" not in observed
    assert req_calls == []


@pytest.mark.parametrize(
    "bad_id,expected_msg,expect_cause",
    [
        ("not-a-uuid", "submitted user message id is missing or invalid", True),
        (str(uuid.uuid4()).upper(), "submitted user message id is not a canonical UUIDv4", False),
    ],
)
def test_execute_work_item_submit_rejects_invalid_or_non_canonical_post_send_user_message_id(
    tmp_path, monkeypatch, bad_id, expected_msg, expect_cause
):
    args, _observed, _expected = _runtime(tmp_path, monkeypatch)
    orig_send = sender._send_prompt_impl

    def corrupting_send(api, *a, **kw):
        res = orig_send(api, *a, **kw)
        api.last_user_message_id = bad_id
        return res

    monkeypatch.setattr(sender, "_send_prompt_impl", corrupting_send)
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True
    assert expected_msg in str(exc.value)
    assert (exc.value.__cause__ is not None) is expect_cause


@pytest.mark.parametrize("stale_id", [None, "not-a-uuid", str(uuid.uuid4()).upper()])
def test_execute_work_item_submit_replaces_non_canonical_preexisting_user_message_id(
    tmp_path, monkeypatch, stale_id
):
    args, observed, expected = _runtime(tmp_path, monkeypatch)
    api = args[0]
    api.last_user_message_id = stale_id
    seen_before_post = []

    def dynamic_req(_method, _url, **_kwargs):
        return 200, _mapping(
            api.last_user_message_id,
            expected["assistant_message_id"],
            expected["prompt"],
            expected["reply"],
            expected["conversation_id"],
        )

    api.req = dynamic_req
    evidence = sender.execute_work_item_submit(
        *args,
        before_post=lambda mid: seen_before_post.append(mid),
    )

    fresh_id = evidence["user_message_id"]
    assert fresh_id != stale_id
    assert seen_before_post == [fresh_id]
    assert observed["_user_message_id"] == fresh_id
    parsed = uuid.UUID(fresh_id)
    assert parsed.version == 4 and str(parsed) == fresh_id


def test_execute_work_item_submit_log_begin_failure_preserves_api_state(tmp_path, monkeypatch):
    args, observed, _expected = _runtime(tmp_path, monkeypatch)
    api = args[0]
    api._require_secure_reply_archive = False
    api._last_reply_text = "prior-reply"
    prior_user_id = api.last_user_message_id
    api.last_send_certainty = "SUBMITTED"
    root_err = OSError("disk full")
    monkeypatch.setattr(sender, "log_begin", lambda *_a, **_kw: (_ for _ in ()).throw(root_err))

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _mid: None)

    assert exc.value.code == "NOT_SUBMITTED"
    assert exc.value.outcome_unknown is False
    assert exc.value.__cause__ is root_err
    assert api._require_secure_reply_archive is True
    assert api._last_reply_text == "prior-reply"
    assert api.last_user_message_id == prior_user_id
    assert api.last_send_certainty == "SUBMITTED"
    assert observed == {}


@pytest.mark.parametrize("raise_unknown", [False, True])
def test_execute_work_item_submit_log_end_failure_preserves_send_classification(
    tmp_path, monkeypatch, raise_unknown
):
    args, _observed, _expected = _runtime(tmp_path, monkeypatch)
    unknown_err = sender.RemoteSendOutcomeUnknown("post 429 ambiguous", status=429)

    def fake_send(api, *_a, **_kw):
        if raise_unknown:
            api.last_send_certainty = "UNKNOWN"
            raise unknown_err
        api.last_send_certainty = "NOT_SUBMITTED"
        return 429, None, None

    monkeypatch.setattr(sender, "_send_prompt_impl", fake_send)
    monkeypatch.setattr(sender, "log_end", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("log io")))

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _mid: None)

    assert exc.value.status == 429
    if raise_unknown:
        assert exc.value.code == "OUTCOME_UNKNOWN"
        assert exc.value.outcome_unknown is True
        assert exc.value.__cause__ is unknown_err
    else:
        assert exc.value.code == "NOT_SUBMITTED"
        assert exc.value.outcome_unknown is False
