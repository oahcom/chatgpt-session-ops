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


class TestAccountExpansionAcct6(unittest.TestCase):
    """历史 acct6 顺序回归；线上轮转池现在由凭证目录动态发现。"""

    def setUp(self):
        patcher = mock.patch.object(m, "_rotation_primary", return_value=list(LEGACY_ROTATION_PRIMARY))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_acct6_in_rotation_constants(self):
        self.assertIn("acct6", LEGACY_ROTATION_ORDER)
        self.assertIn("acct6", LEGACY_ROTATION_PRIMARY)
        # nologin 仍只能是兜底，不能进 PRIMARY
        self.assertNotIn("nologin", LEGACY_ROTATION_PRIMARY)
        self.assertLess(
            LEGACY_ROTATION_ORDER.index("acct6"),
            LEGACY_ROTATION_ORDER.index("nologin"),
        )

    def test_acct6_is_a_valid_identity(self):
        self.assertTrue(m._is_account_identity("acct6"))
        self.assertEqual(m.normalize_account_identity("acct6"), "acct6")

    def test_dynamic_account_identity_is_valid_but_paths_are_rejected(self):
        """身份格式允许任意正整数 acctN；路径片段仍必须拒绝。"""
        self.assertEqual(m.normalize_account_identity("acct7"), "acct7")
        self.assertEqual(m.normalize_account_identity("acct109"), "acct109")
        for bad in ("acct0", "acct09", "../etc", "acct6/../acct1", ""):
            with self.assertRaises(ValueError):
                m.normalize_account_identity(bad)

    def test_acct6_rotation_participates_and_shares_cursor(self):
        """cursor 推进必须覆盖 acct6，而不是在 4 个老账号里打转。"""
        seen = []
        for start in range(len(LEGACY_ROTATION_PRIMARY)):
            st = m._normalize_rotation({"cursor": start})
            plan = [LEGACY_ROTATION_PRIMARY[(st["cursor"] + i) % len(LEGACY_ROTATION_PRIMARY)]
                    for i in range(len(LEGACY_ROTATION_PRIMARY))]
            seen.extend(plan)
        self.assertIn("acct6", seen)
        self.assertEqual(
            len([a for a in seen if a == "acct6"]),
            len(LEGACY_ROTATION_PRIMARY),
            "每个 cursor 起点下 acct6 都应恰好出现一次",
        )

    def test_acct6_failure_state_is_isolated(self):
        """acct6 的失败计数不得污染其他账号。"""
        st = m._normalize_rotation({})
        for name in LEGACY_ROTATION_PRIMARY:
            self.assertIn(name, st["failures"])
            self.assertIn(name, st["created"])


class TestAccountRecoveryAcct5(unittest.TestCase):
    """历史 acct5 顺序回归；线上轮转池现在由凭证目录动态发现。

    源文件名与内容不符（`acct6-export (1).json` 里其实是 acct5），
    因此身份判定必须以凭据内容（sub/email）为准，不得按文件名。
    """

    def setUp(self):
        patcher = mock.patch.object(m, "_rotation_primary", return_value=list(LEGACY_ROTATION_PRIMARY))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_acct5_in_rotation_constants(self):
        self.assertIn("acct5", LEGACY_ROTATION_ORDER)
        self.assertIn("acct5", LEGACY_ROTATION_PRIMARY)
        self.assertNotIn("nologin", LEGACY_ROTATION_PRIMARY)
        self.assertLess(
            LEGACY_ROTATION_ORDER.index("acct5"),
            LEGACY_ROTATION_ORDER.index("nologin"),
        )

    def test_acct5_keeps_natural_number_order(self):
        """DECISION-154 Q2=A：按编号自然序，acct5 夹在 acct4 与 acct6 之间。"""
        self.assertLess(LEGACY_ROTATION_ORDER.index("acct4"), LEGACY_ROTATION_ORDER.index("acct5"))
        self.assertLess(LEGACY_ROTATION_ORDER.index("acct5"), LEGACY_ROTATION_ORDER.index("acct6"))
        self.assertEqual(
            list(LEGACY_ROTATION_PRIMARY),
            sorted(LEGACY_ROTATION_PRIMARY),
            "PRIMARY 必须是编号升序",
        )

    def test_acct5_is_a_valid_identity(self):
        self.assertTrue(m._is_account_identity("acct5"))
        self.assertEqual(m.normalize_account_identity("acct5"), "acct5")

    def test_dynamic_identity_format_accepts_positive_account_numbers(self):
        """账户身份采用 acctN 格式；正整数编号开放，路径片段仍拒绝。"""
        for bad in ("acct0", "acct05", "acct5/../acct1", "ACCT5"):
            with self.assertRaises(ValueError):
                m.normalize_account_identity(bad)
        self.assertEqual(m.normalize_account_identity("acct7"), "acct7")
        self.assertEqual(m.normalize_account_identity("acct55"), "acct55")

    def test_acct5_rotation_participates_and_shares_cursor(self):
        seen = []
        for start in range(len(LEGACY_ROTATION_PRIMARY)):
            st = m._normalize_rotation({"cursor": start})
            plan = [LEGACY_ROTATION_PRIMARY[(st["cursor"] + i) % len(LEGACY_ROTATION_PRIMARY)]
                    for i in range(len(LEGACY_ROTATION_PRIMARY))]
            seen.extend(plan)
        self.assertEqual(
            len([a for a in seen if a == "acct5"]),
            len(LEGACY_ROTATION_PRIMARY),
            "每个 cursor 起点下 acct5 都应恰好出现一次",
        )

    def test_acct5_failure_state_is_isolated(self):
        st = m._normalize_rotation({})
        for name in LEGACY_ROTATION_PRIMARY:
            self.assertIn(name, st["failures"])
            self.assertIn(name, st["created"])


