"""Regression tests for Track 1 P0: revoked account exclusion & send/harvest cooldown decoupling."""
from __future__ import annotations

import json
import os
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import scripts.chatgpt_send as cli
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.direct_client_pkg.common import SessionOpsError
from tests.test_so_mcp_p2_speed import ClientTestCase


def _write_fake_creds(root: str, accounts: list[str]) -> None:
    for acct in accounts:
        d = os.path.join(root, "accounts", acct)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "cookies.json"), "w", encoding="utf-8") as fh:
            json.dump([{"name": "__Secure-next-auth.session-token", "value": "tok", "domain": ".chatgpt.com"}], fh)
        with open(os.path.join(d, "access_token.txt"), "w", encoding="utf-8") as fh:
            fh.write("eyJhbGciOiJub25lIn0.test.sig")


def test_env_disabled_accounts_excluded_from_rotation_and_proxy_pool(monkeypatch, tmp_path):
    _write_fake_creds(str(tmp_path), [f"acct{i}" for i in range(1, 13)])
    rot_file = tmp_path / "account-rotation.json"
    rot_file.write_text(json.dumps({"order": [f"acct{i}" for i in range(1, 13)], "cursor": 0}), encoding="utf-8")

    monkeypatch.setattr(cli, "AUTH_BASE", str(tmp_path))
    monkeypatch.setattr(cli, "BASE", str(tmp_path))
    monkeypatch.setattr(cli, "ROTATION_FILE", str(rot_file))
    monkeypatch.setattr(cli, "ROTATION_PRIMARY", None)
    monkeypatch.setenv("SO_MCP_DISABLED_ACCOUNTS", "acct2,acct9,acct10,acct12")
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7916")
    monkeypatch.setattr(cli, "_tcp_alive", lambda host, port: True)
    cli._proxy_cooldown_reset()
    cli._invalidate_proxy_cache()

    primary = cli._rotation_primary()
    for revoked in ("acct2", "acct9", "acct10", "acct12"):
        assert revoked not in primary
    for healthy in ("acct5", "acct7", "acct8", "acct11"):
        assert healthy in primary

    st = cli.load_rotation()
    assert {"acct2", "acct9", "acct10", "acct12"}.issubset(set(st["operator_disabled"]))
    plan = cli.rotation_plan(st)
    for revoked in ("acct2", "acct9", "acct10", "acct12"):
        assert revoked not in plan

    # On-disk account-rotation.json must remain unmutated for clean rollback.
    on_disk = json.loads(rot_file.read_text(encoding="utf-8"))
    assert "operator_disabled" not in on_disk

    # Revoked accounts must not receive pooled proxies; healthy accounts keep fixed ports.
    for revoked in ("acct2", "acct9", "acct10", "acct12"):
        assert cli.resolve_proxy_info(account=revoked)["source"] != "env:CHATGPT_PROXY_PORT_POOL"
    assert cli.resolve_proxy_info(account="acct5")["url"] == "http://127.0.0.1:7905"
    assert cli.resolve_proxy_info(account="acct7")["url"] == "http://127.0.0.1:7907"
    assert cli.resolve_proxy_info(account="acct8")["url"] == "http://127.0.0.1:7908"
    assert cli.resolve_proxy_info(account="acct11")["url"] == "http://127.0.0.1:7911"

    # Disabled account ports (7902/7909/7910/7912) become available as reserve slots.
    cli._proxy_mark_cooldown("http://127.0.0.1:7905", reason="test")
    failover = cli.resolve_proxy_info(account="acct5")
    assert failover["source"] == "env:CHATGPT_PROXY_PORT_POOL"
    assert failover["url"] in {
        "http://127.0.0.1:7902",
        "http://127.0.0.1:7909",
        "http://127.0.0.1:7910",
        "http://127.0.0.1:7912",
        "http://127.0.0.1:7913",
        "http://127.0.0.1:7914",
        "http://127.0.0.1:7915",
        "http://127.0.0.1:7916",
    }


def test_env_disabled_accounts_fail_closed_on_malformed_entry(monkeypatch):
    monkeypatch.setenv("SO_MCP_DISABLED_ACCOUNTS", "acct2,invalid_acct")
    with pytest.raises(ValueError, match="invalid account identity"):
        cli._env_disabled_accounts()


