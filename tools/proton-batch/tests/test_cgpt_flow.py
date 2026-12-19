import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "cgpt_flow.py")


class _FakePWTimeout(Exception):
    pass


def _load_module():
    saved_pw = sys.modules.get("playwright")
    saved_sync = sys.modules.get("playwright.sync_api")
    pw_mod = types.ModuleType("playwright")
    sync_mod = types.ModuleType("playwright.sync_api")
    sync_mod.sync_playwright = mock.MagicMock()
    sync_mod.TimeoutError = _FakePWTimeout
    sys.modules["playwright"] = pw_mod
    sys.modules["playwright.sync_api"] = sync_mod
    try:
        spec = importlib.util.spec_from_file_location("cgpt_flow_under_test", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved_pw is None:
            sys.modules.pop("playwright", None)
        else:
            sys.modules["playwright"] = saved_pw
        if saved_sync is None:
            sys.modules.pop("playwright.sync_api", None)
        else:
            sys.modules["playwright.sync_api"] = saved_sync


MOD = _load_module()


class CgptFlowTests(unittest.TestCase):
    def test_extract_code_from_latest_falls_back_to_subject_when_read_fails(self):
        pm = mock.MagicMock()
        pm.read_message.side_effect = RuntimeError("decrypt failed")
        msg = types.SimpleNamespace(
            subject="Your ChatGPT code is 654321",
            sender=types.SimpleNamespace(address="noreply@openai.com"),
        )
        self.assertEqual(MOD._extract_code_from_latest(pm, [msg]), "654321")
        self.assertIsNone(MOD._extract_code_from_latest(pm, []))

    def test_try_pm_login_host_reraises_rate_limit_immediately(self):
        C = types.SimpleNamespace(urls_api={})
        PC = types.SimpleNamespace(urls_api={})

        class _FakePM:
            def __init__(self):
                self.session = types.SimpleNamespace(headers={})

            def login(self, email, pw):
                raise RuntimeError("Too many recent logins")

        with mock.patch.object(MOD, "pick_node") as pick_mock:
            with self.assertRaisesRegex(RuntimeError, "Too many recent logins"):
                MOD._try_pm_login_host(C, PC, _FakePM, "https://account.proton.me/api", "a@b", "pw", 0)
        pick_mock.assert_not_called()

    def test_persist_flow_result_writes_token_and_handles_missing_token(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(MOD, "WORK", tmpdir):
                ctx = mock.MagicMock()
                pg = mock.MagicMock()
                store = mock.MagicMock()
                pg.evaluate.return_value = {"accessToken": "tok-flow", "account": {"id": "acc-9"}}
                self.assertEqual(MOD._persist_flow_result(ctx, pg, store, 9, "f@proton.me", "pw"), 0)
                self.assertEqual(open(os.path.join(tmpdir, "cgpt_9.token"), encoding="utf-8").read(), "tok-flow")
                self.assertEqual(
                    json.load(open(os.path.join(tmpdir, "cgpt_9.session.json"), encoding="utf-8"))["account"]["id"],
                    "acc-9",
                )
                store.reset_mock()
                pg.evaluate.return_value = {}
                self.assertEqual(MOD._persist_flow_result(ctx, pg, store, 10, "f@proton.me", "pw"), 1)
                self.assertEqual(store.update.call_args.kwargs["chatgpt_status"], "session_missing")


    def test_persist_flow_result_hardens_dir_and_secret_file_permissions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            work_dir = os.path.join(tmpdir, "work")
            os.makedirs(work_dir, mode=0o755)
            os.chmod(work_dir, 0o755)
            state_file = os.path.join(work_dir, "cgpt_11.json")
            token_file = os.path.join(work_dir, "cgpt_11.token")
            sess_file = os.path.join(work_dir, "cgpt_11.session.json")
            for p in (state_file, token_file, sess_file):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("old")
                os.chmod(p, 0o644)
            with mock.patch.object(MOD, "WORK", work_dir):
                ctx = mock.MagicMock()
                pg = mock.MagicMock()
                store = mock.MagicMock()
                pg.evaluate.return_value = {"accessToken": "tok-sec", "account": {"id": "acc-11"}}
                self.assertEqual(MOD._persist_flow_result(ctx, pg, store, 11, "s@proton.me", "pw"), 0)
            self.assertEqual(os.stat(work_dir).st_mode & 0o777, 0o700)
            for p in (state_file, token_file, sess_file):
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)

    def test_persist_flow_result_hardens_existing_secret_files_when_token_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            work_dir = os.path.join(tmpdir, "work")
            os.makedirs(work_dir, mode=0o755)
            os.chmod(work_dir, 0o755)
            state_file = os.path.join(work_dir, "cgpt_12.json")
            token_file = os.path.join(work_dir, "cgpt_12.token")
            sess_file = os.path.join(work_dir, "cgpt_12.session.json")
            for p in (state_file, token_file, sess_file):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("stale")
                os.chmod(p, 0o644)
            with mock.patch.object(MOD, "WORK", work_dir):
                ctx = mock.MagicMock()
                pg = mock.MagicMock()
                store = mock.MagicMock()
                pg.evaluate.return_value = {}
                self.assertEqual(MOD._persist_flow_result(ctx, pg, store, 12, "m@proton.me", "pw"), 1)
            self.assertEqual(os.stat(work_dir).st_mode & 0o777, 0o700)
            for p in (state_file, token_file, sess_file):
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)

if __name__ == "__main__":
    unittest.main()
