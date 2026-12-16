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


class TestAnonReadFallback(TmpBase):
    CID = "33333333-4444-4555-8666-777777777777"

    def test_falls_back_to_other_device_and_repairs_mapping(self):
        m.save_device_cookie("oai-did=%s" % DEV_A)
        m.save_device_cookie("oai-did=%s" % DEV_B)
        m.record_anon_session(self.CID, device=DEV_A)   # 记录的设备已失效
        api = FakeAnonAPI({DEV_B: 200})
        status, last, transcript = m.read_anon(api, self.CID)
        self.assertEqual(status, 200)
        self.assertEqual(last, "a")
        self.assertEqual(api.calls, [DEV_A, DEV_B])
        self.assertEqual(m.anon_session(self.CID)["device"], DEV_B, "命中后应自动修正归属")

    def test_stops_immediately_on_rate_limit(self):
        m.save_device_cookie("oai-did=%s" % DEV_A)
        m.save_device_cookie("oai-did=%s" % DEV_B)
        m.record_anon_session(self.CID, device=DEV_A)   # 先试登记设备，它是 429
        api = FakeAnonAPI({DEV_A: 429, DEV_B: 200})
        status, _last, _t = m.read_anon(api, self.CID)
        self.assertEqual(status, 429)
        self.assertEqual(api.calls, [DEV_A], "429 是通道问题，换设备没有意义")

    def test_no_snapshot_falls_back_to_live_browser(self):
        api = FakeAnonAPI({DEV_B: 200})
        status, _last, _t = m.read_anon(api, self.CID)
        self.assertEqual(status, 200)
        self.assertEqual(api.calls, [DEV_B])

    def test_archive_written_when_transcript_saved(self):
        m.save_device_cookie("oai-did=%s" % DEV_A)
        m.record_anon_session(self.CID, device=DEV_A)
        api = FakeAnonAPI({DEV_A: 200})
        m.read_anon(api, self.CID)
        path = m.anon_archive_path(self.CID)
        self.assertTrue(os.path.exists(path))
        self.assertIn(self.CID, _read(path))


