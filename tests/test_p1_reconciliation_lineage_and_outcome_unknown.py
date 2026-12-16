import json
import logging
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from scripts import chatgpt_send as sender
from src.session_ops.direct_client_pkg import reconciliation_engine as re_eng
from src.session_ops.direct_client_pkg.common import SessionOpsError
from tests.test_so_mcp_p2_speed import ClientTestCase

CID = "00000000-0000-4000-8000-000000000099"
UID = "00000000-0000-4000-8000-000000000101"
AID = "00000000-0000-4000-8000-000000000102"
PROMPT = "exact submitted prompt"
REPLY = "verified final reply"


def _msg(mid, role, text=None, created=1.0):
    c = {"content_type": "text", "parts": [text]} if text is not None else None
    return {"id": mid, "author": {"role": role}, "content": c, "create_time": created}


def _verify_mutated(extra_nodes, assistant_parent="tool-node", check_direct=False):
    mapping = {
        "user-node": {"parent": None, "message": _msg(UID, "user", PROMPT, 1.0)},
        "assistant-node": {
            "parent": UID,
            "message": {**_msg(AID, "assistant", REPLY, 2.0), "status": "finished_successfully", "end_turn": True, "recipient": "all"},
        },
        **extra_nodes,
    }
    if assistant_parent is not None:
        mapping["assistant-node"]["parent"] = assistant_parent
    if check_direct:
        assert mapping["assistant-node"]["parent"] == UID
    body = json.dumps({"conversation_id": CID, "mapping": mapping})
    return sender._verify_work_item_mapping(body, UID, PROMPT, {"message_id": AID}, REPLY, CID)


def _node(parent, role):
    return {"parent": parent, "message": {"author": {"role": role}}}


def _tool(msg):
    return {"tool-node": {"parent": "user-node", "message": msg}}


@pytest.mark.parametrize(
    ("extra", "parent", "direct"),
    [
        ({"thoughts-node": _node("user-node", "assistant"), "recap": _node("thoughts-node", "assistant"), "tool-node": _node("recap", "tool")}, "tool-node", False),
        ({}, None, True),
        ({"dev": _node("user-node", "developer")}, "dev", False),
    ],
)
def test_work_item_mapping_accepts_valid_lineage(extra, parent, direct):
    assert _verify_mutated(extra, parent, check_direct=direct) == AID


@pytest.mark.parametrize(
    ("extra", "parent"),
    [
        ({}, str(uuid.uuid4())),
        ({"thoughts-node": _node("tool-node", "assistant"), "tool-node": _node("thoughts-node", "tool")}, "tool-node"),
        ({"u2": {"parent": "user-node", "message": _msg(str(uuid.uuid4()), "user", "another prompt", 1.5)}}, "u2"),
        (_tool("not-a-message-dict"), "tool-node"),
        (_tool(None), "tool-node"),
        ({"tool-node": {"parent": "user-node"}}, "tool-node"),
        (_tool({}), "tool-node"),
        (_tool({"author": {}}), "tool-node"),
        (_tool({"author": {"role": None}}), "tool-node"),
        ({"tool-node": _node("user-node", "unknown_role")}, "tool-node"),
    ],
)
def test_work_item_mapping_rejects_invalid_lineage(extra, parent):
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as raised:
        _verify_mutated(extra, parent)
    assert raised.value.code == "OUTCOME_UNKNOWN" and raised.value.outcome_unknown is True


def _fake_lease_cls(acquired):
    noop = lambda *_a, **_kw: None
    return lambda *_a, **_kw: SimpleNamespace(
        holder="test-holder", fencing_token=1, acquire=lambda: acquired,
        start_renewal=noop, release_flock=noop, release=noop,
    )


@contextmanager
def _apply_patches(*specs):
    with ExitStack() as stack:
        for target, attr, kw in specs:
            stack.enter_context(patch.object(target, attr, **kw))
        yield


