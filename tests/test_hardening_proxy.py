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


class TestProxy(TmpBase):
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

    # ---- 形态与优先级 ----
    def test_normalize_proxy_variants(self):
        self.assertEqual(m.normalize_proxy("127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(m.normalize_proxy(" socks5h://u:p@1.2.3.4:1080 "),
                         "socks5h://u:p@1.2.3.4:1080")
        self.assertEqual(m.normalize_proxy(""), "")
        for bad in ("ftp://x:1", "http://", "socks4://x:1"):
            with self.assertRaises(ValueError):
                m.normalize_proxy(bad)

    # ---- F-35：代理端口字段收敛 ----
    def test_normalize_proxy_rejects_illegal_port(self):
        """坏端口（超范围/非数字）＝配置非法，与坏 scheme 同待遇；
        不得一路潜到 _parse_socks_proxy 的 u.port 才炸（错误出处变成 urllib 内部）。"""
        for bad in ("socks5://127.0.0.1:99999", "socks5h://127.0.0.1:notaport",
                    "http://127.0.0.1:70000"):
            with self.subTest(url=bad):
                with self.assertRaises(ValueError) as cm:
                    m.normalize_proxy(bad)
                self.assertIn("端口", str(cm.exception))
        self.assertEqual(m.normalize_proxy("socks5://127.0.0.1:1080"),
                         "socks5://127.0.0.1:1080")

    def test_tcp_alive_never_raises_on_junk_port(self):
        """_tcp_alive 契约 = 返回 bool；int() 的 TypeError/OverflowError 不得穿出。"""
        for port in ([1], None, float("inf"), {"a": 1}, True, "abc", 0, -1, 65536, 10**400):
            with self.subTest(port=port):
                self.assertIs(m._tcp_alive("127.0.0.1", port, timeout=0.1), False)

    def test_autodetect_ports_pollution_never_escapes(self):
        """proxy.json 的 autodetect_ports 是不可信状态：畸形项跳过，不得崩整轮解析。"""
        for ports in ([float("inf")], ["abc"], [True], [None], [{"p": 1}], ["65536"], [0]):
            with self.subTest(ports=ports):
                self._cfg(autodetect=True, autodetect_ports=ports)
                info = m.resolve_proxy_info(refresh=True)
                self.assertEqual(info["url"], "", "畸形端口不得被探测成出口")

    def test_socks5_open_junk_port_raises_oserror_not_typeerror(self):
        """F-36：_socks5_open 的失败契约是 OSError——端口/配置垃圾不得让
        int()/struct.pack 的 TypeError/OverflowError 穿出（那不是调用方预期的异常族）。"""
        for cfg, port in (({"host": "127.0.0.1", "port": 1080}, [1]),
                          ({"host": "127.0.0.1", "port": 1080}, float("inf")),
                          ({"host": "127.0.0.1", "port": 1080}, 99999),
                          ({"host": "127.0.0.1", "port": "abc"}, 443),
                          ({"host": "127.0.0.1"}, 443),
                          ("junk", 443)):
            with self.subTest(cfg=cfg, port=port):
                with self.assertRaises(OSError):
                    m._socks5_open(cfg, "example.com", port, 0.2)

    def test_env_beats_file(self):
        self._cfg(url="socks5h://file:1080")
        os.environ["CHATGPT_PROXY"] = "http://env:8080"
        self.assertEqual(m.resolve_proxy(refresh=True), "http://env:8080")
        del os.environ["CHATGPT_PROXY"]
        self.assertEqual(m.resolve_proxy(refresh=True), "socks5h://file:1080")

    def test_fail_closed_when_nothing_configured(self):
        self._cfg()
        with self.assertRaises(SystemExit) as cm:
            m.require_proxy(refresh=True)
        # 3 = 「未满足联网条件」，与参数错(2)、业务失败(1) 区分开
        self.assertEqual(cm.exception.code, 3)

    def test_invalid_env_proxy_exits_cleanly(self):
        self._cfg()
        os.environ["CHATGPT_PROXY"] = "ftp://x:1"
        with self.assertRaises(SystemExit) as cm:
            m.resolve_proxy_info(refresh=True)
        self.assertEqual(cm.exception.code, 3)

    def test_allow_direct_is_explicit_only(self):
        self._cfg()
        os.environ["CHATGPT_ALLOW_DIRECT"] = "1"
        self.assertEqual(m.require_proxy(refresh=True), "")
        self.assertTrue(m.allow_direct())

    def test_proxy_set_then_clear(self):
        m.save_proxy_config("socks5h://u:p@1.2.3.4:1080")
        self.assertEqual(m.load_proxy_config()["url"], "socks5h://u:p@1.2.3.4:1080")
        m.save_proxy_config("")
        self.assertNotIn("url", m.load_proxy_config())

    # ---- 真分流 ----
    def test_http_request_goes_through_proxy(self):
        def handler(conn, seen):
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            seen["line"] = data.split(b"\r\n")[0].decode("latin1")
            body = b"via-proxy"
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                         b"Content-Length: %d\r\n\r\n" % len(body) + body)

        stub = _StubServer(handler)
        try:
            st, txt = m._http_get_text("http://example.invalid/x",
                                       "http://127.0.0.1:%d" % stub.port, timeout=10)
        finally:
            stub.close()
        self.assertEqual(st, 200)
        self.assertEqual(txt, "via-proxy")
        # 走代理时请求行是 absolute-form，证明没在本地直连
        self.assertIn("http://example.invalid/x", stub.seen.get("line", ""))

    def test_socks5_handshake_reaches_target(self):
        def handler(conn, seen):
            head = conn.recv(2)
            conn.recv(head[1])                      # 客户端支持的方法列表
            conn.sendall(b"\x05\x00")
            req = conn.recv(4)                      # VER CMD RSV ATYP
            if req[3] == 3:
                n = conn.recv(1)[0]
                seen["host"] = conn.recv(n).decode()
            elif req[3] == 1:
                seen["host"] = socket.inet_ntoa(conn.recv(4))
            seen["port"] = struct.unpack(">H", conn.recv(2))[0]
            conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0")
                         + struct.pack(">H", 0))
            data = conn.recv(4096)                  # 隧道通了之后回显
            conn.sendall(b"ECHO:" + data)

        stub = _StubServer(handler)
        try:
            cfg = {"host": "127.0.0.1", "port": stub.port, "user": "",
                   "password": "", "rdns": True}
            sock = m._socks5_open(cfg, "example.com", 443, 5)
            try:
                sock.sendall(b"hi")
                got = sock.recv(64)
            finally:
                sock.close()
        finally:
            stub.close()
        self.assertEqual(got, b"ECHO:hi")
        self.assertEqual(stub.seen.get("host"), "example.com")   # socks5h：远端解析
        self.assertEqual(stub.seen.get("port"), 443)

    def test_socks5_username_password_auth(self):
        def handler(conn, seen):
            head = conn.recv(2)
            conn.recv(head[1])
            conn.sendall(b"\x05\x02")               # 要求用户名密码
            ver = conn.recv(1)
            ulen = conn.recv(1)[0]
            seen["user"] = conn.recv(ulen).decode()
            plen = conn.recv(1)[0]
            seen["pwd"] = conn.recv(plen).decode()
            conn.sendall(b"\x01\x00")
            conn.recv(4)
            conn.recv(1)                            # 域名长度
            conn.recv(64)
            conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0")
                         + struct.pack(">H", 0))

        stub = _StubServer(handler)
        try:
            cfg = {"host": "127.0.0.1", "port": stub.port, "user": "u1",
                   "password": "p1", "rdns": True}
            sock = m._socks5_open(cfg, "a.example", 443, 5)
            sock.close()
        finally:
            stub.close()
        self.assertEqual((stub.seen.get("user"), stub.seen.get("pwd")), ("u1", "p1"))

    def test_local_hosts_bypass_proxy(self):
        h = m._BypassProxyHandler({"https": "http://127.0.0.1:1"})
        h.proxy_open(m.urllib.request.Request("http://127.0.0.1:9333/json"), "http://p:1", "http")
        # 只有本机被放过：远端请求会被改写 host 指到代理
        rq = m.urllib.request.Request("https://chatgpt.com/x")
        m._BypassProxyHandler({"https": "http://127.0.0.1:1"}).proxy_open(rq, "http://127.0.0.1:1", "https")
        self.assertEqual(rq.host, "127.0.0.1:1")

    # ---- 探活与出口判定 ----
    def test_dead_proxy_detected_even_if_port_accepts(self):
        """端口开着、CONNECT 也回 200，但隧道立刻断——这种代理必须判死。"""
        def handler(conn, seen):
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

        stub = _StubServer(handler)
        try:
            ok, why = m._proxy_alive("http://127.0.0.1:%d" % stub.port, timeout=5)
        finally:
            stub.close()
        self.assertFalse(ok)
        self.assertTrue(why)

    def test_check_egress_verdicts(self):
        real = m._http_get_text
        try:
            m._http_get_text = lambda url, proxy, timeout=10: (200, "1.2.3.4")
            self.assertEqual(m.check_egress("http://p:1")["verdict"],
                             "代理未生效：代理出口与直连出口是同一个 IP")

            m._http_get_text = lambda url, proxy, timeout=10: (200, "1.2.3.4" if proxy else "5.6.7.8")
            res = m.check_egress("http://p:1")
            self.assertFalse(res["same"])
            self.assertEqual(res["verdict"], "代理生效")

            def boom(url, proxy, timeout=10):
                if proxy:
                    raise OSError("connection refused")
                return 200, "5.6.7.8"
            m._http_get_text = boom
            self.assertEqual(m.check_egress("http://p:1")["verdict"][:5], "代理不可用")
        finally:
            m._http_get_text = real


    # ---- A26：探活必须验目标站，不能只量 IP ----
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

    def test_probe_site_ok(self):
        res = self._probe_with(200, b"<html>ok</html>")
        self.assertEqual(res["verdict"], "ok")
        self.assertTrue(res["ok"])

    def test_probe_site_blocked_by_vpn(self):
        """实测事故页型：IP 通、站点 403「Unable to load site」→ 必须判死。"""
        res = self._probe_with(403, b"<p>Unable to load site. If you are using a VPN, try turning it off.</p>")
        self.assertEqual(res["verdict"], "blocked_vpn")
        self.assertFalse(res["ok"])

    def test_probe_site_challenge_is_usable(self):
        """CF 挑战页说明出口没被封，浏览器能过 → 不算失败。"""
        res = self._probe_with(403, b"<title>Just a moment...</title><script src='/cdn-cgi/challenge-platform/x'></script>")
        self.assertEqual(res["verdict"], "challenge")
        self.assertTrue(res["ok"])

    def test_probe_site_other_status_not_ok(self):
        res = self._probe_with(500, b"boom")
        self.assertEqual(res["verdict"], "http_500")
        self.assertFalse(res["ok"])

    # ---- A23：WebRTC 泄漏判定（纯函数）----
    def test_webrtc_no_candidates_is_clean(self):
        self.assertEqual(m._classify_webrtc([])["status"], "clean")

    def test_webrtc_private_only(self):
        self.assertEqual(m._classify_webrtc(["10.0.0.3", "192.168.1.9"])["status"], "private_only")

    def test_webrtc_via_proxy(self):
        self.assertEqual(m._classify_webrtc(["1.2.3.4"], "1.2.3.4")["status"], "via_proxy")

    def test_webrtc_leak_detected(self):
        res = m._classify_webrtc(["1.2.3.4"], "5.6.7.8")
        self.assertEqual(res["status"], "leaked")
        self.assertIn("泄漏", res["error"])

    def test_webrtc_public_without_expected_ip(self):
        self.assertEqual(m._classify_webrtc(["1.2.3.4"], None)["status"], "public_unknown")

    # ---- A22：锁持有者身份校验 ----
    def _write_lock(self, path, payload):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f)

    def test_lock_live_holder_not_reclaimed(self):
        """进程还活着但租约过期：不得回收（旧逻辑会按 mtime 直接删）。"""
        lock = os.path.join(self.tmp, "a.json.lock")
        self._write_lock(lock, {"pid": os.getpid(),
                                "process_start_time": m._proc_start_time(os.getpid()),
                                "created_at": time.time() - 999})
        self.assertFalse(m._lock_holder_stale(lock))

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

    # ---- F-08 补充：非法 UTF-8 不得穿透为异常 ----
    def test_lock_invalid_utf8_not_reclaimed(self):
        """锁文件含非法 UTF-8 字节：读取失败 → 不回收，不得抛 UnicodeDecodeError。"""
        lock = os.path.join(self.tmp, "bad-utf8.lock")
        with open(lock, "wb") as f:
            f.write(b"\xff\xfe\x00garbage\x80\x81")
        os.utime(lock, (time.time() - 999, time.time() - 999))
        self.assertFalse(m._lock_holder_stale(lock))  # 不抛异常、不回收

    # ---- F-09：锁身份写入失败/短写不得进临界区 ----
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

    # ---- F-30：状态文件里的超大数值不得让 OverflowError 穿出锁判定 ----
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

    # ---- F-10：process_start_time 损坏值不得当 pid_reused 证据 ----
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
