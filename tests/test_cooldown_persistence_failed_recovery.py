from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

from tests.test_chatgpt_direct_client import make_client


def _set_health(client, account: str, state: str, reason: str = "test") -> None:
    now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with client._db_lock, client._connect() as conn:
        conn.execute(
            """INSERT INTO chatgpt_account_health(account, state, reason, updated_at)
               VALUES(?, ?, ?, ?)
               ON CONFLICT(account) DO UPDATE SET
                   state=excluded.state,
                   reason=excluded.reason,
                   updated_at=excluded.updated_at""",
            (account, state, reason, now_ts),
        )


def _expire_emergency_quarantine_marker(client, account: str) -> None:
    past_deadline = time.time() - 5.0
    marker = client.runtime_dir / "account-quarantine.json"
    payload = {
        "version": 1,
        "accounts": {
            account: {
                "until": past_deadline,
                "reason": "cooldown persistence failed",
            }
        },
    }
    marker.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(marker, 0o600)
    client._emergency_quarantine_deadlines[account] = past_deadline


def test_cooldown_persistence_failed_stays_quarantined_while_window_active(tmp_path):
    client = make_client(tmp_path)
    try:
        client._quarantine_account(
            "acct1",
            "harvest 429 cooldown persistence failed",
            cooldown_seconds=120,
        )
        assert client._account_health("acct1")[0] == "cooldown_persistence_failed"
        assert client._recover_expired_cooldown_quarantines() == []
        assert "acct1" not in client._active_accounts()
        assert "acct2" in client._active_accounts()

        # Subsequent cooldown persistence while emergency quarantine window is
        # still active must NOT prematurely un-quarantine the account.
        client._persist_account_cooldown("acct1", time.time() + 120.0)
        assert client._account_health("acct1")[0] == "cooldown_persistence_failed"
        assert "acct1" not in client._active_accounts()
    finally:
        client.stop()


def test_cooldown_persistence_failed_auto_recovers_after_window_expires(tmp_path):
    client = make_client(tmp_path)
    try:
        client._quarantine_account(
            "acct1",
            "harvest 429 cooldown persistence failed",
            cooldown_seconds=10,
        )
        assert "acct1" not in client._active_accounts()

        _expire_emergency_quarantine_marker(client, "acct1")

        # Admission via _active_accounts() automatically recovers expired rows.
        admitted = client._active_accounts()
        assert "acct1" in admitted
        assert client._account_health("acct1")[0] == "active"
    finally:
        client.stop()


def test_cooldown_persistence_failed_respects_active_db_cooldown_until_expiry(tmp_path):
    client = make_client(tmp_path)
    try:
        client._quarantine_account(
            "acct1",
            "harvest 429 cooldown persistence failed",
            cooldown_seconds=10,
        )
        future_ts = (datetime.now(timezone.utc) + timedelta(seconds=180)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        with client._db_lock, client._connect() as conn:
            conn.execute(
                """INSERT INTO chatgpt_account_cooldowns(account, cooldown_until, updated_at)
                   VALUES(?, ?, ?)
                   ON CONFLICT(account) DO UPDATE SET
                       cooldown_until=excluded.cooldown_until,
                       updated_at=excluded.updated_at""",
                ("acct1", future_ts, future_ts),
            )
        _expire_emergency_quarantine_marker(client, "acct1")

        # Still inside DB cooldown_until window -> must stay quarantined.
        assert client._recover_expired_cooldown_quarantines() == []
        assert client._account_health("acct1")[0] == "cooldown_persistence_failed"
        assert "acct1" not in client._active_accounts()

        # Once DB cooldown_until expires -> auto-recovers.
        past_ts = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        with client._db_lock, client._connect() as conn:
            conn.execute(
                "UPDATE chatgpt_account_cooldowns SET cooldown_until=? WHERE account=?",
                (past_ts, "acct1"),
            )
        assert client._recover_expired_cooldown_quarantines() == ["acct1"]
        assert client._account_health("acct1")[0] == "active"
        assert "acct1" in client._active_accounts()
    finally:
        client.stop()


def test_cooldown_persistence_failed_recovers_on_subsequent_persist_success(tmp_path):
    client = make_client(tmp_path)
    try:
        # Simulate stale DB quarantine after emergency marker expired.
        _set_health(
            client,
            "acct1",
            "cooldown_persistence_failed",
            "harvest 429 cooldown persistence failed",
        )
        client._persist_account_cooldown("acct1", time.time() + 45.0)
        assert client._account_health("acct1")[0] == "active"

        # Also verify clearing cooldown recovers stale quarantine when no
        # newer active cooldown exists.
        _set_health(
            client,
            "acct1",
            "cooldown_persistence_failed",
            "harvest 429 cooldown persistence failed",
        )
        client._persist_account_cooldown("acct1", None)
        assert client._account_health("acct1")[0] == "active"

        # Stale CAS clear that leaves another worker's future cooldown intact
        # must NOT recover cooldown_persistence_failed.
        future = time.time() + 180.0
        client._persist_account_cooldown("acct1", future)
        _set_health(
            client,
            "acct1",
            "cooldown_persistence_failed",
            "harvest 429 cooldown persistence failed",
        )
        client._persist_account_cooldown(
            "acct1", None, expected_cooldown_until=time.time() + 5.0
        )
        assert client._account_health("acct1")[0] == "cooldown_persistence_failed"
    finally:
        client.stop()


def test_cooldown_recovery_never_touches_auth_unavailable_or_operator_disabled(tmp_path):
    client = make_client(tmp_path)
    try:
        _set_health(client, "acct1", "auth_unavailable", "HTTP 401")
        _set_health(
            client,
            "acct2",
            "cooldown_persistence_failed",
            "harvest 429 cooldown persistence failed",
        )

        # Operator-disable acct2 first: must NOT be auto-recovered.
        client._cli.mutate_rotation(
            lambda st: st.setdefault("operator_disabled", []).append("acct2")
        )
        assert client._recover_expired_cooldown_quarantines() == []
        assert client._account_health("acct1")[0] == "auth_unavailable"
        assert client._account_health("acct2")[0] == "cooldown_persistence_failed"

        # Remove operator_disabled from acct2 -> only acct2 recovers; acct1 stays auth_unavailable.
        client._cli.mutate_rotation(
            lambda st: st.update({"operator_disabled": []})
        )
        assert client._recover_expired_cooldown_quarantines() == ["acct2"]
        assert client._account_health("acct2")[0] == "active"
        assert client._account_health("acct1")[0] == "auth_unavailable"

        # Subsequent _persist_account_cooldown on auth_unavailable must NEVER flip it to active.
        client._persist_account_cooldown("acct1", time.time() + 30.0)
        assert client._account_health("acct1")[0] == "auth_unavailable"
        client._persist_account_cooldown("acct1", None)
        assert client._account_health("acct1")[0] == "auth_unavailable"
    finally:
        client.stop()
