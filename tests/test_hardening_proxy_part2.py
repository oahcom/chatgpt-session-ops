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


class TestProxyPart2(TmpBase):
    """统一出口：解析优先级、fail-closed、http/socks 真实分流、出口判定。"""
    ENV_KEYS = ("CHATGPT_PROXY", "CHATGPT_PROXY_URL", "CHATGPT_ALLOW_DIRECT",
                "https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY",
                "all_proxy", "ALL_PROXY")
    def setUp(self):
        super().setUp()
        self._pf = m.PROXY_FILE
        m.PROXY_FILE = os.path.join(self.tmp, "proxy.json")
        m._PROXY_CACHE.clear()
        self._env = {}
        for k in self.ENV_KEYS:
            self._env[k] = os.environ.pop(k, None)
    def tearDown(self):
        m.PROXY_FILE = self._pf
        m._PROXY_CACHE.clear()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()
    def _cfg(self, **kw):
        base = {"autodetect": False}
        base.update(kw)
        with open(m.PROXY_FILE, "w", encoding="utf-8") as f:
            json.dump(base, f)
    def _probe_with(self, status, body):
        class _Resp(object):
            def __init__(self, st, b):
                self.status = st
                self._b = b

            def read(self, n=None):
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _Opener(object):
            def open(self, rq, timeout=None):
                if status >= 400:
                    raise urllib.error.HTTPError(rq.full_url, status, "x", {}, io.BytesIO(body))
                return _Resp(status, body)

        real = m.build_opener_for
        m.build_opener_for = lambda *a, **k: _Opener()
        try:
            return m.probe_site("http://127.0.0.1:1", timeout=1)
        finally:
            m.build_opener_for = real
    def _write_lock(self, path, payload):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f)

    def test_lock_dead_holder_reclaimed(self):
        lock = os.path.join(self.tmp, "b.json.lock")
        self._write_lock(lock, {"pid": 999999, "process_start_time": 1,
                                "created_at": time.time() - 999})
        self.assertTrue(m._lock_holder_stale(lock))
    def test_lock_pid_reused_reclaimed(self):
        """PID 被复用（存活但启动时间不符）→ 视为残留。"""
        lock = os.path.join(self.tmp, "c.json.lock")
        real = m._proc_start_time(os.getpid())
        self._write_lock(lock, {"pid": os.getpid(),
                                "process_start_time": _different_start_time(real, 12345),
                                "created_at": time.time() - 999})
        self.assertTrue(m._lock_holder_stale(lock))
    def test_lock_unknown_identity_kept(self):
        """进程身份读不到 → 宁可等超时也不误删活锁。"""
        lock = os.path.join(self.tmp, "d.json.lock")
        real_state, real_start = m._proc_state, m._proc_start_time
        try:
            m._proc_state = lambda pid: m.PROC_ALIVE
            m._proc_start_time = lambda pid: None
            self._write_lock(lock, {"pid": 4242, "process_start_time": 7,
                                    "created_at": time.time() - 999})
            self.assertFalse(m._lock_holder_stale(lock))
        finally:
            m._proc_state, m._proc_start_time = real_state, real_start
    def test_lock_legacy_format_uses_mtime(self):
        """老格式（无 pid）退化为 mtime 判据，保持兼容。"""
        lock = os.path.join(self.tmp, "e.json.lock")
        with open(lock, "w", encoding="utf-8") as f:
            f.write("")
        os.utime(lock, (time.time() - 999, time.time() - 999))
        self.assertTrue(m._lock_holder_stale(lock))
    def test_lock_records_holder_identity(self):
        """加锁时必须把 pid/启动时间写进锁文件（供下一次回收判定）。"""
        path = os.path.join(self.tmp, "f.json")
        with m._file_lock(path):
            data = json.load(open(path + ".lock", encoding="utf-8"))
        self.assertEqual(data["pid"], os.getpid())
        self.assertIsNotNone(data["process_start_time"])
    def test_lock_invalid_utf8_not_reclaimed(self):
        """锁文件含非法 UTF-8 字节：读取失败 → 不回收，不得抛 UnicodeDecodeError。"""
        lock = os.path.join(self.tmp, "bad-utf8.lock")
        with open(lock, "wb") as f:
            f.write(b"\xff\xfe\x00garbage\x80\x81")
        os.utime(lock, (time.time() - 999, time.time() - 999))
        self.assertFalse(m._lock_holder_stale(lock))  # 不抛异常、不回收
    def test_lock_write_failure_does_not_enter_critical_section(self):
        """os.write 抛 OSError：必须抛 LockTimeout，临界区不执行，锁文件被清理。"""
        path = os.path.join(self.tmp, "f09a.json")
        entered = []
        real_write = m.os.write

        def boom(fd, data):
            raise OSError("模拟磁盘写失败")
        try:
            m.os.write = boom
            with self.assertRaises(m.LockTimeout):
                with m._file_lock(path, strict=True):
                    entered.append(1)
        finally:
            m.os.write = real_write
        self.assertEqual(entered, [], "写入失败绝不能进临界区")
        self.assertFalse(os.path.exists(path + ".lock"), "半成品锁必须清理")
    def test_lock_short_write_does_not_enter_critical_section(self):
        """os.write 短写（返回字节数不足）：必须抛 LockTimeout，不得当成功。"""
        path = os.path.join(self.tmp, "f09b.json")
        entered = []
        real_write = m.os.write
        state = {"first": True}

        def short(fd, data):
            if state["first"]:
                state["first"] = False
                return max(1, len(data) // 3)   # 只写 1/3
            raise OSError("模拟后续写失败")
        try:
            m.os.write = short
            with self.assertRaises(m.LockTimeout):
                with m._file_lock(path, strict=True):
                    entered.append(1)
        finally:
            m.os.write = real_write
        self.assertEqual(entered, [], "短写不得进临界区")
    def test_lock_write_failure_non_strict_also_blocks(self):
        """非 strict 模式下写入失败同样不得进临界区（身份缺失 ≠ 锁竞争超时）。"""
        path = os.path.join(self.tmp, "f09c.json")
        entered = []
        real_write = m.os.write

        def boom(fd, data):
            raise OSError("模拟写失败")
        try:
            m.os.write = boom
            with self.assertRaises(m.LockTimeout):
                with m._file_lock(path, strict=False):
                    entered.append(1)
        finally:
            m.os.write = real_write
        self.assertEqual(entered, [], "非 strict 也不能带着空锁进临界区")
    def test_as_float_never_raises_on_overflow(self):
        """`float(10**400)` 抛的是 OverflowError，不是 TypeError/ValueError。

        历史上六处 `except (TypeError, ValueError)` 全都漏了它——损坏的
        `created_at`/`lease_until`/`ttl` 会让异常穿过锁判定路径。
        """
        huge = 10 ** 400
        for bad in (huge, -huge, float("inf"), float("-inf"), float("nan"),
                    None, True, False, "abc", {"a": 1}, [1]):
            with self.subTest(value=type(bad).__name__):
                self.assertEqual(m._as_float(bad, 0.0), 0.0)
        # 正常值必须原样通过
        self.assertEqual(m._as_float("1.5", 0.0), 1.5)
        self.assertEqual(m._as_float(1.5, 0.0), 1.5)
        self.assertEqual(m._as_float(10 ** 18, 0.0), 1e18)
        # default 可为 None（调用方用「没有可用值」表达缺失）
        self.assertIsNone(m._as_float("abc", None))
    def test_overflow_in_server_rate_fields_does_not_raise(self):
        """服务端响应体的超大限速字段：解析降级为 None，不得抛 OverflowError。"""
        api = m.ChatGPTAPI.__new__(m.ChatGPTAPI)
        for body in ({"detail": {"resets_in": 10 ** 400}},
                     {"detail": {"reset": 10 ** 400}},
                     {"error": {"retry_after": 10 ** 400}}):
            with self.subTest(body=str(body)[:30]):
                self.assertIsNone(api._rate_seconds_from(body))
        self.assertEqual(api._rate_seconds_from({"detail": {"resets_in": 42}}), 42.0)
    def test_overflow_created_at_does_not_break_lock_judgement(self):
        """坏 created_at 的残留锁：判定返回 False，`_file_lock` 抛 LockTimeout 而非 OverflowError。"""
        path = os.path.join(self.tmp, "f30a.json")
        with open(path + ".lock", "w", encoding="utf-8") as f:
            f.write('{"pid": %d, "created_at": %s}' % (os.getppid(), "9" * 400))
        self.assertFalse(m._lock_holder_stale(path + ".lock"),
                         "损坏的时间戳只能降级为「不可回收」，不得抛异常")
        entered = []
        with self.assertRaises(m.LockTimeout):
            with m._file_lock(path, timeout=0.3, strict=True):
                entered.append(1)
        self.assertEqual(entered, [], "锁判定崩溃不得退化成无锁进临界区")
    def test_overflow_lease_and_ttl_do_not_raise(self):
        """租约与不可用标记的超大 ttl/epoch 同样只降级，不抛异常。"""
        st = {"unavailable": {"a": {"ttl": 10 ** 400, "epoch": 10 ** 400},
                              "b": {"ttl": "x", "epoch": None}}}
        self.assertFalse(m.is_unavailable(st, "a"))
        self.assertFalse(m.is_unavailable(st, "b"))
        self.assertIsInstance(m.purge_expired(st), bool)
        # lease_until 是超大值 → 降级为 0.0 → 租约视为已过期，走进程身份判定；
        # 关键是不得抛 OverflowError。这里只断言「不抛异常且返回二元组」。
        ok, reason = m._lease_reclaimable(
            {"run_id": "r", "lease_until": 10 ** 400, "pid": os.getppid()},
            now=time.time())
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(reason, str)
    def test_lock_corrupt_start_time_not_reclaimed(self):
        """存储的 process_start_time 是垃圾串/±inf/负数：不得当 pid_reused 证据回收。"""
        for bad in ("corrupted", True, False, [1], {"x": 1}, float("nan"),
                    float("inf"), float("-inf"), -1, -0.5):
            lock = os.path.join(self.tmp, "f10-%s.lock" % str(bad)[:8])
            self._write_lock(lock, {"pid": os.getpid(),
                                    "process_start_time": bad,
                                    "created_at": time.time() - 999})
            with self.subTest(value=bad):
                self.assertFalse(m._lock_holder_stale(lock),
                                 "损坏 start_time=%r 不得触发回收" % (bad,))
    def test_lock_valid_start_time_mismatch_is_reclaimed(self):
        """合法且同格式的启动身份确实不等（PID 复用）→ 可回收。"""
        lock = os.path.join(self.tmp, "f10-valid.lock")
        real = m._proc_start_time(os.getpid())
        self._write_lock(lock, {"pid": os.getpid(),
                                "process_start_time": _different_start_time(real, 99999),
                                "created_at": time.time() - 999})
        self.assertTrue(m._lock_holder_stale(lock))
    def test_parse_start_time_contract(self):
        """_parse_start_time 直接契约测试：None/合法/损坏三类。"""
        # None → 旧格式兼容
        ok, v = m._parse_start_time(None)
        self.assertTrue(ok)
        self.assertIsNone(v)
        # 合法 int / float → 原值返回（不转 float，防 FILETIME 精度丢失）
        for good in (12345, 12345.678, 0, 0.0, 2**64 - 1, 2**64 - 2,
                     "linux-proc-stat-v1:12345678-1234-1234-1234-123456789abc:98765"):
            ok, v = m._parse_start_time(good)
            self.assertTrue(ok, "合法值 %r 应通过" % (good,))
            self.assertEqual(v, good, "必须原值返回，不得 float() 归一化")
            if isinstance(good, int) and good > 2**53:
                round_trip = json.loads(json.dumps(good))
                self.assertEqual(round_trip, good)
                self.assertNotEqual(round_trip, good - 1)
        # 损坏 → False（含 F-10 第二十一轮补：±inf / 负数）
        for bad in (True, False, "12345", "linux-proc-stat-v1:not-a-uuid:1",
                    [1], {"a": 1}, float("nan"),
                    float("inf"), float("-inf"), -1, -0.5):
            ok, v = m._parse_start_time(bad)
            self.assertFalse(ok, "损坏值 %r 应判无效" % (bad,))
            self.assertIsNone(v)
    def test_proxy_check_requires_site_ok(self):
        """--proxy-check 的 ok 必须同时满足「代理生效」与「目标站可用」。"""
        real_eg, real_site, real_res = m.check_egress, m.probe_site, m.resolve_proxy_info
        real_argv = sys.argv
        try:
            m.resolve_proxy_info = lambda refresh=False: {"url": "http://p:1", "source": "test"}
            m.check_egress = lambda url=None, timeout=10: {
                "proxy": url, "proxy_ip": "1.2.3.4", "direct_ip": "5.6.7.8",
                "same": False, "verdict": "代理生效", "errors": []}
            m.probe_site = lambda url=None, timeout=25: {
                "verdict": "blocked_vpn", "ok": False, "note": "turn it off", "status": 403}
            sys.argv = ["chatgpt_send.py", "--proxy-check"]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = m.main()
            self.assertEqual(rc, 3)   # 出口不满足 = 未满足联网条件，不是业务失败
            self.assertIn("目标站不可用", buf.getvalue())
        finally:
            m.check_egress, m.probe_site, m.resolve_proxy_info = real_eg, real_site, real_res
            sys.argv = real_argv



if __name__ == "__main__":
    unittest.main()
