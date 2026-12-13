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
