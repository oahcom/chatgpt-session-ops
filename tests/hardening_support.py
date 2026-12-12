# -*- coding: utf-8 -*-
"""chatgpt_send.py 的离线回归测试（不触网、不需要凭据）。

    python -m unittest discover -s tests -v
    python tests/test_hardening.py          # 直接跑也支持

覆盖的都是「出过事或一想就疼」的点：id 路径穿越、状态文件损坏被静默覆盖、
归档写半截、回复被静默截断、锁重入与 stale 回收、轮转兜底判定。
"""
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

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.environ.get("CHATGPT_SEND_PY") or os.path.join(HERE, "..", "scripts", "chatgpt_send.py")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _different_start_time(value, delta):
    if isinstance(value, str) and value.startswith("linux-proc-stat-v1:"):
        prefix, boot_id, ticks = value.rsplit(":", 2)
        return "%s:%s:%d" % (prefix, boot_id, int(ticks) + delta)
    return value + delta


def load_module():
    spec = importlib.util.spec_from_file_location("chatgpt_send_under_test", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


m = load_module()

# Historical fixture for regression cases; production account pools are discovered dynamically.
LEGACY_ROTATION_PRIMARY = ("acct1", "acct2", "acct3", "acct4", "acct5", "acct6")
LEGACY_ROTATION_ORDER = LEGACY_ROTATION_PRIMARY + ("nologin",)

# `_replace_with_bounded_retry` 的退避预算是 0.05+0.10+0.20+0.40+0.80+1.00 = 2.55s：
# Windows 上 AV/索引器短暂持有目标文件时，一次**合法**的 replace 重试就能吃掉整个
# 预算，CI 负载高时更久。所以锁路径的墙钟断言只做 10s「死锁/挂死保护」：真正等满
# LOCK_TIMEOUT_SEC=3s 的情况由 `_file_lock(strict=True)` 抛 LockTimeout 兜住，
# 不靠这条上界；这条只兜死锁或超出 timeout 的挂死。原先的 1.0s/3s 上界低于
# 2.55s 预算，一次瞬时 WinError 32/5 就会误红。
LOCK_WALL_CLOCK_GUARD_SEC = 10.0


class TmpBase(unittest.TestCase):
    """把模块级 BASE 指到临时目录，避免测试污染真实运行态。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cgpt-test-")
        self._base = m.BASE
        self._rot = m.ROTATION_FILE
        self._conv = m.CONV_MAP_FILE
        self._anon = m.ANON_SESSIONS_FILE
        m.BASE = self.tmp
        m.ROTATION_FILE = os.path.join(self.tmp, "account-rotation.json")
        m.CONV_MAP_FILE = os.path.join(self.tmp, "conv-accounts.json")
        m.ANON_SESSIONS_FILE = os.path.join(self.tmp, "anon-sessions.json")

    def tearDown(self):
        m.BASE = self._base
        m.ROTATION_FILE = self._rot
        m.CONV_MAP_FILE = self._conv
        m.ANON_SESSIONS_FILE = self._anon
        shutil.rmtree(self.tmp, ignore_errors=True)


DEV_A = "aaaaaaaa-1111-4111-8111-111111111111"
DEV_B = "bbbbbbbb-2222-4222-8222-222222222222"
CLAUSE_ID = r"[A-E]\d{1,2}(?:-[A-Z])?"

HARDENING_SPLIT_FILES = (
    "test_hardening.py",
    "test_hardening_rotation_and_device.py",
    "test_hardening_anon_and_send_flow.py",
    "test_hardening_proxy.py",
    "test_hardening_sse_parsing.py",
    "test_hardening_landing_and_custody.py",
    "test_hardening_slots_recovery.py",
    "test_hardening_slots_lifecycle.py",
    "test_hardening_evidence_and_registry.py",
    "test_hardening_accounts_and_cookies.py",
    "test_hardening_conv_log_core.py",
    "test_hardening_conv_log_migration_and_security.py",
    "test_hardening_conv_log_cli_and_routing.py",
)

class FakeAnonAPI:
    """read_anon 用：按 cookie 里的设备号返回预设状态码。"""

    account = "nologin"
    is_anon = True

    def __init__(self, status_by_device, body='{"mapping": {}}'):
        self.cookie = ""
        self.status_by_device = status_by_device
        self.body = body
        self.calls = []

    def req(self, method, url, body=None, extra_headers=None, timeout=120):
        did = m.device_id_from_cookie(self.cookie)
        self.calls.append(did)
        return self.status_by_device.get(did, 404), self.body

    def harvest_transcript(self, raw):
        return [("user", "q"), ("assistant", "a")]

    def harvest_transcript_checked(self, raw):
        return [("user", "q"), ("assistant", "a")], True

    def _device_id(self):
        return m.device_id_from_cookie(self.cookie)

    def ensure_device_cookie(self, refresh=False):
        self.cookie = "oai-did=%s" % DEV_B
        return self.cookie


class FakeBrowser:
    """send_anon 用：只实现发送前的身份留存与发送失败。"""

    def __init__(self, did, last_cid=None):
        self.did = did
        self.last_cid = last_cid
        self.last_tab = "tab-1"

    def cookie_jar(self):
        return [{"name": "oai-did", "value": self.did, "domain": ".chatgpt.com", "path": "/"}]

    def identity(self):
        return m.save_device_cookie(self.cookie_jar())

    def cookie(self):
        return "oai-did=" + self.did

    def send(self, text, conv_id=None):
        raise RuntimeError("boom")


class FakeAPI:
    """只实现 send_prompt 用到的那几个方法，用来在没有网络/凭据时跑通主流程。"""

    is_anon = False
    account = "acct1"

    def __init__(self, base_dir, send_status=200, sse=None):
        self.base_dir = base_dir
        self.send_status = send_status
        self.sse = sse
        self.sent = []
        self.last_headers = {}
        self.last_truncated = False
        self.last_partial_path = None
        self.last_partial_bytes = 0
        self.gets = []
        self.get_status = 200
        self.get_body = "{}"

    def req(self, method, url, body=None, extra_headers=None, timeout=120):
        self.gets.append((method, url))
        return self.get_status, self.get_body

    def live_tail(self, conv_id, tries=2):
        return "parent-msg-1", '{"mapping": {}}'

    def cached_tail(self, conv_id):
        return None

    def requirements(self):
        return "req-token", "proof-token"

    def send(self, conv_id, text, parent_message_id, req_token, proof, timeout=420, model=None):
        self.sent.append({"conv_id": conv_id, "parent": parent_message_id, "text": text,
                          "model": model, "timeout": timeout})
        return self.send_status, self.sse or ""

    def warm_cookies(self):
        return False

    def extract_reply_sse(self, raw):
        return m.ChatGPTAPI.extract_reply_sse(raw)

    def extract_reply_sse_checked(self, raw):
        return m.ChatGPTAPI.extract_reply_sse_checked(raw)

    def harvest_mapping(self, raw):
        return m.ChatGPTAPI.harvest_mapping(raw)

    def harvest_mapping_checked(self, raw):
        return m.ChatGPTAPI.harvest_mapping_checked(raw)

    def save_reply(self, conv_id, pfile, text):
        return m.ChatGPTAPI.save_reply(self, conv_id, pfile, text)

    def quota(self):
        return {}


class _StubServer(object):
    """起一个只接一次连接的本地 TCP 服务，用 handler(conn) 定义协议。"""

    def __init__(self, handler):
        self.seen = {}
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self._handler = handler
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self):
        conn = None
        try:
            conn, _ = self.srv.accept()
            self._handler(conn, self.seen)
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            self.srv.close()

    def close(self):
        try:
            self.srv.close()
        except OSError:
            pass


def _fake_build_opener(proxy, context=None, extra=()):
    return _NullOpener(extra)


class _NullOpener:
    """warm_cookies 里 opener.open(...) 的替身：不触网，只往 jar 里塞一颗新 cookie。

    warm_cookies 自己 new 一个 CookieJar，通过 `extra=[HTTPCookieProcessor(jar)]`
    交给 build_opener_for。替身必须把 cookie 写进**那个** jar，否则 jar 里只有
    原有 cookie，`changed` 为空会提前 return，回写分支压根不会被执行 —— 那样
    测试就只是「跑了一遍但什么也没验证」。
    """

    def __init__(self, extra=()):
        self._extra = list(extra)

    def open(self, req, timeout=None):
        for h in self._extra:
            jar = getattr(h, "cookiejar", None)
            if jar is None:
                continue
            import http.cookiejar as _cj
            jar.set_cookie(_cj.Cookie(
                0, "__cf_bm_fresh", "fresh", None, False, ".openai.com",
                False, False, "/", True, False, None, False, None, None, {}))

        class _R:
            def read(self_inner):
                return b""

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False

        return _R()


def _load_p1():
    """加载 continue_full.py（它 import cdp，测试里用桩顶掉）。"""
    import types
    fake_cdp = types.ModuleType("cdp")
    class _C:
        def __init__(self, *a, **k):
            pass
    fake_cdp.CDPClient = _C
    spec = importlib.util.spec_from_file_location(
        "continue_full_under_test", os.path.join(HERE, "..", "scripts", "continue_full.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("cdp", fake_cdp)
    saved = sys.modules.get("cdp")
    sys.modules["cdp"] = fake_cdp
    try:
        spec.loader.exec_module(mod)
    finally:
        if saved is not None:
            sys.modules["cdp"] = saved
    return mod


class _FakeCdp:
    """按顺序吐出 reply_snapshot 的返回值，用于驱动 reply_after 的判定分支。

    R375-01 之后 captured 需要连续两次"正文一致且 streaming=False"，
    所以默认把同一帧重复吐（stable_repeat>=2），单次断言不被误伤。
    """

    def __init__(self, counts, last="未完成的正文", streaming=True,
                 has_error=False, frames=None, alert_text=""):
        self.counts = list(counts)
        self.last = last
        self.streaming = streaming
        self.has_error = has_error
        self.alert_text = alert_text
        self.frames = list(frames) if frames else None

    def evaluate(self, js):
        if self.frames:
            f = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
            return {"value": json.dumps(f)}
        n = self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]
        alert = self.alert_text
        if self.has_error and not alert:
            alert = "Something went wrong"   # 注入结构错误（等价于页面有 alert）
        return {"value": json.dumps({"count": n, "last": self.last,
                                     "streaming": self.streaming,
                                     "alert_text": alert})}


class _FakeCdpForMain:
    """驱动 continue_full.main() 走"无需续接、成功发送"分支。"""

    def ensure_page(self, **k):
        return None

    def navigate(self, url, timeout=30):
        return None

    def send(self, *a, **k):
        return None

    def evaluate(self, js):
        import json as _j
        s = str(js)
        if "data-message-author-role" in s:
            return {"value": _j.dumps({"count": 4, "last": "P1 回复",
                                       "streaming": False, "alert_text": ""})}
        if "composerLen" in s:
            return {"value": _j.dumps({"url": "https://chatgpt.com/c/"
                                       "9f8e7d6c-1111-4222-8333-444455556666",
                                       "composerLen": 0, "ctxLimit": False,
                                       "hasFup": False, "streaming": False})}
        return {"value": "OK"}