class TestAnonSendFailure(TmpBase):
    """匿名浏览器失败路径测试。

    使用临时 proxy.json 满足生产 require_proxy() 的 fail-closed 前置条件。
    假代理只通过配置校验，不建立真实网络连接。
    """

    ENV_KEYS = (
        "CHATGPT_PROXY",
        "CHATGPT_PROXY_URL",
        "CHATGPT_ALLOW_DIRECT",
        "https_proxy",
        "HTTPS_PROXY",
        "http_proxy",
        "HTTP_PROXY",
        "all_proxy",
        "ALL_PROXY",
    )

    def setUp(self):
        super().setUp()

        # PROXY_FILE 是模块导入时计算的常量。
        # 仅修改 BASE 不会改变它，必须显式重定向。
        self._proxy_file = m.PROXY_FILE
        m.PROXY_FILE = os.path.join(
            self.tmp,
            "proxy.json",
        )

        # 保存原有缓存，避免测试之间互相污染。
        self._proxy_cache = dict(m._PROXY_CACHE)
        m._PROXY_CACHE.clear()

        # 清除外部代理和直连许可，确保只使用本测试配置。
        self._proxy_env = {}

        for key in self.ENV_KEYS:
            self._proxy_env[key] = os.environ.pop(
                key,
                None,
            )

        # 假代理：require_proxy() 只解析配置字符串，
        # AnonBrowser.__init__ 不建立代理连接。
        with open(
            m.PROXY_FILE,
            "w",
            encoding="utf-8",
        ) as f:
            json.dump(
                {
                    "autodetect": False,
                    "url": "socks5h://127.0.0.1:1080",
                },
                f,
            )

        # 防止其他测试留下的缓存覆盖临时配置。
        m._PROXY_CACHE.clear()

    def tearDown(self):
        # 恢复模块级路径。
        m.PROXY_FILE = self._proxy_file

        # 恢复原缓存，而不是留下测试代理的缓存。
        m._PROXY_CACHE.clear()
        m._PROXY_CACHE.update(self._proxy_cache)

        # 恢复所有环境变量。
        for key, value in self._proxy_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

        super().tearDown()

    def test_orphan_session_keeps_its_device(self):
        api = object.__new__(m.ChatGPTAPI)
        api.account = "nologin"
        api.is_anon = True
        api.cookie = ""
        api.anon = FakeBrowser(DEV_A, last_cid="44444444-5555-4666-8777-888888888888")
        with self.assertRaises(RuntimeError):
            m.send_anon(api, None, "p.md", "hello")
        s = m.anon_session("44444444-5555-4666-8777-888888888888")
        self.assertIsNotNone(s, "异常路径也必须登记会话，否则就是查不到的孤儿")
        self.assertEqual(s.get("device"), DEV_A, "设备号必须取浏览器侧的，不能取空的 api.cookie")

    def test_anon_browser_port_pollution_degrades_to_default(self):
        """F-36：CDP 端口是不可信配置——int() 的三类异常不得穿出构造器；
        变量写错不该让匿名通道起不来（降级 9333 + WARN，与 CHATGPT_REPLY_MAX_CHARS 同口径）。"""
        old = os.environ.pop("CHATGPT_ANON_CDP_PORT", None)
        try:
            for raw in ("notaport", "99999", "inf", "", "0"):
                with self.subTest(env=raw):
                    os.environ["CHATGPT_ANON_CDP_PORT"] = raw
                    self.assertEqual(m.AnonBrowser().port, 9333)
            for port in ([1], float("inf"), {"p": 1}, True, 70000):
                with self.subTest(port=port):
                    self.assertEqual(m.AnonBrowser(port=port).port, 9333)
            self.assertEqual(m.AnonBrowser(port=9444).port, 9444, "合法端口不得被改")
        finally:
            os.environ.pop("CHATGPT_ANON_CDP_PORT", None)
            if old is not None:
                os.environ["CHATGPT_ANON_CDP_PORT"] = old


class TestAnonSendSuccess(TmpBase):
    """匿名通道**成功**路径：建会话 → 收割 → 归档。

    2026-11-21 实证过的真实事故：`send_anon` 把 `harvest_mapping_checked()`
    的二元组按三元组解包，于是匿名会话**一旦建成就在收割处必抛 ValueError**，
    调用方只看到「失败」。结果是匿名通道被整体误判为不可用（并写进了治理
    记录：nologin「审计载体缺失」），实际是收割代码崩了。
    本用例钉住成功路径能走完并落盘，防止回归。
    """

    class _Browser:
        def __init__(self, did, cid, reply):
            self.did, self.cid, self.reply = did, cid, reply
            self.last_cid = self.last_tab = None

        def cookie_jar(self):
            return [{"name": "oai-did", "value": self.did,
                     "domain": ".chatgpt.com", "path": "/"}]

        def identity(self):
            return m.save_device_cookie(self.cookie_jar())

        def send(self, text, conv_id=None):
            self.last_cid, self.last_tab = self.cid, "tab-ok"
            return self.cid, self.reply, "tab-ok"

    def test_anon_send_harvests_and_archives(self):
        did = "cccccccc-3333-4333-8333-333333333333"
        cid = "dddddddd-4444-4444-8444-444444444444"
        body = json.dumps({"mapping": {"m1": {"message": {
            "id": "m1", "author": {"role": "assistant"},
            "content": {"parts": ["ANON_OK"]}, "create_time": 1}}}})

        api = object.__new__(m.ChatGPTAPI)
        api.account, api.is_anon, api.cookie = "nologin", True, ""
        api.base_dir = self.tmp
        api.anon = self._Browser(did, cid, "ANON_OK")
        api.req = lambda *a, **k: (200, body)

        status, path, got = m.send_anon(api, None, "p.md", "hello")

        self.assertEqual(status, 200, "成功路径不得因解包崩溃而退化成失败")
        self.assertEqual(got, cid)
        self.assertTrue(path and os.path.exists(path), "回复必须落盘")
        with open(path, encoding="utf-8") as f:
            self.assertIn("ANON_OK", f.read())
        s = m.anon_session(cid)
        self.assertIsNotNone(s, "成功路径同样要登记会话归属")
        self.assertEqual(s.get("device"), did)

    def test_harvest_returns_two_tuple(self):
        """契约钉死：harvest_mapping_checked 是二元组，不是三元组。"""
        raw = json.dumps({"mapping": {"m": {"message": {
            "id": "m", "author": {"role": "assistant"},
            "content": {"parts": ["x"]}, "create_time": 1}}}})
        out = m.ChatGPTAPI.harvest_mapping_checked(raw)
        self.assertEqual(len(out), 2, "签名是 (text, complete)")
        self.assertEqual(out, ("x", True))


