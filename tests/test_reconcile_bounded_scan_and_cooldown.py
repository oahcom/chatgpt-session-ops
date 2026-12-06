import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


class _FakeListAPI:
    account = "acct1"

    def __init__(self, pages, *, fail_guard_after=None):
        self._pages = pages
        self._fail_guard_after = fail_guard_after
        self.req_calls = 0
        self.list_calls = 0
        self.last_failure_retry_after = None

    def list_conversations(self, **kwargs):
        self.list_calls += 1
        guard = kwargs.get("lease_guard")
        if guard is not None and not guard():
            return [], 0, "stale reconciliation fencing token"
        return list(self._pages), 200, None

    def req(self, method, url, **_kwargs):
        self.req_calls += 1
        return 200, '{"mapping":{}}'


class ReconcileCooldownCasAndLeaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "session_ops.sqlite3"
        self.runtime_dir = self.tmp / "runtime"
        self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.accounts_dir = self.tmp / "accounts"
        self.accounts_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.client = ChatGPTDirectClient(
            self.db_path,
            repository_root=REPO_ROOT,
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            enable_async_harvest=True,
        )

    def tearDown(self):
        self.client.stop()
        self._tmp.cleanup()

    def test_clear_cooldown_with_none_expected_never_wipes_active_cross_process_cooldown(self):
        future_ts = self.client._format_harvest_after(time.time() + 180.0)
        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_account_cooldowns(account, cooldown_until, updated_at) "
                "VALUES(?, ?, ?)",
                ("acct1", future_ts, future_ts),
            )
            conn.commit()

        # Process has no in-memory cooldown (e.g., restarted or another worker set 429).
        gen = self.client._get_harvest_rate_limit_generation("acct1")
        cleared = self.client._clear_harvest_rate_limit_strikes("acct1", gen)
        self.assertTrue(cleared)

        with self.client._connect() as conn:
            row = conn.execute(
                "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
        self.assertEqual(row["cooldown_until"], future_ts)

    def test_clear_cooldown_with_none_expected_clears_expired_sqlite_cooldown_after_restart(self):
        expired_ts = "2000-01-01T00:00:00Z"
        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_account_cooldowns(account, cooldown_until, updated_at) "
                "VALUES(?, ?, ?)",
                ("acct1", expired_ts, expired_ts),
            )
            conn.commit()

        gen = self.client._get_harvest_rate_limit_generation("acct1")
        self.client._clear_harvest_rate_limit_strikes("acct1", gen)

        with self.client._connect() as conn:
            row = conn.execute(
                "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
        self.assertIsNone(row["cooldown_until"])

    def test_clear_cooldown_with_expected_ts_cas_preserves_newer_cross_process_429(self):
        t1 = time.time() + 60.0
        t2 = time.time() + 240.0
        t2_ts = self.client._format_harvest_after(t2)
        with self.client._connect() as conn:
            conn.execute(
                "INSERT INTO chatgpt_account_cooldowns(account, cooldown_until, updated_at) "
                "VALUES(?, ?, ?)",
                ("acct1", t2_ts, t2_ts),
            )
            conn.commit()

        # Stale expected_cooldown_until=t1 must NOT clear newer t2 in SQLite.
        self.client._persist_account_cooldown(
            "acct1",
            None,
            expected_cooldown_until=t1,
            expected_generation=0,
        )
        with self.client._connect() as conn:
            row = conn.execute(
                "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
        self.assertEqual(row["cooldown_until"], t2_ts)

    def test_persist_account_cooldown_never_nests_rate_limit_lock_inside_db_lock(self):
        observed_nested = []
        orig_db_lock = self.client._db_lock
        orig_rl_lock = self.client._harvest_rate_limit_lock
        db_held = threading.local()
        db_held.flag = False

        class _TrackLock:
            def __init__(self, inner, is_db):
                self._inner = inner
                self._is_db = is_db

            def __enter__(self):
                if not self._is_db and getattr(db_held, "flag", False):
                    observed_nested.append(True)
                self._inner.__enter__()
                if self._is_db:
                    db_held.flag = True
                return self

            def __exit__(self, *args):
                if self._is_db:
                    db_held.flag = False
                return self._inner.__exit__(*args)

        self.client._db_lock = _TrackLock(orig_db_lock, True)
        self.client._harvest_rate_limit_lock = _TrackLock(orig_rl_lock, False)
        try:
            self.client._persist_account_cooldown(
                "acct1",
                None,
                expected_cooldown_until=time.time() + 60.0,
                expected_generation=0,
            )
        finally:
            self.client._db_lock = orig_db_lock
            self.client._harvest_rate_limit_lock = orig_rl_lock

        self.assertEqual(observed_nested, [])

    def test_reconcile_session_create_aborts_immediately_when_lease_guard_fails(self):
        prompt_file = self.tmp / "prompt.txt"
        prompt_file.write_text("hello", encoding="utf-8")
        api = _FakeListAPI([{"id": str(uuid.uuid4()), "updated": "2099-01-01T00:00:00Z"}])
        with self.assertRaises(self.client._cli.WorkItemSubmitEvidenceError) as ctx:
            self.client._cli.reconcile_session_create(
                api,
                str(prompt_file),
                "hello",
                str(uuid.uuid4()),
                "2099-01-01T00:00:00Z",
                conversation_id=None,
                retry_429=False,
                candidate_pacing_seconds=0.0,
                lease_guard=lambda: False,
            )
        self.assertEqual(ctx.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(api.req_calls, 0)


    def test_cross_process_backfill_bumps_generation_blocking_stale_clear(self):
        client = self.client
        gen_before_get = client._get_harvest_rate_limit_generation("acct1")
        future_ts = time.time() + 180.0
        future_iso = client._format_harvest_after(future_ts)
        with client._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO chatgpt_account_cooldowns(account,cooldown_until,updated_at) VALUES(?,?,?)",
                ("acct1", future_iso, future_iso),
            )
            conn.commit()
        loaded = client._get_harvest_cooldown_until("acct1")
        self.assertGreaterEqual(loaded, future_ts - 1.0)
        self.assertGreater(
            client._get_harvest_rate_limit_generation("acct1"),
            gen_before_get,
        )
        cleared = client._clear_harvest_rate_limit_strikes("acct1", gen_before_get)
        self.assertFalse(cleared)
        with client._connect() as conn:
            row = conn.execute(
                "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                ("acct1",),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["cooldown_until"], future_iso)

if __name__ == "__main__":
    unittest.main()