class TestCookiePersistenceBoundary(TmpBase):
    """DECISION-156：Cookie 持久化边界。

    实测事故：acct1 的 cookies.json 里混进整包 Google 会话（50 条，覆盖
    accounts.google.com / .google.com / .youtube.com / .google.co.jp /
    .google.com.hk）。请求头过滤让它们发不出去，但 warm_cookies() 会把整个
    列表反复回写磁盘——凭据存储边界失守。这里锁死「哪些凭据有资格被保存」。
    """

    def test_chatgpt_domain_allowed(self):
        for d in ("chatgpt.com", ".chatgpt.com", "ws.chatgpt.com", "CHATGPT.COM"):
            with self.subTest(domain=d):
                self.assertTrue(m._cookie_domain_allowed(d))

    def test_openai_domain_allowed(self):
        for d in ("openai.com", ".openai.com", "auth.openai.com",
                  ".auth.openai.com", "files.openai.com", ".bzr.openai.com"):
            with self.subTest(domain=d):
                self.assertTrue(m._cookie_domain_allowed(d))

    def test_lookalike_domains_rejected(self):
        """精确边界：包含不等于属于。"""
        for d in ("notchatgpt.com", "evil-openai.com", "chatgpt.com.evil.io",
                  "openai.com.evil.io", "fakechatgpt.com", "chatgpt.co",
                  "myopenai.com", "google.com", ".google.com",
                  "accounts.google.com", ".youtube.com", ".google.co.jp",
                  ".google.com.hk", ".oaistatic.com"):
            with self.subTest(domain=d):
                self.assertFalse(m._cookie_domain_allowed(d))

    def test_empty_and_malformed_domain_rejected(self):
        for d in ("", None, "   ", ".", ".."):
            with self.subTest(domain=repr(d)):
                self.assertFalse(m._cookie_domain_allowed(d))

    def test_filter_keeps_only_openai(self):
        cookies = [
            {"name": "oai-did", "value": "x", "domain": ".chatgpt.com"},
            {"name": "__Secure-next-auth.session-token.0", "value": "y", "domain": "chatgpt.com"},
            {"name": "__cf_bm", "value": "z", "domain": ".openai.com"},
            {"name": "SID", "value": "g1", "domain": ".google.com"},
            {"name": "HSID", "value": "g2", "domain": ".google.com"},
            {"name": "LSID", "value": "g3", "domain": "accounts.google.com"},
            {"name": "__Secure-1PSID", "value": "g4", "domain": ".youtube.com"},
            {"name": "NID", "value": "g5", "domain": ".google.co.jp"},
        ]
        out = m._filter_openai_cookies(cookies)
        self.assertEqual(len(out), 3)
        self.assertEqual(
            sorted(c["name"] for c in out),
            ["__Secure-next-auth.session-token.0", "__cf_bm", "oai-did"],
        )

    def test_filter_preserves_all_fields(self):
        """过滤不得重构字段——只挑不选。"""
        c = {"name": "oai-did", "value": "v", "domain": ".chatgpt.com",
             "path": "/", "secure": True, "httpOnly": True, "sameSite": "Lax",
             "expires": 1796110471}
        out = m._filter_openai_cookies([c])
        self.assertEqual(out, [c])
        self.assertIs(out[0], c)

    def test_filter_handles_non_list_and_non_dict(self):
        self.assertEqual(m._filter_openai_cookies(None), [])
        self.assertEqual(m._filter_openai_cookies("x"), [])
        self.assertEqual(m._filter_openai_cookies([]), [])
        self.assertEqual(
            m._filter_openai_cookies(["junk", None, 5,
                                      {"name": "oai-did", "value": "v",
                                       "domain": ".chatgpt.com"}]),
            [{"name": "oai-did", "value": "v", "domain": ".chatgpt.com"}],
        )

    def test_extract_auth_shares_the_same_domain_semantics(self):
        """两份独立实现必须由同一组向量约束（DECISION-156 验收要求）。

        `extract_auth.py` 故意不 import 主脚本（避免脚本互相依赖），于是
        `_cookie_domain_allowed` 存在两份实现。两份实现最危险的失败模式不是
        一起错，而是**漂移**：有人只改了一处，边界就在另一条路径上裂开。
        这里把同一组向量同时喂给两份实现，任一处语义变化立刻红。
        """
        src = os.path.join(HERE, "..", "scripts", "extract_auth.py")
        spec = importlib.util.spec_from_file_location("extract_auth_under_test", src)
        ea = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ea)

        allow = ("chatgpt.com", ".chatgpt.com", "ws.chatgpt.com",
                 "openai.com", ".openai.com", "auth.openai.com", "CHATGPT.COM")
        deny = ("notchatgpt.com", "evil-openai.com", "chatgpt.com.evil.io",
                "openai.com.evil.io", "chatgpt.co", "myopenai.com",
                "google.com", ".google.com", "accounts.google.com",
                ".youtube.com", ".oaistatic.com", "", None, "  ", ".")

        for d in allow:
            with self.subTest(domain=d, kind="allow"):
                self.assertTrue(m._cookie_domain_allowed(d), "主脚本应允许 %r" % (d,))
                self.assertTrue(ea._cookie_domain_allowed(d), "extract_auth 应允许 %r" % (d,))
        for d in deny:
            with self.subTest(domain=d, kind="deny"):
                self.assertFalse(m._cookie_domain_allowed(d), "主脚本应拒绝 %r" % (d,))
                self.assertFalse(ea._cookie_domain_allowed(d), "extract_auth 应拒绝 %r" % (d,))

    def test_cookie_header_built_at_init_excludes_foreign_domains(self):
        """构造请求头时就必须过滤——不能只在回写磁盘时过滤。

        第三处同类绕过：`__init__` 与 `warm_cookies()` 末尾都在拼 Cookie 头，
        原实现用 `"chatgpt.com" in domain` 字符串包含，`notchatgpt.com` 会被
        当自己人发出去。这里直接构造实例，断言头里只剩 OpenAI 域。
        """
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "cookies.json"), "w", encoding="utf-8") as f:
                json.dump([
                    {"name": "oai-did", "value": "d", "domain": ".chatgpt.com"},
                    {"name": "__cf_bm", "value": "c", "domain": ".openai.com"},
                    {"name": "SID", "value": "g", "domain": ".google.com"},
                    {"name": "evil", "value": "x", "domain": "notchatgpt.com"},
                    {"name": "evil2", "value": "y", "domain": "chatgpt.com.evil.io"},
                ], f)
            with open(os.path.join(tmp, "access_token.txt"), "w", encoding="utf-8") as f:
                f.write("tok")

            with mock.patch.object(m, "resolve_proxy_info",
                                   return_value={"source": "t", "url": "http://127.0.0.1:7000"}):
                api = m.ChatGPTAPI(base_dir=tmp, account="acct1")

            self.assertEqual(api.cookie, "oai-did=d; __cf_bm=c")
            self.assertNotIn("SID", api.cookie)
            self.assertNotIn("notchatgpt", api.cookie)

    def test_warm_cookies_drops_foreign_cookies_on_writeback(self):
        """回归：真实走 warm_cookies() 的回写路径。

        输入 50 条 Google + 3 条 OpenAI，断言内存与磁盘最终都只剩 OpenAI 域。
        网络层 mock，持久化与过滤走真实代码。
        """
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            foreign = [{"name": "SID%d" % i, "value": "g", "domain": ".google.com"}
                       for i in range(50)]
            keep = [{"name": "oai-did", "value": "d", "domain": ".chatgpt.com"},
                    {"name": "__cf_bm", "value": "c", "domain": ".openai.com"},
                    {"name": "_account", "value": "a", "domain": "chatgpt.com"}]

            api = m.ChatGPTAPI.__new__(m.ChatGPTAPI)
            api.base_dir = tmp
            api.cookies = foreign + keep
            api.cookie = ""
            api.is_anon = False
            api.proxy = "http://127.0.0.1:7000"

            with mock.patch.object(m, "build_opener_for", side_effect=_fake_build_opener):
                api.warm_cookies()

            self.assertEqual(len(api.cookies), 4, "内存里不该留 Google cookie")
            self.assertTrue(all(m._cookie_domain_allowed(c["domain"]) for c in api.cookies))

            on_disk = json.load(open(os.path.join(tmp, "cookies.json"), encoding="utf-8"))
            self.assertEqual(len(on_disk), 4, "磁盘上不该留 Google cookie")
            self.assertTrue(all(m._cookie_domain_allowed(c["domain"]) for c in on_disk))

    def test_save_device_cookie_drops_foreign_domain(self):
        """落盘信任边界：`save_device_cookie` 必须自己 fail-closed。

        调用方今天恰好都先过 `cookie_jar()` 的过滤，但这是「恰好」而不是契约。
        直接喂一个混了 evil.com 的 jar，断言非 OpenAI 域既不进 .txt 也不进 .json。
        """
        jar = [{"name": "oai-did", "value": DEV_A, "domain": ".chatgpt.com", "path": "/"},
               {"name": "sid", "value": "x", "domain": "evil.com", "path": "/"}]
        self.assertEqual(m.save_device_cookie(jar), DEV_A)

        ddir = m.anon_device_dir()
        txt = _read(os.path.join(ddir, DEV_A + ".txt"))
        js = json.loads(_read(os.path.join(ddir, DEV_A + ".json")))
        self.assertNotIn("sid=x", txt)
        self.assertEqual([c["name"] for c in js], ["oai-did"])

        device_txt = os.path.join(m.BASE, "accounts", "nologin", "device-cookie.txt")
        self.assertNotIn("sid=x", _read(device_txt))

    def test_save_device_cookie_all_foreign_yields_nothing(self):
        """整包都是外人域 → 拿不到合法 oai-did → 返回 "" 且不落任何文件。"""
        jar = [{"name": "oai-did", "value": DEV_A, "domain": "notchatgpt.com"},
               {"name": "SID", "value": "g", "domain": ".google.com"}]
        self.assertEqual(m.save_device_cookie(jar), "")
        self.assertFalse(os.path.exists(os.path.join(m.anon_device_dir(), DEV_A + ".json")))
        self.assertFalse(os.path.exists(os.path.join(m.anon_device_dir(), DEV_A + ".txt")))
        self.assertFalse(
            os.path.exists(os.path.join(m.BASE, "accounts", "nologin", "device-cookie.txt")))

    def test_save_device_cookie_legit_jar_unaffected(self):
        """收紧不得误伤：纯 .chatgpt.com jar 照常落盘并返回 did。"""
        jar = [{"name": "oai-did", "value": DEV_A, "domain": ".chatgpt.com", "path": "/"},
               {"name": "__cf_bm", "value": "cf", "domain": ".chatgpt.com", "path": "/"}]
        self.assertEqual(m.save_device_cookie(jar), DEV_A)
        self.assertEqual(len(m.load_device_jar(DEV_A)), 2)
        self.assertIn("oai-did=" + DEV_A, m.load_device_cookie(DEV_A))

    def test_save_device_cookie_str_path_still_works(self):
        """老快照兼容：str 输入被合成 .chatgpt.com，必须仍通过域判定。"""
        self.assertEqual(m.save_device_cookie("oai-did=%s; __cf_bm=x" % DEV_A), DEV_A)
        self.assertIn("oai-did=" + DEV_A, m.load_device_cookie(DEV_A))


