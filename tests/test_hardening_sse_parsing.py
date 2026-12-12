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


class TestMalformedResponse(TmpBase):
    """F-12：解析器对「JSON 合法但形状不符」的响应体必须优雅降级，绝不抛异常。

    事故场景：reply_digest 崩在截断回复的恢复路径上 → save_reply 永不执行 →
    归档（唯一副本）彻底丢失。解析失败降级是这些函数既有的策略，形状不符
    必须同等对待。
    """

    BAD_BODIES = [
        ("顶层是数组", "[]"),
        ("顶层是 null", "null"),
        ("顶层是数字", "123"),
        ("顶层是字符串", '"x"'),
        ("mapping 是列表", json.dumps({"mapping": []})),
        ("mapping 是字符串", json.dumps({"mapping": "x"})),
        ("node 是字符串", json.dumps({"mapping": {"n1": "notadict"}})),
        ("author 是字符串",
         json.dumps({"mapping": {"n1": {"message": {"author": "root",
                                                    "content": {"parts": ["x"]}}}}})),
        ("content 是字符串",
         json.dumps({"mapping": {"n1": {"message": {"author": {"role": "assistant"},
                                                    "content": "text"}}}})),
        ("create_time 类型混",
         json.dumps({"mapping": {
             "a": {"message": {"author": {"role": "assistant"},
                                "content": {"parts": ["x"]},
                                "create_time": "9", "id": "z"}},
             "b": {"message": {"author": {"role": "assistant"},
                                "content": {"parts": ["y"]},
                                "create_time": 5, "id": "a"}}}})),
    ]

    BAD_SSE = [
        ("data 是数字", "data: 123"),
        ("data 是数组", "data: []"),
        ("data 是字符串", 'data: "x"'),
        ("data 是 null", "data: null"),
        ("message 是字符串", 'data: {"message": "s"}'),
        ("content 是字符串",
         'data: {"message": {"author": {"role": "assistant"}, "content": "t"}}'),
        ("author 是字符串",
         'data: {"message": {"author": "root", "content": {"parts": ["x"]}}}'),
    ]

    CONV = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

    def test_malformed_bodies_never_raise(self):
        """所有解析器 × 所有畸形形状：不得抛任何异常。"""
        parsers = [("reply_digest", m.reply_digest),
                   ("harvest_mapping", m.ChatGPTAPI.harvest_mapping),
                   ("harvest_transcript", m.ChatGPTAPI.harvest_transcript),
                   ("tail_from_mapping", m.ChatGPTAPI.tail_from_mapping)]
        for pname, fn in parsers:
            for bname, body in self.BAD_BODIES:
                with self.subTest(parser=pname, body=bname):
                    try:
                        fn(body)
                    except Exception as e:
                        self.fail("%s 遇到 %s 抛 %s: %s" % (pname, bname, type(e).__name__, e))

    def test_malformed_sse_never_raises(self):
        """SSE 收割：畸形 data 行跳过即可，不得让整次收割崩掉。"""
        for bname, line in self.BAD_SSE:
            with self.subTest(line=bname):
                try:
                    m.ChatGPTAPI.extract_reply_sse(line)
                except Exception as e:
                    self.fail("extract_reply_sse 遇到 %s 抛 %s: %s"
                              % (bname, type(e).__name__, e))

    def test_malformed_sse_skipped_but_good_line_kept(self):
        """坏行跳过后，好行仍要收得到（降级不能变成「全丢」）。"""
        raw = ("data: 123\n"
               "data: {\"message\": \"s\"}\n"
               "data: {\"message\": {\"author\": {\"role\": \"assistant\"}, "
               "\"content\": {\"parts\": [\"真正的回复\"]}}}\n")
        self.assertEqual(m.ChatGPTAPI.extract_reply_sse(raw), "真正的回复")

    def test_sse_parsers_accept_non_str_without_raising(self):
        """F-31：`_scan_sse`/`_sse_conv_ids` 收到 bytes/int/None 只能降级，不得抛异常。

        旧版直接 `(raw or "").splitlines()`：bytes 抛
        `TypeError: startswith first arg must be bytes`、int 抛 AttributeError。
        而 `reply_digest`/`harvest_mapping_checked` 对同一类输入都降级成 None——
        同一份不可信输入不能两种待遇（F-12 口径）。
        """
        for bad in (None, 123, 1.5, True, [], {}, object()):
            with self.subTest(kind=type(bad).__name__):
                self.assertEqual(m._scan_sse(bad)[:2], ("", False))
                self.assertEqual(m._sse_conv_ids(bad), (None, []))

    def test_lock_judgement_rejects_non_path(self):
        """F-31b：`_lock_holder_stale`/`_try_reclaim_stale` 收到非路径只能返回 False。

        `open(True)` 在 Python 中等价于 `open(1)`——**把 stdout 当文件读**，
        fuzz 时实测会挂住；`open(10**400)` 抛 `OverflowError`（既非 OSError
        也非 ValueError，旧 except 抓不到）。
        """
        for bad in (True, False, 0, 1, 10 ** 400, 1.5, None, [], {}, object()):
            with self.subTest(kind=type(bad).__name__):
                self.assertFalse(m._lock_holder_stale(bad))
                self.assertFalse(m._try_reclaim_stale(bad))

    def test_sse_parsers_decode_bytes(self):
        """bytes 是 HTTP 体的天然形态：解码后照常解析，不因类型差异丢掉证据。"""
        sse = ('data: {"conversation_id": "11111111-2222-4333-8444-555555555555"}\n'
               'data: {"message": {"author": {"role": "assistant"}, '
               '"content": {"parts": ["hi"]}, "create_time": 1}}\n'
               "data: [DONE]\n")
        self.assertEqual(m._sse_conv_ids(sse.encode("utf-8")),
                         ("11111111-2222-4333-8444-555555555555",
                          ["11111111-2222-4333-8444-555555555555"]))
        self.assertEqual(m._scan_sse(sse.encode("utf-8"))[:2], ("hi", True))

    def test_reply_digest_malformed_returns_none(self):
        """对账器遇到畸形体：一律返回 None（核不了），不得抛异常。

        第二十六轮审查口径：对账器是**完整性证明器**，不是内容提取器——
        跳过一个坏 node 后拿剩余 part 算摘要，等于把缺失的 part 藏进一个
        「看起来正常」的摘要里。因此任何畸形都整体判不可用。
        """
        for bname, body in self.BAD_BODIES:
            with self.subTest(body=bname):
                self.assertIsNone(m.reply_digest(body),
                                  "畸形体 %r 必须整体判不可用" % (bname,))

    def test_shape_helper_contract(self):
        """_as_dict / _as_seq / _as_ctime 直接契约。"""
        self.assertEqual(m._as_dict({"a": 1}), {"a": 1})
        for bad in (None, [], "x", 1, 1.5, True):
            self.assertEqual(m._as_dict(bad), {}, "_as_dict(%r) 应返回 {}" % (bad,))
        self.assertEqual(m._as_seq([1, 2]), [1, 2])
        for bad in (None, {}, "x", 1):
            self.assertEqual(m._as_seq(bad), [], "_as_seq(%r) 应返回 []" % (bad,))
        # _as_ctime 返回 (ok, float)：ok=False = 时间值不可用，记录无效
        self.assertEqual(m._as_ctime(5), (True, 5.0))
        self.assertEqual(m._as_ctime(5.5), (True, 5.5))
        self.assertEqual(m._as_ctime(None), (True, 0.0))       # 缺失 = 最旧，内容照收
        self.assertEqual(m._as_ctime("9"), (False, 0.0))       # 类型不对 = 不可用
        self.assertEqual(m._as_ctime(True), (False, 0.0))      # bool 不算时间戳

    def test_conv_owner_tolerates_non_dict_state_file(self):
        """会话归属文件内容不是 dict 时：不得抛异常（返回 None）。"""
        path = os.path.join(self.tmp, "conv-accounts.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[]")
        real = m.CONV_MAP_FILE
        try:
            m.CONV_MAP_FILE = path
            self.assertIsNone(m.conv_owner("whatever"))
        finally:
            m.CONV_MAP_FILE = real

    # ---- 第二十六轮审查口径：跳过坏 node ≠ 证明完整 ----
    def test_mapping_checked_reports_incomplete(self):
        """收割必须能识别「不完整」——坏 node 不能被静默当成完整 mapping。"""
        for bname, body in self.BAD_BODIES:
            with self.subTest(body=bname):
                _text, complete = m.ChatGPTAPI.harvest_mapping_checked(body)
                self.assertFalse(complete, "畸形体 %r 必须标记为不完整" % (bname,))

    def test_transcript_checked_reports_incomplete(self):
        """匿名留存也必须能识别不完整（否则「尽力而为」冒充完整对话）。"""
        for bname, body in self.BAD_BODIES:
            with self.subTest(body=bname):
                _rows, complete = m.ChatGPTAPI.harvest_transcript_checked(body)
                self.assertFalse(complete, "畸形体 %r 必须标记为不完整" % (bname,))

    def test_mapping_checked_complete_when_clean(self):
        """干净的 mapping：complete=True（不能把降级做成永远报警）。"""
        body = json.dumps({"mapping": {
            "a": {"message": {"author": {"role": "user"},
                               "content": {"parts": ["q"]},
                               "create_time": 1.0}},
            "b": {"message": {"author": {"role": "assistant"},
                               "content": {"parts": ["a"]},
                               "create_time": 2.0}},
        }})
        text, complete = m.ChatGPTAPI.harvest_mapping_checked(body)
        self.assertTrue(complete)
        self.assertEqual(text, "a")

    def test_sse_checked_reports_bad_events_and_done(self):
        """SSE 必须记录坏事件数与是否 [DONE] 收尾——部分流不得冒充完整回复。"""
        clean = ('data: {"message": {"author": {"role": "assistant"}, '
                 '"content": {"parts": ["ok"]}}}\ndata: [DONE]\n')
        text, complete, detail = m.ChatGPTAPI.extract_reply_sse_checked(clean)
        self.assertEqual(text, "ok")
        self.assertTrue(complete, "干净流应判完整")
        self.assertIn("[DONE]", detail)

        bad = 'data: 123\ndata: [DONE]\n'
        text, complete, detail = m.ChatGPTAPI.extract_reply_sse_checked(bad)
        self.assertFalse(complete, "含坏事件必须判不完整")
        self.assertIn("坏事件 1", detail)

        no_done = ('data: {"message": {"author": {"role": "assistant"}, '
                   '"content": {"parts": ["ok"]}}}\n')
        text, complete, detail = m.ChatGPTAPI.extract_reply_sse_checked(no_done)
        self.assertEqual(text, "ok", "内容照收")
        self.assertFalse(complete, "未见 [DONE] 必须判不完整")
        self.assertIn("未见 [DONE]", detail)

    def test_tail_from_mapping_returns_none_when_malformed(self):
        """尾部确认：mapping 有畸形就整体返回 None——不把不完整的尾部当真实尾部。"""
        for bname, body in self.BAD_BODIES:
            with self.subTest(body=bname):
                self.assertIsNone(m.ChatGPTAPI.tail_from_mapping(body),
                                  "畸形体 %r 的尾部不可确认" % (bname,))

    def test_archiving_not_blocked_by_digest_failure(self):
        """辅助对账器不得成为归档的前置硬依赖：对账失败/崩溃都仍要落盘。

        事故场景：对账器抛异常 → 控制流跳出 send_prompt → save_reply 永不执行
        → 归档（唯一副本）彻底丢失。
        """
        path = os.path.join(self.tmp, "f12-block.json")
        saved = []
        CONV = self.CONV

        class Stub:
            is_anon = False
            account = "acct1"
            last_truncated = True
            last_status = 200
            last_body = ""

            def live_tail(self, conv_id, tries=2):
                return ("p1", "{}")

            def cached_tail(self, conv_id):
                return "p1"

            def resolve_thinking_model(self, api):
                return "auto"

            def requirements(self):
                return "tok", "proof"

            def send(self, conv_id, text, tail, req_token, proof, model=None, timeout=420):
                sse = ('data: {"conversation_id": "%s"}\n'
                       'data: {"message": {"author": {"role": "assistant"}, '
                       '"content": {"parts": ["半截回复"]}}}\n' % CONV)
                return 200, sse

            def req(self, method, url, body=None, timeout=60):
                return 200, "null"          # 畸形 GET body → 对账器核不了

            def extract_reply_sse_checked(self, raw):
                return m.ChatGPTAPI.extract_reply_sse_checked(raw)

            def harvest_mapping_checked(self, raw):
                return m.ChatGPTAPI.harvest_mapping_checked(raw)

            def save_reply(self, conv_id, pfile, text):
                saved.append((conv_id, text))
                return "<path>"

        prompt = os.path.join(self.tmp, "p12.md")
        with open(prompt, "w", encoding="utf-8") as f:
            f.write("提示词\n")
        st, _p, conv = m.send_prompt(Stub(), CONV, prompt)
        self.assertEqual(st, 200)
        self.assertTrue(saved, "对账器核不了也必须落盘——归档是唯一副本")
        self.assertEqual(saved[0][0], CONV)