def test_submit_and_harvest_cooldowns_are_isolated_across_sqlite_restart(tmp_path):
    accounts_dir = tmp_path / "accounts"
    _write_fake_creds(str(tmp_path), ["acct1"])
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o700)
    database_path = tmp_path / "session-ops.sqlite3"
    repository_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def new_client():
        return ChatGPTDirectClient(
            database_path,
            repository_root=repository_root,
            accounts_dir=accounts_dir,
            runtime_dir=runtime_dir,
        )

    first = new_client()
    first._jitter_fn = lambda lo, hi: lo
    submit_deadline = time.time() + 300.0
    try:
        assert first._cooldown_bound_account_after_429(
            "acct1", cooldown_seconds=300.0, scope="submit"
        )
        assert first._get_harvest_cooldown_until("acct1") <= time.time()
    finally:
        first.stop()

    second = new_client()
    second._jitter_fn = lambda lo, hi: lo
    try:
        with patch.object(
            second._cli, "discover_configured_accounts", return_value=["acct1"]
        ):
            assert second._get_submit_cooldown_until("acct1") >= submit_deadline - 2.0
            assert second._get_harvest_cooldown_until("acct1") <= time.time()
            assert "acct1" in second._active_accounts()
        assert not second._cli.is_unavailable(
            second._load_rotation_state(), "acct1"
        )

        harvest_deadline, _ = second._record_harvest_rate_limit(
            "acct1", retry_after=240.0
        )
        assert harvest_deadline > time.time()
        assert second._get_submit_cooldown_until("acct1") >= submit_deadline - 2.0
    finally:
        second.stop()

    third = new_client()
    try:
        assert third._get_harvest_cooldown_until("acct1") >= harvest_deadline - 2.0
        assert third._get_submit_cooldown_until("acct1") >= submit_deadline - 2.0
        with third._connect() as conn:
            submit_row = conn.execute(
                "SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
            harvest_row = conn.execute(
                "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
        assert submit_row is not None and submit_row["cooldown_until"]
        assert harvest_row is not None and harvest_row["cooldown_until"]
    finally:
        third.stop()


class TestTrack1DirectClientAdmission(ClientTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)
        self.client._jitter_fn = lambda lo, hi: lo
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)

    def _pp(self, name: str = "p.txt") -> str:
        path = os.path.join(self._td.name, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("hello")
        return path

    def test_resource_exhausted_job_failure_log_includes_account(self) -> None:
        row = {
            "job_id": "j-account-log",
            "operation": "session.create",
            "requested_account": "acct1",
            "resolved_account": "acct1",
            "conversation_id": None,
            "active_attempt_id": None,
            "prompt_path": None,
        }
        with patch.object(self.client, "_claim_job", return_value=row), \
             patch.object(
                 self.client, "_run_operation",
                 side_effect=SessionOpsError("RESOURCE_EXHAUSTED", "rate limited"),
             ), \
             patch.object(self.client, "_record_job_failure_with_busy_retry"), \
             patch.object(self.client, "_notify_events_dispatcher"), \
             patch.object(self.client, "_notify_job_waiters"), \
             self.assertLogs("src.session_ops.chatgpt_direct_client", level="WARNING") as logs:
            self.client._execute_job("j-account-log")

        assert (
            "chatgpt_job_failed job_id=j-account-log op=session.create "
            "account=acct1 code=RESOURCE_EXHAUSTED"
        ) in "\n".join(logs.output)

    def test_env_disabled_account_rejected_by_validate_and_send(self) -> None:
        with patch.dict(os.environ, {"SO_MCP_DISABLED_ACCOUNTS": "acct2,acct9,acct10,acct12"}):
            with patch.object(self.client._cli, "discover_configured_accounts", return_value=["acct5", "acct7", "acct10"]):
                active = self.client._active_accounts()
                self.assertIn("acct7", active)
                self.assertNotIn("acct10", active)
                with self.assertRaises(SessionOpsError) as ctx:
                    self.client._validate_create_account("acct10")
                self.assertEqual(ctx.exception.code, "RESOURCE_EXHAUSTED")
                self.assertIn("operator-disabled", str(ctx.exception))

    def test_session_create_explicit_and_auto_not_killed_by_harvest_cooldown(self) -> None:
        pp = self._pp()
        self.client._record_harvest_rate_limit("acct8", retry_after=90.0)
        seen_pools: list[list[str]] = []

        def _fake_create(_p, **kw):
            pool = list(kw.get("primary_pool") or self.client._cli.ROTATION_PRIMARY or [])
            seen_pools.append(pool)
            kw["result_out"].update({
                "terminal_cause": "RECONCILE_PENDING",
                "account": pool[0],
                "conversation_id": None,
                "outcomes": {},
            })
            return 0

        with patch.object(self.client, "_active_accounts", return_value=["acct7", "acct8"]), \
             patch.object(self.client._cli, "create_chat_rotating", side_effect=_fake_create):
            # Explicit acct8 succeeds even while acct8 is in harvest GET cooldown.
            res = self.client._run_session_create(
                {"job_id": "j-exp", "active_attempt_id": None},
                tenant_id="t1", principal_id="p1", requested="acct8", prompt_path=pp,
            )
            self.assertTrue(res["_reconcile_pending"])
            # Auto prefers non-harvest-cooled acct7 first.
            res2 = self.client._run_session_create(
                {"job_id": "j-auto", "active_attempt_id": None},
                tenant_id="t1", principal_id="p1", requested="auto", prompt_path=pp,
            )
            self.assertTrue(res2["_reconcile_pending"])
            self.assertEqual(seen_pools[-1], ["acct7"])

        # If ALL active accounts are only harvest-cooled, auto still falls back instead of deadlocking.
        self.client._record_harvest_rate_limit("acct7", retry_after=90.0)
        with patch.object(self.client, "_active_accounts", return_value=["acct7", "acct8"]), \
             patch.object(self.client._cli, "create_chat_rotating", side_effect=_fake_create):
            res3 = self.client._run_session_create(
                {"job_id": "j-auto-fb", "active_attempt_id": None},
                tenant_id="t1", principal_id="p1", requested="auto", prompt_path=pp,
            )
            self.assertTrue(res3["_reconcile_pending"])
            self.assertEqual(seen_pools[-1], ["acct7", "acct8"])

        # Explicit submit 429 cooldown DOES reject explicit session.create.
        self.client._record_submit_rate_limit("acct8", time.time() + 90.0)
        with patch.object(self.client, "_active_accounts", return_value=["acct7", "acct8"]):
            with self.assertRaises(SessionOpsError) as ctx:
                self.client._run_session_create(
                    {"job_id": "j-sub-cool", "active_attempt_id": None},
                    tenant_id="t1", principal_id="p1", requested="acct8", prompt_path=pp,
                )
            self.assertEqual(ctx.exception.code, "RESOURCE_EXHAUSTED")
            self.assertTrue(ctx.exception.retryable)

    def test_submit_and_harvest_429_cooldowns_are_isolated(self) -> None:
        harvest_until, _ = self.client._record_harvest_rate_limit(
            "acct1", retry_after=90.0
        )
        self.assertGreater(harvest_until, time.time())
        self.assertLessEqual(self.client._get_submit_cooldown_until("acct1"), time.time())

        submit_until = time.time() + 120.0
        self.assertTrue(self.client._cooldown_bound_account_after_429(
            "acct1", cooldown_seconds=120.0, scope="submit"
        ))
        self.assertGreaterEqual(self.client._get_submit_cooldown_until("acct1"), submit_until - 1.0)
        self.assertGreaterEqual(self.client._get_harvest_cooldown_until("acct1"), harvest_until)

        with self.client._connect() as conn:
            harvest_row = conn.execute(
                "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
            submit_row = conn.execute(
                "SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
        self.assertIsNotNone(harvest_row)
        self.assertIsNotNone(submit_row)
        self.assertFalse(self.client._cli.is_unavailable(
            self.client._load_rotation_state(), "acct1"
        ))
        self.assertNotIn("acct1", self.client._emergency_unavailable_accounts)

    def test_session_create_auto_skips_submit_cooldown_and_restores_expired_account(self) -> None:
        pp = self._pp("auto-submit-cooldown.txt")
        seen_pools: list[list[str]] = []

        def _fake_create(_p, **kw):
            pool = list(kw.get("primary_pool") or self.client._cli.ROTATION_PRIMARY or [])
            seen_pools.append(pool)
            kw["result_out"].update({
                "terminal_cause": "RECONCILE_PENDING",
                "account": pool[0],
                "conversation_id": None,
                "outcomes": {},
            })
            return 0

        future = time.time() + 120.0
        self.assertTrue(self.client._record_submit_rate_limit("acct7", future))
        with patch.object(self.client, "_active_accounts", return_value=["acct7", "acct8"]), \
             patch.object(self.client._cli, "create_chat_rotating", side_effect=_fake_create):
            result = self.client._run_session_create(
                {"job_id": "j-auto-submit-cool", "active_attempt_id": None},
                tenant_id="t1", principal_id="p1", requested="auto", prompt_path=pp,
            )
            self.assertTrue(result["_reconcile_pending"])
            self.assertEqual(seen_pools[-1], ["acct8"])

            # Simulate natural expiry in both process and durable state.
            expired = self.client._format_harvest_after(time.time() - 1.0)
            with self.client._harvest_rate_limit_lock:
                self.client._submit_account_cooldowns["acct7"] = time.time() - 1.0
            with self.client._db_lock, self.client._connect() as conn:
                conn.execute(
                    "UPDATE chatgpt_submit_account_cooldowns SET cooldown_until=? WHERE account=?",
                    (expired, "acct7"),
                )
            result = self.client._run_session_create(
                {"job_id": "j-auto-submit-expired", "active_attempt_id": None},
                tenant_id="t1", principal_id="p1", requested="auto", prompt_path=pp,
            )
            self.assertTrue(result["_reconcile_pending"])
            self.assertEqual(seen_pools[-1], ["acct7", "acct8"])
