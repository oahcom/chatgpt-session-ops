import json
import logging
import threading
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from scripts import chatgpt_send as sender
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.direct_client_pkg import reconciliation_engine
from src.session_ops.direct_client_pkg.common import SessionOpsError
from tests.test_so_mcp_p2_speed import ClientTestCase


CONVERSATION_ID = "00000000-0000-4000-8000-000000000099"
USER_MESSAGE_ID = "00000000-0000-4000-8000-000000000101"
ASSISTANT_MESSAGE_ID = "00000000-0000-4000-8000-000000000102"
PROMPT = "exact submitted prompt"
REPLY = "verified final reply"


def _message(message_id, role, text=None, created=1.0):
    content = {"content_type": "text", "parts": [text]} if text is not None else None
    return {
        "id": message_id,
        "author": {"role": role},
        "content": content,
        "create_time": created,
    }


def _lineage_mapping():
    return {
        "user-node": {
            "parent": None,
            "message": _message(USER_MESSAGE_ID, "user", PROMPT, 1.0),
        },
        "assistant-node": {
            "parent": USER_MESSAGE_ID,
            "message": {
                **_message(ASSISTANT_MESSAGE_ID, "assistant", REPLY, 2.0),
                "status": "finished_successfully",
                "end_turn": True,
                "recipient": "all",
            },
        },
    }


def _verify(mapping):
    body = json.dumps({
        "conversation_id": CONVERSATION_ID,
        "mapping": mapping,
    })
    return sender._verify_work_item_mapping(
        body,
        USER_MESSAGE_ID,
        PROMPT,
        {"message_id": ASSISTANT_MESSAGE_ID},
        REPLY,
        CONVERSATION_ID,
    )


def _intermediate(parent, role):
    return {
        "parent": parent,
        "message": {"author": {"role": role}},
    }


def test_work_item_mapping_accepts_multi_hop_thinking_and_tool_lineage():
    mapping = _lineage_mapping()
    mapping["thoughts-node"] = _intermediate("user-node", "assistant")
    mapping["reasoning-recap-node"] = _intermediate("thoughts-node", "assistant")
    mapping["tool-node"] = _intermediate("reasoning-recap-node", "tool")
    mapping["assistant-node"]["parent"] = "tool-node"

    assert _verify(mapping) == ASSISTANT_MESSAGE_ID


def test_work_item_mapping_keeps_direct_child_fast_path():
    mapping = _lineage_mapping()

    assert mapping["assistant-node"]["parent"] == USER_MESSAGE_ID
    assert _verify(mapping) == ASSISTANT_MESSAGE_ID


def test_work_item_mapping_accepts_intermediate_developer_role():
    mapping = _lineage_mapping()
    mapping["developer-node"] = _intermediate("user-node", "developer")
    mapping["assistant-node"]["parent"] = "developer-node"

    assert _verify(mapping) == ASSISTANT_MESSAGE_ID


def test_work_item_mapping_rejects_dangling_parent_fail_closed():
    mapping = _lineage_mapping()
    mapping["assistant-node"]["parent"] = str(uuid.uuid4())

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as raised:
        _verify(mapping)

    assert raised.value.code == "OUTCOME_UNKNOWN"
    assert raised.value.outcome_unknown is True


def test_work_item_mapping_rejects_parent_cycle_fail_closed():
    mapping = _lineage_mapping()
    mapping["thoughts-node"] = _intermediate("tool-node", "assistant")
    mapping["tool-node"] = _intermediate("thoughts-node", "tool")
    mapping["assistant-node"]["parent"] = "tool-node"

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as raised:
        _verify(mapping)

    assert raised.value.code == "OUTCOME_UNKNOWN"


def test_work_item_mapping_rejects_intervening_second_user_message():
    mapping = _lineage_mapping()
    mapping["later-user-node"] = {
        "parent": "user-node",
        "message": _message(str(uuid.uuid4()), "user", "another prompt", 1.5),
    }
    mapping["assistant-node"]["parent"] = "later-user-node"

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as raised:
        _verify(mapping)

    assert raised.value.code == "OUTCOME_UNKNOWN"


