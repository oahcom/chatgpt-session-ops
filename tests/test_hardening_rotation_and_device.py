# -*- coding: utf-8 -*-
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

try:
    from tests.hardening_support import (
        CLAUSE_ID,
        DEV_A,
        DEV_B,
        HARDENING_SPLIT_FILES,
        HERE,
        LEGACY_ROTATION_ORDER,
        LEGACY_ROTATION_PRIMARY,
        LOCK_WALL_CLOCK_GUARD_SEC,
        SCRIPT,
        FakeAnonAPI,
        FakeAPI,
        FakeBrowser,
        TmpBase,
        _FakeCdp,
        _FakeCdpForMain,
        _NullOpener,
        _StubServer,
        _different_start_time,
        _fake_build_opener,
        _load_p1,
        _read,
        load_module,
        m,
    )
except ImportError:
    from hardening_support import (
        CLAUSE_ID,
        DEV_A,
        DEV_B,
        HARDENING_SPLIT_FILES,
        HERE,
        LEGACY_ROTATION_ORDER,
        LEGACY_ROTATION_PRIMARY,
        LOCK_WALL_CLOCK_GUARD_SEC,
        SCRIPT,
        FakeAnonAPI,
        FakeAPI,
        FakeBrowser,
        TmpBase,
        _FakeCdp,
        _FakeCdpForMain,
        _NullOpener,
        _StubServer,
        _different_start_time,
        _fake_build_opener,
        _load_p1,
        _read,
        load_module,
        m,
    )


