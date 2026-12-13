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


class TestRegistryMonotonicGuard(TmpBase):
    """DECISION-143：注册表只增不删，删除阈值 0。"""

    def setUp(self):
        super().setUp()
        self._conv = m.CONV_MAP_FILE
        m.CONV_MAP_FILE = os.path.join(self.tmp, "conv-accounts.json")
        self._env = os.environ.pop("CHATGPT_REGISTRY_HIGHWATER_RECONCILE", None)

    def tearDown(self):
        m.CONV_MAP_FILE = self._conv
        if self._env is not None:
            os.environ["CHATGPT_REGISTRY_HIGHWATER_RECONCILE"] = self._env
        else:
            os.environ.pop("CHATGPT_REGISTRY_HIGHWATER_RECONCILE", None)
        super().tearDown()

    def test_record_conv_refuses_to_drop_existing_id(self):
        m.record_conv("6afd0001-1111-83ee-8000-000000000001", "acct1", "p1.md")
        m.record_conv("6afd0002-2222-83ee-8000-000000000002", "acct1", "p2.md")

        def shrink(data):
            data.pop("6afd0001-1111-83ee-8000-000000000001")
            return True

        with self.assertRaises(m.RegistryShrinkRefused):
            m._update_json(m.CONV_MAP_FILE, shrink, {})

        on_disk = m._load_json(m.CONV_MAP_FILE, {})
        self.assertIn("6afd0001-1111-83ee-8000-000000000001", on_disk)
        self.assertIn("6afd0002-2222-83ee-8000-000000000002", on_disk)

        # 第二层（高水位）在场时，上面那两条断言其实是被它兜住的，不是被
        # `lost` 兜住的——把 `if lost:` 改成永假，这一半仍然绿。`lost` 唯一
        # 不可替代的场景是 A 态：高水位基准还不存在。删掉基准再测一次，
        # 才能让那个分支真的被覆盖。
        #
        # 这一段的现实意义：A 态意味着这是本机第一次跑带守卫的版本。基准用
        # 当前注册表初始化，所以如果没有 `lost`，删除会静默落盘，而且基准会
        # 用**删完之后**的集合写下去——高水位从此永久抹平，后面再也发现不了。
        os.remove(m.CONV_MAP_FILE + ".highwater.json")

        with self.assertRaises(m.RegistryShrinkRefused):
            m._update_json(m.CONV_MAP_FILE, shrink, {})

        self.assertIn("6afd0001-1111-83ee-8000-000000000001",
                      m._load_json(m.CONV_MAP_FILE, {}),
                      "A 态下删除被放行——lost 守卫不是冗余的")
        self.assertFalse(
            os.path.exists(m.CONV_MAP_FILE + ".highwater.json"),
            "守卫必须在初始化基准之前就拒绝，否则基准会用删完的集合落盘",
        )

    def test_guard_detects_cross_process_deletion_via_highwater(self):
        path = m.CONV_MAP_FILE
        m.record_conv("6afd0003-3333-83ee-8000-000000000003", "acct1", "p3.md")
        self.assertTrue(os.path.exists(path + ".highwater.json"))

        # 模拟另一个写入者绕过 guard 直接删掉一条（legacy 脚本行为）。
        with open(path, "w", encoding="utf-8") as f:
            json.dump({}, f)

        with self.assertRaises(m.RegistryShrinkRefused):
            m.record_conv("6afd0004-4444-83ee-8000-000000000004", "acct1", "p4.md")

    def test_guard_allows_pure_addition(self):
        m.record_conv("6afd0005-5555-83ee-8000-000000000005", "acct2", "p5.md")
        m.record_conv("6afd0006-6666-83ee-8000-000000000006", "acct2", "p6.md")
        self.assertEqual(
            sorted(m._load_json(m.CONV_MAP_FILE, {})),
            ["6afd0005-5555-83ee-8000-000000000005",
             "6afd0006-6666-83ee-8000-000000000006"],
        )