class TestMalformedParts(TmpBase):
    """F-12a/b/c：内容元素形状不符与时间戳不可用的处置。

    事故场景：`"".join(p for p in parts if isinstance(p, str))` 把 parts 里的
    非字符串元素**静默丢掉**——内容凭空消失，而完整性却报告为 True；
    SSE 里缺 author / author 不是 dict 的消息事件也不进坏事件计数，
    于是残缺流被当成完整回复落盘；时间戳侧，NaN/±inf 与超出 float64
    精确整数范围的大整数都会让「顺序」变成编出来的。
    """

    CONV = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

    def _body(self, parts):
        return json.dumps({"mapping": {"n1": {"message": {
            "author": {"role": "assistant"},
            "content": {"parts": parts},
            "create_time": 9}}}})

    def test_non_string_part_makes_mapping_incomplete(self):
        rows, complete = m._scan_mapping(self._body(["ok", 42]))
        self.assertFalse(complete, "parts 里有非字符串 → mapping 必须报不完整")
        self.assertEqual(rows, [], "内容不完整的节点不得当有效记录收下")

    def test_non_string_part_makes_reply_digest_none(self):
        self.assertIsNone(m.reply_digest(self._body(["ok", 42])),
                          "完整性证明器遇到畸形必须整体判不可用，不得拿剩余 part 算摘要")

    def test_non_string_part_marks_sse_bad_event(self):
        raw = ('data: {"message": {"author": {"role": "assistant"}, '
               '"content": {"parts": ["ok", 42]}}}\ndata: [DONE]')
        text, complete, detail = m._scan_sse(raw)
        self.assertFalse(complete, "坏 part 的事件必须计入坏事件")
        self.assertIn("坏事件 1 个", detail)
        self.assertEqual(text, "", "坏事件不得产出内容")

    def test_sse_missing_author_counts_as_bad_event(self):
        raw = 'data: {"message": {"content": {"parts": ["hi"]}}}\ndata: [DONE]'
        _t, complete, detail = m._scan_sse(raw)
        self.assertFalse(complete, "缺 author 的消息事件是畸形，不能静默跳过")
        self.assertIn("坏事件 1 个", detail)

    def test_sse_non_dict_author_counts_as_bad_event(self):
        raw = ('data: {"message": {"author": "assistant", '
               '"content": {"parts": ["hi"]}}}\ndata: [DONE]')
        _t, complete, detail = m._scan_sse(raw)
        self.assertFalse(complete, "author 不是 dict 的消息事件是畸形")
        self.assertIn("坏事件 1 个", detail)

    def test_sse_event_without_message_is_not_bad(self):
        """合法非消息事件（如只带 conversation_id）不算畸形，否则正常流会被误报残缺。"""
        raw = (
            'data: {"conversation_id": "x"}\n'
            'data: {"message": {"author": {"role": "assistant"}, "end_turn": true, "content": {"parts": ["ok"]}}}\n'
            'data: [DONE]'
        )
        _t, complete, _d = m._scan_sse(raw)
        self.assertTrue(complete, "没有 message 的事件是正常的")

    def test_as_ctime_rejects_non_finite_and_huge(self):
        for bad in (float("nan"), float("inf"), float("-inf"), 10 ** 20, -(10 ** 20)):
            with self.subTest(value=bad):
                ok, val = m._as_ctime(bad)
                self.assertFalse(ok, "非有限/超精度时间戳必须判不可用，不得进排序")
                self.assertEqual(val, 0.0)

    def test_as_ctime_accepts_normal_values(self):
        self.assertEqual(m._as_ctime(None), (True, 0.0))
        self.assertEqual(m._as_ctime(5), (True, 5.0))
        self.assertEqual(m._as_ctime(1.5), (True, 1.5))


