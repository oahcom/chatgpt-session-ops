import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "cgpt_signup.py")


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
        spec = importlib.util.spec_from_file_location("cgpt_signup_under_test", SCRIPT)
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


class CgptSignupTests(unittest.TestCase):
    def test_load_account_credentials_reuses_existing_or_generates_password(self):
        fake_store = mock.MagicMock()
        fake_store.list.return_value = [
            {"id": 1, "proton_email": "a@proton.me", "proton_password": "p1", "chatgpt_password": "c1"},
            {"id": 2, "proton_email": "b@proton.me", "proton_password": "p2", "chatgpt_password": ""},
        ]
        with mock.patch.object(MOD, "decrypt_secret", side_effect=lambda s: s):
            self.assertEqual(MOD._load_account_credentials(fake_store, 1), ("a@proton.me", "p1", "c1"))
            email, pw, chat_pw = MOD._load_account_credentials(fake_store, 2)
            self.assertEqual((email, pw), ("b@proton.me", "p2"))
            self.assertTrue(chat_pw.startswith("Pg") and chat_pw.endswith("!9"))
            with self.assertRaises(StopIteration):
                MOD._load_account_credentials(fake_store, 999)

    def test_click_continue_or_enter_falls_back_on_timeout(self):
        pg = mock.MagicMock()
        pg.get_by_role.return_value.first.click.side_effect = _FakePWTimeout("slow")
        MOD._click_continue_or_enter(pg)
        pg.keyboard.press.assert_called_once_with("Enter")

    def test_complete_password_and_profile_fills_password_and_stops_when_done(self):
        pg = mock.MagicMock()
        calls = {"name": 0, "birthdate": 0}

        def fake_qs(sel):
            if sel == 'input[type="password"]':
                return object()
            if sel == 'input[name="name"]':
                calls["name"] += 1
                return object() if calls["name"] == 1 else None
            if sel == 'input[name="birthdate"]':
                calls["birthdate"] += 1
                return object() if calls["birthdate"] == 1 else None
            return None

        pg.query_selector.side_effect = fake_qs
        with mock.patch.object(MOD.time, "sleep"), mock.patch.object(MOD, "dump"):
            MOD._complete_password_and_profile(pg, "Secret!9")

        pg.fill.assert_any_call('input[type="password"]', "Secret!9")
        pg.fill.assert_any_call('input[name="name"]', "Alex Chen")
        pg.fill.assert_any_call('input[name="birthdate"]', "1994-06-12")
        self.assertEqual(pg.get_by_role.return_value.first.click.call_count, 2)

    def test_persist_signup_result_writes_artifacts_and_handles_missing_token(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(MOD, "WORK", tmpdir):
                ctx = mock.MagicMock()
                pg = mock.MagicMock()
                store = mock.MagicMock()
                pg.evaluate.return_value = {"accessToken": "tok-123", "account": {"id": "acc-1"}}
                rc = MOD._persist_signup_result(ctx, pg, store, 7, "u@proton.me", "pw", "node-1")
                self.assertEqual(rc, 0)
                self.assertEqual(
                    open(os.path.join(tmpdir, "cgpt_7.token"), encoding="utf-8").read(),
                    "tok-123",
                )
                self.assertEqual(
                    json.load(open(os.path.join(tmpdir, "cgpt_7.session.json"), encoding="utf-8"))["account"]["id"],
                    "acc-1",
                )
                store.update.assert_called_once_with(
                    7,
                    chatgpt_status="registered",
                    chatgpt_email="u@proton.me",
                    chatgpt_password="pw",
                    chatgpt_session=os.path.join(tmpdir, "cgpt_7.json"),
                    chatgpt_account_id="acc-1",
                    chatgpt_error=None,
                )

                store.reset_mock()
                pg.evaluate.return_value = {}
                rc_missing = MOD._persist_signup_result(ctx, pg, store, 8, "u@proton.me", "pw", "node-1")
                self.assertEqual(rc_missing, 1)
                self.assertFalse(os.path.exists(os.path.join(tmpdir, "cgpt_8.token")))
                store.update.assert_called_once_with(
                    8,
                    chatgpt_status="session_missing",
                    chatgpt_email="u@proton.me",
                    chatgpt_password="pw",
                    chatgpt_session=os.path.join(tmpdir, "cgpt_8.json"),
                    chatgpt_account_id=None,
                    chatgpt_error=None,
                )


if __name__ == "__main__":
    unittest.main()