class TestBatchAddedCountSemantics(TmpBase):
    """DECISION-151：`registered` != `added_count`，幂等性判据只能是后者。"""

    def setUp(self):
        super().setUp()
        self._conv = m.CONV_MAP_FILE
        m.CONV_MAP_FILE = os.path.join(self.tmp, "conv-accounts.json")
        self.path = m.CONV_MAP_FILE

    def tearDown(self):
        m.CONV_MAP_FILE = self._conv
        super().tearDown()

    def _seed(self, ids):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({i: {"account": "acct1", "prompt": None, "ts": "t"} for i in ids}, f)

    def test_existing_candidates_report_zero_added(self):
        self._seed(["6afd7001-0000-83ee-8000-000000000001",
                    "6afd7002-0000-83ee-8000-000000000002"])
        before = open(self.path, "rb").read()

        out = m.register_conversations_batch([
            {"id": "6afd7001-0000-83ee-8000-000000000001", "account": "acct1"},
            {"id": "6afd7002-0000-83ee-8000-000000000002", "account": "acct1"},
        ])

        # 已验证归属的候选照常返回全部……
        self.assertEqual(len(out), 2)
        # ……但真正新增为 0，且磁盘一字未动
        self.assertEqual(m.register_conversations_batch.last_added_count, 0)
        self.assertEqual(open(self.path, "rb").read(), before)

    def test_new_candidates_report_matching_added(self):
        self._seed(["6afd7101-0000-83ee-8000-000000000001"])
        out = m.register_conversations_batch([
            {"id": "6afd7102-0000-83ee-8000-000000000002", "account": "acct2"},
            {"id": "6afd7103-0000-83ee-8000-000000000003", "account": "acct2"},
        ])
        self.assertEqual(len(out), 2)
        self.assertEqual(m.register_conversations_batch.last_added_count, 2)

    def test_mixed_batch_reports_only_new(self):
        self._seed(["6afd7201-0000-83ee-8000-000000000001"])
        out = m.register_conversations_batch([
            {"id": "6afd7201-0000-83ee-8000-000000000001", "account": "acct1"},
            {"id": "6afd7202-0000-83ee-8000-000000000002", "account": "acct3"},
        ])
        self.assertEqual(len(out), 2)
        self.assertEqual(m.register_conversations_batch.last_added_count, 1)