class TestSendFlow(TmpBase):
    def _prompt(self, body):
        p = os.path.join(self.tmp, "prompt.md")
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        return p

    def _sse(self, conv_id, reply):
        return "\n".join([
            'data: {"conversation_id": "%s", "message": {"author": {"role": "assistant"},'
            ' "content": {"parts": ["%s"]}}}' % (conv_id, reply),
            "data: [DONE]",
        ])

    def test_happy_path_keeps_conversation_id(self):
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"), sse=self._sse(cid, "hello"))
        # `#` 开头的行**不删**：旧版按注释头删行，把 Rust 的 `#[derive]`/`#[test]`/
        # `#[cfg]` 和 markdown 标题一起吃掉，投递的代码正文被静默截断
        # （2026-11-21 r1d/r1e 实证）。本用例钉住「原文照发」。
        prompt = self._prompt("# 注释行会被去掉\n真正的正文\n")
        status, path, conv = m.send_prompt(api, cid, prompt)
        self.assertEqual(status, 200)
        self.assertEqual(conv, cid, "必须认回原会话，不能静默落新会话")
        self.assertEqual(api.sent[0]["conv_id"], cid)
        self.assertEqual(api.sent[0]["text"], "# 注释行会被去掉\n真正的正文",
                         "`#` 行必须原样保留，删行会静默截断 Rust 属性")
        self.assertIn("hello", _read(path))

    def test_thinking_uses_thinking_slug(self):
        """CHATGPT_THINKING 开启时必须把 -t- 思考模型传进 POST body。"""
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"),
                      sse='data: {"conversation_id": "%s"}\n\ndata: [DONE]' % cid)
        api.resolve_thinking_model = lambda _a: "gpt-6-t-mini"
        old = os.environ.get("CHATGPT_THINKING")
        os.environ["CHATGPT_THINKING"] = "1"
        try:
            status, _p, _c = m.send_prompt(api, None, self._prompt("x"), new_chat=True)
        finally:
            if old is None:
                os.environ.pop("CHATGPT_THINKING", None)
            else:
                os.environ["CHATGPT_THINKING"] = old
        self.assertEqual(status, 200)
        self.assertEqual(api.sent[-1]["model"], "gpt-6-t-mini")

    def test_truncated_stream_completed_by_get(self):
        """A28：流被截断时用 GET 补全文落盘，且不得换身份重投（sent 只 1 条）。"""
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"),
                      sse='data: {"conversation_id": "%s"}\n\ndata: [DONE]' % cid)
        api.last_truncated = True
        api.extract_reply_sse = lambda raw: "HALF-ANSWER"
        api.get_body = json.dumps({"mapping": {"n1": {"message": {
            "author": {"role": "assistant"},
            "content": {"parts": ["FULL-ANSWER-END"]},
            "create_time": 9}}}})
        status, path, conv = m.send_prompt(api, None, self._prompt("x"), new_chat=True,
                                           thinking=False)
        self.assertEqual(status, 200)
        self.assertEqual(conv, cid)
        self.assertEqual(len(api.sent), 1, "截断不得触发重投")
        self.assertTrue(any(cid in u for _m, u in api.gets), "必须 GET 拉全文")
        with open(path, encoding="utf-8") as f:
            self.assertIn("FULL-ANSWER-END", f.read())

    def test_missing_conversation_id_is_failure_not_silent_success(self):
        """A11：200 但解析不出 id → 判失败；禁止回落原 id 继续落盘，也禁止重投。"""
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"), sse="data: {\"v\": 1}\n\ndata: [DONE]")
        status, path, conv = m.send_prompt(api, cid, self._prompt("x"), thinking=False)
        self.assertEqual(status, 1, "解析不出 id 必须判失败")
        self.assertIsNone(path, "没有落点证据就不许落盘")
        self.assertEqual(len(api.sent), 1, "不得换身份重投")

    def test_invalid_conversation_id_is_rejected(self):
        """A11：解析出的 id 不合规（如路径穿越串）→ 判失败，不得回落原 id。"""
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"),
                      sse='data: {"conversation_id": "../../evil"}\n\ndata: [DONE]')
        status, path, _conv = m.send_prompt(api, cid, self._prompt("x"), thinking=False)
        self.assertEqual(status, 1)
        self.assertIsNone(path)
        self.assertEqual(len(api.sent), 1)

    def test_reply_digest_reports_parts_and_sha(self):
        """A12：GET 全文要按 part 数 + 拼接 SHA-256 对账，不能只看「变长了」。"""
        raw = json.dumps({"mapping": {
            "u": {"message": {"author": {"role": "user"},
                              "content": {"parts": ["ask"]}, "create_time": 1}},
            "a": {"message": {"id": "msg-1", "author": {"role": "assistant"},
                              "content": {"parts": ["abc", "defgh"]}, "create_time": 5}},
        }})
        dg = m.reply_digest(raw)
        self.assertEqual(dg["parts"], [3, 5])
        self.assertEqual(dg["chars"], 8)
        self.assertEqual(dg["sha256"], __import__("hashlib").sha256(b"abcdefgh").hexdigest())
        self.assertEqual(dg["message_id"], "msg-1")
        self.assertIsNone(m.reply_digest('{"mapping": {}}'))
        self.assertIsNone(m.reply_digest("not json"))

    def test_reply_digest_matches_harvest_with_whitespace(self):
        """F-26：digest 与 harvest 必须同口径——首尾带空白的合法回复不能被误判不完整。

        旧版 reply_digest 按未 strip 的 parts 算 chars/sha，harvest_mapping_checked
        返回 strip 后的 full；send_prompt 逐字节比对两者，合法完整回复只要首尾带
        空白（LLM 输出极常见）就永不相等 → 被误标「完整性未证明」，F-24 门禁失去
        区分度。修复后两者共用 _assistant_text，本用例钉住口径一致。
        """
        import hashlib
        raw = json.dumps({"mapping": {"a": {"message": {
            "id": "msg-ws", "author": {"role": "assistant"},
            "content": {"parts": ["\nHello  ", " world\n"]},
            "create_time": 5}}}})
        dg = m.reply_digest(raw)
        full, complete = m.ChatGPTAPI.harvest_mapping_checked(raw)
        self.assertTrue(complete)
        self.assertEqual(full, "Hello   world", "harvest 按 strip 口径返回")
        self.assertEqual(dg["chars"], len(full), "摘要字数必须与落盘全文同口径")
        self.assertEqual(dg["sha256"], hashlib.sha256(full.encode("utf-8")).hexdigest(),
                         "摘要 sha 必须与落盘全文逐字节一致（F-26）")

    def test_reply_digest_selects_same_assistant_as_harvest_on_ct_tie(self):
        """F-27：多条 assistant 的 create_time 相同时，digest 选中的节点必须与 harvest 一致。

        旧版 reply_digest 用 (ct, id字符串) 选字典序最大者，harvest 经 _scan_mapping
        稳定排序 + reversed 取插入序最后者。两者在 ct 相同（含都缺失归 0）时选出
        不同节点 → sha 不等 → 合法完整回复被误标「完整性未证明」（F-24 门禁口径分裂）。
        """
        import hashlib
        # 插入序 zzz 先、aaa 后；都缺 create_time → ct 均归 0；id 字典序 zzz > aaa
        raw = json.dumps({"mapping": {
            "zzz": {"message": {"id": "zzz", "author": {"role": "assistant"},
                                "content": {"parts": ["ZZZ 节点"]}}},
            "aaa": {"message": {"id": "aaa", "author": {"role": "assistant"},
                                "content": {"parts": ["AAA 节点"]}}},
        }})
        dg = m.reply_digest(raw)
        full, complete = m.ChatGPTAPI.harvest_mapping_checked(raw)
        self.assertTrue(complete)
        self.assertEqual(full, "AAA 节点", "harvest 取插入序最后者")
        self.assertEqual(dg["message_id"], "aaa", "digest 必须选中同一节点，而非 id 字典序最大者")
        self.assertEqual(dg["sha256"], hashlib.sha256(full.encode("utf-8")).hexdigest(),
                         "同 ct 时摘要仍须与落盘全文一致（F-27）")

    def test_digest_none_never_leaves_harvest_complete(self):
        """加证（PASS 后加固）：对账器判不可用的 body，harvest 不得以 complete=True 放行。

        这不是新条款——F-24 门禁本就要求 digest 参与放行；这里把「两边对畸形输入的
        判定对称」这个不变量钉住，防止未来改动让 digest 返回 None 而 harvest 却报
        complete=True（那样 send_prompt 会把 digest_ok=False 当不完整处理，行为仍
        保守，但两侧语义分裂本身是隐患）。固定用例覆盖：非法 part / assistant 结构化
        part / 畸形 create_time。
        """
        import hashlib
        bodies = [
            # 非法 part（non-string 且非结构化）
            json.dumps({"mapping": {"n": {"message": {
                "id": "m", "author": {"role": "assistant"},
                "content": {"parts": ["ok", 123]}, "create_time": 1}}}}),
            # assistant 含合法结构化 part（多模态）——文本只是投影
            json.dumps({"mapping": {"n": {"message": {
                "id": "m", "author": {"role": "assistant"},
                "content": {"parts": [{"content_type": "image/png"}]}, "create_time": 1}}}}),
            # 不可用时间戳
            json.dumps({"mapping": {"n": {"message": {
                "id": "m", "author": {"role": "assistant"},
                "content": {"parts": ["ok"]}, "create_time": "bad"}}}}),
        ]
        for body in bodies:
            with self.subTest(body=body[:60]):
                dg = m.reply_digest(body)
                full, complete = m.ChatGPTAPI.harvest_mapping_checked(body)
                self.assertIsNone(dg, "这些畸形输入对账器必须判不可用")
                self.assertFalse(complete,
                                 "对账器判不可用时，harvest 不得报 complete=True 完整放行"
                                 "（可尽力收割部分文本，但须标记不完整）")

    def _run_cli(self, argv, api):
        """跑**真实 CLI 入口**（sys.argv → _main_impl），只把账号构造换成桩。

        为什么必须走 CLI：DEF-ops-04 的缺陷在 `_main_impl` 的超时装配里（无 --timeout
        时把 SEND_TIMEOUT 无条件写成 600），库路径 `send_prompt(...)` 根本不经过那段，
        所以只测库路径的用例永远绿、缺陷永远在。
        """
        out = io.StringIO()
        ctor = m.ChatGPTAPI

        class _Ctor(ctor):
            # 只替换「构造出哪个 api」，类上的静态解析器保持原样：
            # FakeAPI 内部就靠 ChatGPTAPI.extract_reply_sse_checked 解析 SSE。
            def __new__(cls, *a, **kw):
                return api

        m.ChatGPTAPI = _Ctor
        old_argv = sys.argv
        try:
            sys.argv = ["chatgpt_send.py"] + argv
            with contextlib.redirect_stdout(out):
                code = m.main()
        finally:
            sys.argv = old_argv
            m.ChatGPTAPI = ctor
        return code, out.getvalue()

    def test_cli_thinking_keeps_1800s_tier_without_timeout_flag(self):
        """--thinking 且没给 --timeout：必须按分档拿 1800s（旧版 CLI 会压成 600s）。"""
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"), sse=self._sse(cid, "deep"))
        api.resolve_thinking_model = lambda _a: "gpt-6-t-mini"
        code, out = self._run_cli(
            ["--account", "acct1", "--thinking", "--new", self._prompt("x")], api)
        self.assertEqual(api.sent[-1]["timeout"], 1800,
                         "CLI 不传 --timeout 时不得覆盖 --thinking 的 1800s 分档")
        self.assertEqual(code, 0)
        self.assertIn("SEND prompt.md -> 200", out)

    def test_cli_thinking_tier_is_420_when_not_thinking(self):
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"), sse=self._sse(cid, "fast"))
        code, _out = self._run_cli(
            ["--account", "acct1", "--new", self._prompt("x")], api)
        self.assertEqual(api.sent[-1]["timeout"], 420)
        self.assertEqual(code, 0)

    def test_cli_explicit_timeout_still_overrides_thinking(self):
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"), sse=self._sse(cid, "deep"))
        api.resolve_thinking_model = lambda _a: "gpt-6-t-mini"
        code, out = self._run_cli(
            ["--account", "acct1", "--thinking", "--timeout", "900", "--new",
             self._prompt("x")], api)
        self.assertEqual(api.sent[-1]["timeout"], 900, "显式 --timeout 必须在分档之后覆盖")
        self.assertIn("timeout: 900s (source=cli)", out)
        self.assertEqual(code, 0)

    def test_truncated_send_prints_no_send_line_and_exits_3(self):
        """DEF-ops-01：截断响应不得打 `SEND ... -> 200`，且退出码必须是 3。"""
        cid = "11111111-2222-4333-8444-555555555555"
        # 有 conversation_id、但流没有 [DONE]：这就是被截断的半截响应
        api = FakeAPI(os.path.join(self.tmp, "auth"),
                      sse='data: {"conversation_id": "%s", "message": '
                          '{"author": {"role": "assistant"}, "content": {"parts": ["半截"]}}}'
                          % cid)
        api.last_truncated = True
        api.last_partial_bytes = 4096
        api.last_partial_path = os.path.join(self.tmp, "partial.txt")
        code, out = self._run_cli(
            ["--account", "acct1", "--new", self._prompt("x")], api)
        self.assertFalse(re.search(r"^SEND .* -> 200", out, re.M),
                         "截断响应不得打印唯一送达凭证 `SEND ... -> 200`")
        self.assertIn("SEND_TRUNCATED pfile=prompt.md st=200 bytes=4096", out)
        self.assertEqual(code, 3, "截断投递必须以 exit 3 收场，不能 exit 0")

    def test_complete_send_keeps_send_line_and_exits_0(self):
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"), sse=self._sse(cid, "完整回复"))
        code, out = self._run_cli(
            ["--account", "acct1", "--new", self._prompt("x")], api)
        self.assertIn("SEND prompt.md -> 200", out)
        self.assertNotIn("SEND_TRUNCATED", out)
        self.assertEqual(code, 0)


    def test_default_keeps_auto_model(self):
        """未开启思考模式时不覆写 model（保持 auto）。"""
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"),
                      sse='data: {"conversation_id": "%s"}\n\ndata: [DONE]' % cid)
        status, _p, _c = m.send_prompt(api, None, self._prompt("x"), new_chat=True)
        self.assertEqual(status, 200)
        self.assertIsNone(api.sent[-1]["model"])

    def test_new_chat_has_no_parent(self):
        cid = "11111111-2222-4333-8444-555555555555"
        api = FakeAPI(os.path.join(self.tmp, "auth"), sse=self._sse(cid, "owner ruling"))
        status, _p, conv = m.send_prompt(api, None, self._prompt("x"), new_chat=True)
        self.assertEqual(status, 200)
        self.assertEqual(conv, cid, "新会话必须从 SSE 里认出 id")
        self.assertIsNone(api.sent[0]["parent"], "新会话不该带 parent_message_id")
        self.assertIsNone(api.sent[0]["conv_id"], "新会话请求体不许带 conversation_id（A3）")

    def test_post_payload_carries_conversation_id_only_when_given(self):
        """A3/A10 的请求体级别证据：--new 时 body 里根本没有 conversation_id 字段。"""
        api = m.ChatGPTAPI.__new__(m.ChatGPTAPI)
        seen = {}

        def fake_req(method, url, body=None, extra_headers=None, timeout=120):
            seen.clear()
            seen.update(body or {})
            return 200, ""

        api.req = fake_req
        api.send(None, "hi", None, "tok", "proof", model=None)
        self.assertNotIn("conversation_id", seen, "新会话不许带该字段")
        api.send("11111111-2222-4333-8444-555555555555", "hi", "p1", "tok", "proof")
        self.assertEqual(seen.get("conversation_id"), "11111111-2222-4333-8444-555555555555")

    def test_413_is_reported_not_swallowed(self):
        api = FakeAPI(os.path.join(self.tmp, "auth"), send_status=413,
                      sse='{"detail": "conversation_too_large"}')
        status, path, conv = m.send_prompt(api, "11111111-2222-4333-8444-555555555555", self._prompt("x"))
        self.assertEqual(status, 413)
        self.assertIsNone(path)

    def test_missing_prompt_file_is_a_clean_error(self):
        api = FakeAPI(os.path.join(self.tmp, "auth"))
        with self.assertRaises(RuntimeError):
            m.send_prompt(api, None, os.path.join(self.tmp, "nope.md"), new_chat=True)

    def test_empty_or_comment_only_prompt_is_rejected(self):
        api = FakeAPI(os.path.join(self.tmp, "auth"))
        for body in ("", "   \n", "# 只有注释\n# 还是注释\n"):
            with self.subTest(body=body):
                with self.assertRaises(RuntimeError):
                    m.send_prompt(api, None, self._prompt(body), new_chat=True)

    def test_invalid_conv_id_rejected_before_network(self):
        api = FakeAPI(os.path.join(self.tmp, "auth"))
        with self.assertRaises(ValueError):
            m.send_prompt(api, "../../evil", self._prompt("x"))
        self.assertEqual(api.sent, [])


