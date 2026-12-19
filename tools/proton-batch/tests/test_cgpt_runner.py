import binascii
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "cgpt_runner.py")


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
        spec = importlib.util.spec_from_file_location("cgpt_runner_under_test", SCRIPT)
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


class CgptRunnerTests(unittest.TestCase):
    def test_extract_code_from_messages_filters_sender_and_reads_six_digits(self):
        pm = mock.MagicMock()
        other = types.SimpleNamespace(subject="Promo", sender=types.SimpleNamespace(address="news@shop.com"))
        otp = types.SimpleNamespace(subject="Your OpenAI code", sender=types.SimpleNamespace(address="noreply@openai.com"))
        pm.read_message.return_value = types.SimpleNamespace(body="Use code 482913 to continue.")
        self.assertEqual(MOD._extract_code_from_messages(pm, [other, otp]), "482913")
        pm.read_message.assert_called_once_with(otp)

    def test_acquire_proton_client_discards_on_rate_limit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            disc_path = os.path.join(tmpdir, "discarded.json")
            discarded = {}
            store = mock.MagicMock()
            row = {"id": 42, "proton_email": "u@proton.me", "proton_password": "enc"}
            with mock.patch.object(MOD, "DISCARDED", disc_path), \
                    mock.patch.object(MOD, "pick_node", return_value=("node-a", "1.2.3.4")), \
                    mock.patch.object(MOD, "decrypt_secret", return_value="pw"), \
                    mock.patch.object(MOD, "pm_login", side_effect=RuntimeError("Too many recent logins")):
                pm, node = MOD._acquire_proton_client(mock.MagicMock(), store, discarded, row)
            self.assertIsNone(pm)
            self.assertEqual(node, "")
            self.assertIn("42", discarded)
            self.assertEqual(json.load(open(disc_path, encoding="utf-8"))["42"]["reason"], "proton_login_limited")
            store.update.assert_called_once()

    def test_process_account_handles_registered_and_timeout_discard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            disc_path = os.path.join(tmpdir, "discarded.json")
            discarded = {}
            store = mock.MagicMock()
            row = {"id": 7, "proton_email": "ok@proton.me", "proton_password": "enc"}
            with mock.patch.object(MOD, "WORK", tmpdir), \
                    mock.patch.object(MOD, "DISCARDED", disc_path), \
                    mock.patch.object(MOD, "_acquire_proton_client", return_value=(mock.MagicMock(), "node-1")), \
                    mock.patch.object(MOD, "register", return_value=("tok-xyz", {"account": {"id": "acc-7"}})):
                self.assertTrue(MOD._process_account(mock.MagicMock(), mock.MagicMock(), store, discarded, row))
            store.update.assert_called_once()
            self.assertEqual(store.update.call_args.kwargs["chatgpt_status"], "registered")

            store.reset_mock()
            row2 = {"id": 8, "proton_email": "to@proton.me", "proton_password": "enc"}
            with mock.patch.object(MOD, "WORK", tmpdir), \
                    mock.patch.object(MOD, "DISCARDED", disc_path), \
                    mock.patch.object(MOD, "_acquire_proton_client", return_value=(mock.MagicMock(), "node-2")), \
                    mock.patch.object(MOD, "register", side_effect=TimeoutError("收件箱 240s 内无验证码")):
                self.assertFalse(MOD._process_account(mock.MagicMock(), mock.MagicMock(), store, discarded, row2))
            self.assertIn("8", discarded)
            self.assertEqual(store.update.call_args.kwargs["chatgpt_status"], "discarded")


    def test_decrypt_failure_stays_isolated_and_does_not_discard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            disc_path = os.path.join(tmpdir, "discarded.json")
            discarded = {}
            store = mock.MagicMock()
            for err in (binascii.Error("Invalid base64"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
                row = {"id": 99, "proton_email": "bad@proton.me", "proton_password": "v1plain:A"}
                with mock.patch.object(MOD, "DISCARDED", disc_path), \
                        mock.patch.object(MOD, "pick_node", return_value=("node-x", "1.2.3.4")), \
                        mock.patch.object(MOD, "decrypt_secret", side_effect=err):
                    self.assertFalse(MOD._process_account(mock.MagicMock(), mock.MagicMock(), store, discarded, row))
            self.assertEqual(discarded, {})
            self.assertFalse(os.path.exists(disc_path))
            store.update.assert_not_called()

if __name__ == "__main__":
    unittest.main()
