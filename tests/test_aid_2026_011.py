"""Regression tests for AID-2026-011.

These tests isolate rotation state in a temporary directory.
They never access real credentials, account directories, or the network.
"""

import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock


HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.environ.get("CHATGPT_SEND_PY") or os.path.join(
    HERE, "..", "scripts", "chatgpt_send.py"
)


def load_module():
    spec = importlib.util.spec_from_file_location(
        "chatgpt_send_aid_2026_011_under_test",
        SCRIPT,
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


m = load_module()

LEGACY_ROTATION_PRIMARY = ("acct1", "acct2", "acct3", "acct4", "acct5", "acct6")


def initial_rotation_state():
    return {
        "order": ["acct1", "acct2", "acct3", "acct4"],
        "cursor": 0,
        "created": {},
        "failures": {},
        "unavailable": {},
        "fallback_uses": 0,
        "last": {},
        "updated": 0,
    }


class StubAPI:
    """Credential-free ChatGPTAPI replacement."""

    def __init__(self, account):
        self.account = account
        self.is_anon = account == "nologin"


class SendPromptAPI:
    """Minimal API surface required by send_prompt(new_chat=True)."""

    def __init__(self, status, body):
        self.account = "acct1"
        self.is_anon = False
        self.status = status
        self.body = body

    def requirements(self):
        return "test-requirements-token", "test-proof"

    def send(
        self,
        conv_id,
        text,
        tail,
        req_token,
        proof,
        model=None,
        timeout=420,
    ):
        return self.status, self.body


class AID2026011Tests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aid-2026-011-")
        self._rot = m.ROTATION_FILE
        self._conv = m.CONV_MAP_FILE
        self._base = m.BASE

        # 会话日志按 BASE 落盘：不隔离就会把测试提示词写进真实运行目录
        m.BASE = self.tmp

        m.ROTATION_FILE = os.path.join(
            self.tmp, "account-rotation.json"
        )
        m.CONV_MAP_FILE = os.path.join(
            self.tmp, "conv-accounts.json"
        )

        self.write_rotation(initial_rotation_state())
        self._discovery = mock.patch.object(
            m, "_rotation_primary", return_value=list(LEGACY_ROTATION_PRIMARY)
        )
        self._discovery.start()
        self.addCleanup(self._discovery.stop)

    def tearDown(self):
        m.BASE = self._base
        m.ROTATION_FILE = self._rot
        m.CONV_MAP_FILE = self._conv

        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_rotation(self, state):
        with open(m.ROTATION_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)

    def read_rotation(self):
        return m._load_json(m.ROTATION_FILE, {})

    def test_200_body_containing_historical_token_is_not_413(self):
        """Assert that response-body content cannot turn HTTP 200 into 413."""

        body = (
            "HTTP response body containing "
            "conversation_too_large"
        )

        prompt_file = os.path.join(self.tmp, "prompt.txt")
        with open(prompt_file, "w", encoding="utf-8") as f:
            f.write("test prompt\n")

        api = SendPromptAPI(200, body)

        with mock.patch.object(m.time, "sleep"):
            status, path, conv = m.send_prompt(
                api,
                None,
                prompt_file,
                new_chat=True,
                thinking=False,
            )

        self.assertNotEqual(
            status,
            413,
            "An HTTP 200 response must not be reclassified as HTTP 413",
        )

        self.assertEqual(
            status,
            1,
            "Without a structured conversation_id, the existing "
            "A11 boundary must reject the response",
        )

        self.assertIsNone(path)
        self.assertTrue(
            conv.mismatch,
            "Unresolved conversation identity must remain explicit",
        )

    def test_real_413_terminates_rotation_without_retry_or_fallback(self):
        """Assert one 413 attempt, no second account, and no nologin."""

        calls = []

        def fake_send_prompt(api, *args, **kwargs):
            calls.append(api.account)
            return 413, None, None

        call_result = {}
        with (
            mock.patch.object(m, "ChatGPTAPI", StubAPI),
            mock.patch.object(m, "send_prompt", side_effect=fake_send_prompt),
            mock.patch.object(m, "_attempt_create", wraps=m._attempt_create) as attempt,
            mock.patch("builtins.print"),
        ):
            result = m.create_chat_rotating("unused-prompt.txt", result_out=call_result)

        self.assertEqual(result, 1)
        self.assertEqual(call_result["terminal_cause"], "HTTP_413")
        self.assertEqual(call_result["outcomes"], {"acct1": 413})
        self.assertFalse(hasattr(m, "LAST_CREATE_RESULT"), "create results must be call-local, never module-global")
        self.assertEqual(attempt.call_count, 1)
        self.assertEqual(calls, ["acct1"])

        self.assertNotIn(
            "nologin",
            calls,
            "HTTP 413 must never open anonymous fallback",
        )

    def test_real_413_does_not_increment_failure_or_add_cooldown(self):
        """Assert actual _attempt_create leaves account failure state unchanged."""

        with (
            mock.patch.object(m, "ChatGPTAPI", StubAPI),
            mock.patch.object(
                m,
                "send_prompt",
                return_value=(413, None, None),
            ),
            mock.patch("builtins.print"),
        ):
            st = m.load_rotation()
            attempts = []

            status, conv = m._attempt_create(
                st,
                "acct1",
                "unused-prompt.txt",
                attempts,
            )

        self.assertEqual(status, 413)
        self.assertIsNone(conv)

        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["status"], 413)

        saved = self.read_rotation()

        self.assertEqual(
            saved["failures"].get("acct1", 0),
            0,
            "413 must not increment the account failure counter",
        )

        self.assertNotIn(
            "acct1",
            saved["unavailable"],
            "413 must not create an account cooldown entry",
        )

    def test_413_does_not_open_anonymous_fallback(self):
        """Assert 413 is terminal even when anonymous fallback is eligible."""

        calls = []

        def fake_attempt(st, name, prompt_file, attempts, thinking=None):
            calls.append(name)
            attempts.append({
                "account": name,
                "status": 413,
                "conv_id": None,
            })
            return 413, None

        with (
            mock.patch.object(m, "_attempt_create", side_effect=fake_attempt),
            mock.patch("builtins.print"),
        ):
            result = m.create_chat_rotating("unused-prompt.txt")

        self.assertEqual(result, 1)
        self.assertEqual(calls, ["acct1"])
        self.assertNotIn("nologin", calls)

    def test_unknown_send_outcome_stops_account_rotation(self):
        calls = []

        def fake_attempt(st, name, prompt_file, attempts, thinking=None):
            calls.append(name)
            attempts.append({"account": name, "status": "OUTCOME_UNKNOWN"})
            return "OUTCOME_UNKNOWN", None

        with (
            mock.patch.object(m, "_attempt_create", side_effect=fake_attempt),
            mock.patch("builtins.print"),
        ):
            result = m.create_chat_rotating("unused-prompt.txt")

        self.assertEqual(result, 2)
        self.assertEqual(calls, ["acct1"])
        self.assertNotIn("nologin", calls)

    def test_ambiguous_convref_stops_rotation_before_next_account(self):
        with tempfile.TemporaryDirectory(prefix="so-unknown-convref-") as directory:
            prompt = os.path.join(directory, "prompt.txt")
            with open(prompt, "w", encoding="utf-8") as stream:
                stream.write("hello")
            state = initial_rotation_state()
            attempts = []
            candidate = m.ConvRef(
                None, mismatch=True,
                reason="conversation_id_unresolved: no unique SSE id",
            )
            with (
                mock.patch.object(m, "ChatGPTAPI", StubAPI),
                mock.patch.object(m, "send_prompt", return_value=(1, None, candidate)),
            ):
                status, conversation_id = m._attempt_create(
                    state, "acct1", prompt, attempts
                )
            self.assertEqual(status, "OUTCOME_UNKNOWN")
            self.assertIsNone(conversation_id)
            self.assertEqual(attempts[0]["status"], "OUTCOME_UNKNOWN")

    def test_send_transport_error_is_unknown_not_safe_to_rotate(self):
        api = object.__new__(m.ChatGPTAPI)
        api.req = lambda *args, **kwargs: (0, "EXC connection reset")
        status, _body = api.send(None, "prompt", None, "token", "proof")
        self.assertEqual(status, 0)
        self.assertEqual(api.last_send_certainty, "UNKNOWN")

        api.req = lambda *args, **kwargs: (429, "rate limited")
        status, _body = api.send(None, "prompt", None, "token", "proof")
        self.assertEqual(status, 429)
        self.assertEqual(api.last_send_certainty, "UNKNOWN")

    def test_anonymous_status_zero_retains_long_cooldown(self):
        with (
            mock.patch.object(m, "ChatGPTAPI", side_effect=StubAPI),
            mock.patch.object(m, "send_prompt", return_value=(0, None, None)),
            mock.patch("builtins.print"),
        ):
            state = m.load_rotation()
            status, conversation_id = m._attempt_create(
                state, "nologin", "prompt.md", []
            )

        self.assertEqual(status, 0)
        self.assertIsNone(conversation_id)
        saved = self.read_rotation()
        self.assertEqual(
            saved["unavailable"]["nologin"]["reason"],
            "匿名浏览器通道不可用（CDP/Turnstile）",
        )
        self.assertEqual(saved["unavailable"]["nologin"]["ttl"], 1800)

    def test_requirements_429_is_preserved_and_rotates_before_conversation_post(self):
        """A repeated requirements 429 is pre-POST and must cool down the account."""
        created = []

        class Requirements429API:
            def __init__(self, account):
                self.account = account
                self.is_anon = False
                self.last_status = 429
                self.last_body = '{"message":"rate limited"}'
                self.requirements_calls = 0
                self.send_calls = 0

            def requirements(self):
                self.requirements_calls += 1
                self.last_status = 429
                return None, None

            def classify_failure(self, status, body):
                return "rate_limit"

            def _retry_after(self, fallback, body):
                return 0

            def send(self, *args, **kwargs):
                self.send_calls += 1
                raise AssertionError("conversation POST must not run without requirements")

        def make_api(account):
            api = Requirements429API(account)
            created.append(api)
            return api

        def send_prompt(api, *_args, **_kwargs):
            return m._send_prompt_impl(
                api,
                None,
                "prompt.md",
                new_chat=True,
                thinking=False,
                text="task body",
            )

        with (
            mock.patch.object(m, "ChatGPTAPI", side_effect=make_api),
            mock.patch.object(m, "send_prompt", side_effect=send_prompt),
            mock.patch.object(m.time, "sleep"),
            mock.patch("builtins.print"),
        ):
            state = m.load_rotation()
            attempts = []
            status, conversation_id = m._attempt_create(
                state, "acct1", "prompt.md", attempts
            )

        self.assertEqual(status, 429)
        self.assertIsNone(conversation_id)
        self.assertEqual(created[0].requirements_calls, 1)
        self.assertEqual(created[0].send_calls, 0)
        saved = self.read_rotation()
        self.assertEqual(
            saved["unavailable"]["acct1"]["reason"],
            "HTTP 429 限速冷却",
        )
        self.assertEqual(
            saved["unavailable"]["acct1"]["ttl"],
            m.COOLDOWN_429,
        )

    def test_requirements_429_cools_first_account_and_continues_to_next_account(self):
        created = []

        class Requirements429API:
            def __init__(self, account):
                self.account = account
                self.is_anon = False
                self.last_status = 429
                self.last_body = '{"message":"rate limited"}'
                self.requirements_calls = 0
                self.send_calls = 0

            def requirements(self):
                self.requirements_calls += 1
                self.last_status = 429
                return None, None

            def classify_failure(self, status, body):
                return "rate_limit"

            def _retry_after(self, fallback, body):
                return 0

            def send(self, *args, **kwargs):
                self.send_calls += 1
                raise AssertionError("first account must not submit a conversation POST")

        def make_api(account):
            api = Requirements429API(account)
            created.append(api)
            return api

        def send_prompt(api, *_args, **_kwargs):
            if api.account == "acct1":
                return m._send_prompt_impl(
                    api,
                    None,
                    "prompt.md",
                    new_chat=True,
                    thinking=False,
                    text="task body",
                )
            return 200, None, m.ConvRef("conv-from-acct2")

        with (
            mock.patch.object(m, "ChatGPTAPI", side_effect=make_api),
            mock.patch.object(m, "send_prompt", side_effect=send_prompt),
            mock.patch.object(m.time, "sleep"),
            mock.patch("builtins.print"),
        ):
            result = m.create_chat_rotating(
                "prompt.md",
                work_item_context={"job_id": "job-1"},
            )

        self.assertEqual(result, 0)
        self.assertEqual([api.account for api in created], ["acct1", "acct2"])
        self.assertEqual(created[0].requirements_calls, 1)
        self.assertEqual(created[0].send_calls, 0)
        saved = self.read_rotation()
        self.assertEqual(saved["unavailable"]["acct1"]["reason"], "HTTP 429 限速冷却")
        self.assertEqual(saved["unavailable"]["acct1"]["ttl"], m.COOLDOWN_429)
        self.assertEqual(saved["last"]["account"], "acct2")

    def test_requirements_503_is_preserved_as_pre_post_dependency_failure(self):
        class Requirements503API:
            account = "acct1"
            is_anon = False
            last_status = 503
            last_body = "upstream unavailable"

            def requirements(self):
                self.last_status = 503
                return None, None

            def classify_failure(self, status, body):
                return "upstream"

            def _retry_after(self, fallback, body):
                return 0

            def send(self, *args, **kwargs):
                raise AssertionError("conversation POST must not run after failed requirements")

        with mock.patch.object(m.time, "sleep"):
            result = m._send_prompt_impl(
                Requirements503API(),
                None,
                "prompt.md",
                new_chat=True,
                thinking=False,
                text="task body",
            )
        self.assertEqual(result, (503, None, None))

    def test_send_transport_error_raises_unknown_outcome(self):
        class AmbiguousAPI:
            account = "acct1"
            is_anon = False
            status = 0
            certainty = "UNKNOWN"

            def requirements(self):
                return "token", "proof"

            def send(self, *args, **kwargs):
                self.last_send_certainty = self.certainty
                return self.status, "ambiguous response"

        with tempfile.TemporaryDirectory(prefix="so-unknown-send-") as directory:
            prompt = os.path.join(directory, "prompt.txt")
            with open(prompt, "w", encoding="utf-8") as stream:
                stream.write("hello")
            with self.assertRaises(m.RemoteSendOutcomeUnknown):
                m._send_prompt_impl(
                    AmbiguousAPI(), None, prompt, new_chat=True, thinking=False
                )
            accepted = AmbiguousAPI()
            accepted.status = 202
            accepted.certainty = "SUBMITTED"
            with self.assertRaises(m.RemoteSendOutcomeUnknown):
                m._send_prompt_impl(
                    accepted, None, prompt, new_chat=True, thinking=False
                )
            rate_limited = AmbiguousAPI()
            rate_limited.status = 429
            rate_limited.certainty = "UNKNOWN"
            with self.assertRaises(m.RemoteSendOutcomeUnknown) as raised:
                m._send_prompt_impl(
                    rate_limited, None, prompt, new_chat=True, thinking=False
                )
            self.assertEqual(raised.exception.status, 429)

            r = AmbiguousAPI(); r.status, r.certainty = 429, None
            with self.assertRaises(m.RemoteSendOutcomeUnknown) as raised_none:
                m._send_prompt_impl(r, None, prompt, new_chat=True, thinking=False)
            self.assertEqual(raised_none.exception.status, 429)
            self.assertEqual((r.last_send_certainty, r.last_failure_stage), ("UNKNOWN", "conversation_post"))

    def test_post_429_stops_rotation_cools_account_and_advances_cursor(self):
        rc, cs, eq, P, bp, A1, ST = m.ChatGPTAPI, [], self.assertEqual, mock.patch.object, mock.patch("builtins.print"), "acct1", "conversation_post"
        class FA:
            is_anon, last_status, last_body, last_send_certainty = False, 200, "", None
            _rate_seconds_from, _retry_after = staticmethod(rc._rate_seconds_from), rc._retry_after
            def __init__(s, a): s.account, s.last_headers = a, {}
            def requirements(self): return "t", "p"
            def send(s, *a, **k):
                if s.account == A1:
                    s.last_status, s.last_body, s.last_send_certainty = 429, '{"detail":{"rate_limit":{"resets_in":75}}}', "UNKNOWN"
                    return 429, s.last_body
                s.last_status, s.last_send_certainty = 200, "SUBMITTED"; return 200, "ok"
        mk = lambda account: cs.append(FA(account)) or cs[-1]
        sp = lambda x, *a, **k: m._send_prompt_impl(x, None, "p.md", new_chat=True, thinking=False, text="b") if x.account == A1 else (200, None, m.ConvRef("c2"))
        p1, p2 = P(m, "ChatGPTAPI", side_effect=mk), P(m, "send_prompt", side_effect=sp)
        with p1, p2, bp: res = {}; eq(m.create_chat_rotating("p.md", result_out=res), 2)
        s = self.read_rotation()
        eq(([a.account for a in cs], cs[0].last_failure_stage, cs[0].last_failure_retry_after, res["terminal_cause"], s["unavailable"][A1]["ttl"], s["cursor"]), ([A1], ST, 75.0, "OUTCOME_UNKNOWN", 75, 1))
        # Subsequent independent create skips cooled acct1 and succeeds on acct2 without deadlock.
        cs.clear()
        with p1, p2, bp: res2 = {}; eq(m.create_chat_rotating("p.md", result_out=res2), 0)
        eq(([a.account for a in cs], res2["account"]), (["acct2"], "acct2"))
        cs.clear()
        with p1, p2, P(m, "mutate_rotation", side_effect=OSError("disk")), P(m, "load_rotation", return_value=dict(cursor=0, created={}, failures={}, unavailable={})), bp:
            er = {}; eq(m.create_chat_rotating("p.md", result_out=er), 5)
        f = m.LAST_CREATE_FAILURE; eq((er["terminal_cause"], [a.account for a in cs], f["stage"], f["cooldown_persisted"], f["cooldown_seconds"]), ("COOLDOWN_PERSISTENCE_FAILED", [A1], ST, False, 75))
        cs.clear()
        with p1, p2, P(m, "mutate_rotation", side_effect=OSError("disk")), P(m, "load_rotation", return_value=dict(cursor=0, created={}, failures={}, unavailable={})), bp:
            er2 = {}; eq(m.create_chat_rotating("p.md", work_item_context={"on_rate_limited": lambda *_a: True}, result_out=er2), 2)
        eq((er2["terminal_cause"], m.LAST_CREATE_FAILURE["cooldown_persisted"]), ("OUTCOME_UNKNOWN", True))
        cs.clear()
        with p1, p2, P(m, "mutate_rotation", side_effect=json.JSONDecodeError("bad", "", 0)), P(m, "load_rotation", return_value=dict(cursor=0, created={}, failures={}, unavailable={})), self.assertLogs(level="WARNING") as lg, bp:
            er3 = {}; eq(m.create_chat_rotating("p.md", work_item_context={"on_rate_limited": lambda *_a: (_ for _ in ()).throw(RuntimeError("cb-boom"))}, result_out=er3), 5)
        eq(er3["terminal_cause"], "COOLDOWN_PERSISTENCE_FAILED")
        self.assertTrue(any("RuntimeError" in r and "cb-boom" in r for r in lg.output))

    def test_401_403_429_preserve_failure_and_cooldown_behavior(self):
        """Assert failure counts, unavailable reasons, and existing TTLs."""

        cases = (
            (401, None),
            (403, m.COOLDOWN_403),
            (429, m.COOLDOWN_429),
        )

        for status, expected_ttl in cases:
            with self.subTest(status=status):
                self.write_rotation(initial_rotation_state())

                mark_calls = []

                original_mark_unavailable = m.mark_unavailable

                def recording_mark_unavailable(
                    state,
                    name,
                    reason,
                    ttl=None,
                ):
                    mark_calls.append({
                        "account": name,
                        "reason": reason,
                        "ttl": ttl,
                    })
                    return original_mark_unavailable(
                        state,
                        name,
                        reason,
                        ttl,
                    )

                with (
                    mock.patch.object(m, "ChatGPTAPI", StubAPI),
                    mock.patch.object(
                        m,
                        "send_prompt",
                        return_value=(status, None, None),
                    ),
                    mock.patch.object(
                        m,
                        "mark_unavailable",
                        side_effect=recording_mark_unavailable,
                    ),
                    mock.patch("builtins.print"),
                ):
                    st = m.load_rotation()
                    attempts = []

                    actual_status, conv = m._attempt_create(
                        st,
                        "acct1",
                        "unused-prompt.txt",
                        attempts,
                    )

                self.assertEqual(actual_status, status)
                self.assertIsNone(conv)

                saved = self.read_rotation()

                self.assertEqual(
                    saved["failures"].get("acct1", 0),
                    1,
                    "401/403/429 must each increment failure count",
                )

                self.assertEqual(
                    len(mark_calls),
                    1,
                    "Each of these statuses must call mark_unavailable",
                )

                recorded = mark_calls[0]

                self.assertEqual(recorded["account"], "acct1")
                self.assertTrue(recorded["reason"])

                self.assertEqual(
                    recorded["ttl"],
                    expected_ttl,
                    "401 must have no TTL; 403/429 must preserve "
                    "their existing cooldown TTLs",
                )

                self.assertIn(
                    "acct1",
                    saved["unavailable"],
                    "401/403/429 must preserve unavailable-state recording",
                )

                self.assertEqual(
                    saved["unavailable"]["acct1"]["reason"],
                    recorded["reason"],
                )

    def test_all_logged_in_429_still_allows_anonymous_fallback(self):
        """Assert the existing all-429 fallback gate remains functional."""

        calls = []

        def fake_attempt(st, name, prompt_file, attempts, thinking=None):
            calls.append(name)

            if name in LEGACY_ROTATION_PRIMARY:
                attempts.append({
                    "account": name,
                    "status": 429,
                    "conv_id": None,
                })
                return 429, None

            attempts.append({
                "account": name,
                "status": 200,
                "conv_id": None,
            })
            return 200, None

        with (
            mock.patch.object(m, "_attempt_create", side_effect=fake_attempt),
            mock.patch("builtins.print"),
        ):
            result = m.create_chat_rotating("unused-prompt.txt")

        self.assertEqual(result, 0)

        self.assertEqual(len(calls), len(LEGACY_ROTATION_PRIMARY) + 1)
        self.assertEqual(set(calls[:len(LEGACY_ROTATION_PRIMARY)]), set(LEGACY_ROTATION_PRIMARY))
        self.assertEqual(calls[len(LEGACY_ROTATION_PRIMARY)], "nologin")

    def test_anonymous_transport_failure_keeps_long_cooldown(self):
        api = StubAPI("nologin")
        api.last_status = 0
        attempts = []
        with (
            mock.patch.object(m, "ChatGPTAPI", return_value=api),
            mock.patch.object(m, "send_prompt", return_value=(0, None, None)),
            mock.patch("builtins.print"),
        ):
            status, conversation_id = m._attempt_create(
                self.read_rotation(), "nologin", "unused-prompt.txt", attempts
            )

        self.assertEqual(status, 0)
        self.assertIsNone(conversation_id)
        saved = self.read_rotation()
        self.assertEqual(
            saved["unavailable"]["nologin"]["reason"],
            "匿名浏览器通道不可用（CDP/Turnstile）",
        )
        self.assertEqual(saved["unavailable"]["nologin"]["ttl"], 1800)

    def test_200_without_conv_id_stops_rotation(self):
        """Assert a 200 without identity does not cause another account attempt."""

        calls = []

        def fake_attempt(st, name, prompt_file, attempts, thinking=None):
            calls.append(name)
            attempts.append({
                "account": name,
                "status": 200,
                "conv_id": None,
            })
            return 200, None

        with (
            mock.patch.object(m, "_attempt_create", side_effect=fake_attempt),
            mock.patch("builtins.print"),
        ):
            result = m.create_chat_rotating("unused-prompt.txt")

        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("nologin", calls)


if __name__ == "__main__":
    unittest.main()