def test_work_item_mapping_rejects_malformed_intermediate_message():
    mapping = _lineage_mapping()
    mapping["tool-node"] = {
        "parent": "user-node",
        "message": "not-a-message-dict",
    }
    mapping["assistant-node"]["parent"] = "tool-node"

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as raised:
        _verify(mapping)

    assert raised.value.code == "OUTCOME_UNKNOWN"


@pytest.mark.parametrize("message_value", [None, pytest.param("absent", id="absent")])
def test_work_item_mapping_rejects_missing_or_null_intermediate_message(message_value):
    mapping = _lineage_mapping()
    intermediate = {"parent": "user-node"}
    if message_value != "absent":
        intermediate["message"] = message_value
    mapping["tool-node"] = intermediate
    mapping["assistant-node"]["parent"] = "tool-node"

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as raised:
        _verify(mapping)

    assert raised.value.code == "OUTCOME_UNKNOWN"
    assert raised.value.outcome_unknown is True


@pytest.mark.parametrize("message", [{}, {"author": {}}, {"author": {"role": None}}])
def test_work_item_mapping_rejects_missing_intermediate_author_or_role(message):
    mapping = _lineage_mapping()
    mapping["tool-node"] = {"parent": "user-node", "message": message}
    mapping["assistant-node"]["parent"] = "tool-node"

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as raised:
        _verify(mapping)

    assert raised.value.code == "OUTCOME_UNKNOWN"


def test_work_item_mapping_rejects_disallowed_intermediate_role():
    mapping = _lineage_mapping()
    mapping["tool-node"] = _intermediate("user-node", "unknown_role")
    mapping["assistant-node"]["parent"] = "tool-node"

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as raised:
        _verify(mapping)

    assert raised.value.code == "OUTCOME_UNKNOWN"
    assert raised.value.outcome_unknown is True


class _DueCursor:
    def fetchall(self):
        return [{"account_id": "acct1"}]


class _DueConnection:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, *_args):
        return _DueCursor()


def test_reconciliation_dispatch_skips_account_until_contention_backoff_expires():
    client = object.__new__(ChatGPTDirectClient)
    executor = SimpleNamespace(submit=Mock())
    client._closed = False
    client._prune_terminal_reconciliations = lambda: None
    client._cleanup_orphaned_reconciliations = lambda: None
    client._reconciliation_metrics_snapshot = lambda: {}
    client._maybe_log_reconciliation_metrics = lambda _metrics: None
    client._connect = lambda: _DueConnection()
    client._db_lock = threading.Lock()
    client._get_harvest_executor = lambda: executor
    client._harvest_in_flight_lock = threading.Lock()
    client._harvest_in_flight_accounts = set()
    client._reconciliation_lease_contention_lock = threading.Lock()
    client._reconciliation_lease_contention_backoff = {"acct1": (1, 10.5)}

    with patch.object(reconciliation_engine.time, "monotonic", return_value=10.0):
        assert client._dispatch_due_reconciliations() == 0
    executor.submit.assert_not_called()

    with patch.object(reconciliation_engine.time, "monotonic", return_value=10.6):
        assert client._dispatch_due_reconciliations() == 1
    executor.submit.assert_called_once_with(client._run_reconciliation_account, "acct1")


