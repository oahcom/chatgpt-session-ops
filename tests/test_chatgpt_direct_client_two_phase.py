import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient


class TestChatGPTDirectClientTwoPhase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "work-items.sqlite3"
        self.accounts_dir = self.root / "accounts"
        self.runtime_dir = self.root / "runtime"
        for acct in ("acct1", "acct3", "acct6"):
            (self.accounts_dir / acct).mkdir(parents=True, exist_ok=True)
            (self.accounts_dir / acct / "access_token.txt").write_text(f"tok_{acct}", encoding="utf-8")
            (self.accounts_dir / acct / "cookies.json").write_text(json.dumps([{"name": "session", "value": "test-cookie", "domain": ".chatgpt.com"}]), encoding="utf-8")
        self.runtime_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_from_env_reads_workers_and_expands_queue_capacity(self):
        with patch.dict(
            os.environ,
            {
                "CHATGPT_SESSION_OPS_ROOT": "/srv/chatgpt-session-ops-source",
                "CHATGPT_SESSION_OPS_ACCOUNTS_DIR": str(self.accounts_dir),
                "CHATGPT_SESSION_OPS_RUNTIME_DIR": str(self.runtime_dir),
                "SO_MCP_CHATGPT_WORKERS": "30",
            },
            clear=False,
        ):
            client = ChatGPTDirectClient.from_env(self.db_path)
            try:
                self.assertEqual(client.max_workers, 30)
                self.assertGreaterEqual(client.max_queue_size, 120)
                self.assertTrue(client.allow_multi_worker)
                self.assertTrue(client.enable_async_harvest)
            finally:
                client.stop()

    def test_fast_submit_releases_worker_and_async_harvest_completes_and_recovers_on_restart(self):
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=4,
            max_queue_size=32,
            allow_multi_worker=True,
            enable_async_harvest=True,
        )
        conv_id = "00000000-0000-4000-8000-000000000099"
        client._store_owner(conv_id, "t1", "p1", "acct3")

        def fake_send(api, cid, ppath):
            self.assertTrue(getattr(api, "fast_submit", False))
            api.last_fast_submit_acked = True
            return 200, "", SimpleNamespace(reply_complete=False, send_truncated=False)

        # Hold harvest at INCOMPLETE first, then switch to complete=True
        harvest_state = {"complete": False, "calls": 0}
        def fake_live_tail(cid, timeout=15.0):
            harvest_state["calls"] += 1
            if not harvest_state["complete"]:
                return None, "{}", 200, None
            raw = json.dumps({
                "mapping": {
                    "u1": {"id": "u1", "parent": None, "children": ["m1"], "message": {"id": "u1", "author": {"role": "user"}, "content": {"parts": ["hello"]}}},
                    "m1": {"id": "m1", "parent": "u1", "children": [], "message": {"id": "m1", "author": {"role": "assistant"}, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"parts": ["FINAL_HARVESTED_REPLY"]}}},
                },
                "current_node": "m1",
            })
            return None, raw, 200, None

        def fake_scan(raw):
            if harvest_state["complete"]:
                return [("m1", "assistant", "FINAL_HARVESTED_REPLY")], True
            return [], False

        try:
            def fake_api(account="acct1"):
                return SimpleNamespace(account=account, live_tail_once=fake_live_tail, last_status=200, last_failure_status=None)
            with client._connect() as conn:
                client._upsert_conversation_snapshot_in_conn(
                    conn,
                    conversation_id=conv_id,
                    tenant_id="t1",
                    principal_id="p1",
                    account="acct3",
                    messages=[],
                    complete=True,
                    source="test_seed",
                )
            with patch.object(client._cli, "send_prompt", side_effect=fake_send), \
                 patch.object(client._cli, "_scan_mapping", side_effect=fake_scan), \
                 patch.object(client._cli, "ChatGPTAPI", side_effect=fake_api):
                job = client.enqueue(
                    principal_id="p1",
                    tenant_id="t1",
                    operation="session.send",
                    idempotency_key="11111111-1111-4111-8111-111111111111",
                    arguments={"conversation_id": conv_id, "prompt": "hello"},
                )
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    with sqlite3.connect(self.db_path) as conn:
                        conn.row_factory = sqlite3.Row
                        row = conn.execute("SELECT status, phase FROM chatgpt_jobs WHERE job_id=?", (job["job_id"],)).fetchone()
                    if row and row["phase"] == "harvesting":
                        break
                    time.sleep(0.05)
                self.assertEqual(row["status"], "running")
                self.assertEqual(row["phase"], "harvesting")

                # Simulate process restart while harvesting -> MUST NOT become OUTCOME_UNKNOWN!
                client.stop()
                harvest_state["complete"] = True
                with patch.object(client._cli, "_scan_mapping", side_effect=fake_scan), \
                     patch.object(client._cli, "ChatGPTAPI", side_effect=fake_api):
                    restarted = ChatGPTDirectClient(
                        self.db_path,
                        repository_root=Path(__file__).resolve().parents[1],
                        accounts_dir=self.accounts_dir,
                        runtime_dir=self.runtime_dir,
                        max_workers=4,
                        max_queue_size=32,
                        allow_multi_worker=True,
                        enable_async_harvest=True,
                    )
                    try:
                        deadline = time.monotonic() + 5.0
                        final_job = None
                        while time.monotonic() < deadline:
                            final_job = restarted.get_job(principal_id="p1", tenant_id="t1", job_id=job["job_id"])
                            if final_job["status"] == "succeeded":
                                break
                            time.sleep(0.1)
                        self.assertEqual(final_job["status"], "succeeded")
                        self.assertEqual(final_job["result"]["reply_source"], "async_harvest")
                        self.assertEqual(final_job["result"]["response_chars"], len("FINAL_HARVESTED_REPLY"))
                    finally:
                        restarted.stop()
        finally:
            client.stop()

    def test_cross_account_submits_run_concurrently_while_same_account_serializes(self):
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=4,
            max_queue_size=32,
            allow_multi_worker=True,
            enable_async_harvest=True,
        )
        c1 = "00000000-0000-4000-8000-000000000001"
        c2 = "00000000-0000-4000-8000-000000000002"
        client._store_owner(c1, "t1", "p1", "acct1")
        client._store_owner(c2, "t1", "p1", "acct3")

        entered = []
        both_entered = threading.Event()
        lock = threading.Lock()

        def fake_send(api, cid, ppath):
            with lock:
                entered.append(api.account)
                if len(entered) >= 2:
                    both_entered.set()
            both_entered.wait(timeout=2.0)
            return 200, "/tmp/r", SimpleNamespace(reply_complete=True, send_truncated=False)

        try:
            def fake_api2(account="acct1"):
                return SimpleNamespace(account=account, live_tail_once=lambda *a, **k: (None, None, 0, "skip"), last_status=200, last_failure_status=None)
            with patch.object(client._cli, "send_prompt", side_effect=fake_send), patch.object(client._cli, "ChatGPTAPI", side_effect=fake_api2):
                j1 = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.send", idempotency_key="22222222-2222-4222-8222-222222222201", arguments={"conversation_id": c1, "prompt": "hi1"})
                j2 = client.enqueue(principal_id="p1", tenant_id="t1", operation="session.send", idempotency_key="22222222-2222-4222-8222-222222222202", arguments={"conversation_id": c2, "prompt": "hi2"})
                self.assertTrue(both_entered.wait(timeout=3.0), "Cross-account submits did not run concurrently!")
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    s1 = client.get_job(principal_id="p1", tenant_id="t1", job_id=j1["job_id"])["status"]
                    s2 = client.get_job(principal_id="p1", tenant_id="t1", job_id=j2["job_id"])["status"]
                    if s1 == "succeeded" and s2 == "succeeded":
                        break
                    time.sleep(0.05)
                self.assertEqual((s1, s2), ("succeeded", "succeeded"))
        finally:
            client.stop()

    def test_async_harvest_waits_for_finished_end_turn_and_ignores_tool_calls(self):
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=2,
            allow_multi_worker=True,
            enable_async_harvest=False,
        )
        client._harvest_account_min_interval_seconds = 0.0
        conv_id = "00000000-0000-4000-8000-000000000077"
        client._store_owner(conv_id, "t1", "p1", "acct3")

        def _make_mapping(extra_nodes):
            mapping = {
                "u_init": {
                    "parent": None,
                    "message": {
                        "author": {"role": "user"},
                        "create_time": 99.0,
                        "content": {"content_type": "text", "parts": ["ping"]},
                    },
                },
                "n_init": {
                    "parent": "u_init",
                    "message": {
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "create_time": 100.0,
                        "content": {"content_type": "text", "parts": ["pong"]},
                    }
                },
                "n_old_tool": {
                    "parent": "u_init",
                    "message": {
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": False,
                        "recipient": "api_tool.call_tool",
                        "create_time": 101.0,
                        "content": {"content_type": "code", "text": '{"path":"/old"}'},
                    }
                },
            }
            mapping.update(extra_nodes)
            return json.dumps({"mapping": mapping})

        # Pre-submit baseline should count only completed user-facing replies (1, not 2).
        base_msgs, _ = client._extract_completed_assistant_replies(
            _make_mapping({}), require_complete=False
        )
        self.assertEqual(base_msgs, ["pong"])

        # Insert a running harvesting job with base_asst_count=1.
        job_id = "cgj_00000000-0000-4000-8000-000000000077"
        from datetime import datetime, timezone
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, submitted_at, base_asst_count, harvest_attempts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, "t1", "p1", "session.send", "33333333-3333-4333-8333-333333333333",
                    "running", conv_id, "acct3", "acct3",
                    now_iso, now_iso, "harvesting",
                    now_iso, 1, 0,
                ),
            )

        def _get_row():
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                return conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()

        # Snapshot 1: intermediate tool call + streaming 9-char in_progress reply -> MUST NOT succeed.
        snap_streaming = _make_mapping({
            "u_next": {
                "parent": "n_init",
                "message": {
                    "author": {"role": "user"},
                    "create_time": 199.0,
                    "content": {"content_type": "text", "parts": ["write code"]},
                },
            },
            "n_tool": {
                "parent": "u_next",
                "message": {
                    "author": {"role": "assistant"},
                    "status": "finished_successfully",
                    "end_turn": False,
                    "recipient": "python",
                    "create_time": 200.0,
                    "content": {"content_type": "code", "text": "print(1)"},
                }
            },
            "n_stream": {
                "parent": "n_tool",
                "message": {
                    "author": {"role": "assistant"},
                    "status": "in_progress",
                    "end_turn": False,
                    "recipient": "all",
                    "create_time": 201.0,
                    "content": {"content_type": "text", "parts": ["open()\n\n<"]},
                }
            },
        })

        # Snapshot 2: leftover in_progress thoughts node + finished end_turn=True full reply -> MUST succeed.
        full_code = "open()\n\n" + ("pub fn open() {}\n" * 100)
        future_ts = time.time() + 10.0
        snap_done = _make_mapping({
            "u_next": {
                "parent": "n_init",
                "message": {
                    "author": {"role": "user"},
                    "create_time": future_ts - 2.0,
                    "content": {"content_type": "text", "parts": ["write code"]},
                },
            },
            "n_thought": {
                "parent": "u_next",
                "message": {
                    "author": {"role": "assistant"},
                    "status": "in_progress",
                    "end_turn": False,
                    "recipient": "all",
                    "create_time": future_ts - 1.0,
                    "content": {"content_type": "thoughts", "parts": []},
                }
            },
            "n_final": {
                "parent": "n_thought",
                "message": {
                    "author": {"role": "assistant"},
                    "status": "finished_successfully",
                    "end_turn": True,
                    "recipient": "all",
                    "create_time": future_ts,
                    "content": {"content_type": "text", "parts": [full_code]},
                }
            },
        })

        try:
            snapshots = [snap_streaming, snap_done]
            def fake_api(account="acct3"):
                raw = snapshots.pop(0)
                return SimpleNamespace(
                    account=account,
                    live_tail_once=lambda cid, timeout=90: (None, raw, 200, None),
                    last_status=200,
                    last_failure_status=None,
                )
            with patch.object(client._cli, "ChatGPTAPI", side_effect=fake_api):
                client._harvest_one(_get_row())
                row1 = _get_row()
                self.assertEqual(row1["status"], "running")
                self.assertEqual(row1["phase"], "harvesting")

                client._harvest_one(row1)
                row2 = _get_row()
                self.assertEqual(row2["status"], "succeeded")
                res = json.loads(row2["result_json"])
                self.assertEqual(res["response_chars"], len(full_code.strip()))
        finally:
            client.stop()

    def test_async_harvest_recovers_inflated_legacy_base_asst_count_via_submitted_at(self):
        from datetime import datetime, timezone
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=2,
            allow_multi_worker=True,
            enable_async_harvest=False,
        )
        client._harvest_account_min_interval_seconds = 0.0
        conv_id = "00000000-0000-4000-8000-000000000088"
        client._store_owner(conv_id, "t1", "p1", "acct3")
        now_dt = datetime.now(timezone.utc)
        now_epoch = now_dt.timestamp()
        now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        job_id = "cgj_00000000-0000-4000-8000-000000000088"
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, submitted_at, base_asst_count, harvest_attempts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, "t1", "p1", "session.send", "44444444-4444-4444-8444-444444444444",
                    "running", conv_id, "acct3", "acct3",
                    now_iso, now_iso, "harvesting", now_iso, 13, 0,
                ),
            )

        def _get_row():
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                return conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()

        snap_old = json.dumps({
            "mapping": {
                "u1": {
                    "parent": None,
                    "message": {
                        "author": {"role": "user"},
                        "create_time": now_epoch - 31.0,
                        "content": {"content_type": "text", "parts": ["old prompt"]},
                    },
                },
                "n1": {
                    "parent": "u1",
                    "message": {
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "create_time": now_epoch - 30.0,
                        "content": {"content_type": "text", "parts": ["older reply"]},
                    }
                }
            }
        })
        snap_new = json.dumps({
            "mapping": {
                "u1": {
                    "parent": None,
                    "message": {
                        "author": {"role": "user"},
                        "create_time": now_epoch - 31.0,
                        "content": {"content_type": "text", "parts": ["old prompt"]},
                    },
                },
                "n1": {
                    "parent": "u1",
                    "message": {
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "create_time": now_epoch - 30.0,
                        "content": {"content_type": "text", "parts": ["older reply"]},
                    }
                },
                "u2": {
                    "parent": "n1",
                    "message": {
                        "author": {"role": "user"},
                        "create_time": now_epoch,
                        "content": {"content_type": "text", "parts": ["new prompt"]},
                    },
                },
                "n2": {
                    "parent": "u2",
                    "message": {
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "create_time": now_epoch + 5.0,
                        "content": {"content_type": "text", "parts": ["fresh completed reply"]},
                    }
                },
            }
        })
        try:
            snaps = [snap_old, snap_new]
            def fake_api(account="acct3"):
                raw = snaps.pop(0)
                return SimpleNamespace(
                    account=account,
                    live_tail_once=lambda cid, timeout=90: (None, raw, 200, None),
                    last_status=200,
                    last_failure_status=None,
                )
            with patch.object(client._cli, "ChatGPTAPI", side_effect=fake_api):
                client._harvest_one(_get_row())
                r1 = _get_row()
                self.assertEqual(r1["status"], "running")

                client._harvest_one(r1)
                r2 = _get_row()
                self.assertEqual(r2["status"], "succeeded")
                self.assertEqual(json.loads(r2["result_json"])["response_chars"], len("fresh completed reply"))
        finally:
            client.stop()

    def test_create_chat_rotating_skips_lock_busy_account_and_rotates(self):
        import scripts.chatgpt_send as cli
        prompt_file = self.root / "prompt.txt"
        prompt_file.write_text("ping", encoding="utf-8")
        seen = []

        def fake_attempt(st, name, pf, attempts, thinking=None, work_item_context=None):
            seen.append(name)
            if name == "acct1":
                raise cli.LockTimeout("busy acct1")
            return 200, "conv-acct3-ok"

        result_out = {}
        with patch.object(cli, "BASE", str(self.runtime_dir)), \
             patch.object(cli, "AUTH_BASE", str(self.root)), \
             patch.object(cli, "ROTATION_FILE", str(self.runtime_dir / "account-rotation.json")), \
             patch.object(cli, "_attempt_create", side_effect=fake_attempt), \
             patch.object(cli, "_mark_success") as mock_mark:
            code = cli.create_chat_rotating(
                str(prompt_file),
                result_out=result_out,
                primary_pool=("acct1", "acct3"),
            )
        self.assertEqual(code, 0)
        self.assertEqual(seen, ["acct1", "acct3"])
        self.assertEqual(result_out.get("account"), "acct3")
        self.assertEqual(result_out.get("conversation_id"), "conv-acct3-ok")
        self.assertEqual(mock_mark.call_count, 1)

    def test_stop_with_bounded_wait_timeout_does_not_block_on_stuck_worker(self):
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=2,
            max_queue_size=16,
            allow_multi_worker=True,
            enable_async_harvest=False,
        )
        started = threading.Event()
        release = threading.Event()

        def blocked_worker():
            started.set()
            release.wait(timeout=5.0)

        try:
            future = client._executor.submit(blocked_worker)
            self.assertTrue(started.wait(timeout=2.0))
            t0 = time.monotonic()
            client.stop(wait_timeout=0.15)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.0)
            self.assertTrue(client.shutdown_timed_out)
        finally:
            release.set()
            future.result(timeout=2.0)
            client._executor.shutdown(wait=True)
            client._close_wal_anchor()
            client._release_process_lock()

    def test_stop_default_waits_for_active_worker_cleanly(self):
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=2,
            max_queue_size=16,
            allow_multi_worker=True,
            enable_async_harvest=False,
        )
        started = threading.Event()
        finished = threading.Event()

        def quick_worker():
            started.set()
            time.sleep(0.1)
            finished.set()

        client._executor.submit(quick_worker)
        self.assertTrue(started.wait(timeout=2.0))
        client.stop()
        self.assertTrue(finished.is_set())
        self.assertFalse(client.shutdown_timed_out)

    def test_async_harvest_does_not_accept_stale_reply_when_base_asst_count_is_none(self):
        from datetime import datetime, timezone
        from unittest import mock
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=2,
            allow_multi_worker=True,
            enable_async_harvest=False,
        )
        client._harvest_account_min_interval_seconds = 0.0
        conv_id = "00000000-0000-4000-8000-000000000099"
        client._store_owner(conv_id, "t1", "p1", "acct3")
        now_dt = datetime.now(timezone.utc)
        now_epoch = now_dt.timestamp()
        now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        job_id = "cgj_00000000-0000-4000-8000-000000000099"
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, submitted_at, base_asst_count, harvest_attempts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, "t1", "p1", "session.send", "55555555-5555-4555-8555-555555555555",
                    "running", conv_id, "acct3", "acct3",
                    now_iso, now_iso, "harvesting", now_iso, None, 0,
                ),
            )

        def _get_row():
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                return conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()

        snap_stale_pong = json.dumps({
            "mapping": {
                "u1": {
                    "parent": None,
                    "message": {
                        "author": {"role": "user"},
                        "create_time": now_epoch - 11.0,
                        "content": {"content_type": "text", "parts": ["ping"]},
                    },
                },
                "n1": {
                    "parent": "u1",
                    "message": {
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "create_time": now_epoch - 10.0,
                        "content": {"content_type": "text", "parts": ["Pong. Ready."]},
                    }
                }
            }
        })
        snap_real_reply = json.dumps({
            "mapping": {
                "u1": {
                    "parent": None,
                    "message": {
                        "author": {"role": "user"},
                        "create_time": now_epoch - 11.0,
                        "content": {"content_type": "text", "parts": ["ping"]},
                    },
                },
                "n1": {
                    "parent": "u1",
                    "message": {
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "create_time": now_epoch - 10.0,
                        "content": {"content_type": "text", "parts": ["Pong. Ready."]},
                    }
                },
                "u2": {
                    "parent": "n1",
                    "message": {
                        "author": {"role": "user"},
                        "create_time": now_epoch,
                        "content": {"content_type": "text", "parts": ["real prompt"]},
                    },
                },
                "n2": {
                    "parent": "u2",
                    "message": {
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "create_time": now_epoch + 15.0,
                        "content": {"content_type": "text", "parts": ["Real Owner A reply"]},
                    }
                },
            }
        })
        try:
            with mock.patch.object(client._cli, "ChatGPTAPI") as mock_api_cls:
                mock_api = mock_api_cls.return_value
                mock_api.live_tail_once.return_value = (None, snap_stale_pong, 200, None)
                client._harvest_one(_get_row())
                r1 = _get_row()
                self.assertEqual(r1["status"], "running")
                self.assertEqual(r1["harvest_attempts"], 1)

                mock_api.live_tail_once.return_value = (None, snap_real_reply, 200, None)
                client._harvest_one(r1)
                r2 = _get_row()
                self.assertEqual(r2["status"], "succeeded")
                res = json.loads(r2["result_json"])
                self.assertEqual(res["response_chars"], len("Real Owner A reply"))
        finally:
            client.stop()

    def test_async_harvest_fails_closed_on_zero_ctime_and_missing_submitted_at(self):
        from unittest import mock
        client = ChatGPTDirectClient(
            self.db_path,
            repository_root=Path(__file__).resolve().parents[1],
            accounts_dir=self.accounts_dir,
            runtime_dir=self.runtime_dir,
            max_workers=2,
            allow_multi_worker=True,
            enable_async_harvest=False,
        )
        client._harvest_account_min_interval_seconds = 0.0
        conv_id = "00000000-0000-4000-8000-000000000098"
        client._store_owner(conv_id, "t1", "p1", "acct3")
        job_id = "cgj_00000000-0000-4000-8000-000000000098"
        from datetime import datetime, timezone
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO chatgpt_jobs(
                       job_id, tenant_id, principal_id, operation, idempotency_key,
                       status, conversation_id, requested_account, resolved_account,
                       created_at, started_at, phase, submitted_at, base_asst_count, harvest_attempts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, "t1", "p1", "session.send", "66666666-6666-4666-8666-666666666666",
                    "running", conv_id, "acct3", "acct3",
                    now_iso, now_iso, "harvesting", None, None, 0,
                ),
            )

        def _get_row():
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                return conn.execute("SELECT * FROM chatgpt_jobs WHERE job_id=?", (job_id,)).fetchone()

        snap_zero_ctime = json.dumps({
            "mapping": {
                "n1": {
                    "message": {
                        "author": {"role": "assistant"},
                        "status": "finished_successfully",
                        "end_turn": True,
                        "recipient": "all",
                        "create_time": 0.0,
                        "content": {"content_type": "text", "parts": ["Pong. Ready."]},
                    }
                }
            }
        })
        try:
            with mock.patch.object(client._cli, "ChatGPTAPI") as mock_api_cls:
                mock_api = mock_api_cls.return_value
                mock_api.live_tail_once.return_value = (None, snap_zero_ctime, 200, None)
                # Missing submitted_at AND base_asst_count -> Fail-Closed (stays running)
                client._harvest_one(_get_row())
                self.assertEqual(_get_row()["status"], "running")
                # Even with submitted_at present, ctime=0.0 -> Fail-Closed (stays running)
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute("UPDATE chatgpt_jobs SET submitted_at=? WHERE job_id=?", (now_iso, job_id))
                client._harvest_one(_get_row())
                self.assertEqual(_get_row()["status"], "running")
                # Guardrail against stale local snapshot: even when base_asst_count=0 and 1 reply exists,
                # if reply create_time <= submitted_at it MUST be rejected (stays running).
                stale_ts = time.time() - 60.0
                snap_stale_ts = json.dumps({
                    "mapping": {
                        "n1": {
                            "message": {
                                "author": {"role": "assistant"},
                                "status": "finished_successfully",
                                "end_turn": True,
                                "recipient": "all",
                                "create_time": stale_ts,
                                "content": {"content_type": "text", "parts": ["Old reply before submit"]},
                            }
                        }
                    }
                })
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute("UPDATE chatgpt_jobs SET base_asst_count=0 WHERE job_id=?", (job_id,))
                mock_api.live_tail_once.return_value = (None, snap_stale_ts, 200, None)
                client._harvest_one(_get_row())
                self.assertEqual(_get_row()["status"], "running")
        finally:
            client.stop()
