"""Submit-only 429 cooldown schema, persistence, and CLI callback contracts."""
from __future__ import annotations

import sqlite3
import time
import pytest
from unittest import mock

from scripts import chatgpt_send as sender
from tests.test_chatgpt_direct_client import make_client
from tests.test_chatgpt_requirements_failure import RequirementsFailureAPI


def test_submit_cooldown_schema_and_harvest_namespace_are_independent(tmp_path):
    client = make_client(tmp_path / "submit-schema")
    try:
        with client._connect() as conn:
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        assert "chatgpt_submit_account_cooldowns" in tables
        assert "chatgpt_account_cooldowns" in tables

        deadline = time.time() + 90.0
        assert client._record_submit_rate_limit("acct1", deadline) is True
        assert client._get_submit_cooldown_until("acct1") >= deadline - 1.0
        assert client._get_harvest_cooldown_until("acct1") == 0.0
        with client._connect() as conn:
            submit = conn.execute(
                "SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
            harvest = conn.execute(
                "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
        assert submit is not None and submit["cooldown_until"]
        assert harvest is None
    finally:
        client.stop()


def test_submit_cooldown_sqlite_failure_isolated_from_harvest_state(tmp_path):
    client = make_client(tmp_path / "submit-persist-failure")
    try:
        with client._connect() as conn:
            conn.execute("DROP TABLE chatgpt_submit_account_cooldowns")
        deadline = time.time() + 90.0
        assert client._record_submit_rate_limit("acct1", deadline) is False
        # The in-process submit deadline remains conservative, while the
        # Harvest cooldown namespace and its database row stay untouched.
        assert client._get_submit_cooldown_until("acct1") >= deadline - 1.0
        assert client._get_harvest_cooldown_until("acct1") == 0.0
        with client._connect() as conn:
            assert conn.execute(
                "SELECT 1 FROM chatgpt_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone() is None
    finally:
        client.stop()


def test_harvest_cooldown_persistence_failure_is_verified_and_quarantined(tmp_path):
    client = make_client(tmp_path / "harvest-persist-failure")
    quarantined = []
    try:
        client._jitter_fn = lambda lo, hi: lo
        client._persist_account_cooldown = lambda *args, **kwargs: None
        client._quarantine_account = lambda account, reason, **kwargs: quarantined.append(
            (account, reason, kwargs)
        )
        _until, seconds = client._record_harvest_rate_limit("acct1")
        assert seconds >= 60.0
        assert quarantined
        assert quarantined[0][0] == "acct1"
        assert "persistence failed" in quarantined[0][1]
    finally:
        client.stop()


@pytest.mark.parametrize(("failure_stage", "submitted"), (("requirements", False), ("conversation", True)))
def test_work_item_create_429_callback_persists_submit_lane_without_rotation_quarantine(
    tmp_path, failure_stage, submitted,
):
    client = make_client(tmp_path / "callback-client")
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
                    "on_rate_limited": lambda account, seconds: client._record_submit_rate_limit(
                        account, time.time() + seconds
                    )
                },
            )
        assert (status, conv) == (429, None)
        assert attempts[0]["cooldown_persisted"] is True
        assert state["unavailable"] == {}
        assert client._get_submit_cooldown_until("acct1") > time.time()
        assert client._get_harvest_cooldown_until("acct1") <= 0
    finally:
        client.stop()


def test_explicit_cli_429_helper_persists_submit_cooldown(tmp_path):
    database = tmp_path / "cli-submit.sqlite3"

    class Store:
        def _connect(self):
            return sqlite3.connect(database)

    assert sender._persist_cli_submit_cooldown(Store(), "acct1", 75) is True
    assert sender._persist_cli_submit_cooldown(database, "acct2", 75) is True
    with sqlite3.connect(database) as conn:
        acct1 = conn.execute(
            "SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account='acct1'"
        ).fetchone()
        acct2 = conn.execute(
            "SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account='acct2'"
        ).fetchone()
    assert acct1 is not None and acct1[0]
    assert acct2 is not None and acct2[0]


def test_submit_cli_cooldown_rejects_missing_store_and_account(tmp_path):
    assert sender._persist_cli_submit_cooldown(None, "acct1", 75) is False
    assert sender._persist_cli_submit_cooldown(":memory:", "", 75) is False
    assert sender._persist_cli_submit_cooldown(tmp_path / "x.sqlite3", "acct1", "bad") is False


@pytest.mark.parametrize("mode", ("returns_false", "raises", "lock_timeout"))
def test_work_item_create_429_callback_failure_falls_back_to_rotation_quarantine(mode):
    api = RequirementsFailureAPI(429, "rate limited", retry_after=75)
    state = {"failures": {}, "unavailable": {}}
    attempts = []

    def fake_send_prompt(*args, **kwargs):
        api.last_failure_stage = "requirements"
        api.last_failure_submitted = False
        return 429, None, None

    def fake_mutate(fn):
        if mode == "lock_timeout":
            return {"failures": {}, "unavailable": {}}
        fn(state)
        return state

    def failing_cb(account, seconds):
        if mode == "raises":
            raise RuntimeError("sqlite down")
        return False

    with mock.patch.object(sender, "ChatGPTAPI", return_value=api), \
            mock.patch.object(sender, "send_prompt", side_effect=fake_send_prompt), \
            mock.patch.object(sender, "mutate_rotation", side_effect=fake_mutate):
        status, conv = sender._attempt_create(
            state, "acct1", "prompt.md", attempts,
            work_item_context={"on_rate_limited": failing_cb},
        )
    assert (status, conv) == ("COOLDOWN_PERSISTENCE_FAILED", None)
    expected_q = mode != "lock_timeout"
    assert attempts[0]["fallback_quarantined"] is expected_q
    assert ("acct1" in state["unavailable"]) is expected_q