class TestReconciliationLeaseContention(ClientTestCase):
    def test_failed_lease_acquisition_sets_backoff_without_wakeup(self):
        client = self.make_client(execution_mode="gateway")
        wakeup = Mock()
        client._harvest_wakeup = wakeup
        client._harvest_in_flight_accounts.add("acct1")

        class ContendedLease:
            def __init__(self, *_args, **_kwargs):
                pass

            def acquire(self):
                return False

            def release(self):
                pass

        with patch.object(
            reconciliation_engine, "AccountReconcileLease", ContendedLease
        ), patch.object(reconciliation_engine.time, "monotonic", return_value=100.0):
            client._run_reconciliation_account("acct1")

        assert client._reconciliation_lease_contention_backoff["acct1"] == (1, 100.5, 100.0)
        assert "acct1" not in client._harvest_in_flight_accounts
        wakeup.set.assert_not_called()

    def test_successful_lease_acquisition_clears_contention_backoff(self):
        client = self.make_client(execution_mode="gateway")
        wakeup = Mock()
        client._harvest_wakeup = wakeup
        client._reconciliation_lease_contention_backoff["acct1"] = (3, 105.0)

        class AcquiredLease:
            holder = "test-holder"
            fencing_token = 1

            def __init__(self, *_args, **_kwargs):
                pass

            def acquire(self):
                return True

            def start_renewal(self):
                pass

            def release_flock(self):
                pass

            def release(self):
                pass

        with patch.object(
            reconciliation_engine, "AccountReconcileLease", AcquiredLease
        ):
            client._run_reconciliation_account("acct1")

        assert "acct1" not in client._reconciliation_lease_contention_backoff
        wakeup.set.assert_called_once_with()

    def test_repeated_contention_caps_interval_and_stops_at_cumulative_deadline(self):
        client = self.make_client(execution_mode="gateway")
        client._harvest_wakeup = Mock()

        class ContendedLease:
            def __init__(self, *_args, **_kwargs):
                pass

            def acquire(self):
                return False

            def release(self):
                pass

        times = [100.0, 100.5, 101.5, 103.5, 107.5, 112.5, 117.5, 122.5,
                 127.5, 132.5, 137.5, 142.5, 147.5, 152.5, 157.5, 160.0]
        observed_delays = []
        with patch.object(
            reconciliation_engine, "AccountReconcileLease", ContendedLease
        ), patch.object(
            reconciliation_engine.time, "monotonic", side_effect=times
        ), self.assertLogs(
            level="ERROR"
        ) as captured:
            for now in times:
                client._run_reconciliation_account("acct1")
                state = client._reconciliation_lease_contention_backoff["acct1"]
                if state[1] != float("inf"):
                    observed_delays.append(state[1] - now)

        attempts, next_retry_at, started_at = client._reconciliation_lease_contention_backoff["acct1"]
        assert attempts == len(times)
        assert 5.0 in observed_delays
        assert max(observed_delays) <= 5.0
        assert started_at == 100.0
        assert next_retry_at == float("inf")
        output = "\n".join(captured.output)
        assert "chatgpt_reconciliation_lease_contention_budget_exhausted" in output
        assert "operator intervention required" in output