class TestReconciliationLeaseContention(ClientTestCase):
    def _gw_client(self):
        client = self.make_client(execution_mode="gateway")
        client._harvest_wakeup = Mock()
        return client

    def _dispatch_setup(self, client):
        executor = SimpleNamespace(submit=Mock())
        conn = MagicMock()
        conn.__enter__.return_value.execute.return_value.fetchall.return_value = [{"account_id": "acct1"}]
        client._prune_terminal_reconciliations = client._cleanup_orphaned_reconciliations = lambda: 0
        client._reconciliation_metrics_snapshot = lambda: {}
        client._maybe_log_reconciliation_metrics = lambda _m: None
        client._connect = client._connect_readonly = lambda: conn
        client._get_harvest_executor = lambda: executor
        return executor

    def test_dispatch_skips_account_until_contention_backoff_expires(self):
        client = self._gw_client()
        executor = self._dispatch_setup(client)
        client._reconciliation_lease_contention_backoff["acct1"] = (1, 10.5)
        for now, expected in ((10.0, 0), (10.6, 1)):
            with patch.object(re_eng.time, "monotonic", return_value=now):
                assert client._dispatch_due_reconciliations() == expected
        executor.submit.assert_called_once_with(client._run_reconciliation_account, "acct1")

    def test_failed_lease_acquisition_sets_backoff_without_wakeup(self):
        client = self._gw_client()
        client._harvest_in_flight_accounts.add("acct1")
        with _apply_patches((re_eng, "AccountReconcileLease", {"new": _fake_lease_cls(False)}), (re_eng.time, "monotonic", {"return_value": 100.0})):
            client._run_reconciliation_account("acct1")
        assert client._reconciliation_lease_contention_backoff["acct1"] == (1, 100.5, 100.0)
        assert "acct1" not in client._harvest_in_flight_accounts
        client._harvest_wakeup.set.assert_not_called()

    def test_successful_lease_acquisition_clears_contention_backoff(self):
        client = self._gw_client()
        client._reconciliation_lease_contention_backoff["acct1"] = (3, 105.0)
        with patch.object(re_eng, "AccountReconcileLease", _fake_lease_cls(True)):
            client._run_reconciliation_account("acct1")
        assert "acct1" not in client._reconciliation_lease_contention_backoff
        client._harvest_wakeup.set.assert_called_once_with()

    def test_repeated_contention_caps_interval_and_recovers_after_cooldown(self):
        client = self._gw_client()
        times = [100.0, 100.5, 101.5, 103.5, *[107.5 + 5 * i for i in range(11)], 160.0]
        delays = []
        bk = client._reconciliation_lease_contention_backoff
        with _apply_patches((re_eng, "AccountReconcileLease", {"new": _fake_lease_cls(False)}), (re_eng.time, "monotonic", {"side_effect": times})), self.assertLogs(level="ERROR") as captured:
            for now in times:
                client._run_reconciliation_account("acct1")
                if bk["acct1"][0] > 0:
                    delays.append(bk["acct1"][1] - now)
        assert 5.0 in delays and max(delays) <= 5.0
        assert bk["acct1"] == (0, 220.0, None)
        out = "\n".join(captured.output)
        assert "chatgpt_reconciliation_lease_contention_budget_exhausted" in out
        assert f"attempts={len(times)}" in out and "entering 60.0s cooldown" in out
        executor = self._dispatch_setup(client)
        for now, expected in ((219.9, 0), (220.0, 1)):
            with patch.object(re_eng.time, "monotonic", return_value=now):
                assert client._dispatch_due_reconciliations() == expected
        executor.submit.assert_called_once_with(client._run_reconciliation_account, "acct1")
        with patch.object(re_eng, "AccountReconcileLease", _fake_lease_cls(True)):
            client._run_reconciliation_account("acct1")
        assert "acct1" not in bk
        client._harvest_wakeup.set.assert_called_once_with()