class TestRegistryHighwaterLifecycle(TmpBase):
    """DECISION-144 D2：高水位四态 A/B/C/D 与提交顺序。"""

    def setUp(self):
        super().setUp()
        self._conv = m.CONV_MAP_FILE
        m.CONV_MAP_FILE = os.path.join(self.tmp, "conv-accounts.json")
        self.path = m.CONV_MAP_FILE
        self.baseline = self.path + ".highwater.json"
        self._env = os.environ.pop("CHATGPT_REGISTRY_HIGHWATER_RECONCILE", None)

    def tearDown(self):
        m.CONV_MAP_FILE = self._conv
        if self._env is not None:
            os.environ["CHATGPT_REGISTRY_HIGHWATER_RECONCILE"] = self._env
        else:
            os.environ.pop("CHATGPT_REGISTRY_HIGHWATER_RECONCILE", None)
        super().tearDown()

    def _seed(self, ids):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({i: {"account": "acct1", "prompt": None, "ts": "t"} for i in ids}, f)

    def _baseline_ids(self):
        with open(self.baseline, "r", encoding="utf-8") as f:
            return set(json.load(f)["ids"])

    # ---- D2-A 首次初始化 ----
    def test_first_init_uses_real_registry_not_empty(self):
        self._seed(["6afd1001-0000-83ee-8000-000000000001"])
        self.assertFalse(os.path.exists(self.baseline))

        m.record_conv("6afd1002-0000-83ee-8000-000000000002", "acct1", "p.md")

        self.assertTrue(os.path.exists(self.baseline))
        self.assertEqual(
            self._baseline_ids(),
            {"6afd1001-0000-83ee-8000-000000000001",
             "6afd1002-0000-83ee-8000-000000000002"},
        )

    def test_first_init_refuses_empty_registry(self):
        with self.assertRaises(m.RegistryBaselineUnavailable):
            m._registry_guard(self.path, {}, {})
        self.assertFalse(os.path.exists(self.baseline))

    # ---- D2-B 正常比对 ----
    def test_valid_baseline_allows_addition(self):
        self._seed(["6afd2001-0000-83ee-8000-000000000001"])
        m.record_conv("6afd2002-0000-83ee-8000-000000000002", "acct1", "p.md")
        m.record_conv("6afd2003-0000-83ee-8000-000000000003", "acct1", "p.md")
        self.assertEqual(len(m._load_json(self.path, {})), 3)

    # ---- D2-C 基准损坏/不可写 ----
    def test_corrupt_baseline_refuses_write(self):
        self._seed(["6afd3001-0000-83ee-8000-000000000001"])
        with open(self.baseline, "w", encoding="utf-8") as f:
            f.write("{not json")
        with self.assertRaises(m.RegistryBaselineUnavailable):
            m.record_conv("6afd3002-0000-83ee-8000-000000000002", "acct1", "p.md")
        # 注册表未被写入
        self.assertEqual(len(m._load_json(self.path, {})), 1)

    def test_baseline_missing_ids_key_refuses_write(self):
        self._seed(["6afd3003-0000-83ee-8000-000000000001"])
        with open(self.baseline, "w", encoding="utf-8") as f:
            json.dump({"count": 0}, f)
        with self.assertRaises(m.RegistryBaselineUnavailable):
            m.record_conv("6afd3004-0000-83ee-8000-000000000002", "acct1", "p.md")

    def test_unwritable_baseline_refuses_write_before_touching_registry(self):
        self._seed(["6afd3005-0000-83ee-8000-000000000001"])
        m._write_baseline(self.baseline, {"6afd3005-0000-83ee-8000-000000000001"})

        real_probe = m._probe_baseline_writable
        def boom(path):
            raise m.RegistryBaselineUnavailable("simulated unwritable baseline")
        m._probe_baseline_writable = boom
        try:
            with self.assertRaises(m.RegistryBaselineUnavailable):
                m.record_conv("6afd3006-0000-83ee-8000-000000000002", "acct1", "p.md")
        finally:
            m._probe_baseline_writable = real_probe
        self.assertEqual(len(m._load_json(self.path, {})), 1)

    # ---- D2-D 基准领先 ----
    def test_baseline_ahead_refuses_without_reconcile_flag(self):
        self._seed(["6afd4001-0000-83ee-8000-000000000001"])
        m._write_baseline(
            self.baseline,
            {"6afd4001-0000-83ee-8000-000000000001",
             "6afd4099-0000-83ee-8000-000000000099"},   # 磁盘上不存在
        )
        with self.assertRaises(m.RegistryShrinkRefused):
            m.record_conv("6afd4002-0000-83ee-8000-000000000002", "acct1", "p.md")
        self.assertEqual(len(m._load_json(self.path, {})), 1)

    def test_baseline_ahead_recovers_with_reconcile_flag(self):
        self._seed(["6afd4003-0000-83ee-8000-000000000001"])
        m._write_baseline(
            self.baseline,
            {"6afd4003-0000-83ee-8000-000000000001",
             "6afd4098-0000-83ee-8000-000000000098"},
        )
        os.environ["CHATGPT_REGISTRY_HIGHWATER_RECONCILE"] = "1"
        m.record_conv("6afd4004-0000-83ee-8000-000000000004", "acct1", "p.md")
        self.assertEqual(
            self._baseline_ids(),
            {"6afd4003-0000-83ee-8000-000000000001",
             "6afd4004-0000-83ee-8000-000000000004"},
        )

    # ---- 提交顺序：基准永不领先注册表 ----
    def test_baseline_never_leads_registry_on_write_failure(self):
        self._seed(["6afd5001-0000-83ee-8000-000000000001"])
        m._write_baseline(self.baseline, {"6afd5001-0000-83ee-8000-000000000001"})

        real_write = m._atomic_write
        def fail(path, text):
            raise OSError("simulated registry write failure")
        m._atomic_write = fail
        try:
            with self.assertRaises(OSError):
                m.record_conv("6afd5002-0000-83ee-8000-000000000002", "acct1", "p.md")
        finally:
            m._atomic_write = real_write

        # 注册表没写进去，基准也不能包含那条 id
        self.assertEqual(
            self._baseline_ids(), {"6afd5001-0000-83ee-8000-000000000001"}
        )
        self.assertEqual(len(m._load_json(self.path, {})), 1)