class TestIds(TmpBase):
    def test_accepts_real_uuid(self):
        cid = "11111111-2222-4333-8444-555555555555"
        self.assertEqual(m.safe_id(cid), cid)

    def test_rejects_traversal_and_junk(self):
        for bad in ["../../evil", r"..\..\evil", "a/b", "", "   ", "-lead", "x" * 200,
                    "6afe78eb/../../etc/passwd", "id with space", "id\x00null"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    m.safe_id(bad)

    def test_id8_never_emits_separators(self):
        for bad in ["../../evil", r"..\..\x", "a/b/c", ""]:
            short = m.id8(bad)
            self.assertNotIn("/", short)
            self.assertNotIn("\\", short)
            self.assertNotIn("..", short)

    def test_id8_empty_falls_back(self):
        self.assertEqual(m.id8("", "new"), "new")

    def test_non_str_ids_use_contract_error_not_attributeerror(self):
        """F-37：safe_id 契约是「不合法 → ValueError」——非 str 不得借 .strip 炸
        AttributeError；id8/cli_id 同步不得抛异常（id8 退 fallback，cli_id 返回 None）。"""
        for bad in (-1, 3.5, True, float("inf"), [1], {"a": 1}, object(), b"bytes"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    m.safe_id(bad)
                self.assertIsInstance(m.id8(bad), str)
                self.assertIsNone(m.cli_id(bad))

    def test_archive_path_stays_inside(self):
        path = os.path.abspath(m.anon_archive_path("../../evil"))
        inside = os.path.abspath(os.path.join(self.tmp, "anon-sessions"))
        self.assertTrue(path.startswith(inside + os.sep), path)

    def test_archive_path_prefix_collision_gets_suffix(self):
        a = "aaaaaaa1-1111-1111-1111-111111111111"
        b = "aaaaaaa2-2222-2222-2222-222222222222"  # 同 8 位前缀
        p1 = m.anon_archive_path(a)
        m._atomic_write(p1, "# 匿名会话 %s\n" % a)
        p2 = m.anon_archive_path(b)
        self.assertNotEqual(p1, p2)
        self.assertTrue(p2.endswith(".md"))

if __name__ == "__main__":
    unittest.main()