class TestParserEdges(TmpBase):
    """F-15/F-16/F-19：解析边界——显式 null、DONE 终点、多模态 part。

    F-15：`obj.get("message")` 分不清「没有 message 字段」与「显式
    `message: null`」。后者是畸形事件，却按正常非消息事件放过去了——
    于是 `complete=True` 里混进了畸形事件。
    F-16：`[DONE]` 是解析终点；其后的数据不能参与落点证明。
    F-19：多模态 part（`{"content_type": ...}` 对象）**合法但不可文本化**——
    把它当畸形会把正常的用户多模态消息误报成「assistant 回复残缺」；
    当成普通字符串拼进去又会让内容凭空消失。必须分开认。
    """

    CONV = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    IMG = {"content_type": "image_asset_pointer", "asset_pointer": "file-service://x"}

    def test_explicit_null_message_is_bad_event(self):
        raw = 'data: {"message": null}\ndata: [DONE]'
        _t, complete, detail = m._scan_sse(raw)
        self.assertFalse(complete, "显式 message: null 是畸形事件，不能放行")
        self.assertIn("坏事件 1 个", detail)

    def test_explicit_non_dict_message_is_bad_event(self):
        raw = 'data: {"message": "hi"}\ndata: [DONE]'
        _t, complete, detail = m._scan_sse(raw)
        self.assertFalse(complete)
        self.assertIn("坏事件 1 个", detail)

    def test_absent_message_key_is_not_bad_event(self):
        """合法非消息事件（只有 conversation_id）不算畸形。"""
        raw = (
            'data: {"conversation_id": "x"}\n'
            'data: {"message": {"author": {"role": "assistant"}, "end_turn": true, "content": {"parts": ["ok"]}}}\n'
            'data: [DONE]'
        )
        _t, complete, _d = m._scan_sse(raw)
        self.assertTrue(complete)

    def test_events_after_done_are_ignored(self):
        """F-16：[DONE] 之后的事件不参与身份判断——结束标记之后没有发言权。"""
        raw = ('data: {"conversation_id": "%s"}\n' % self.CONV +
               "data: [DONE]\n" +
               'data: {"conversation_id": "ffffffff-9999-4aaa-8bbb-cccccccccccc"}\n')
        first, uniq = m._sse_conv_ids(raw)
        self.assertEqual(first, self.CONV)
        self.assertEqual(uniq, [self.CONV], "[DONE] 之后的 id 不得进入候选集")

    def test_id_after_done_alone_is_not_accepted(self):
        """只有 [DONE] 之后才有 id → 解析不出 id，必须失败关闭。"""
        raw = ('data: [DONE]\n'
               'data: {"conversation_id": "ffffffff-9999-4aaa-8bbb-cccccccccccc"}\n')
        first, uniq = m._sse_conv_ids(raw)
        self.assertIsNone(first)
        self.assertEqual(uniq, [])

    def test_sse_content_after_done_is_not_harvested(self):
        raw = ('data: {"message": {"author": {"role": "assistant"}, '
               '"content": {"parts": ["DONE 之前的话"]}}}\n'
               "data: [DONE]\n"
               'data: {"message": {"author": {"role": "assistant"}, '
               '"content": {"parts": ["DONE 之后的话"]}}}\n')
        text, complete, _d = m._scan_sse(raw)
        self.assertEqual(text, "DONE 之前的话", "[DONE] 之后的内容不得被采信")
        self.assertNotIn("DONE 之后的话", text)
        self.assertTrue(complete, "见到 [DONE] 且无坏事件")

    def test_structured_user_part_does_not_break_mapping(self):
        """F-19：用户消息含合法多模态 part，不得把 assistant 回复误报成残缺。"""
        body = json.dumps({"mapping": {
            "u": {"message": {"author": {"role": "user"},
                              "content": {"parts": ["看图", self.IMG]},
                              "create_time": 1}},
            "a": {"message": {"id": "msg-1", "author": {"role": "assistant"},
                              "content": {"parts": ["这是回答"]}, "create_time": 5}},
        }})
        rows, complete = m._scan_mapping(body)
        self.assertTrue(complete, "用户多模态消息不是畸形")
        self.assertEqual([r for r in rows if r[1] == "assistant"], [(5.0, "assistant", "这是回答")])

    def test_structured_user_part_does_not_break_digest(self):
        """F-19：用户多模态消息不得让对账器整体判不可用（它核的是 assistant 消息）。"""
        body = json.dumps({"mapping": {
            "u": {"message": {"author": {"role": "user"},
                              "content": {"parts": ["看图", self.IMG]},
                              "create_time": 1}},
            "a": {"message": {"id": "msg-1", "author": {"role": "assistant"},
                              "content": {"parts": ["这是回答"]}, "create_time": 5}},
        }})
        dg = m.reply_digest(body)
        self.assertIsNotNone(dg, "用户多模态消息不影响 assistant 消息的对账")
        self.assertEqual(dg["chars"], 4)

    def test_illegal_part_in_user_message_makes_digest_none(self):
        """D-01（第31轮）：完整性证明器承诺「body 有一处畸形就整体 None」——
        user 节点的非法 part（既非字符串也非结构化对象）也不能被跳过。"""
        body = json.dumps({"mapping": {
            "u": {"message": {"author": {"role": "user"},
                              "content": {"parts": [123]}, "create_time": 1}},
            "a": {"message": {"id": "msg-1", "author": {"role": "assistant"},
                              "content": {"parts": ["正常回复"]}, "create_time": 5}},
        }})
        self.assertIsNone(m.reply_digest(body),
                          "user 非法 part 不得被忽略后仍出具可信摘要")

    def test_structured_assistant_part_makes_digest_none(self):
        """F-19：assistant 消息含非文本内容 → 核不了全文，整体判不可用。"""
        body = json.dumps({"mapping": {
            "a": {"message": {"id": "msg-1", "author": {"role": "assistant"},
                              "content": {"parts": ["文字", self.IMG]},
                              "create_time": 5}},
        }})
        self.assertIsNone(m.reply_digest(body))
        _rows, complete = m._scan_mapping(body)
        self.assertFalse(complete, "assistant 的文本只是投影，不能报完整")

    def test_structured_user_part_in_sse_is_not_bad_event(self):
        raw = ('data: {"message": {"author": {"role": "user"}, '
               '"content": {"parts": ["看图", %s]}}}\n'
               'data: {"message": {"author": {"role": "assistant"}, '
               '"content": {"parts": ["回答"]}}}\ndata: [DONE]' % json.dumps(self.IMG))
        text, complete, detail = m._scan_sse(raw)
        self.assertTrue(complete, "用户多模态事件不是坏事件")
        self.assertEqual(text, "回答")

    def test_illegal_part_still_counts_as_bad_event(self):
        """F-12a 仍然成立：既不是字符串也不是结构化对象的 part 是非法 part。"""
        raw = ('data: {"message": {"author": {"role": "assistant"}, '
               '"content": {"parts": ["ok", 42]}}}\ndata: [DONE]')
        _t, complete, detail = m._scan_sse(raw)
        self.assertFalse(complete)
        self.assertIn("坏事件 1 个", detail)

    def test_atomic_create_exclusive_never_overwrites(self):
        """F-21：O_EXCL 原子独占创建——已存在的文件绝不能被覆盖（TOCTOU 封堵）。"""
        p = os.path.join(self.tmp, "excl.md")
        m._atomic_create_exclusive(p, "第一份证据")
        self.assertEqual(_read(p), "第一份证据")
        with self.assertRaises(FileExistsError):
            m._atomic_create_exclusive(p, "第二份证据——不得覆盖")
        self.assertEqual(_read(p), "第一份证据", "已存在的隔离证据必须原样保留")

    def test_as_ctime_rejects_large_integer_valued_float(self):
        """F-12c（第30轮）：整数值型 float 超 ±2^53−1 必须拒——
        9007199254740992.0 / 1e20 不能被当可靠时间戳参与排序。"""
        for bad in (9007199254740992.0, 1e20, -1e20):
            with self.subTest(v=bad):
                self.assertEqual(m._as_ctime(bad), (False, 0.0))
        # 安全范围内与非整数型 float 仍接受
        self.assertEqual(m._as_ctime(9007199254740991.0)[0], True)
        self.assertEqual(m._as_ctime(1.5), (True, 1.5))



if __name__ == "__main__":
    unittest.main()
