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


class TestCustody(TmpBase):
    """A1/A2/A4：交付正文的字节级托管。

    事故背景：正文长期靠「人眼看、手复制」，于是出现两种静默改写——用「最长代码块」
    误取别的段落；以及提取时顺手 strip/Unicode 规范化，把 CRLF 与全角空格改掉。
    两者都不会报错，只会让投递出去的正文与 ChatGPT 自产的正文不是同一份字节。
    """

    def test_extract_deliverable_non_path_is_custodyerror(self):
        """F-37：路径参数非法 → CustodyError（契约），不得让 os.path.isfile 炸 TypeError
        （isfile(True) 更是把 True 当 fd 1，F-31b 同款陷阱）。"""
        for bad in (None, 3.5, True, float("inf"), [1], object()):
            with self.subTest(bad=bad):
                with self.assertRaises(m.CustodyError):
                    m.extract_deliverable(bad, begin="B", end="E")

    def _src(self, body, name="src.md"):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(body)
        return path

    def test_between_extracts_exact_bytes_and_offsets(self):
        body = (b"preamble\r\n<<<BEGIN>>>\r\nline1 \r\nline2\t\r\n<<<END>>>\r\ntrailer\r\n")
        src = self._src(body)
        out = os.path.join(self.tmp, "body.md")
        res = m.extract_deliverable(src, begin="<<<BEGIN>>>", end="<<<END>>>", out=out)
        got = open(out, "rb").read()
        # CRLF、行尾空格、制表符都必须原样保留（A1：不得转换换行、不得规范化）
        self.assertEqual(got, b"line1 \r\nline2\t\r\n")
        self.assertEqual(res["bytes"], len(got))
        self.assertEqual(res["sha256"], m._sha256_bytes(got))
        self.assertEqual(body[res["offset_start"]:res["offset_end"]], got)

    def test_only_blank_lines_are_trimmed(self):
        src = self._src(b"<b>\n\n  \n" + "正文  ".encode() + b"\n\n</e>\n")
        out = os.path.join(self.tmp, "o.md")
        m.extract_deliverable(src, begin="<b>", end="</e>", out=out)
        # 首尾空行可裁，但「正文  」的尾随空格属于正文字节，不得裁
        self.assertEqual(open(out, "rb").read(), ("正文  " + "\n").encode())

    def test_byte_exact_matrix(self):
        """A1 唯一口径：删首尾整行空白；首尾非空行的全部原始字节（含行终止符）保留。

        四种边界各断言精确字节：LF、CRLF、末行无换行、尾随空格 + 多空行。
        """
        cases = [
            (b"<b>\nabc\n</e>\n", b"abc\n"),
            (b"<b>\r\nabc\r\n</e>\r\n", b"abc\r\n"),
            (b"<b>\nabc\n\n\n</e>", b"abc\n"),
            (b"<b>\n\n  \nabc  \n \n\n</e>\n", b"abc  \n"),
        ]
        for raw, want in cases:
            with self.subTest(raw=raw):
                src = self._src(raw, "case.md")
                out = os.path.join(self.tmp, "case.out")
                m.extract_deliverable(src, begin="<b>", end="</e>", out=out)
                got = open(out, "rb").read()
                self.assertEqual(got, want)
                self.assertEqual(got.hex(), want.hex())

    def test_duplicate_marker_rejected(self):
        src = self._src(b"<b>\na\n</e>\n<b>\nb\n</e>\n")
        with self.assertRaises(m.CustodyError):
            m.extract_deliverable(src, begin="<b>", end="</e>",
                                  out=os.path.join(self.tmp, "x.md"))

    def test_reversed_marker_rejected(self):
        src = self._src(b"</e>\na\n<b>\n")
        with self.assertRaises(m.CustodyError):
            m.extract_deliverable(src, begin="<b>", end="</e>",
                                  out=os.path.join(self.tmp, "x.md"))

    def test_fence_picks_nth_not_longest(self):
        # 最长块是第 1 个（干扰项），必须取第 2 个（A2：不按「最长」定位）
        src = self._src(b"```\n" + b"x" * 400 + b"\n```\n```\nreal\n```\n")
        out = os.path.join(self.tmp, "o.md")
        res = m.extract_deliverable(src, fence=2, out=out)
        self.assertEqual(open(out, "rb").read(), b"real\n")
        self.assertEqual(res["locator"], "fence:2")

    def test_fence_out_of_range_rejected(self):
        src = self._src(b"```\nonly\n```\n")
        with self.assertRaises(m.CustodyError):
            m.extract_deliverable(src, fence=2, out=os.path.join(self.tmp, "x.md"))

    def test_empty_block_rejected(self):
        src = self._src(b"<b>\n\n   \n</e>\n")
        with self.assertRaises(m.CustodyError):
            m.extract_deliverable(src, begin="<b>", end="</e>",
                                  out=os.path.join(self.tmp, "x.md"))

    def test_locator_is_mandatory(self):
        src = self._src(b"<b>\na\n</e>\n")
        with self.assertRaises(m.CustodyError):
            m.extract_deliverable(src, out=os.path.join(self.tmp, "x.md"))

    def test_verify_copy_detects_single_byte_change(self):
        a = self._src(b"same\n", "a.md")
        b = self._src(b"same\n", "b.md")
        self.assertTrue(m.verify_copy(a, b)["equal"])
        with open(b, "wb") as f:
            f.write(b"Same\n")           # 只差一个大小写，也算不一致
        res = m.verify_copy(a, b)
        self.assertFalse(res["equal"])
        self.assertNotEqual(res["src_sha256"], res["dst_sha256"])

    def _cli(self, *argv):
        p = subprocess.run([sys.executable, SCRIPT] + list(argv),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        return p.returncode, (p.stdout or "")

    def test_cli_exit_codes(self):
        good = self._src(b"<b>\nreal\n</e>\n", "good.md")
        dup = self._src(b"<b>\na\n</e>\n<b>\nb\n</e>\n", "dup.md")
        out = os.path.join(self.tmp, "cli-body.md")
        code, so = self._cli("--extract", good, "--between", "<b>", "</e>", "--out", out)
        self.assertEqual(code, 0, so)
        self.assertIn("\"result\": \"ok\"", so)
        self.assertEqual(open(out, "rb").read(), b"real\n")
        code, _ = self._cli("--extract", dup, "--between", "<b>", "</e>", "--out", out)
        self.assertEqual(code, 2)         # 标记不唯一：禁止投递
        code, _ = self._cli("--verify-copy", good, dup)
        self.assertEqual(code, 2)         # 不一致：禁止回灌

class TestScheduleContract(unittest.TestCase):
    """B1/B10/B11：命名即契约、1 小时维度。

    事故背景：审查两次抓到这里——先是用 `^.+ .+ .+$` 放行四段名，
    后用 `startswith("--rotation")` 把 `--rotation-reset` 放进只读白名单。
    两个漏洞的共同点是「人眼正则代替分词与整段比对」。
    """

    def test_readonly_name_ok(self):
        res = m.check_automation_name("配额 盘点（只读）")
        self.assertEqual(res["kind"], "readonly")
        self.assertEqual(res["verb"], "盘点")

    def test_write_name_ok(self):
        for name, verb in (("到期项 处置 执行", "执行"), ("协调器 收敛 处置", "处置")):
            with self.subTest(name=name):
                res = m.check_automation_name(name)
                self.assertEqual(res["kind"], "write")
                self.assertEqual(res["verb"], verb)

    def test_fullwidth_space_counts_as_separator(self):
        # 一个全角空格 = 2 段（只读合法）；两个全角空格 = 3 段，会被判成写入并因动词不认识而拒绝
        res = m.check_automation_name("配额\u3000盘点（只读）")
        self.assertEqual(res["segments"], ["配额", "盘点（只读）"])
        with self.assertRaises(m.ScheduleError):
            m.check_automation_name("配额\u3000盘点\u3000（只读）")

    def test_single_segment_rejected(self):
        with self.assertRaises(m.ScheduleError):
            m.check_automation_name("每小时收敛巡检（协调器值班）")

    def test_four_segments_rejected(self):
        # 贪婪正则 `^.+ .+ .+$` 会放行这个
        with self.assertRaises(m.ScheduleError):
            m.check_automation_name("协调器 收敛 巡检 执行")

    def test_two_segments_without_suffix_rejected(self):
        with self.assertRaises(m.ScheduleError):
            m.check_automation_name("配额 盘点")

    def test_readonly_suffix_with_write_verb_rejected(self):
        with self.assertRaises(m.ScheduleError):
            m.check_automation_name("会话 删除（只读）")

    def test_write_name_with_readonly_verb_rejected(self):
        # 写入名的动作词取第 3 段；把读词表动词放在第 3 段，就是「无后缀 + 读动词」的矛盾
        with self.assertRaises(m.ScheduleError):
            m.check_automation_name("会话 执行 盘点")

    def test_verb_must_match_whole_segment(self):
        # `查看并删除` 不是只读词表里的词，包含匹配会误放行
        with self.assertRaises(m.ScheduleError):
            m.check_automation_name("会话 查看并删除（只读）")

    def test_readonly_argv_whitelist_is_exact(self):
        ok = m.check_automation_name("配额 盘点（只读）", ["--rotation", "--list-all"])
        self.assertEqual(ok["argv"], ["--rotation", "--list-all"])
        for bad in ("--rotation-reset", "--anon-send", "--new", "--proxy-set"):
            with self.subTest(cmd=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_automation_name("配额 盘点（只读）", ["--rotation", bad])

    def test_write_name_may_use_write_argv(self):
        res = m.check_automation_name("到期项 处置 执行", ["--new", "p.md"])
        self.assertEqual(res["kind"], "write")

    def test_hourly_rrule_ok(self):
        self.assertEqual(m.check_schedule("FREQ=HOURLY;INTERVAL=1")["interval"], 1)
        self.assertEqual(m.check_schedule("FREQ=HOURLY")["interval"], 1)

    def test_non_hourly_rrule_rejected(self):
        for bad in ("FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                    "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0",
                    "FREQ=MONTHLY;BYMONTHDAY=1;BYHOUR=9;BYMINUTE=0",
                    "FREQ=MINUTELY;INTERVAL=5"):
            with self.subTest(rrule=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    def test_interval_not_one_rejected(self):
        for bad in ("FREQ=HOURLY;INTERVAL=0", "FREQ=HOURLY;INTERVAL=2", "FREQ=HOURLY;INTERVAL=x"):
            with self.subTest(rrule=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    # ---- F-14：校验语义必须等于下发语义 ----

    def test_duplicate_rrule_part_rejected(self):
        """RFC 5545 §3.3.10：rule part 不得重复。

        旧版用字典解析（同名 key 取最后一个）：`FREQ=DAILY;FREQ=HOURLY` 校验时
        读到 HOURLY 判通过，下发的却是原始串——调度器若取第一个就成了 DAILY，
        「周期固定 1 小时」被确定性绕过。
        """
        for bad in ("FREQ=DAILY;FREQ=HOURLY",
                    "FREQ=HOURLY;INTERVAL=1;INTERVAL=1",
                    "FREQ=HOURLY;INTERVAL=1;INTERVAL=2"):
            with self.subTest(rrule=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    def test_rrule_output_is_canonical(self):
        """下发必须用已验证字段重新构造的规范化串，不下发用户原始串。"""
        self.assertEqual(m.check_schedule("FREQ=HOURLY;INTERVAL=1")["rrule"],
                         "FREQ=HOURLY;INTERVAL=1")
        self.assertEqual(m.check_schedule("FREQ=HOURLY")["rrule"],
                         "FREQ=HOURLY;INTERVAL=1")

    def test_lowercase_freq_accepted_and_normalised(self):
        """RFC 5545 §2：枚举属性值不区分大小写——`freq=hourly` 不构成违规。

        大小写本身不能当拒绝理由：合法输入被拒 = 校验比 RFC 还严，
        那不是安全，是把用户的合法排程挡在门外。
        """
        res = m.check_schedule("freq=hourly;interval=1")
        self.assertEqual(res["freq"], "HOURLY")
        self.assertEqual(res["interval"], 1)
        self.assertEqual(res["rrule"], "FREQ=HOURLY;INTERVAL=1")

    def test_internal_whitespace_rejected(self):
        """旧版 `.replace(" ", "")` 会把 `FREQ=HO URLY` 悄悄修补成合法输入。"""
        for bad in ("FREQ=HO URLY", "FREQ=HOURLY ;INTERVAL=1", "FREQ=HOUR LY;INTERVAL=1"):
            with self.subTest(rrule=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    def test_interval_strict_decimal(self):
        """INTERVAL 必须按 RFC 十进制整数解析：`int()` 会接受 '1_0'、' 1' 这类串。"""
        for bad in ("FREQ=HOURLY;INTERVAL=1_0", "FREQ=HOURLY;INTERVAL=0x1",
                    "FREQ=HOURLY;INTERVAL=1.0", "FREQ=HOURLY;INTERVAL=+2",
                    "FREQ=HOURLY;INTERVAL=-1", "FREQ=HOURLY;INTERVAL=１"):
            with self.subTest(rrule=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    def test_unsupported_rule_part_rejected(self):
        """BYxxx/UNTIL/COUNT 会改变触发语义，不得静默忽略后照样下发。"""
        for bad in ("FREQ=HOURLY;BYHOUR=9", "FREQ=HOURLY;UNTIL=20260101T000000Z",
                    "FREQ=HOURLY;COUNT=5"):
            with self.subTest(rrule=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    def test_malformed_rule_part_rejected(self):
        """没有 '='、空值、空 rule part 一律拒绝——旧版 `if "=" in chunk` 会整段忽略。"""
        for bad in ("FREQ", "FREQ=", "FREQ=HOURLY;;INTERVAL=1", "FREQ=HOURLY;INTERVAL",
                    ";FREQ=HOURLY"):
            with self.subTest(rrule=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    def test_rrule_part_regex_rejects_newline_in_value(self):
        """F-22：`_RRULE_PART_RE` 的 `.` 配 re.S 会跨行，`INTERVAL=1\\nX=2`
        曾被当成单个合法 VALUE 放行——换行必须是畸形 rule part。"""
        for bad in ("FREQ=HOURLY;INTERVAL=1\nX=2", "FREQ=HO\r\nHOURLY",
                    "FREQ=HOURLY\n;INTERVAL=1"):
            with self.subTest(rrule=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    def test_rrule_rejects_leading_trailing_newline(self):
        """F-22（第30轮）：`.strip()` 会吃掉首尾换行——必须在清理前拒绝 CR/LF。"""
        for bad in ("FREQ=HOURLY\n", "\nFREQ=HOURLY", "FREQ=HOURLY\r\n",
                    "\r\nFREQ=HOURLY\r\n"):
            with self.subTest(rrule=bad):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    def test_huge_interval_does_not_escape_as_exception(self):
        """Python 3.11+ 对超长十进制串 int() 会抛 ValueError（位数上限 4300）——
        从 check_schedule 里逃逸出去就是异常逃逸（与 F-07 同型）。"""
        for bad in ("FREQ=HOURLY;INTERVAL=" + "9" * 5000,
                    "FREQ=HOURLY;INTERVAL=" + "9" * 4301,
                    "FREQ=HOURLY;INTERVAL=" + "0" * 5000):
            with self.subTest(length=len(bad)):
                with self.assertRaises(m.ScheduleError):
                    m.check_schedule(bad)

    def test_only_rrule_field_is_executable(self):
        """契约：唯一可执行字段是 `rrule`；原始串只能作为审计留档，不得被误当下发值。"""
        res = m.check_schedule("freq=hourly")
        self.assertEqual(res["rrule"], "FREQ=HOURLY;INTERVAL=1")
        self.assertEqual(res["executable_field"], "rrule")
        self.assertEqual(res["original_input_for_audit_only"], "freq=hourly")
        for k in res:
            if k != "executable_field":
                self.assertNotIn(k, ("rrule_input_echo", "rrule_canonical"),
                                 "不得再留容易被误当下发值的字段名：%s" % k)

    def test_oneshot_within_hour_ok(self):
        from datetime import datetime, timedelta
        at = (datetime.now().astimezone() + timedelta(minutes=30)).isoformat()
        self.assertTrue(m.check_oneshot(at)["lifetime_ok"])
        # Z 后缀等价于 +00:00，也要能过
        utc = (datetime.now().astimezone() + timedelta(minutes=30)).astimezone(
            __import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertTrue(m.check_oneshot(utc)["lifetime_ok"])

    def test_oneshot_in_the_past_rejected(self):
        from datetime import datetime, timedelta
        at = (datetime.now().astimezone() - timedelta(minutes=1)).isoformat()
        with self.assertRaises(m.ScheduleError):
            m.check_oneshot(at)

    def test_oneshot_without_timezone_rejected(self):
        with self.assertRaises(m.ScheduleError):
            m.check_oneshot("2026-11-19T16:00:00")

    def test_oneshot_beyond_one_hour_rejected(self):
        from datetime import datetime, timedelta
        at = (datetime.now().astimezone() + timedelta(hours=3)).isoformat()
        with self.assertRaises(m.ScheduleError):
            m.check_oneshot(at)

    def test_oneshot_bad_now_never_escapes_typeerror(self):
        """F-28：`now` 非 datetime / naive 时只能抛 ScheduleError，不得让 TypeError 逃逸。

        旧版 `base = now or datetime.now(dt.tzinfo)` 直接参与减法：naive datetime
        抛 "can't subtract offset-naive and offset-aware"，字符串抛 TypeError。
        调用方按 ScheduleError 处理，异常一逃逸就等于校验器自己崩了（与 F-07 同型）。
        """
        from datetime import datetime, timedelta
        at = (datetime.now().astimezone() + timedelta(minutes=30)).isoformat()
        for bad in (datetime.now(),              # naive
                    "2026-11-19T00:00:00+08:00",  # 字符串
                    12345):                       # 非时间类型
            with self.assertRaises(m.ScheduleError):
                m.check_oneshot(at, now=bad)

    def test_oneshot_echoes_canonical_iso(self):
        """F-29：回显必须是规范化 ISO，原始串只进 audit 字段（校验语义=下发语义）。"""
        from datetime import datetime, timedelta, timezone
        base = datetime.now(timezone.utc) + timedelta(minutes=30)
        for raw in (base.strftime("%Y-%m-%d %H:%M:%S+00:00"),   # 空格分隔
                    base.strftime("%Y%m%dT%H%M%S+0000"),        # 紧凑
                    base.strftime("%Y-%m-%dT%H:%M:%SZ"),        # Z 后缀
                    base.strftime("%Y-%m-%dT%H:%M+00:00")):     # 无秒
            res = m.check_oneshot(raw)
            self.assertEqual(res["scheduled_at"], datetime.fromisoformat(raw).isoformat(),
                             "回显必须是规范化 ISO，不得原样透传用户写法（F-29）")
            self.assertEqual(res["original_input_for_audit_only"], raw)
            self.assertEqual(res["executable_field"], "scheduled_at")

    def test_cli_check_name_and_schedule(self):
        p = subprocess.run([sys.executable, SCRIPT, "--check-name", "配额 盘点（只读）",
                            "--argv", "--rotation"], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout)
        p = subprocess.run([sys.executable, SCRIPT, "--check-name", "配额 删除（只读）"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        self.assertEqual(p.returncode, 2)
        p = subprocess.run([sys.executable, SCRIPT, "--check-schedule", "FREQ=DAILY;BYHOUR=9"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        self.assertEqual(p.returncode, 2)


if __name__ == "__main__":
    unittest.main()
