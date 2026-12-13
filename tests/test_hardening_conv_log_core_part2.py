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


class TestConversationLogCorePart2(TmpBase):
    """会话日志回归（第 1 部分：基础留存、P1 通道与 pending 迁移）。"""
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

    def test_p1_main_flow_takes_baseline_before_send(self):
        """P1 主流程必须在 fill/发送**之前**取基线，且判定要经过 reply_after。

        否则「取最后一条 assistant」的归属错误会在真实流程里复活——
        单测 reply_after 挡不住，因为漏的是调用点。
        """
        src = _read(os.path.join(HERE, "..", "scripts", "continue_full.py"))
        i_base = src.index("baseline = reply_snapshot(c)")
        i_send = src.index('print("send:", c.evaluate(JS_SEND)')
        self.assertLess(i_base, i_send, "基线必须在发送之前取")

        # 不能再有无基线的直接判定（旧写法：captured if rp else empty）
        self.assertNotIn('"captured" if rp else "empty"', src,
                         "必须用 reply_after 判定，不能按非空就 captured")
        self.assertIn("reply_after(c, baseline)", src, "判定必须传入基线")
        self.assertNotIn("last_reply_text(c)", src, "旧的取最后一条写法必须消失")
    def test_pending_never_deleted_when_unreadable(self):
        """pending 读不出来时绝不能删——那是唯一副本。"""
        cid = "11112222-3333-4444-8555-666677778888"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-read-fail")
        with open(begin, "wb") as f:
            f.write(bytes([255, 254]) + b" not utf8 at all")   # 非法 UTF-8，读必失败
        m._migrate_pending("t-read-fail", begin, cid)
        self.assertTrue(os.path.exists(begin), "读失败必须保留 pending")
    def test_migration_conflict_returns_none(self):
        """冲突时返回 None，让调用方知道迁移未完成（不能返回看似成功的 target）。"""
        cid = "22223333-4444-4555-8666-777788889999"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-conflict")
        a = {"turn_id": "t-conflict", "phase": "begin", "conv_id": "",
             "prompt": "A 版本", "prompt_chars": 4, "status": None, "reply": ""}
        b = dict(a, prompt="B 版本")
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(a, ensure_ascii=False) + "\n")
            f.write(json.dumps(b, ensure_ascii=False) + "\n")
        self.assertIsNone(m._migrate_pending("t-conflict", begin, cid))
        self.assertTrue(os.path.exists(begin))
    def test_begin_migrated_before_end_written(self):
        """新会话：必须先迁 begin，再写 end，避免崩溃后同一轮被拆成两半。"""
        real = "33334444-5555-4666-8777-888899990000"
        api = FakeAPI(os.path.join(self.tmp, "auth"),
                      sse=self._sse(real, "回复内容"))
        m.send_prompt(api, None, self._prompt("新会话"), new_chat=True)
        path = m.conversation_log_path(real)
        phases = [r.get("phase") for r in m._read_jsonl(path)]
        self.assertEqual(phases, ["begin", "end"], "目标文件里 begin 必须在 end 之前")
        self.assertFalse(os.path.exists(m.pending_log_path("x")), "不应残留暂存")
        self.assertEqual(len(list(m.iter_turns(real))), 1)
    def test_migration_failure_never_writes_end_alone(self):
        """迁移失败时不得只写 end——那会造出「有 end 无 begin」的残轮。"""
        cid = "44445555-6666-4777-8888-999900001111"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-half")
        a = {"turn_id": "t-half", "phase": "begin", "conv_id": "",
             "prompt": "A", "prompt_chars": 1, "status": None, "reply": ""}
        b = dict(a, prompt="B")          # 同键冲突 → 迁移必然返回 None
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(a, ensure_ascii=False) + "\n")
            f.write(json.dumps(b, ensure_ascii=False) + "\n")

        class _Api:
            account = "acct1"
            _last_reply_text = None
            reply_source = "api"
        m.log_end(_Api(), "t-half", begin, None, cid, 200, None, "captured")

        target = m.conversation_log_path(cid)
        phases = [r.get("phase") for r in m._read_jsonl(target)]
        self.assertNotIn("end", phases, "迁移失败时目标里绝不能单独出现 end")
        self.assertTrue(os.path.exists(begin), "begin 与 end 都应留在 pending")
    def test_crash_after_begin_written_before_pending_deleted(self):
        """begin 已进目标、pending 还没删时崩溃：重试必须补齐且不重复。"""
        cid = "aaaabbbb-cccc-4ddd-8eee-ffff00001111"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-crash1")
        rows = [
            {"turn_id": "t-crash1", "phase": "begin", "conv_id": "", "prompt": "P",
             "prompt_chars": 1, "status": None, "reply": ""},
            {"turn_id": "t-crash1", "phase": "end", "conv_id": "", "reply": "R",
             "reply_chars": 1, "reply_state": "captured", "status": 200},
        ]
        with open(begin, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            # 真实迁移写入时会把 conv_id 改写成目标会话 id，预置数据必须一致，
            # 否则模拟的就不是"begin 已进目标"这个状态（R378-01 会正确拒绝）。
            f.write(json.dumps(dict(rows[0], conv_id=cid), ensure_ascii=False) + "\n")

        m._migrate_pending("t-crash1", begin, cid)   # 模拟恢复
        got = m._read_jsonl(target)
        self.assertEqual([r.get("phase") for r in got], ["begin", "end"])
        self.assertFalse(os.path.exists(begin), "补齐后才删 pending")
    def test_end_write_fails_pending_retained(self):
        """end 写入 pending 失败时不得删除任何东西，且不能留下半轮。"""
        cid = "bbbbcccc-dddd-4eee-8fff-000011112222"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-crash2")
        rec = {"turn_id": "t-crash2", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        real = m._log_write
        def boom(path, record):
            if record.get("phase") == "end":
                raise OSError("模拟 end 写失败")
            return real(path, record)
        m._log_write = boom
        try:
            class _A:
                account = "acct1"
                _last_reply_text = None
                reply_source = "api"
            out = m.log_end(_A(), "t-crash2", begin, None, cid, 200, None, "captured")
        finally:
            m._log_write = real
        self.assertIsNone(out, "end 写不进 pending 时必须报未完成")
        self.assertTrue(os.path.exists(begin), "pending 必须保留")
        self.assertFalse(os.path.exists(m.conversation_log_path(cid)),
                         "不得在目标里留下任何残缺行")
    def test_target_unicode_error_keeps_pending(self):
        """target 编码坏（读不出来）时必须中止迁移并保留 pending（R376-04）。"""
        cid = "ccccdddd-eeee-4fff-8000-111122223333"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-crash3")
        rec = {"turn_id": "t-crash3", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            f.write(bytes([255, 254]) + b"broken")
        self.assertIsNone(m._migrate_pending("t-crash3", begin, cid))
        self.assertTrue(os.path.exists(begin), "target 读不出来时 pending 必须保留")
    def test_pending_unicode_error_keeps_pending(self):
        """pending 编码坏时必须保留（已覆盖，这里钉住返回 None）。"""
        cid = "ddddeeee-ffff-4000-8111-222233334444"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-crash4")
        with open(begin, "wb") as f:
            f.write(bytes([255, 254]) + b"broken")
        self.assertIsNone(m._migrate_pending("t-crash4", begin, cid))
        self.assertTrue(os.path.exists(begin))
    def test_long_body_with_error_word_is_not_error(self):
        """500 字正文里提到"网络错误"（在讨论它）不算错误。"""
        p1 = _load_p1()
        body = ("网络错误" * 100) + "这一段是在讨论该错误，不是真的出错"
        c = _FakeCdp([], frames=[
            {"count": 4, "last": body, "streaming": False, "hasError": False},
            {"count": 4, "last": body, "streaming": False, "hasError": False},
        ])
        text, state = p1.reply_after(c, {"count": 3, "last": "旧", "streaming": False,
                                       "hasError": False}, settle_tries=2, settle_gap=0)
        self.assertEqual(state, "captured", "长正文不应因含错误词被判错")
    def test_structural_error_with_long_body_is_error(self):
        """长正文 + 真实结构性错误：不得因正文长而漏判（R376-01 反例）。"""
        p1 = _load_p1()
        c = _FakeCdp([], frames=[
            {"count": 4, "last": "很长很长的正文" * 50, "streaming": False,
             "alert_text": "Something went wrong"},
        ])
        text, state = p1.reply_after(c, {"count": 3, "last": "旧", "streaming": False,
                                       "hasError": False}, settle_tries=3, settle_gap=0)
        self.assertEqual(state, "partial", "结构性错误不得被长正文屏蔽")
    def test_no_new_message_ever_returns_unavailable(self):
        """连续采样始终没有新增消息：必须 unavailable，且不能 NameError（R376-02）。"""
        p1 = _load_p1()
        c = _FakeCdp([3])        # 条数一直是基线
        text, state = p1.reply_after(c, {"count": 3, "last": "旧", "streaming": False,
                                       "hasError": False}, settle_tries=3, settle_gap=0)
        self.assertIsNone(text)
        self.assertEqual(state, "unavailable")
    def test_unreadable_target_gets_no_appended_bytes(self):
        """target 读不出来时绝不能往里追加——那会把坏文件进一步弄乱（R376-04）。"""
        cid = "11113333-2222-4444-8555-666677778888"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-ro")
        rec = {"turn_id": "t-ro", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        bad = bytes([255, 254]) + b"broken"
        with open(target, "wb") as f:
            f.write(bad)
        m._migrate_pending("t-ro", begin, cid)
        with open(target, "rb") as f:
            after = f.read()
        self.assertEqual(after, bad, "读不出来时不得追加任何字节")
    def test_silently_lost_write_keeps_pending(self):
        """end 写入静默丢失（不抛错但不落盘）：回读校验必须挡住，pending 保留。"""
        cid = "22224444-3333-4555-8666-777788889999"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.log_pending_dir() + "/t-lost"
        begin = m.pending_log_path("t-lost")
        rows = [
            {"turn_id": "t-lost", "phase": "begin", "conv_id": "", "prompt": "P",
             "prompt_chars": 1, "status": None, "reply": ""},
            {"turn_id": "t-lost", "phase": "end", "conv_id": "", "reply": "R",
             "reply_chars": 1, "reply_state": "captured", "status": 200},
        ]
        with open(begin, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        real = m._log_write
        def swallow(path, record):
            if record.get("phase") == "end" and path != begin:
                return path      # 静默不写：既不抛错也不落盘
            return real(path, record)
        m._log_write = swallow
        try:
            out = m._migrate_pending("t-lost", begin, cid)
        finally:
            m._log_write = real
        self.assertIsNone(out, "回读发现缺行时必须报未完成")
        self.assertTrue(os.path.exists(begin), "end 没真正落盘时 pending 必须保留")
    def test_judge_error_structural_independent_of_length(self):
        """结构性错误不受正文长度影响（R376-01 的核心反例）。"""
        p1 = _load_p1()
        long_body = "很长正文" * 200
        has, struct, text = p1.judge_error(long_body, "Something went wrong")
        self.assertTrue(has, "长正文必须不能屏蔽结构性错误")
        self.assertTrue(struct)
    def test_judge_error_long_body_mentioning_error_is_not_error(self):
        """长正文里提到"网络错误"（在讨论它）不算错。"""
        p1 = _load_p1()
        body = ("网络错误" * 5) + "这一段是在讨论该错误，并不是真的出错，请继续"
        has, struct, _text = p1.judge_error(body, "")
        self.assertFalse(has, "长正文提及错误词不得判错")
        self.assertFalse(struct)
    def test_judge_error_short_error_sentence_is_error(self):
        """整条正文就是一句错误提示 → 判错。"""
        p1 = _load_p1()
        has, _s, text = p1.judge_error("Something went wrong.", "")
        self.assertTrue(has)
        self.assertTrue(text)
    def test_judge_error_clean_reply_is_clean(self):
        """正常回复不误判。"""
        p1 = _load_p1()
        has, struct, text = p1.judge_error("这是正常回复", "")
        self.assertFalse(has)
        self.assertFalse(struct)
        self.assertFalse(text)



if __name__ == "__main__":
    unittest.main()