class TestRegistryAuditAndReconcileAudit(TmpBase):
    """DECISION-145 Q2/Q3：重建留痕 + 只读 --registry-audit。"""

    def setUp(self):
        super().setUp()
        self._conv = m.CONV_MAP_FILE
        m.CONV_MAP_FILE = os.path.join(self.tmp, "conv-accounts.json")
        self.path = m.CONV_MAP_FILE
        self.baseline = self.path + ".highwater.json"
        self.audit = self.path + ".audit.jsonl"
        self._env = os.environ.pop("CHATGPT_REGISTRY_HIGHWATER_RECONCILE", None)
        self._reason = os.environ.pop("CHATGPT_REGISTRY_RECONCILE_REASON", None)
        m._RECONCILE_CONSUMED.clear()

    def tearDown(self):
        m.CONV_MAP_FILE = self._conv
        for k, v in (("CHATGPT_REGISTRY_HIGHWATER_RECONCILE", self._env),
                     ("CHATGPT_REGISTRY_RECONCILE_REASON", self._reason)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        m._RECONCILE_CONSUMED.clear()
        super().tearDown()

    def _seed(self, ids):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({i: {"account": "acct1", "prompt": None, "ts": "t"} for i in ids}, f)

    def _audit_rows(self):
        with open(self.audit, "r", encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]

    # ---- Q2：重建必须留痕 ----
    def test_reconcile_writes_persistent_audit_with_full_diff(self):
        self._seed(["6afd6001-0000-83ee-8000-000000000001",
                    "6afd6002-0000-83ee-8000-000000000002"])
        m._write_baseline(self.baseline, {"6afd6001-0000-83ee-8000-000000000001",
                                          "6afd6002-0000-83ee-8000-000000000002",
                                          "6afd6003-0000-83ee-8000-000000000003"})
        os.environ["CHATGPT_REGISTRY_HIGHWATER_RECONCILE"] = "1"
        os.environ["CHATGPT_REGISTRY_RECONCILE_REASON"] = "人工核验：确认该 id 属已删会话"

        m.record_conv("6afd6004-0000-83ee-8000-000000000004", "acct1", "p.md")

        rows = self._audit_rows()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["op"], "HIGHWATER_RECONCILE")
        self.assertEqual(r["basis"], "人工核验：确认该 id 属已删会话")
        self.assertEqual(r["lost_ids"], ["6afd6003-0000-83ee-8000-000000000003"])
        self.assertEqual(r["baseline_before"]["count"], 3)
        self.assertTrue(r["baseline_before"]["sha256"])
        # registry 记录的是「重建后将被写入的注册表」：2 条既有 + 本次新增 1 条
        self.assertEqual(r["registry"]["count"], 3)
        self.assertIn("ts_utc", r)
        self.assertIn("git_sha", r)
        self.assertEqual(r["result"], "attempted")

    def test_reconcile_without_reason_still_records_placeholder(self):
        self._seed(["6afd6101-0000-83ee-8000-000000000001"])
        m._write_baseline(self.baseline, {"6afd6101-0000-83ee-8000-000000000001",
                                          "6afd6102-0000-83ee-8000-000000000002"})
        os.environ["CHATGPT_REGISTRY_HIGHWATER_RECONCILE"] = "1"

        m.record_conv("6afd6103-0000-83ee-8000-000000000003", "acct1", "p.md")

        r = self._audit_rows()[0]
        self.assertIn("unspecified", r["basis"])

    def test_reconcile_env_is_one_shot_per_process(self):
        """DECISION-145：不得成为永久宽松模式。"""
        self._seed(["6afd6201-0000-83ee-8000-000000000001"])
        m._write_baseline(self.baseline, {"6afd6201-0000-83ee-8000-000000000001",
                                          "6afd6202-0000-83ee-8000-000000000002"})
        os.environ["CHATGPT_REGISTRY_HIGHWATER_RECONCILE"] = "1"
        m.record_conv("6afd6203-0000-83ee-8000-000000000003", "acct1", "p.md")

        # 第二次再遇到基准领先，env 仍在但授权已消费 → 必须拒绝
        m._write_baseline(self.baseline, {"6afd6201-0000-83ee-8000-000000000001",
                                          "6afd6202-0000-83ee-8000-000000000002",
                                          "6afd6209-0000-83ee-8000-000000000009"})
        with self.assertRaises(m.RegistryShrinkRefused):
            m.record_conv("6afd6204-0000-83ee-8000-000000000004", "acct1", "p.md")

    def test_no_audit_written_when_reconcile_refused(self):
        self._seed(["6afd6301-0000-83ee-8000-000000000001"])
        m._write_baseline(self.baseline, {"6afd6301-0000-83ee-8000-000000000001",
                                          "6afd6302-0000-83ee-8000-000000000002"})
        with self.assertRaises(m.RegistryShrinkRefused):
            m.record_conv("6afd6303-0000-83ee-8000-000000000003", "acct1", "p.md")
        self.assertFalse(os.path.exists(self.audit))

    # ---- Q3：只读审计 ----
    def test_audit_reports_consistent_and_mutates_nothing(self):
        self._seed(["6afd6401-0000-83ee-8000-000000000001"])
        m._write_baseline(self.baseline, {"6afd6401-0000-83ee-8000-000000000001"})
        before = open(self.path, "rb").read()
        b_before = open(self.baseline, "rb").read()

        res = m.registry_audit(self.path)

        self.assertEqual(res["consistency"], "CONSISTENT")
        self.assertEqual(res["mutation"], "NONE")
        self.assertEqual(res["missing_from_registry"], [])
        self.assertEqual(open(self.path, "rb").read(), before)
        self.assertEqual(open(self.baseline, "rb").read(), b_before)

    def test_audit_reports_baseline_ahead_with_full_id_list(self):
        self._seed(["6afd6501-0000-83ee-8000-000000000001"])
        m._write_baseline(self.baseline, {"6afd6501-0000-83ee-8000-000000000001",
                                          "6afd6502-0000-83ee-8000-000000000002",
                                          "6afd6503-0000-83ee-8000-000000000003"})
        res = m.registry_audit(self.path)
        self.assertEqual(res["consistency"], "BASELINE_AHEAD")
        self.assertEqual(res["recovery"], "MANUAL_REVIEW_REQUIRED")
        self.assertEqual(res["missing_from_registry"],
                         ["6afd6502-0000-83ee-8000-000000000002",
                          "6afd6503-0000-83ee-8000-000000000003"])
        # 审计不得自动恢复
        self.assertEqual(len(m._load_json(self.path, {})), 1)
        self.assertEqual(res["mutation"], "NONE")

    def test_audit_reports_missing_baseline(self):
        self._seed(["6afd6601-0000-83ee-8000-000000000001"])
        res = m.registry_audit(self.path)
        self.assertEqual(res["consistency"], "BASELINE_MISSING")
        self.assertFalse(os.path.exists(self.baseline))

    def test_audit_reports_corrupt_baseline(self):
        self._seed(["6afd6701-0000-83ee-8000-000000000001"])
        with open(self.baseline, "w", encoding="utf-8") as f:
            f.write("{not json")
        res = m.registry_audit(self.path)
        self.assertEqual(res["consistency"], "BASELINE_UNREADABLE")
        self.assertTrue(res["baseline_error"])

    def test_audit_reports_unreadable_registry(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("[]")
        res = m.registry_audit(self.path)
        self.assertEqual(res["consistency"], "REGISTRY_UNREADABLE")


if __name__ == "__main__":
    unittest.main()