class TestSendLogVerdict(TmpBase):
    """CB-B8 的机读版：三合取必须先看进程死活，否则在飞投递会被判死并重复投递。"""

    def _log(self, body, age=0, name="send.log"):
        p = os.path.join(self.tmp, name)
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        with open(p, "wb") as f:
            f.write(data)
        stamp = time.time() - age
        os.utime(p, (stamp, stamp))
        return p

    def test_send_line_is_sent(self):
        p = self._log("SEND prompt.md -> 200 respLen=12 in 8s\n")
        v = m.judge_send_log(p, None, live_pids=[])
        self.assertEqual(v["verdict"], "SENT")
        self.assertTrue(v["sent"])

    def test_truncated_line_is_not_a_delivery_credential(self):
        p = self._log("SEND_TRUNCATED pfile=prompt.md st=200 bytes=4096\n")
        v = m.judge_send_log(p, None, live_pids=[])
        self.assertEqual(v["verdict"], "TRUNCATED")
        self.assertFalse(v["sent"], "截断不是送达凭证")
        self.assertFalse(v["not_sent"], "已发出去的内容不该判 NOT_SENT 触发重投")

    def test_dead_empty_log_is_not_sent(self):
        p = self._log(b"", age=7200)
        v = m.judge_send_log(p, None, live_pids=[])
        self.assertEqual(v["verdict"], "NOT_SENT")
        self.assertTrue(v["not_sent"])

    def test_live_sender_process_blocks_not_sent(self):
        """在飞：0 字节 + mtime 早破 5 分钟，但同 pfile 的进程还活着 → 不得判死。"""
        p = self._log(b"", age=1200)
        v = m.judge_send_log(p, "prompt.md", live_pids=[os.getpid()])
        self.assertEqual(v["verdict"], "IN_FLIGHT")
        self.assertIn("sender_process_alive", v["reasons"])
        self.assertFalse(v["not_sent"])

    def test_unknown_liveness_is_conservative(self):
        """枚举不到进程（None）不等于没有进程：按可能活着处理，绝不判死。"""
        p = self._log(b"", age=3600 * 3)
        with mock.patch.object(m, "live_senders", return_value=None):
            v = m.judge_send_log(p, "prompt.md")
        self.assertEqual(v["verdict"], "IN_FLIGHT")
        self.assertTrue(v["liveness_unknown"])
        self.assertIn("liveness_unknown", v["reasons"])

    def test_backoff_window_with_timeout_first_line_is_in_flight(self):
        """`timeout:` 首行 + mtime 在 3600s 退避窗口内 → 进程可能正在退避，不得判死。"""
        p = self._log("timeout: 1800s (source=cli)\n", age=900)
        v = m.judge_send_log(p, None, live_pids=[])
        self.assertEqual(v["verdict"], "IN_FLIGHT")
        self.assertIn("inside_backoff_window", v["reasons"])

    def test_same_log_past_backoff_window_is_not_sent(self):
        """同一形态但超出 3600s 退避上限、且无存活进程 → NOT_SENT。"""
        p = self._log("timeout: 1800s (source=cli)\n", age=4000, name="old.log")
        v = m.judge_send_log(p, None, live_pids=[])
        self.assertEqual(v["verdict"], "NOT_SENT")

    def test_utf16_log_is_decoded_by_bom(self):
        """PowerShell 重定向产物是 UTF-16LE；按 utf-8 硬读会漏掉 SEND 行（CB-B10）。"""
        p = self._log("SEND prompt.md -> 200 respLen=5 in 3s\r\n".encode("utf-16"),
                      name="utf16.log")
        v = m.judge_send_log(p, None, live_pids=[])
        self.assertEqual(v["verdict"], "SENT")

    def test_live_senders_matches_prompt_file_in_cmdline(self):
        rows = [
            (101, "python chatgpt_send.py 11111111 prompt.md"),
            (102, "python other.py --list"),
        ]
        with mock.patch.object(m, "_iter_process_cmdlines", return_value=rows):
            self.assertEqual(m.live_senders("/work/prompt.md"), [101])
        with mock.patch.object(m, "_iter_process_cmdlines", return_value=None):
            self.assertIsNone(m.live_senders("/work/prompt.md"),
                              "枚举不可用必须返回 None，不能返回空列表冒充「没有进程」")

    def test_live_senders_never_counts_the_checker_itself(self):
        """判定器自己的命令行里就有 pfile（--prompt），不排除自己就永远判不出 NOT_SENT。"""
        rows = [(os.getpid(), "python chatgpt_send.py --check-send-log l.log --prompt prompt.md")]
        with mock.patch.object(m, "_iter_process_cmdlines", return_value=rows):
            self.assertEqual(m.live_senders("/work/prompt.md"), [])



if __name__ == "__main__":
    unittest.main()
