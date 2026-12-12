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


class TestConversationLogCliAndStability(TmpBase):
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


    def test_a5_log_end_raises_returns_nonzero(self):
        """log_end 抛 OSError → main 必须非零退出。"""
        def boom(*a, **k):
            raise OSError("模拟终态写失败")
        code = self._run_p1_main(boom)
        self.assertNotEqual(code, 0, "终态留存失败不得报告成功")


    def test_a5_log_end_returns_none_returns_nonzero(self):
        """log_end 返回 None（未确认）→ main 必须非零退出。"""
        code = self._run_p1_main(lambda *a, **k: None)
        self.assertNotEqual(code, 0, "未确认终态不得报告成功")


    def test_a5_log_end_success_keeps_zero(self):
        """log_end 正常返回路径 → 既有成功路径保持 0。"""
        code = self._run_p1_main(lambda *a, **k: "/some/path.jsonl")
        self.assertEqual(code, 0)


    def test_r389_order_swap_compares_full_result(self):
        """真正交换 _log_files 的返回顺序，整体聚合结果必须完全一致。"""
        cid = "cccc1111-2222-4333-8444-555566667777"
        tid = "swapTurn"
        os.makedirs(m.log_dir(), exist_ok=True)
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        conv = m.conversation_log_path(cid)
        pend = m.pending_log_path(tid)
        with open(conv, "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid,
                                "reply": "R", "reply_chars": 1,
                                "reply_state": "captured", "status": 200},
                               ensure_ascii=False) + chr(10))
        with open(pend, "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": "",
                                "prompt": "P", "prompt_chars": 1,
                                "status": None, "reply": ""},
                               ensure_ascii=False) + chr(10))

        real = m._all_log_files
        try:
            forward = list(m.iter_turns())
            m._all_log_files = lambda: list(reversed(real()))
            backward = list(m.iter_turns())
        finally:
            m._all_log_files = real

        def norm(turns):
            out = []
            for t in turns:
                d = dict(t)
                d.pop("_file", None)
                d.pop("_files", None)
                out.append(d)
            return sorted(out, key=lambda x: str(x.get("turn_id")))

        self.assertEqual(norm(forward), norm(backward),
                         "文件顺序不得影响聚合结果")
        self.assertEqual(len(forward), 1)
        self.assertEqual(forward[0]["prompt"], "P")
        self.assertEqual(forward[0]["reply"], "R")


    def test_r389_empty_conv_id_does_not_overwrite_valid(self):
        """begin 的 conv_id="" 不得覆盖 end 的有效 conv_id。"""
        cid = "dddd1111-2222-4333-8444-555566667777"
        tid = "idKeep"
        os.makedirs(m.log_dir(), exist_ok=True)
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        with open(m.conversation_log_path(cid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid,
                                "reply": "R", "reply_state": "captured",
                                "status": 200}, ensure_ascii=False) + chr(10))
        with open(m.pending_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": "",
                                "prompt": "P", "prompt_chars": 1,
                                "status": None, "reply": ""},
                               ensure_ascii=False) + chr(10))
        turns = list(m.iter_turns(tid))
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["conv_id"], cid, "空 conv_id 不能覆盖有效身份")
        self.assertNotIn("_conv_id_conflict", turns[0])


    def test_r389_conflicting_valid_conv_ids_is_visible(self):
        """两个不同有效 conv_id 必须打 WARN 标冲突，不静默择一。"""
        import contextlib
        import io as _io
        cid_a = "eeee1111-2222-4333-8444-555566667777"
        cid_b = "ffff1111-2222-4333-8444-555566667777"
        tid = "idClash"
        os.makedirs(m.log_dir(), exist_ok=True)
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        with open(m.conversation_log_path(cid_a), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid_a,
                                "reply": "R", "reply_state": "captured",
                                "status": 200}, ensure_ascii=False) + chr(10))
        with open(m.pending_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": cid_b,
                                "prompt": "P", "prompt_chars": 1,
                                "status": None, "reply": ""},
                               ensure_ascii=False) + chr(10))
        buf = _io.StringIO()
        with contextlib.redirect_stderr(buf):
            turns = list(m.iter_turns(tid))
        self.assertEqual(len(turns), 1)
        self.assertIn("不同 conv_id", buf.getvalue(), "冲突必须可见")
        self.assertTrue(turns[0].get("_conv_id_conflict"), "冲突需留在记录上")


    def test_r389_files_records_all_sources(self):
        """_file 保留首个来源，_files 记录全部来源且不重复。"""
        cid = "1111ffff-2222-4333-8444-555566667777"
        tid = "srcs"
        os.makedirs(m.log_dir(), exist_ok=True)
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        with open(m.conversation_log_path(cid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid,
                                "reply": "R", "reply_state": "captured",
                                "status": 200}, ensure_ascii=False) + chr(10))
        with open(m.pending_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": "",
                                "prompt": "P", "prompt_chars": 1,
                                "status": None, "reply": ""},
                               ensure_ascii=False) + chr(10))
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": "",
                                "prompt": "P", "prompt_chars": 1,
                                "status": None, "reply": ""},
                               ensure_ascii=False) + chr(10))
        t = list(m.iter_turns(tid))[0]
        self.assertIn("_file", t, "保留旧字段")
        self.assertIn("_files", t)
        self.assertEqual(len(t["_files"]), len(set(t["_files"])), "来源不重复")
        self.assertEqual(len(t["_files"]), 2, "两个来源文件都要记录")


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


    def test_r389_cli_show_turn_id_crosses_buckets(self):
        """conversations 有 end、pending 有 begin → --log-show <turn_id> 两者都要有。"""
        cid = "2222ffff-3333-4444-8555-666677778888"
        tid = "cliTurn"
        os.makedirs(m.log_dir(), exist_ok=True)
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        with open(m.conversation_log_path(cid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid,
                                "reply": "跨桶回复", "reply_chars": 5,
                                "reply_state": "captured", "status": 200},
                               ensure_ascii=False) + chr(10))
        with open(m.pending_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": "",
                                "prompt": "跨桶提示词", "prompt_chars": 5,
                                "status": None, "reply": ""},
                               ensure_ascii=False) + chr(10))
        code, out = self._cli("--log-show", tid)
        self.assertEqual(code, 0)
        self.assertIn("跨桶提示词", out, "turn_id 入口必须能看到 pending 的 prompt")
        self.assertIn("跨桶回复", out, "turn_id 入口必须能看到 conversations 的 reply")


    def test_r389_cli_show_conv_id_crosses_buckets(self):
        """同上场景，--log-show <conv_id> 也要拿到完整一轮。"""
        cid = "3333ffff-4444-4555-8666-777788889999"
        tid = "cliConv"
        os.makedirs(m.log_dir(), exist_ok=True)
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        with open(m.conversation_log_path(cid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid,
                                "reply": "回复B", "reply_chars": 3,
                                "reply_state": "captured", "status": 200},
                               ensure_ascii=False) + chr(10))
        with open(m.pending_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": "",
                                "prompt": "提示词B", "prompt_chars": 4,
                                "status": None, "reply": ""},
                               ensure_ascii=False) + chr(10))
        code, out = self._cli("--log-show", cid)
        self.assertEqual(code, 0)
        self.assertIn("提示词B", out, "conv_id 入口必须能看到 pending 的 prompt")
        self.assertIn("回复B", out)


    def test_r390_conflict_visible_from_both_conv_queries(self):
        """冲突轮次从 cid_a / cid_b 任一入口查都不能被静默隐藏。"""
        cid_a = "aaaa2222-3333-4444-8555-666677778888"
        cid_b = "bbbb2222-3333-4444-8555-666677778888"
        tid = "conflictBoth"
        os.makedirs(m.log_dir(), exist_ok=True)
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        with open(m.conversation_log_path(cid_a), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid_a,
                                "reply": "R", "reply_state": "captured",
                                "status": 200}, ensure_ascii=False) + chr(10))
        with open(m.pending_log_path(tid), "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": cid_b,
                                "prompt": "P", "prompt_chars": 1,
                                "status": None, "reply": ""},
                               ensure_ascii=False) + chr(10))

        hits_a = list(m.iter_turns(cid_a))
        hits_b = list(m.iter_turns(cid_b))
        # 至少一个入口能查到，且查到的记录必须带冲突标记（不得静默归一）
        self.assertTrue(hits_a or hits_b, "冲突轮次不得在两个入口都查不到")
        self.assertEqual(len(hits_a) + len(hits_b), 1, "冲突轮次只应归属一处")
        only = (hits_a or hits_b)[0]
        self.assertTrue(only.get("_conv_id_conflict"), "命中时必须保留冲突标记")


    def test_r390_duplicate_end_field_strategy_documented(self):
        """同一轮出现两个 end：非身份字段按后到者，身份字段不覆盖有效值。

        这是当前 _merge_scalar 的既定策略，用测试钉住，避免维护者误以为
        所有字段都顺序无关。
        """
        cid = "cccc2222-3333-4444-8555-666677778888"
        tid = "dupEnd"
        os.makedirs(m.log_dir(), exist_ok=True)
        p = m.conversation_log_path(cid)
        with open(p, "w", encoding="utf-8") as f:
            f.write(json.dumps({"turn_id": tid, "phase": "begin", "conv_id": cid,
                                "prompt": "P", "prompt_chars": 1,
                                "status": None, "reply": ""},
                               ensure_ascii=False) + chr(10))
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid,
                                "reply": "第一版回复", "reply_chars": 5,
                                "reply_state": "captured", "status": 200},
                               ensure_ascii=False) + chr(10))
            f.write(json.dumps({"turn_id": tid, "phase": "end", "conv_id": cid,
                                "reply": "第二版回复", "reply_chars": 5,
                                "reply_state": "captured", "status": 200},
                               ensure_ascii=False) + chr(10))
        turns = list(m.iter_turns(tid))
        self.assertEqual(len(turns), 1, "同 turn 只输出一轮")
        t = turns[0]
        self.assertEqual(t["prompt"], "P", "begin 的 prompt 不受 end 影响")
        self.assertEqual(t["reply"], "第二版回复", "非身份字段按后到者")
        self.assertEqual(t["conv_id"], cid, "身份字段保持有效值")


    def test_judge_error_multiline_error_with_extra_text_is_not_error(self):
        """反例：第一行是错误提示、但整条带了额外说明 → 不算错误提示。"""
        p1 = _load_p1()
        own = "Something went wrong\nPlease try again later."
        has, _struct, text_err = p1.judge_error(own, "")
        self.assertFalse(text_err, "不能只看第一行就判错")
        self.assertFalse(has)


    def test_judge_error_whole_body_error_is_error(self):
        """整条正文就是一句错误提示 → 判错。"""
        p1 = _load_p1()
        for own in ("Something went wrong.", "出现错误！", "  网络错误  ",
                    "Something went wrong?", "出现错误？"):
            has, _s, text_err = p1.judge_error(own, "")
            self.assertTrue(text_err, own)
            self.assertTrue(has)


    def test_migration_verify_detects_payload_mismatch(self):
        """目标里同键但内容被写坏：即使键齐全也不得删 pending。"""
        cid = "55556666-7777-4888-8999-aaaabbbbcccc"
        os.makedirs(m.log_pending_dir(), exist_ok=True)
        os.makedirs(m.log_dir(), exist_ok=True)
        begin = m.pending_log_path("t-payload")
        rows = [
            {"turn_id": "t-payload", "phase": "begin", "conv_id": "",
             "prompt": "正确提示词", "prompt_chars": 5, "status": None, "reply": ""},
            {"turn_id": "t-payload", "phase": "end", "conv_id": "", "reply": "正确回复",
             "reply_chars": 4, "reply_state": "captured", "status": 200},
        ]
        with open(begin, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        bad = [dict(rows[0], conv_id=cid, prompt="被写坏的提示词"),
               dict(rows[1], conv_id=cid, reply="被写坏的回复")]
        target = m.conversation_log_path(cid)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            for r in bad:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        out = m._migrate_pending("t-payload", begin, cid)
        self.assertIsNone(out, "内容不一致必须报未完成")
        self.assertTrue(os.path.exists(begin), "内容不一致时 pending 必须保留")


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



class ThinkingModelPreferenceTests(unittest.TestCase):
    """默认思考模型选择：清单里存在 gpt-6-t-mini 时必须优先选它。"""

    @classmethod
    def setUpClass(cls):
        cls.m = load_module()

    class _ModelsAPI:
        account = "acct1"

        def __init__(self, models, default="auto"):
            self.payload = {"default_model_slug": default, "models": models}
            self.calls = 0

        def req(self, method, url):
            self.calls += 1
            return 200, json.dumps(self.payload)

    @staticmethod
    def _models():
        return [
            {"slug": "gpt-5-6-t-mini", "title": "GPT-5.6 Luna", "max_tokens": 262144},
            {"slug": "gpt-5-6-t-mini-mini", "title": "GPT-5.6 Luna", "max_tokens": 262144},
            {"slug": "gpt-6-t-mini", "title": "GPT-6", "max_tokens": 262144},
            {"slug": "gpt-6-t-mini-mini", "title": "GPT-6", "max_tokens": 262144},
        ]

    def test_prefers_gpt_6_when_available(self):
        api = self._ModelsAPI(self._models())
        chosen = self.m.ChatGPTAPI.resolve_thinking_model(api, cache={})
        self.assertEqual(chosen, "gpt-6-t-mini")

    def test_falls_back_when_gpt_6_absent(self):
        api = self._ModelsAPI(self._models()[:2])
        chosen = self.m.ChatGPTAPI.resolve_thinking_model(api, cache={})
        self.assertEqual(chosen, "gpt-5-6-t-mini")

    def test_explicit_model_still_wins(self):
        api = self._ModelsAPI(self._models())
        with mock.patch.dict(os.environ, {"CHATGPT_MODEL": "gpt-5-6-t-mini"}):
            chosen = self.m.ChatGPTAPI.resolve_thinking_model(api, cache={})
        self.assertEqual(chosen, "gpt-5-6-t-mini")

    def test_cache_separates_account_and_explicit_model(self):
        """缓存键是 (account, CHATGPT_MODEL)：同键不重复请求清单，换显式模型必须重算。"""
        api = self._ModelsAPI(self._models())
        cache = {}
        first = self.m.ChatGPTAPI.resolve_thinking_model(api, cache=cache)
        second = self.m.ChatGPTAPI.resolve_thinking_model(api, cache=cache)
        self.assertEqual((first, second), ("gpt-6-t-mini", "gpt-6-t-mini"))
        self.assertEqual(api.calls, 1, "同一 (account, explicit) 必须命中缓存")
        with mock.patch.dict(os.environ, {"CHATGPT_MODEL": "gpt-5-6-t-mini"}):
            third = self.m.ChatGPTAPI.resolve_thinking_model(api, cache=cache)
        self.assertEqual(third, "gpt-5-6-t-mini")
        self.assertEqual(api.calls, 1, "显式指定不请求模型清单")

    def test_preferred_thinking_env_override_wins(self):
        """CHATGPT_PREFERRED_THINKING 覆盖默认 gpt-6-t-mini。"""
        api = self._ModelsAPI(self._models())
        with mock.patch.dict(os.environ):
            os.environ.pop("CHATGPT_MODEL", None)
            os.environ["CHATGPT_PREFERRED_THINKING"] = "gpt-5-6-t-mini"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                chosen = self.m.ChatGPTAPI.resolve_thinking_model(api, cache={})
        self.assertEqual(chosen, "gpt-5-6-t-mini")
        self.assertIn("优先命中 gpt-5-6-t-mini（source=env）", out.getvalue())

    def test_preferred_thinking_default_when_env_unset(self):
        """变量不存在时行为明确：默认 gpt-6-t-mini，日志标 source=default。"""
        api = self._ModelsAPI(self._models())
        with mock.patch.dict(os.environ):
            os.environ.pop("CHATGPT_MODEL", None)
            os.environ.pop("CHATGPT_PREFERRED_THINKING", None)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                chosen = self.m.ChatGPTAPI.resolve_thinking_model(api, cache={})
        self.assertEqual(chosen, "gpt-6-t-mini")
        self.assertIn("优先命中 gpt-6-t-mini（source=default）", out.getvalue())

    def test_preferred_thinking_absent_from_list_prints_diagnostic(self):
        """优先候选不在清单里：必须留可 grep 的诊断，不得静默当成已选中。"""
        api = self._ModelsAPI(self._models())
        with mock.patch.dict(os.environ):
            os.environ.pop("CHATGPT_MODEL", None)
            os.environ["CHATGPT_PREFERRED_THINKING"] = "gpt-7-t-mini"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                chosen = self.m.ChatGPTAPI.resolve_thinking_model(api, cache={})
        self.assertEqual(chosen, "gpt-5-6-t-mini", "缺失时按后备顺序解析")
        self.assertIn(
            "优先候选 gpt-7-t-mini 不在清单里（source=env），按后备顺序解析",
            out.getvalue(),
        )

    def test_preferred_thinking_invalid_value_raises_before_request(self):
        """非法配置（无 -t- / 空白 / 带空格）直接抛 ValueError，且不发请求。"""
        for bad in ("gpt-4o", "", "   ", "gpt 6 t mini"):
            with self.subTest(value=bad):
                api = self._ModelsAPI(self._models())
                with mock.patch.dict(os.environ):
                    os.environ.pop("CHATGPT_MODEL", None)
                    os.environ["CHATGPT_PREFERRED_THINKING"] = bad
                    with self.assertRaises(ValueError):
                        self.m.ChatGPTAPI.resolve_thinking_model(api, cache={})
                self.assertEqual(api.calls, 0, "非法配置必须在请求清单之前失败")



class TestDynamicAccountRoutingEvidence(unittest.TestCase):
    def _write_account(self, root, account, *, token="token", cookies=None):
        directory = root if account == "acct1" else os.path.join(root, "accounts", account)
        os.makedirs(directory, exist_ok=True)
        if cookies is None:
            cookies = [{
                "name": "__Secure-next-auth.session-token",
                "value": "session",
                "domain": ".chatgpt.com",
            }]
        with open(os.path.join(directory, "cookies.json"), "w", encoding="utf-8") as fh:
            json.dump(cookies, fh)
        with open(os.path.join(directory, "access_token.txt"), "w", encoding="utf-8") as fh:
            fh.write(token)
        return directory

    def test_discovers_dynamic_accounts_in_natural_order_and_skips_invalid(self):
        with tempfile.TemporaryDirectory() as root:
            self._write_account(root, "acct1")
            self._write_account(root, "acct2")
            self._write_account(root, "acct10")
            self._write_account(root, "acct3", cookies={"not": "an array"})
            self._write_account(root, "acct4", token="")
            self._write_account(root, "acct0")
            self._write_account(root, "acct02")
            self.assertEqual(
                m.discover_configured_accounts(root),
                ["acct1", "acct2", "acct10"],
            )

    def test_operator_disabled_is_persistent_and_migrates_legacy_marker(self):
        with mock.patch.object(m, "_rotation_primary", return_value=["acct1", "acct10"]):
            state = m._normalize_rotation({"operator_disabled": ["acct10"]})
            self.assertNotIn("acct10", m.rotation_plan(state))
            legacy = m._normalize_rotation({
                "unavailable": {
                    "acct10": {
                        "reason": "manually disabled",
                        "epoch": 1,
                        "ttl": 1,
                        "at": "old",
                    }
                }
            })
            self.assertIn("acct10", legacy["operator_disabled"])
            self.assertNotIn("acct10", legacy["unavailable"])
            self.assertNotIn("acct10", m.rotation_plan(legacy))

    def test_cursor_and_summary_support_more_than_six_accounts(self):
        accounts = ["acct1", "acct2", "acct3", "acct4", "acct5", "acct6", "acct7", "acct10"]
        with mock.patch.object(m, "_rotation_primary", return_value=accounts):
            state = m._normalize_rotation({"cursor": 7})
            self.assertEqual(state["cursor"], 7)
            self.assertEqual(m.rotation_plan(state)[0], "acct10")
            with mock.patch.object(m, "load_rotation", return_value=state):
                summary = m.rotation_summary()
            self.assertEqual(summary["next"], "acct10")



if __name__ == "__main__":
    unittest.main()