class TestRemoteSendOutcomeUnknown(ClientTestCase):
    def _send_patches(self, client, *extra):
        return _apply_patches(
            (client, "_active_accounts", {"return_value": ["acct1"]}),
            (client, "_load_rotation_state", {"return_value": {}}),
            (client._cli, "is_unavailable", {"return_value": False}),
            *extra,
        )

    def _create_patches(self, client, side_effect):
        return _apply_patches(
            (client, "_validate_create_account", {"return_value": ("acct1",)}),
            (client, "_get_account_submit_lock", {"return_value": nullcontext()}),
            (client._cli, "load_rotation", {"return_value": {"last": {}}}),
            (client._cli, "create_chat_rotating", {"side_effect": side_effect}),
            (client._cli, "ROTATION_PRIMARY", {"new": ()}),
        )

    def _enqueue(self, client, op, args, key):
        return client.enqueue(principal_id="principal-p1", tenant_id="tenant-p1", operation=op, arguments=args, idempotency_key=key)

    def _assert_terminal_and_logs(self, client, job_id, captured):
        with client._connect() as conn:
            failed = conn.execute("SELECT status,phase,outcome_unknown,error_json,completed_at FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()
        assert failed["status"] == "failed" and failed["outcome_unknown"] == 1
        assert json.loads(failed["error_json"]) == {"code": "OUTCOME_UNKNOWN", "retryable": False}
        formatted = "\n".join(logging.Formatter().format(r) for r in captured.records)
        for out in ("\n".join(captured.output), formatted):
            assert "chatgpt_job_failed" in out and "chatgpt_job_crashed" not in out and "Traceback (most recent call last)" not in out
        assert all(r.exc_info is None for r in captured.records)
        return failed

    def test_session_send_unknown_is_structured_and_durably_terminal(self):
        client = self.make_client()
        cid = str(uuid.uuid4())
        client._store_owner(cid, "tenant-p1", "principal-p1", "acct1")
        with self._send_patches(client, (client._executor, "submit", {})):
            job = self._enqueue(client, "session.send", {"conversation_id": cid, "prompt": "ambiguous send"}, "p1-outcome-unknown-send")
        api = SimpleNamespace(last_send_certainty=None, last_send_stage="conversation_post", last_failure_status=None, last_status=None)
        err = client._cli.RemoteSendOutcomeUnknown("conversation POST outcome is unknown", status=429)
        with self._send_patches(client, (client._cli, "ChatGPTAPI", {"return_value": api}), (client._cli, "send_prompt", {"side_effect": err})), self.assertLogs(
            "src.session_ops.chatgpt_direct_client", level=logging.WARNING
        ) as captured:
            client._execute_job(job["job_id"])
        self._assert_terminal_and_logs(client, job["job_id"], captured)
        with client._connect() as conn:
            assert conn.execute("SELECT state FROM chatgpt_session_send_attempts WHERE job_id=?", (job["job_id"],)).fetchone()["state"] == "OUTCOME_UNKNOWN"

    def test_session_create_also_translates_remote_unknown(self):
        client = self.make_client(execution_mode="gateway")
        err = client._cli.RemoteSendOutcomeUnknown("create POST outcome is unknown", status=503)
        row = {"job_id": "cgj_p1-create-unknown", "active_attempt_id": "sca_p1-create-unknown"}
        with self._create_patches(client, err), pytest.raises(SessionOpsError) as raised:
            client._run_session_create(row, tenant_id="tenant-p1", principal_id="principal-p1", requested="acct1", prompt_path=None)
        assert raised.value.code == "OUTCOME_UNKNOWN" and raised.value.retryable is False and raised.value.status == 503

    def test_session_create_remote_unknown_is_durably_terminal(self):
        client = self.make_client()
        with patch.object(client._executor, "submit"), patch.object(client, "_validate_create_account", return_value=("acct1",)):
            job = self._enqueue(client, "session.create", {"account": "acct1", "prompt": "ambiguous create"}, "p1-outcome-unknown-create-durable")
        err = client._cli.RemoteSendOutcomeUnknown("create POST outcome is unknown", status=503)
        uid3 = "00000000-0000-4000-8000-000000000103"
        def ambiguous_create(_p, **kw):
            kw["work_item_context"]["before_post"]("acct1", uid3)
            raise err
        with self._create_patches(client, ambiguous_create), self.assertLogs("src.session_ops.chatgpt_direct_client", level="WARNING") as captured:
            client._execute_job(job["job_id"])
        failed = self._assert_terminal_and_logs(client, job["job_id"], captured)
        assert failed["phase"] == "completed" and failed["completed_at"] is not None
        with client._connect() as conn:
            rcpt = conn.execute("SELECT state,http_status,user_message_id FROM chatgpt_session_create_receipts WHERE job_id=?", (job["job_id"],)).fetchone()
        assert rcpt["state"] == "OUTCOME_UNKNOWN" and rcpt["user_message_id"] == uid3
