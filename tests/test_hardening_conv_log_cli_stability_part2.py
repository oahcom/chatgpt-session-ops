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


class TestConversationLogCliAndStabilityPart2(TmpBase):
    """会话日志回归（第 3 部分：CLI 检索、稳定性与迁移幂等）。"""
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
    def _run_p1_main(self, log_end_impl, argv=None):
        """用假 CDP 跑 continue_full.main()，返回退出码。"""
        import contextlib
        import io as _io
        import types

        p1 = _load_p1()
        fake = _FakeCdpForMain()
        orig_client = p1.CDPClient
        orig_log_end = p1._cs.log_end
        orig_sleep = p1.time.sleep
        p1.CDPClient = lambda *a, **k: fake
        p1._cs.log_end = log_end_impl
        p1.time.sleep = lambda *_a, **_k: None
        old_argv = list(sys.argv)
        sys.argv = ["continue_full.py"] + (argv or [
            "9f8e7d6c-1111-4222-8333-444455556666", self._prompt("P1 正文")])
        buf = _io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                code = p1.main()
        finally:
            p1.CDPClient = orig_client
            p1._cs.log_end = orig_log_end
            p1.time.sleep = orig_sleep
            sys.argv = old_argv
        return code
    def _cli(self, *args):
        import contextlib
        import io as _io
        old_argv = list(sys.argv)
        sys.argv = ["chatgpt_send.py"] + list(args)
        out = _io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = m.main()
        finally:
            sys.argv = old_argv
        return code, out.getvalue()

    def test_migration_verify_rejects_conflicting_duplicate_keys(self):
        """目标里同一键出现两条且内容不同：拒绝迁移、保留 pending。"""
        cid = "66667777-8888-4999-8aaa-bbbbccccdddd"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-dup2")
        rec = {"turn_id": "t-dup2", "phase": "begin", "conv_id": "",
               "prompt": "P", "prompt_chars": 1, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(json.dumps(dict(rec, conv_id=cid, prompt="A"), ensure_ascii=False) + "\n")
            f.write(json.dumps(dict(rec, conv_id=cid, prompt="B"), ensure_ascii=False) + "\n")
        self.assertIsNone(m._migrate_pending("t-dup2", begin, cid))
        self.assertTrue(os.path.exists(begin))
    def test_validate_prompt_rejects_nul(self):
        """8141 个 NUL 必须被拒——这是真实事故（10:26 写入崩溃）。"""
        with self.assertRaises(RuntimeError):
            m.validate_prompt_text(chr(0) * 8141, "p.md")
    def test_validate_prompt_rejects_single_nul_in_body(self):
        """正常正文里混一个 NUL 同样可疑，必须拒。"""
        with self.assertRaises(RuntimeError):
            m.validate_prompt_text("正常正文" + chr(0) + "继续", "p.md")
    def test_validate_prompt_rejects_control_chars(self):
        """除 CR/LF/TAB 外的 Cc 控制字符一律拒。"""
        with self.assertRaises(RuntimeError):
            m.validate_prompt_text("正文" + chr(7) + "响铃", "p.md")
    def test_validate_prompt_rejects_whitespace_only(self):
        """纯空白/换行没有可见正文，必须拒。"""
        with self.assertRaises(RuntimeError):
            m.validate_prompt_text("   \n\n \t \n", "p.md")
    def test_validate_prompt_accepts_normal_text(self):
        """正常中文/英文 Markdown（含 Tab、CRLF）必须通过。"""
        m.validate_prompt_text("# 标题\n\n正文 with tab\tand CRLF\r\n", "p.md")
        m.validate_prompt_text("English markdown body", "p.md")
    def test_nul_prompt_creates_no_begin_record(self):
        """校验失败时不得留下 begin——那一轮根本没发生。"""
        cid = "77778888-9999-4aaa-8bbb-ccccddddeeee"
        pf = os.path.join(self.tmp, "nul.md")
        with open(pf, "wb") as f:
            f.write(bytes([0]) * 100)
        api = FakeAPI(os.path.join(self.tmp, "auth"), sse=self._sse(cid, "x"))
        with self.assertRaises(RuntimeError):
            m.send_prompt(api, cid, pf)
        self.assertEqual(api.sent, [], "校验失败绝不能发送")
        self.assertEqual(list(m.iter_turns(cid)), [], "校验失败不得留下 begin")
        pend = []
        try:
            pend = [n for n in os.listdir(m.log_pending_dir()) if n.endswith(".jsonl")]
        except OSError:
            pass
        self.assertEqual(pend, [], "也不得留下 pending")
    def test_p1_new_node_without_streaming_flag_not_captured(self):
        """新增节点刚出现、streaming 恰好为 false，但正文还在变 → 不得 captured。

        这是 R375-01 的核心：单次 streaming=False 不足以证明完成。
        """
        p1 = _load_p1()
        c = _FakeCdp([], frames=[
            {"count": 4, "last": "第一稿", "streaming": False, "hasError": False},
            {"count": 4, "last": "第一稿还在长", "streaming": False, "hasError": False},
        ])
        text, state = p1.reply_after(c, {"count": 3, "last": "旧", "streaming": False,
                                       "hasError": False}, settle_tries=2, settle_gap=0)
        self.assertEqual(state, "partial", "正文仍在变，不能算完成")
        self.assertEqual(text, "第一稿还在长")
    def test_p1_stable_twice_is_captured(self):
        """连续两次采样正文一致且 streaming=false → 才允许 captured。"""
        p1 = _load_p1()
        c = _FakeCdp([], frames=[
            {"count": 4, "last": "定稿", "streaming": False, "hasError": False},
            {"count": 4, "last": "定稿", "streaming": False, "hasError": False},
        ])
        text, state = p1.reply_after(c, {"count": 3, "last": "旧", "streaming": False,
                                       "hasError": False}, settle_tries=2, settle_gap=0)
        self.assertEqual((text, state), ("定稿", "captured"))
    def test_p1_timeout_without_stability_is_partial(self):
        """超时仍不稳定 → partial，绝不升级为 captured。"""
        p1 = _load_p1()
        frames = [{"count": 4, "last": "字数%d" % i, "streaming": False,
                   "hasError": False} for i in range(6)]
        c = _FakeCdp([], frames=frames)
        text, state = p1.reply_after(c, {"count": 3, "last": "旧", "streaming": False,
                                       "hasError": False}, settle_tries=4, settle_gap=0)
        self.assertEqual(state, "partial")
    def test_p1_error_page_not_captured(self):
        """页面明确报错时，即使正文稳定也不得报 captured。"""
        p1 = _load_p1()
        c = _FakeCdp([], frames=[
            {"count": 4, "last": "部分内容", "streaming": False,
             "alert_text": "Something went wrong"},
            {"count": 4, "last": "部分内容", "streaming": False,
             "alert_text": "Something went wrong"},
        ])
        text, state = p1.reply_after(c, {"count": 3, "last": "旧", "streaming": False,
                                       "hasError": False}, settle_tries=2, settle_gap=0)
        self.assertEqual(state, "partial", "报错页面不得冒充正常完成")
        self.assertEqual(text, "部分内容")
    def test_migration_batch_internal_duplicate_not_written_twice(self):
        """源文件里同键记录出现两次，目标文件只能有一份。"""
        cid = "dddddddd-eeee-4fff-8000-111111111111"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-3")
        rec = {"turn_id": "t-3", "phase": "begin", "conv_id": "",
               "prompt": "同一条", "prompt_chars": 3, "status": None, "reply": ""}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")   # 重复
        m._migrate_pending("t-3", begin, cid)
        got = m._read_jsonl(m.conversation_log_path(cid))
        self.assertEqual(len(got), 1, "批次内部重复键必须去重")
    def test_migration_conflicting_duplicate_keeps_pending(self):
        """同键但内容冲突：不得静默挑一条，必须保留 pending。"""
        cid = "eeeeeeee-ffff-4000-8111-222222222222"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-4")
        a = {"turn_id": "t-4", "phase": "begin", "conv_id": "",
             "prompt": "版本A", "prompt_chars": 3, "status": None, "reply": ""}
        b = dict(a, prompt="版本B")
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(a, ensure_ascii=False) + "\n")
            f.write(json.dumps(b, ensure_ascii=False) + "\n")
        m._migrate_pending("t-4", begin, cid)
        self.assertTrue(os.path.exists(begin), "冲突时必须保留 pending")
        got = m._read_jsonl(m.conversation_log_path(cid))
        self.assertEqual(len(got), 1, "只写入第一条，不静默追加冲突版本")
    def test_migration_registers_after_successful_write(self):
        """写成功后必须登记，否则同批次后续同键仍会重复写。"""
        cid = "ffffffff-0000-4111-8222-333333333333"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-5")
        rows = [
            {"turn_id": "t-5", "phase": "begin", "conv_id": "", "prompt": "P",
             "prompt_chars": 1, "status": None, "reply": ""},
            {"turn_id": "t-5", "phase": "begin", "conv_id": "", "prompt": "P",
             "prompt_chars": 1, "status": None, "reply": ""},
            {"turn_id": "t-5", "phase": "end", "conv_id": "", "reply": "R",
             "reply_chars": 1, "reply_state": "captured", "status": 200},
        ]
        with open(begin, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        m._migrate_pending("t-5", begin, cid)
        got = m._read_jsonl(m.conversation_log_path(cid))
        phases = [r.get("phase") for r in got]
        self.assertEqual(phases, ["begin", "end"], "begin 只有一份，end 也在")
    def test_pending_migration_is_idempotent(self):
        """迁移重复执行不得产生两份记录（崩溃后重试必须安全）。"""
        cid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-1")
        rec = {"turn_id": "t-1", "phase": "begin", "conv_id": "",
               "prompt": "提示词", "prompt_chars": 3, "status": None,
               "reply": "", "reply_state": "unrecorded"}
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        m._migrate_pending("t-1", begin, cid)
        self.assertEqual(len(m._read_jsonl(m.conversation_log_path(cid))), 1)

        # 模拟崩溃后重试：pending 若还在（或手工重建同一份），再迁一次
        with open(begin, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        m._migrate_pending("t-1", begin, cid)
        got = m._read_jsonl(m.conversation_log_path(cid))
        self.assertEqual(len(got), 1, "已有同 turn_id+phase 不得重复追加")
    def test_pending_kept_when_migration_incomplete(self):
        """迁移没搬完时必须保留 pending，供下次重试；读取端不得重复计数。"""
        cid = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        begin = m.pending_log_path("t-2")
        recs = [
            {"turn_id": "t-2", "phase": "begin", "conv_id": "", "prompt": "P",
             "prompt_chars": 1, "status": None, "reply": ""},
            {"turn_id": "t-2", "phase": "end", "conv_id": "", "reply": "R",
             "reply_chars": 1, "reply_state": "captured", "status": 200},
        ]
        with open(begin, "w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        real_write = m._log_write
        calls = {"n": 0}
        def flaky(path, record):
            calls["n"] += 1
            if calls["n"] == 2:          # 第二行（end）写失败
                raise OSError("模拟磁盘写失败")
            return real_write(path, record)
        m._log_write = flaky
        try:
            m._migrate_pending("t-2", begin, cid)
        finally:
            m._log_write = real_write
        self.assertTrue(os.path.exists(begin), "没搬完必须保留 pending")

        # 恢复后再迁一次 → 补齐，且不重复
        m._migrate_pending("t-2", begin, cid)
        got = m._read_jsonl(m.conversation_log_path(cid))
        self.assertEqual(len(got), 2, "begin+end 各一份")
        self.assertFalse(os.path.exists(begin), "搬完后才删 pending")
    def test_cross_file_same_turn_not_double_counted(self):
        """pending 未删时同一轮可能出现在两个文件，读取必须按 turn_id 去重。"""
        cid = "cccccccc-dddd-4eee-8fff-000000000000"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        rec = {"turn_id": "dup-1", "phase": "begin", "conv_id": cid,
               "prompt": "同一轮", "prompt_chars": 3, "status": None, "reply": ""}
        for p in (m.conversation_log_path(cid), m.pending_log_path("dup-1")):
            with open(p, "w", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        turns = list(m.iter_turns())
        self.assertEqual(len(turns), 1, "同一 turn_id 只能算一轮")






if __name__ == "__main__":
    unittest.main()
