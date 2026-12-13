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


class TestConversationLogMigrationSecurity(TmpBase):
    """会话日志回归（第 2 部分：身份校验、双向控制字符与 A1/A2/A4/A6 恢复）。"""
    def _prompt(self, body, name="p.md"):
        p = os.path.join(self.tmp, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        return p
    def _sse(self, conv_id, reply):
        return "\n".join([
            'data: {"conversation_id": "%s", "message": {"author": {"role": "assistant"},'
            ' "content": {"parts": ["%s"]}}}' % (conv_id, reply),
            "data: [DONE]",
        ])

    def test_verify_catches_silent_corruption_during_write(self):
        """回读必须能发现"写进去的内容被悄悄改坏"——这是校验层的独立职责。

        前置的冲突检查只比对迁移前的内容；若写入环节本身损坏，只有回读校验能抓。
        """
        cid = "88889999-aaaa-4bbb-8ccc-ddddeeeeffff"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-corrupt")
        rec = {"turn_id": "t-corrupt", "phase": "begin", "conv_id": "",
               "prompt": "原始正文", "prompt_chars": 4, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        real = m._log_write
        def corrupt(path, record):
            bad = dict(record)
            if bad.get("phase") == "begin" and "prompt" in bad:
                bad["prompt"] = "被写坏的正文"      # 静默篡改，不抛错
            return real(path, bad)
        m._log_write = corrupt
        try:
            out = m._migrate_pending("t-corrupt", begin, cid)
        finally:
            m._log_write = real
        self.assertIsNone(out, "回读必须发现内容不一致")
        self.assertTrue(os.path.exists(begin), "内容不一致时 pending 必须保留")
    def test_verify_catches_conflicting_duplicates_when_source_matches_one(self):
        """目标有同键冲突，且 source 正好等于其中一条 → 冲突检查放行，回读必须拦下。"""
        cid = "9999aaaa-bbbb-4ccc-8ddd-eeeeffff0000"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-dup3")
        rec = {"turn_id": "t-dup3", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            # 三行同键：首行与末行都等于 source，中间夹一条坏值。
            #  - 前置冲突检查取**末行**（dict 覆盖）= source → 放行
            #  - 回读的 payload 校验取**首行**（setdefault）= source → 放行
            #  - 只有"重复键内部一致性检查"能发现中间那条坏值
            f.write(json.dumps(dict(rec, conv_id=cid), ensure_ascii=False) + "\n")
            f.write(json.dumps(dict(rec, conv_id=cid, prompt="中间的坏值"), ensure_ascii=False) + "\n")
            f.write(json.dumps(dict(rec, conv_id=cid), ensure_ascii=False) + "\n")
        out = m._migrate_pending("t-dup3", begin, cid)
        self.assertIsNone(out, "目标存在互相冲突的重复键，不得删 pending")
        self.assertTrue(os.path.exists(begin))
    def test_same_key_same_payload_different_conv_id_rejected(self):
        """同 turn_id + 同 payload 但 conv_id 不同：不得当成一致（R378-01 核心）。"""
        cid = "aaaabbbb-1111-4222-8333-444455556666"
        other = "ccccdddd-2222-4333-8444-555566667777"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-idconf")
        rec = {"turn_id": "t-idconf", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        # 目标里已有同键、同 payload，但归属另一个会话
        with open(target, "w", encoding="utf-8") as f:
            f.write(json.dumps(dict(rec, conv_id=other), ensure_ascii=False) + "\n")
        out = m._migrate_pending("t-idconf", begin, cid)
        self.assertIsNone(out, "conv_id 不符必须拒绝，不能凭 payload 相同就认作一致")
        self.assertTrue(os.path.exists(begin), "pending 必须保留")
    def test_target_conv_id_mismatch_rejected(self):
        """目标记录的 conv_id 必须是本次迁移的预期 id。"""
        cid = "bbbbcccc-3333-4444-8555-666677778888"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-idmis")
        rec = {"turn_id": "t-idmis", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            # 内容完全相同，但挂在错误的会话下
            f.write(json.dumps(dict(rec, conv_id="dddddddd-4444-4555-8666-777788889999"),
                               ensure_ascii=False) + "\n")
        self.assertIsNone(m._migrate_pending("t-idmis", begin, cid))
        self.assertTrue(os.path.exists(begin))
    def test_legacy_empty_conv_id_cannot_satisfy_migrated_source_identity(self):
        """空 conv_id 的历史记录不得作为本次迁移的凭据（R379 唯一阻断）。

        构造：target 同键、同 payload、但 conv_id 为空。
        内容完全一致，只有身份缺失——必须拒绝。
        """
        cid = "11112222-3333-4444-8555-666677778888"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-emptyid")
        rec = {"turn_id": "t-emptyid", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            # 同键、同 payload，但没有身份
            f.write(json.dumps(dict(rec, conv_id=""), ensure_ascii=False) + "\n")
        out = m._migrate_pending("t-emptyid", begin, cid)
        self.assertIsNone(out, "空 conv_id 不得冒充迁移凭据")
        self.assertTrue(os.path.exists(begin), "pending 必须保留")
    def test_empty_and_correct_id_both_present_prefers_correct(self):
        """同键既有空身份记录、也有带正确 cid 的记录 → 应选中正确的那条并成功。"""
        cid = "22223333-4444-4555-8666-777788889999"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-mixed")
        rec = {"turn_id": "t-mixed", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(json.dumps(dict(rec, conv_id=""), ensure_ascii=False) + "\n")   # 空身份在前
            f.write(json.dumps(dict(rec, conv_id=cid), ensure_ascii=False) + "\n")  # 正确身份在后
        out = m._migrate_pending("t-mixed", begin, cid)
        self.assertIsNotNone(out, "有正确 cid 的记录时应成功，不能被前面的空身份记录挡住")
        self.assertFalse(os.path.exists(begin), "成功后应清理 pending")
    def test_duplicate_order_reversal_consistent(self):
        """同键记录顺序反转，结果必须一致（不得依赖遍历顺序）。"""
        for order in ("empty_first", "correct_first"):
            cid = ("33334444-5555-4666-8777-88889999000%d" % (0 if order == "empty_first" else 1))
            os.makedirs(m.log_pending_dir(), exist_ok=True)
            os.makedirs(m.log_dir(), exist_ok=True)
            tid = "t-order-" + order
            begin = m.pending_log_path(tid)
            rec = {"turn_id": tid, "phase": "begin", "conv_id": "",
                   "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
            with open(begin, "w", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            target = m.conversation_log_path(cid)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            rows = [dict(rec, conv_id=""), dict(rec, conv_id=cid)]
            if order == "correct_first":
                rows.reverse()
            with open(target, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            out = m._migrate_pending(tid, begin, cid)
            self.assertIsNotNone(out, "顺序不应影响结果：%s" % order)
    def test_new_chat_live_tail_failure_preserves_prompt(self):
        """新会话投递异常时，begin+end 必须同留在 pending，prompt 原文可读。

        这是 R381 确认的生产缺陷：旧实现把 end 写进 unassigned、再删掉 begin
        （唯一一份 prompt），多轮提示词已因此永久丢失（见 docs/incidents/）。
        """
        prompt = "这段提示词绝不能丢"
        api = FakeAPI(os.path.join(self.tmp, "auth"))
        # 新会话路径不走 live_tail；用 requirements 失败注入真实的投递中断
        api.requirements = lambda: (_ for _ in ()).throw(
            RuntimeError("模拟 PoW/requirements 中断"))

        with self.assertRaises(RuntimeError):
            m.send_prompt(api, None, self._prompt(prompt), new_chat=True)

        self.assertEqual(
            api.last_send_certainty,
            "NOT_SUBMITTED",
            "requirements failure happens before conversation POST",
        )

        pend = [n for n in os.listdir(m.log_pending_dir()) if n.endswith(".jsonl")]
        self.assertEqual(len(pend), 1, "整轮必须留在 pending")
        begin_path = os.path.join(m.log_pending_dir(), pend[0])
        rows = m._read_jsonl(begin_path)
        self.assertEqual([r["phase"] for r in rows], ["begin", "end"])
        self.assertEqual(rows[0]["prompt"], prompt, "prompt 必须原文完整")
        self.assertEqual(rows[1]["reply_state"], "unavailable")
        self.assertEqual(rows[1]["conv_id"], "", "无 cid 时不得编造身份")
        self.assertTrue(os.path.exists(begin_path), "begin 不得被删")
        un = []
        try:
            un = [n for n in os.listdir(m.log_unassigned_dir()) if n.endswith(".jsonl")]
        except OSError:
            pass
        self.assertEqual(un, [], "不得再产生只有 end 的 unassigned 空壳")
    def test_missing_requirements_token_is_not_submitted(self):
        for upstream_status, expected_status in ((200, 0), (429, 429)):
            with self.subTest(upstream_status=upstream_status):
                api = FakeAPI(os.path.join(self.tmp, "auth"))
                api.requirements = lambda: (None, None)
                api.classify_failure = lambda status, body: "ratelimit" if status == 429 else "other"
                api._retry_after = lambda *args: 0
                api.last_status = upstream_status
                api.last_body = '{"detail":"rate"}' if upstream_status == 429 else "{}"

                status, path, conv = m.send_prompt(
                    api, None, self._prompt("requirements token missing"), new_chat=True
                )

                self.assertEqual((status, path, conv), (expected_status, None, None))
                self.assertEqual(api.last_send_certainty, "NOT_SUBMITTED")
                self.assertEqual(api.last_send_stage, "requirements")
                self.assertEqual(api.sent, [], "conversation POST must not run without requirements token")
    def test_end_append_failure_keeps_prompt(self):
        """end 追加进 pending 失败时，原 begin 仍必须存在、prompt 可读。"""
        prompt = "追加失败也不许丢"
        api = FakeAPI(os.path.join(self.tmp, "auth"))
        api.requirements = lambda: (_ for _ in ()).throw(RuntimeError("中断"))

        real = m._log_write
        def fail_end(path, record):
            if record.get("phase") == "end":
                raise OSError("模拟 end 写失败")
            return real(path, record)
        m._log_write = fail_end
        try:
            with self.assertRaises(Exception):
                m.send_prompt(api, None, self._prompt(prompt), new_chat=True)
        finally:
            m._log_write = real

        pend = [n for n in os.listdir(m.log_pending_dir()) if n.endswith(".jsonl")]
        self.assertEqual(len(pend), 1)
        rows = m._read_jsonl(os.path.join(m.log_pending_dir(), pend[0]))
        self.assertEqual([r["phase"] for r in rows], ["begin"], "只有 begin 也合法")
        self.assertEqual(rows[0]["prompt"], prompt, "prompt 必须还在")
    def test_existing_conv_failure_keeps_identity_behavior(self):
        """已有会话投递异常：仍按目标 cid 归属，不进 pending（行为不变）。"""
        cid = "aaa11111-2222-4333-8444-555566667777"
        api = FakeAPI(os.path.join(self.tmp, "auth"))
        def boom(*a, **k):
            raise RuntimeError("中断")
        api.live_tail = boom
        with self.assertRaises(RuntimeError):
            m.send_prompt(api, cid, self._prompt("既有会话"))
        recs = list(m.iter_turns(cid))
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["conv_id"], cid)
        self.assertEqual(recs[0]["reply_state"], "unavailable")
        self.assertEqual(recs[0]["prompt"], "既有会话")
    def test_safe_conv_id_three_states(self):
        """""=历史缺失 / 原值=合法 / None=畸形，三者必须可区分（R382-01 严格 UUID）。"""
        self.assertEqual(m._safe_conv_id(None), "")
        self.assertEqual(m._safe_conv_id(""), "")
        good = "9f8e7d6c-1111-4222-8333-444455556666"
        self.assertEqual(m._safe_conv_id(good), good)
        # 必须是规范的小写、带连字符 UUID
        self.assertIsNone(m._safe_conv_id(good.upper()), "大写 UUID 不是可信身份")
        self.assertIsNone(m._safe_conv_id(good.replace("-", "")), "无连字符不是 UUID")
        self.assertIsNone(m._safe_conv_id("abc"), "宽松标签不是会话身份")
        for bad in ("abc/../x", "a" * 200, "   ", "../evil", "a b"):
            self.assertIsNone(m._safe_conv_id(bad), bad)
        for bad in (123, [], {}, True):
            self.assertIsNone(m._safe_conv_id(bad), bad)
    def test_log_files_malformed_id_has_no_path_traversal(self):
        """畸形 id 的只读查找必须落在 unassigned 目录内（R382-02）。"""
        base = os.path.abspath(m.log_unassigned_dir())
        os.makedirs(m.log_unassigned_dir(), exist_ok=True)
        pend = os.path.abspath(m.log_pending_dir())
        for bad in ("../../evil", "../x", "a/b", "..", "x" * 300):
            for path, root in ((m.unassigned_log_path(bad), base),
                               (m.pending_log_path(bad), pend)):
                actual = os.path.abspath(path)
                self.assertEqual(os.path.commonpath([root, actual]), root,
                                 "畸形 id 不得逃出日志目录：%r -> %r" % (bad, path))
                self.assertNotIn("..", actual)
    def test_malformed_conv_id_rejected_at_migration_entry(self):
        """畸形 cid 进迁移入口必须立即拒绝，不能当历史空值。"""
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-mal")
        rec = {"turn_id": "t-mal", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.assertIsNone(m._migrate_pending("t-mal", begin, "abc/../x"))
        self.assertTrue(os.path.exists(begin), "畸形 id 不许动 pending")
    def test_malformed_identity_in_target_record_rejected(self):
        """目标记录身份畸形 → 拒绝迁移（不能当历史空值放行）。"""
        cid = "bbb22222-3333-4444-8555-666677778888"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-mal2")
        rec = {"turn_id": "t-mal2", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(json.dumps(dict(rec, conv_id="abc/../x"), ensure_ascii=False) + "\n")
        self.assertIsNone(m._migrate_pending("t-mal2", begin, cid))
        self.assertTrue(os.path.exists(begin))



if __name__ == "__main__":
    unittest.main()
