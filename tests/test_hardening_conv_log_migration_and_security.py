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


    def test_migration_entry_distinguishes_malformed_from_missing(self):
        """畸形与缺失必须给出不同诊断（Owner §3.3：两种错误必须区分）。"""
        import contextlib
        import io as _io
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-diag")
        rec = {"turn_id": "t-diag", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            m._migrate_pending("t-diag", begin, "abc/../x")
        malformed_msg = buf.getvalue()

        buf2 = _io.StringIO()
        with contextlib.redirect_stdout(buf2):
            m._migrate_pending("t-diag", begin, "")
        missing_msg = buf2.getvalue()

        self.assertIn("畸形", malformed_msg, "畸形身份必须报畸形")
        self.assertIn("缺失", missing_msg, "缺失身份必须报缺失")
        self.assertNotEqual(malformed_msg, missing_msg, "两种错误不得同一句文案")


    def test_log_end_never_deletes_begin_left_in_conversations(self):
        """即使 begin 落在 conversations（非 pending），无 cid 时也不得删它。

        当前调用方走不到这条路径，但「删掉含 prompt 的文件」是不该存在的兜底行为；
        一旦将来有新调用方，删的是整个会话文件。
        """
        cid = "ccc33333-4444-4555-8666-777788889999"
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.conversation_log_path(cid)
        rec = {"turn_id": "t-keep", "phase": "begin", "conv_id": cid,
               "prompt": "不许删我", "prompt_chars": 5, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        class _Api:
            account = "acct1"
            _last_reply_text = None
            reply_source = "api"
        # 目标与落点都为空 → 走无 cid 分支
        m.log_end(_Api(), "t-keep", begin, None, None, None, None, "unavailable")
        self.assertTrue(os.path.exists(begin), "不得删除含 prompt 的 begin 文件")
        rows = m._read_jsonl(begin)
        self.assertEqual(rows[0]["prompt"], "不许删我")


    def test_bidi_embedding_codepoints_rejected_individually(self):
        """U+202A–U+202E 逐个拒绝（逐码点，不是整类 Cf）。"""
        for cp in range(0x202A, 0x202F):
            with self.assertRaises(RuntimeError, msg="U+%04X 应被拒" % cp):
                m.validate_prompt_text("正常正文" + chr(cp) + "后续", "p.md")


    def test_bidi_isolate_codepoints_rejected_individually(self):
        """U+2066–U+2069 逐个拒绝。"""
        for cp in range(0x2066, 0x206A):
            with self.assertRaises(RuntimeError, msg="U+%04X 应被拒" % cp):
                m.validate_prompt_text("正常正文" + chr(cp) + "后续", "p.md")


    def test_benign_format_chars_are_kept(self):
        """ZWSP/ZWNJ/ZWJ/WJ/LRM/RLM/ALM 是正常排版字符，必须放行。"""
        keep = (0x200B, 0x200C, 0x200D, 0x2060, 0x200E, 0x200F, 0x061C)
        for cp in keep:
            m.validate_prompt_text("正常正文" + chr(cp) + "后续", "p.md")


    def test_bidi_error_message_names_codepoint_and_position(self):
        """错误提示必须报出码点与位置，便于定位（Owner 要求错误提示测试）。"""
        text = "前缀" + chr(0x202E) + "后缀"
        try:
            m.validate_prompt_text(text, "p.md")
            self.fail("应当抛出")
        except RuntimeError as e:
            msg = str(e)
            self.assertIn("U+202E", msg, "必须报出具体码点")
            self.assertIn("2", msg, "必须报出位置（0-based 第 2 位）")
            self.assertIn("p.md", msg)


    def test_multilingual_text_with_legit_format_chars_passes(self):
        """多语言正常文本（含 ZWJ 等）必须通过，不能误杀。"""
        samples = [
            "中文正文，含标点。「引号」【方括号】",
            "English body with emoji \U0001F600 and ZWJ \u200d inside",
            "العربية نص عادي",                 # 阿拉伯语
            "עברית טקסט רגיל",                 # 希伯来语
            "ไทย ข้อความปกติ",                 # 泰语
            "日本語のテキスト、改行あり\r\n二行目",
            "# Markdown\n\n- 列表\t`code`\n",
        ]
        for s in samples:
            m.validate_prompt_text(s, "p.md")


    def test_a1_truncated_tail_without_newline_then_append(self):
        """末尾残缺 JSON（无换行）→ 后续追加记录必须可读。"""
        cid = "1111aaaa-bbbb-4ccc-8ddd-eeee00001111"
        p = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write('{"turn_id": "cut", "phase": "end", "reply": "x"}')   # 故意无换行
        m._log_write(p, {"turn_id": "t2", "phase": "begin", "conv_id": cid,
                         "prompt": "关键提示词", "prompt_chars": 5})
        rows = m._read_jsonl(p)
        self.assertTrue(any(r.get("turn_id") == "t2" for r in rows),
                        "追加记录必须可读，不能被拼进残行")
        self.assertEqual([r["prompt"] for r in rows if r.get("turn_id") == "t2"],
                         ["关键提示词"])


    def test_a1_truncated_tail_with_newline_then_append(self):
        """末尾残缺 JSON（有换行）→ 后续追加记录必须可读。"""
        cid = "2222aaaa-bbbb-4ccc-8ddd-eeee00002222"
        p = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write('{"turn_id": "cut2", "phase": "end"' + chr(10))
        m._log_write(p, {"turn_id": "t3", "phase": "begin", "conv_id": cid,
                         "prompt": "第二条", "prompt_chars": 3})
        rows = m._read_jsonl(p)
        self.assertTrue(any(r.get("turn_id") == "t3" for r in rows))


    def test_a1_middle_corrupt_line_does_not_hide_later_rows(self):
        """中间坏行不得让后续有效行消失。"""
        cid = "3333aaaa-bbbb-4ccc-8ddd-eeee00003333"
        p = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": "a", "phase": "begin", "prompt": "A"}) + chr(10))
            f.write("{坏行" + chr(10))
            f.write(json.dumps({"turn_id": "c", "phase": "begin", "prompt": "C"}) + chr(10))
        rows = m._read_jsonl(p)
        self.assertEqual(sorted(r.get("turn_id") for r in rows), ["a", "c"])


    def test_a1_truncated_tail_reported_to_stderr(self):
        """末尾未完成 JSON 必须在 stderr 明确报 truncated tail。"""
        import contextlib
        import io as _io
        cid = "4444aaaa-bbbb-4ccc-8ddd-eeee00004444"
        p = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": "ok", "phase": "begin"}) + chr(10))
            f.write('{"turn_id": "cut')
        buf = _io.StringIO()
        with contextlib.redirect_stderr(buf):
            m._read_jsonl(p)
        self.assertIn("truncated tail", buf.getvalue())


    def test_a2_pending_begin_not_masked_by_conversations_end(self):
        """conversations 只有 end、pending 有 begin+end → prompt 必须可见。"""
        cid = "5555aaaa-bbbb-4ccc-8ddd-eeee00005555"
        tid = "dupA2"
        os.makedirs(m.log_dir(), exist_ok=True)
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        with open(m.conversation_log_path(cid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid,
                                "reply": "回复", "reply_state": "captured",
                                "status": 200}, ensure_ascii=False) + chr(10))
        with open(m.pending_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": "",
                                "prompt": "唯一副本的提示词", "prompt_chars": 8,
                                "status": None, "reply": ""}, ensure_ascii=False) + chr(10))
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": "",
                                "reply": "回复", "reply_state": "captured",
                                "status": 200}, ensure_ascii=False) + chr(10))
        turns = list(m.iter_turns())
        self.assertEqual(len(turns), 1, "同一 turn_id 只输出一轮")
        self.assertEqual(turns[0].get("prompt"), "唯一副本的提示词")
        self.assertEqual(turns[0].get("reply"), "回复")


    def test_a2_order_independent(self):
        """两文件顺序交换，聚合结果必须一致。"""
        for first in ("conv", "pending"):
            cid = ("6666aaaa-bbbb-4ccc-8ddd-eeee0000%s" %
                   ("6666" if first == "conv" else "7777"))
            tid = "dupA2" + first
            os.makedirs(m.log_dir(), exist_ok=True)
            os.makedirs(m.log_pending_dir(), exist_ok=True)
            conv = m.conversation_log_path(cid)
            pend = m.pending_log_path(tid)
            conv_rec = {"turn_id": tid, "phase": "end", "conv_id": cid,
                        "reply": "R", "reply_state": "captured", "status": 200}
            begin_rec = {"turn_id": tid, "phase": "begin", "conv_id": "",
                         "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
            for path, rec in ((conv, conv_rec), (pend, begin_rec)):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + chr(10))
            turns = [t for t in m.iter_turns() if t.get("turn_id") == tid]
            self.assertEqual(len(turns), 1, first)
            self.assertEqual(turns[0].get("prompt"), "P", first)
            self.assertEqual(turns[0].get("reply"), "R", first)


    def test_a2_pending_only_begin_is_unrecorded(self):
        """pending 只有 begin → reply_state 必须是 unrecorded。"""
        tid = "onlyBegin"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        with open(m.pending_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": "",
                                "prompt": "P", "prompt_chars": 1, "status": None,
                                "reply": ""}, ensure_ascii=False) + chr(10))
        turns = [t for t in m.iter_turns() if t.get("turn_id") == tid]
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["reply_state"], "unrecorded")
        self.assertIsNone(turns[0]["status"])


    def test_a2_three_places_same_turn_yields_one(self):
        """同一 turn_id 在三处重复 → 只输出一轮。"""
        cid = "7777aaaa-bbbb-4ccc-8ddd-eeee00007777"
        tid = "triple"
        for d in (m.log_dir(), m.log_pending_dir(), m.log_unassigned_dir()):
            os.makedirs(d, exist_ok=True)
        rec = {"turn_id": tid, "phase": "begin", "conv_id": cid,
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        for path in (m.conversation_log_path(cid), m.pending_log_path(tid),
                     m.unassigned_log_path(tid)):
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + chr(10))
        turns = [t for t in m.iter_turns() if t.get("turn_id") == tid]
        self.assertEqual(len(turns), 1)


    def test_a2_legacy_rows_without_turn_id_not_merged(self):
        """没有 turn_id 的历史记录不得被误合并。"""
        cid = "8888aaaa-bbbb-4ccc-8ddd-eeee00008888"
        p = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            # 真实旧格式单行记录是带 conv_id 的（只是没有 turn_id）
            f.write(json.dumps({"conv_id": cid, "prompt": "旧1", "reply": "r1",
                                "status": 200}, ensure_ascii=False) + chr(10))
            f.write(json.dumps({"conv_id": cid, "prompt": "旧2", "reply": "r2",
                                "status": 200}, ensure_ascii=False) + chr(10))
        turns = list(m.iter_turns(cid))
        self.assertEqual(len(turns), 2, "两条无 turn_id 记录必须各算一轮")
        self.assertEqual({t["prompt"] for t in turns}, {"旧1", "旧2"})


    def test_a4_unreadable_file_does_not_crash_log_list(self):
        """不可读文件不得让 --log-list 崩溃（真正走 CLI 路径）。"""
        import contextlib
        import io as _io
        cid = "9999aaaa-bbbb-4ccc-8ddd-eeee00009999"
        p = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        # 同时放一个正常文件，保证 _turns_in 会被调用到
        with open(m.conversation_log_path("aaaabbbb-cccc-4ddd-8eee-ffff11112222"),
                  "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": "ok1", "phase": "begin",
                                "conv_id": "aaaabbbb-cccc-4ddd-8eee-ffff11112222",
                                "prompt": "P"}, ensure_ascii=False) + chr(10))
        with open(p, "wb") as f:
            f.write(bytes([255, 254]) + b"broken")
        self.assertIsNone(m._read_jsonl(p), "读不出来必须是 None")

        old_argv = list(sys.argv)
        sys.argv = ["chatgpt_send.py", "--log-list"]
        buf = _io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                code = m.main()
        finally:
            sys.argv = old_argv
        self.assertEqual(code, 0, "--log-list 不得因不可读文件崩溃")
        self.assertTrue(buf.getvalue().strip(), "应有输出")


    def test_a4_empty_jsonl_returns_empty(self):
        """空 JSONL 正常返回空结果。"""
        cid = "aaaabbbb-cccc-4ddd-8eee-ffff00001111"
        p = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()
        self.assertEqual(m._read_jsonl(p), [])


    def test_a6_show_finds_pending_by_turn_id(self):
        tid = "locateMe"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        with open(m.pending_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": "",
                                "prompt": "P", "prompt_chars": 1, "status": None,
                                "reply": ""}, ensure_ascii=False) + chr(10))
        turns = list(m.iter_turns(tid))
        self.assertEqual(len(turns), 1, "应能按 turn_id 定位 pending")
        self.assertEqual(turns[0]["prompt"], "P")


    def test_a6_show_finds_unassigned_by_turn_id(self):
        tid = "locateMe2"
        os.makedirs(m.log_unassigned_dir(), exist_ok=True)
        with open(m.unassigned_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": "",
                                "reply": "R", "reply_state": "unavailable",
                                "status": None}, ensure_ascii=False) + chr(10))
        turns = list(m.iter_turns(tid))
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["reply_state"], "unavailable")


    def test_a6_unknown_turn_id_reports_empty(self):
        self.assertEqual(list(m.iter_turns("noSuchTurn")), [])


    def test_a6_malformed_turn_id_no_traversal(self):
        base = os.path.abspath(m.log_unassigned_dir())
        pend = os.path.abspath(m.log_pending_dir())
        for bad in ("../../evil", "../x", "..", "a/b"):
            for path, root in ((m.unassigned_log_path(bad), base),
                               (m.pending_log_path(bad), pend)):
                actual = os.path.abspath(path)
                self.assertEqual(os.path.commonpath([root, actual]), root,
                                 "%r -> %r 逃出日志目录" % (bad, path))



if __name__ == "__main__":
    unittest.main()