class TestRotation(TmpBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(m, "_rotation_primary", return_value=list(LEGACY_ROTATION_PRIMARY))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_normalize_fills_all_identities(self):
        st = m._normalize_rotation({"cursor": 99})
        self.assertEqual(set(st["order"]), set(LEGACY_ROTATION_ORDER))
        self.assertLess(st["cursor"], len(LEGACY_ROTATION_PRIMARY))
        for a in LEGACY_ROTATION_ORDER:
            self.assertIn(a, st["created"])
            self.assertIn(a, st["failures"])

    def test_purge_expired_drops_only_expired(self):
        st = m._normalize_rotation({})
        m.mark_unavailable(st, "acct1", "HTTP 401", ttl=-1)   # 已过期
        m.mark_unavailable(st, "acct2", "HTTP 403", ttl=3600)  # 未过期
        self.assertTrue(m.purge_expired(st))
        self.assertNotIn("acct1", st["unavailable"])
        self.assertIn("acct2", st["unavailable"])

    def test_fallback_requires_all_login_429(self):
        st = m._normalize_rotation({})
        old = os.environ.get("CHATGPT_ANON_FALLBACK")
        os.environ["CHATGPT_ANON_FALLBACK"] = "1"
        try:
            self.assertIsNone(m.anon_fallback_block_reason(st, {"acct1": 429, "acct2": 429}))
            for outcomes in ({"acct1": 429, "acct2": 401}, {"acct1": 403, "acct2": 403},
                             {"acct1": 429, "acct2": "SKIP:cooldown"}, {}):
                with self.subTest(outcomes=outcomes):
                    self.assertIsNotNone(m.anon_fallback_block_reason(st, outcomes))
        finally:
            if old is None:
                os.environ.pop("CHATGPT_ANON_FALLBACK", None)
            else:
                os.environ["CHATGPT_ANON_FALLBACK"] = old

    def test_fallback_blocked_when_disabled_by_env(self):
        st = m._normalize_rotation({})
        old = os.environ.get("CHATGPT_ANON_FALLBACK")
        os.environ["CHATGPT_ANON_FALLBACK"] = "0"
        try:
            self.assertIsNotNone(m.anon_fallback_block_reason(st, {"acct1": 429, "acct2": 429}))
        finally:
            if old is None:
                os.environ.pop("CHATGPT_ANON_FALLBACK", None)
            else:
                os.environ["CHATGPT_ANON_FALLBACK"] = old

    def test_rotation_plan_puts_unavailable_last(self):
        st = m._normalize_rotation({"cursor": 0})
        m.mark_unavailable(st, "acct1", "HTTP 401")
        plan = m.rotation_plan(st)
        self.assertEqual(plan[-1], "acct1")
        self.assertEqual(len(plan), len(LEGACY_ROTATION_PRIMARY))

    # ---- F-34：状态文件形状/类型畸形 → 确定性结局 ----
    def test_normalize_converges_polluted_shapes(self):
        for blob in ({"cursor": "abc"}, {"cursor": float("inf")}, {"cursor": [1]},
                     {"order": 5}, {"order": {}}, {"created": "x"}, {"created": []},
                     {"failures": 5}, {"unavailable": "x"}, {"unavailable": [1]},
                     {"fallback_uses": "5"}, [1, 2], "top-level-str"):
            with self.subTest(blob=blob):
                st = m._normalize_rotation(blob)
                self.assertIsInstance(st["cursor"], int)
                self.assertLess(st["cursor"], len(LEGACY_ROTATION_PRIMARY))
                self.assertEqual(set(st["order"]), set(LEGACY_ROTATION_ORDER))
                for a in LEGACY_ROTATION_ORDER:
                    self.assertIsInstance(st["created"][a], int)
                    self.assertIsInstance(st["failures"][a], int)
                self.assertIsInstance(st["unavailable"], dict)
                self.assertIsInstance(st["fallback_uses"], int)

    def test_normalize_does_not_fold_bool_or_float_cursor(self):
        """F-07 口径：int(True)==1、int(3.5)==3 都是把非法折叠成合法下标。"""
        self.assertEqual(m._normalize_rotation({"cursor": True})["cursor"], 0)
        self.assertEqual(m._normalize_rotation({"cursor": 3.5})["cursor"], 0)
        self.assertEqual(m._normalize_rotation({"cursor": "3.5"})["cursor"], 0)
        self.assertEqual(m._normalize_rotation({"cursor": "7"})["cursor"],
                         7 % len(LEGACY_ROTATION_PRIMARY), "纯数字串是合法整数，要保住计数")

    def test_rotation_helpers_total_on_polluted_unavailable(self):
        for blob in ({"unavailable": "x"}, {"unavailable": {"acct1": "str"}},
                     {"unavailable": {"acct1": []}}, {"unavailable": 7}):
            with self.subTest(blob=blob):
                st = json.loads(json.dumps(blob))   # 深拷贝，避免用例间互相污染
                self.assertFalse(m.is_unavailable(st, "acct1"))
                self.assertIn(m.purge_expired(st), (True, False))
                m.mark_unavailable(st, "acct1", "r")
                self.assertEqual(len(m.rotation_plan(st)), len(LEGACY_ROTATION_PRIMARY))
                reason = m.anon_fallback_block_reason(st, {"acct1": 429, "acct2": 429})
                self.assertTrue(reason is None or isinstance(reason, str),
                                "结局必须是 None（放行）或人话，不得抛异常")

    def test_polluted_counters_increment_without_typeerror(self):
        st = {"fallback_uses": "5", "failures": {"acct1": "2"}, "created": {"acct1": "x"}}
        m._normalize_rotation(st)
        st["fallback_uses"] = st.get("fallback_uses", 0) + 1
        st["failures"]["acct1"] = st["failures"].get("acct1", 0) + 1
        self.assertEqual(st["fallback_uses"], 6, "纯数字串保住计数再自增")
        self.assertEqual(st["failures"]["acct1"], 3)
        self.assertEqual(st["created"]["acct1"], 0, "非法计数归零，不折叠出假计数")

    # ---- F-33：429 限流时换账号 / 走匿名（用户裁定） ----
    def _run_new(self, account, status, conv=None):
        """跑 `--account <account> --new p.md`，返回 (rc, 是否走到轮转兜底, 输出)。"""
        real_api, real_send = m.ChatGPTAPI, m.send_prompt
        real_rot, real_argv = m.create_chat_rotating, sys.argv
        hit = {"rotate": False}

        class _Api(object):
            account = "x"
            is_anon = False

        m.ChatGPTAPI = lambda account=None: _Api()
        m.send_prompt = lambda *a, **k: (status, None, conv)
        m.create_chat_rotating = lambda *a, **k: hit.update(rotate=True) or 0
        sys.argv = ["chatgpt_send.py", "--account", account, "--new", "p.md"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = m.main()
        finally:
            m.ChatGPTAPI, m.send_prompt = real_api, real_send
            m.create_chat_rotating, sys.argv = real_rot, real_argv
        return rc, hit["rotate"], buf.getvalue()

    def test_explicit_account_429_keeps_strict_pin(self):
        """显式指定 acct1 遇到 429：记录冷却并失败，不得切换身份。"""
        rc, rotated, out = self._run_new("acct1", 429)
        self.assertFalse(rotated, "显式账户不得触发轮转/匿名兜底\n%s" % out)
        self.assertEqual(rc, 1)
        # 该账号要被记进冷却，否则轮转计划会先把它自己再试一遍
        st = m.load_rotation()
        self.assertIn("acct1", st["unavailable"])
        self.assertIn("429", st["unavailable"]["acct1"]["reason"])

    def test_explicit_account_401_does_not_escalate(self):
        """401 = 凭据失效，换账号/匿名都治不了，不得掩盖成「换个身份试试」。"""
        rc, rotated, out = self._run_new("acct1", 401)
        self.assertFalse(rotated, "401 不该触发轮转\n%s" % out)
        self.assertEqual(rc, 1)

    def test_explicit_nologin_429_does_not_recurse(self):
        """显式 nologin 已 429：再兜底还是匿名，不能自己调自己。"""
        rc, rotated, out = self._run_new("nologin", 429)
        self.assertFalse(rotated, "nologin 429 触发匿名兜底 = 无限自递归\n%s" % out)
        self.assertEqual(rc, 1)

    def _run_rotating_thinking(self, responses):
        """不触网、不加载凭据，直接测试默认思考模式轮转。

        responses:
            {
                "acct1": ThinkingModelUnavailable(...),
                "acct2": (200, None, conv_id),
                ...
            }
        """

        real_api = m.ChatGPTAPI
        real_send = m.send_prompt

        calls = []

        class _Api(object):
            def __init__(self, account):
                self.account = account
                self.is_anon = account == "nologin"

        def fake_api(account=None):
            return _Api(account)

        def fake_send(api, *args, **kwargs):
            calls.append(api.account)

            result = responses[api.account]

            if isinstance(result, Exception):
                raise result

            return result

        m.ChatGPTAPI = fake_api
        m.send_prompt = fake_send

        # 明确固定轮转起点，保证 acct1 -> acct2 -> acct3 -> acct4。
        m.save_rotation(
            m._normalize_rotation({"cursor": 0})
        )

        buf = io.StringIO()

        try:
            with contextlib.redirect_stdout(buf):
                rc = m.create_chat_rotating(
                    "p.md",
                    thinking=True,
                )
        finally:
            m.ChatGPTAPI = real_api
            m.send_prompt = real_send

        return rc, calls, buf.getvalue()

    def test_rotating_thinking_401_on_first_account_uses_next(self):
        """默认轮转：acct1 models 401，acct2 成功解析思考模型并建会话。

        401 必须转成账号级不可用，而不是让 SystemExit 终止进程。
        """

        conv = "11111111-2222-4333-8444-555555555555"

        responses = {
            "acct1": m.ThinkingModelUnavailable(
                "AUTH_INVALID",
                "acct1",
                "/backend-api/models HTTP 401",
            ),
            "acct2": (200, None, conv),
            "acct3": (200, None, "22222222-3333-4444-8555-666666666666"),
            "acct4": (200, None, "33333333-4444-4555-8666-777777777777"),
        }

        rc, calls, out = self._run_rotating_thinking(responses)

        self.assertEqual(rc, 0, out)

        self.assertEqual(
            calls,
            ["acct1", "acct2"],
            "acct1 失败后必须尝试 acct2，成功后立即停止",
        )

        self.assertNotIn("nologin", calls)

        st = m.load_rotation()

        self.assertIn("acct1", st["unavailable"])
        self.assertIn(
            "THINKING_UNAVAILABLE[AUTH_INVALID]",
            st["unavailable"]["acct1"]["reason"],
        )

        self.assertEqual(
            st["last"]["account"],
            "acct2",
        )

        self.assertIn(
            "NEW_CONV %s account=acct2" % conv,
            out,
        )

    def test_rotating_thinking_all_accounts_unavailable_fails(self):
        """四个登录态均无法满足思考要求时，最终 exit 1。

        不得：
        - 降级 auto；
        - 尝试 nologin；
        - 无限重试；
        - 把失败伪装成成功。
        """

        responses = {
            "acct1": m.ThinkingModelUnavailable(
                "AUTH_INVALID",
                "acct1",
                "HTTP 401",
            ),
            "acct2": m.ThinkingModelUnavailable(
                "MODEL_ENDPOINT_UNAVAILABLE",
                "acct2",
                "HTTP 503",
            ),
            "acct3": m.ThinkingModelUnavailable(
                "THINKING_MODEL_UNAVAILABLE",
                "acct3",
                "没有 -t- 模型",
            ),
            "acct4": m.ThinkingModelUnavailable(
                "AUTH_INVALID",
                "acct4",
                "HTTP 401",
            ),
            "acct5": m.ThinkingModelUnavailable(
                "AUTH_INVALID",
                "acct5",
                "HTTP 401",
            ),
            "acct6": m.ThinkingModelUnavailable(
                "MODEL_ENDPOINT_UNAVAILABLE",
                "acct6",
                "HTTP 502",
            ),
        }

        rc, calls, out = self._run_rotating_thinking(responses)

        self.assertEqual(rc, 1, out)

        self.assertEqual(
            calls,
            list(LEGACY_ROTATION_PRIMARY),
            "全部登录态必须各尝试一次",
        )

        self.assertNotIn("nologin", calls)

        self.assertIn(
            '"terminal_cause": "THINKING_MODEL_UNAVAILABLE"',
            out,
        )

        self.assertNotIn(
            "thinking model: auto",
            out,
        )

        st = m.load_rotation()

        for account in LEGACY_ROTATION_PRIMARY:
            with self.subTest(account=account):
                self.assertIn(account, st["unavailable"])
                self.assertIn(
                    "THINKING_UNAVAILABLE[",
                    st["unavailable"][account]["reason"],
                )

    def test_explicit_account_thinking_401_does_not_escalate(self):
        """显式 --account acct1，models 401 必须失败，不得自动换号。"""

        real_api = m.ChatGPTAPI
        real_send = m.send_prompt
        real_rotate = m.create_chat_rotating
        real_argv = sys.argv

        old_thinking = os.environ.get("CHATGPT_THINKING")

        hit = {"rotate": False}

        class _Api(object):
            account = "acct1"
            is_anon = False

        def fake_send(*args, **kwargs):
            raise m.ThinkingModelUnavailable(
                "AUTH_INVALID",
                "acct1",
                "/backend-api/models HTTP 401",
            )

        def fake_rotate(*args, **kwargs):
            hit["rotate"] = True
            return 0

        m.ChatGPTAPI = lambda account=None: _Api()
        m.send_prompt = fake_send
        m.create_chat_rotating = fake_rotate

        os.environ["CHATGPT_THINKING"] = "1"

        sys.argv = [
            "chatgpt_send.py",
            "--account",
            "acct1",
            "--new",
            "p.md",
        ]

        buf = io.StringIO()

        try:
            with contextlib.redirect_stdout(buf):
                rc = m.main()
        finally:
            m.ChatGPTAPI = real_api
            m.send_prompt = real_send
            m.create_chat_rotating = real_rotate
            sys.argv = real_argv

            if old_thinking is None:
                os.environ.pop("CHATGPT_THINKING", None)
            else:
                os.environ["CHATGPT_THINKING"] = old_thinking

        out = buf.getvalue()

        self.assertEqual(rc, 1, out)
        self.assertFalse(
            hit["rotate"],
            "显式账号思考模型失败不得触发默认轮转",
        )

        self.assertIn(
            '"reason_code": "AUTH_INVALID"',
            out,
        )

        self.assertIn(
            '"account": "acct1"',
            out,
        )


class TestReplySave(TmpBase):
    def _api(self):
        api = object.__new__(m.ChatGPTAPI)
        api.base_dir = os.path.join(self.tmp, "auth")
        api.account = "acct1"
        api.is_anon = False
        return api

    def test_full_text_is_kept(self):
        api = self._api()
        head = "HEAD" * 1000
        tail = "TAIL" * 6000           # 总长约 2.6 万字符，超过旧的 2 万字截断
        text = head + tail
        path = api.save_reply("11111111-2222-4333-8444-555555555555", "p.md", text)
        body = _read(path)
        self.assertIn(text, body, "回复必须全文落盘，不能只留末尾 2 万字")
        self.assertFalse(os.path.exists(path + ".tmp"))

    def test_optional_truncation_is_labelled(self):
        api = self._api()
        old = os.environ.get("CHATGPT_REPLY_MAX_CHARS")
        os.environ["CHATGPT_REPLY_MAX_CHARS"] = "10"
        try:
            path = api.save_reply("11111111-2222-4333-8444-555555555555", "p.md", "0123456789ABCDEF")
        finally:
            if old is None:
                os.environ.pop("CHATGPT_REPLY_MAX_CHARS", None)
            else:
                os.environ["CHATGPT_REPLY_MAX_CHARS"] = old
        body = _read(path)
        self.assertIn("已按 CHATGPT_REPLY_MAX_CHARS=10 截断", body)
        self.assertIn("0123456789", body)

    def test_same_second_does_not_overwrite(self):
        api = self._api()
        cid = "11111111-2222-4333-8444-555555555555"
        p1 = api.save_reply(cid, "p.md", "first")
        p2 = api.save_reply(cid, "p.md", "second")
        self.assertNotEqual(p1, p2)
        self.assertIn("first", _read(p1))
        self.assertIn("second", _read(p2))

    def test_malicious_conv_id_cannot_escape(self):
        api = self._api()
        path = api.save_reply("../../evil", "p.md", "x")
        inside = os.path.abspath(os.path.join(api.base_dir, "replies"))
        self.assertTrue(os.path.abspath(path).startswith(inside + os.sep), path)


class TestMisc(TmpBase):
    def test_record_conv_rejects_bad_id(self):
        m.record_conv("../../evil", "acct1", "p.md")
        self.assertEqual(m._load_json(m.CONV_MAP_FILE, {}), {})

    def test_device_cookie_rejects_traversal(self):
        m.save_device_cookie("oai-did=../../evil; other=1")
        files = os.listdir(m.anon_device_dir()) if os.path.isdir(m.anon_device_dir()) else []
        self.assertEqual([f for f in files if ".." in f or "/" in f], [])
        self.assertEqual(m.load_device_cookie("../../evil"), "")

    def test_retry_after_is_clamped(self):
        api = object.__new__(m.ChatGPTAPI)
        for raw, want in (("1", 5), ("30", 30), ("99999", 3600), (None, 42), ("junk", 42)):
            api.last_headers = {} if raw is None else {"retry-after": raw}
            self.assertEqual(api._retry_after(42), want)

    def test_retry_after_prefers_body_rate_limit(self):
        # 用户裁定 2026-11-19：限速等待按返回体真实时限，body 优先于 Retry-After 头
        api = object.__new__(m.ChatGPTAPI)
        api.last_headers = {"retry-after": "30"}
        self.assertEqual(api._retry_after(90, '{"detail":{"rate_limit":{"resets_in":300}}}'), 300)
        self.assertEqual(api._retry_after(90, '{"resets_in":45}'), 45)
        self.assertEqual(api._retry_after(90, '{"retry_after":60}'), 60)
        # body 没有时限字段 -> 回退 Retry-After 头
        self.assertEqual(api._retry_after(90, '{"detail":"quota"}'), 30)
        # 代理/网络类失败定性：status 0 / EXC 一律 proxy，429 是 ratelimit
        self.assertEqual(m.ChatGPTAPI.classify_failure(0, "EXC SSL EOF"), "proxy")
        self.assertEqual(m.ChatGPTAPI.classify_failure(429, '{"detail":"rate"}'), "ratelimit")
        self.assertEqual(m.ChatGPTAPI.classify_failure(403, "Unusual activity"), "risk")
        self.assertEqual(m.ChatGPTAPI.classify_failure(500, "oops"), "other")

    def test_extract_reply_sse_takes_last_assistant(self):
        sse = "\n".join([
            'data: {"message":{"author":{"role":"assistant"},"content":{"parts":["one"]}}}',
            'data: not-json',
            'data: {"message":{"author":{"role":"user"},"content":{"parts":["u"]}}}',
            'data: {"message":{"author":{"role":"assistant"},"content":{"parts":["two","!"]}}}',
            'data: [DONE]',
        ])
        self.assertEqual(m.ChatGPTAPI.extract_reply_sse(sse), "two!")

    def test_tail_from_mapping_picks_newest(self):
        raw = json.dumps({"mapping": {
            "a": {"message": {"create_time": 1}},
            "b": {"message": {"create_time": 9}},
            "c": {"message": None},
        }})
        self.assertEqual(m.ChatGPTAPI.tail_from_mapping(raw), "b")

    def test_pow_solver_is_stable(self):
        from pow_solver import solve
        self.assertTrue(solve("seed", "0"))
        self.assertTrue(solve("", "0"))

    def test_continue_full_does_not_string_substitute_js(self):
        """占位符替换会连 `function(text)` 一起换掉，产出语法错误的 JS。"""
        src = _read(os.path.join(HERE, "..", "scripts", "continue_full.py"))
        self.assertNotIn('.replace("text"', src)
        self.assertIn("Input.insertText", src)
        self.assertNotIn("wait=", src, "cdp.navigate 的参数名是 timeout")


class TestDeviceIdentity(TmpBase):
    def _jar(self, did, extra=None):
        jar = [{"name": "oai-did", "value": did, "domain": ".chatgpt.com", "path": "/",
                "httpOnly": False, "secure": True},
               {"name": "__cf_bm", "value": "cf-value", "domain": ".chatgpt.com", "path": "/",
                "httpOnly": True}]
        jar.extend(extra or [])
        return jar

    def test_parse_header_tolerates_junk_and_equals_in_value(self):
        got = m.parse_cookie_header(" a=1; b=2=3 ;; =empty; c ;d=4 ")
        self.assertEqual(got, {"a": "1", "b": "2=3", "d": "4"})

    def test_cookie_helpers_never_raise_on_non_str(self):
        """F-37：parse_cookie_header 文档承诺「不抛错」——非 str 经 _as_text 收敛；
        cookie_header 对不可迭代 jar 按空处理；device_id_from_cookie 随之收敛。"""
        for bad in (-1, 3.5, True, float("inf"), [1], {"a": 1}, object()):
            with self.subTest(bad=bad):
                self.assertEqual(m.parse_cookie_header(bad), {})
                self.assertEqual(m.device_id_from_cookie(bad), "")
                self.assertEqual(m.cookie_header(bad), "")
        self.assertEqual(m.cookie_header("not-a-jar"), "")

    def test_jar_is_persisted_and_header_is_readable(self):
        did = m.save_device_cookie(self._jar(DEV_A))
        self.assertEqual(did, DEV_A)
        self.assertTrue(os.path.exists(os.path.join(m.anon_device_dir(), DEV_A + ".json")))
        self.assertTrue(os.path.exists(os.path.join(m.anon_device_dir(), DEV_A + ".txt")))
        header = m.load_device_cookie(DEV_A)
        self.assertIn("oai-did=" + DEV_A, header)
        self.assertIn("__cf_bm=cf-value", header, "HttpOnly cookie 也必须留在快照里")
        self.assertEqual(len(m.load_device_jar(DEV_A)), 2)

    def test_auth_cookies_are_never_written_to_disk(self):
        jar = self._jar(DEV_A, [{"name": "__Secure-next-auth.session-token", "value": "SECRET",
                                 "domain": ".chatgpt.com", "path": "/"}])
        m.save_device_cookie(jar)
        raw = _read(os.path.join(m.anon_device_dir(), DEV_A + ".json")) + \
            _read(os.path.join(m.anon_device_dir(), DEV_A + ".txt"))
        self.assertNotIn("SECRET", raw, "登录态 token 不该落到 nologin 目录")
        self.assertNotIn("session-token", raw)

    def test_cookie_header_only_snapshot_still_works(self):
        m.save_device_cookie("oai-did=%s; __cf_bm=x" % DEV_A)
        self.assertTrue(m.load_device_cookie(DEV_A).startswith("oai-did="))
        # 删掉 .txt 后应能从 jar 重建（老快照只有 json 的兼容路径）
        os.remove(os.path.join(m.anon_device_dir(), DEV_A + ".txt"))
        self.assertIn(DEV_A, m.load_device_cookie(DEV_A))

    def test_header_string_also_drops_auth_cookie(self):
        m.save_device_cookie("oai-did=%s; __Secure-next-auth.session-token=SECRET2" % DEV_A)
        self.assertNotIn("SECRET2", m.load_device_cookie(DEV_A))

    def test_device_list_is_newest_first(self):
        m.save_device_cookie(self._jar(DEV_A))
        time.sleep(0.05)
        m.save_device_cookie(self._jar(DEV_B))
        self.assertEqual(m.list_device_ids()[:2], [DEV_B, DEV_A])

    def test_device_summary_counts_bound_sessions(self):
        m.save_device_cookie(self._jar(DEV_A))
        m.record_anon_session("11111111-2222-4333-8444-555555555555", device=DEV_A)
        m.record_anon_session("22222222-3333-4444-8555-666666666666", device=DEV_A)
        row = [r for r in m.device_summary()["devices"] if r["device"] == DEV_A][0]
        self.assertEqual(row["sessions"], 2)
        self.assertTrue(row["full_jar"])
        self.assertEqual(row["cookies"], 2)

    def test_read_order_prefers_recorded_then_rest(self):
        m.save_device_cookie(self._jar(DEV_A))
        m.save_device_cookie(self._jar(DEV_B))
        order = m._read_device_order(DEV_B)
        self.assertEqual(order[0], DEV_B)
        self.assertEqual(set(order), {DEV_A, DEV_B})



if __name__ == "__main__":
    unittest.main()