class TestRemoteSendOutcomeUnknown(ClientTestCase):
    def test_session_send_unknown_is_structured_and_durably_terminal(self):
        client = self.make_client()
        conversation_id = str(uuid.uuid4())
        client._store_owner(conversation_id, "tenant-p1", "principal-p1", "acct1")
        with patch.object(
            client, "_active_accounts", return_value=["acct1"]
        ), patch.object(
            client, "_load_rotation_state", return_value={}
        ), patch.object(
            client._cli, "is_unavailable", return_value=False
        ), patch.object(client._executor, "submit"):
            job = client.enqueue(
                principal_id="principal-p1",
                tenant_id="tenant-p1",
                operation="session.send",
                arguments={
                    "conversation_id": conversation_id,
                    "prompt": "ambiguous send",
                },
                idempotency_key="p1-outcome-unknown-send",
            )

        api = SimpleNamespace(
            last_send_certainty=None,
            last_send_stage="conversation_post",
            last_failure_status=None,
            last_status=None,
        )
        remote_error = client._cli.RemoteSendOutcomeUnknown(
            "conversation POST outcome is unknown", status=429
        )
        with patch.object(
            client, "_active_accounts", return_value=["acct1"]
        ), patch.object(
            client, "_load_rotation_state", return_value={}
        ), patch.object(
            client._cli, "is_unavailable", return_value=False
        ), patch.object(
            client._cli, "ChatGPTAPI", return_value=api
        ), patch.object(
            client._cli, "send_prompt", side_effect=remote_error
        ):
            with self.assertLogs(
                "src.session_ops.chatgpt_direct_client", level=logging.WARNING
            ) as captured:
                client._execute_job(job["job_id"])

        with client._connect() as conn:
            attempt = conn.execute(
                "SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?",
                (job["job_id"],),
            ).fetchone()
            failed = conn.execute(
                "SELECT status,outcome_unknown,error_json FROM chatgpt_jobs WHERE job_id=?",
                (job["job_id"],),
            ).fetchone()

        error = json.loads(failed["error_json"])
        assert attempt["state"] == "OUTCOME_UNKNOWN"
        assert failed["status"] == "failed"
        assert failed["outcome_unknown"] == 1
        assert error == {"code": "OUTCOME_UNKNOWN", "retryable": False}
        captured_output = "\n".join(captured.output)
        formatted_output = "\n".join(
            logging.Formatter().format(record) for record in captured.records
        )
        for output in (captured_output, formatted_output):
            assert "chatgpt_job_failed" in output
            assert "chatgpt_job_crashed" not in output
            assert "Traceback (most recent call last)" not in output
        assert all(record.exc_info is None for record in captured.records)

    def test_session_create_also_translates_remote_unknown(self):
        client = self.make_client(execution_mode="gateway")
        remote_error = client._cli.RemoteSendOutcomeUnknown(
            "create POST outcome is unknown", status=503
        )
        row = {
            "job_id": "cgj_p1-create-unknown",
            "active_attempt_id": "sca_p1-create-unknown",
        }
        with patch.object(
            client, "_validate_create_account", return_value=("acct1",)
        ), patch.object(
            client, "_get_account_submit_lock", return_value=nullcontext()
        ), patch.object(
            client._cli, "load_rotation", return_value={"last": {}}
        ), patch.object(
            client._cli, "create_chat_rotating", side_effect=remote_error
        ), patch.object(client._cli, "ROTATION_PRIMARY", ()):
            with pytest.raises(SessionOpsError) as raised:
                client._run_session_create(
                    row,
                    tenant_id="tenant-p1",
                    principal_id="principal-p1",
                    requested="acct1",
                    prompt_path=None,
                )

        assert raised.value.code == "OUTCOME_UNKNOWN"
        assert raised.value.retryable is False
        assert raised.value.status == 503

    def test_session_create_remote_unknown_is_durably_terminal(self):
        client = self.make_client()
        with patch.object(client._executor, "submit"), patch.object(
            client, "_validate_create_account", return_value=("acct1",)
        ):
            job = client.enqueue(
                principal_id="principal-p1",
                tenant_id="tenant-p1",
                operation="session.create",
                arguments={"account": "acct1", "prompt": "ambiguous create"},
                idempotency_key="p1-outcome-unknown-create-durable",
            )

        remote_error = client._cli.RemoteSendOutcomeUnknown(
            "create POST outcome is unknown", status=503
        )

        def ambiguous_create(_prompt_path, **kwargs):
            kwargs["work_item_context"]["before_post"](
                "acct1", "00000000-0000-4000-8000-000000000103"
            )
            raise remote_error

        with patch.object(
            client, "_validate_create_account", return_value=("acct1",)
        ), patch.object(
            client, "_get_account_submit_lock", return_value=nullcontext()
        ), patch.object(
            client._cli, "load_rotation", return_value={"last": {}}
        ), patch.object(
            client._cli, "create_chat_rotating", side_effect=ambiguous_create
        ), patch.object(client._cli, "ROTATION_PRIMARY", ()):
            with self.assertLogs(
                "src.session_ops.chatgpt_direct_client", level="WARNING"
            ) as captured:
                client._execute_job(job["job_id"])

        with client._connect() as conn:
            failed = conn.execute(
                "SELECT status,phase,outcome_unknown,error_json,completed_at FROM chatgpt_jobs WHERE job_id=?",
                (job["job_id"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT state,http_status,user_message_id FROM chatgpt_session_create_receipts WHERE job_id=?",
                (job["job_id"],),
            ).fetchone()

        assert failed["status"] == "failed"
        assert failed["phase"] == "completed"
        assert failed["completed_at"] is not None
        assert failed["outcome_unknown"] == 1
        assert json.loads(failed["error_json"]) == {
            "code": "OUTCOME_UNKNOWN", "retryable": False
        }
        assert receipt["state"] == "OUTCOME_UNKNOWN"
        assert receipt["user_message_id"] == "00000000-0000-4000-8000-000000000103"
        output = "\n".join(captured.output)
        assert "chatgpt_job_failed" in output
        assert "chatgpt_job_crashed" not in output
