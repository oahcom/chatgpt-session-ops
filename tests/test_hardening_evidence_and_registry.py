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


class TestEvidenceMatrix(unittest.TestCase):
    """反夸大校验：`baselines.md` 的每条判定口径都必须在矩阵里有且只有一行，
    且引用的用例名/符号必须真实存在。

    这一条测试是给「文档说可判定、代码里没有」这类漂移上闸：只要有人新增条款
    不补证据、或删了用例却留着引用，测试立刻红。
    """

    ROOT = os.path.dirname(HERE)

    def _read(self, *parts):
        with open(os.path.join(self.ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def _clauses(self):
        text = self._read("references", "baselines.md")
        ids = re.findall(r"^\|\s*\*\*(" + CLAUSE_ID + r")\*\*\s*\|", text, re.M)
        ids += re.findall(r"^###\s+(" + CLAUSE_ID + r")\s", text, re.M)
        return ids

    def _rows(self):
        rows = {}
        for line in self._read("references", "evidence-matrix.md").splitlines():
            m = re.match(r"^\|\s*(" + CLAUSE_ID + r")\s*\|(.*)$", line)
            if m:
                rows.setdefault(m.group(1), []).append(m.group(2))
        return rows

    def test_every_clause_has_exactly_one_row(self):
        # 阳性对照：守卫必须能识别带后缀的条款 id。
        # 没有这一条，把 CLAUSE_ID 退回 `[A-E]\d{1,2}` 不会有任何用例变红——
        # 一个只能靠「今天恰好没有后缀条款」才成立的守卫，等于没守卫。
        # 探针用与 _clauses/_rows 完全相同的三段脱衣，不是单拿 CLAUSE_ID 试。
        probe = "| **B15-R** | x |\n### A4-R 标题\n| B15-R | row |\n"
        with self.subTest(probe="table-row"):
            self.assertEqual(
                re.findall(r"^\|\s*\*\*(" + CLAUSE_ID + r")\*\*\s*\|", probe, re.M),
                ["B15-R"],
                "条款表格行解析不认带后缀的 id",
            )
        with self.subTest(probe="heading"):
            self.assertEqual(
                re.findall(r"^###\s+(" + CLAUSE_ID + r")\s", probe, re.M), ["A4-R"],
                "条款标题解析不认带后缀的 id",
            )
        with self.subTest(probe="matrix-row"):
            self.assertEqual(
                [m.group(1) for m in re.finditer(
                    r"^\|\s*(" + CLAUSE_ID + r")\s*\|(.*)$", probe, re.M)],
                ["B15-R"],
                "证据矩阵行解析不认带后缀的 id",
            )
            # 类别字母仍然是封闭集：不能为了兼容后缀把 Z9 也放进来
            self.assertIsNone(re.search(r"^\|\s*(" + CLAUSE_ID + r")\s*\|", "| Z9 | x |"),
                              "条款 id 语法不能接受 A–E 之外的类别")

        clauses, rows = self._clauses(), self._rows()
        self.assertTrue(clauses, "没解析到任何条款，解析规则失效")
        missing = sorted(set(clauses) - set(rows))
        extra = sorted(set(rows) - set(clauses))
        dup = sorted(c for c, v in rows.items() if len(v) > 1)
        self.assertEqual(missing, [], "这些条款在证据矩阵里没有对应行")
        self.assertEqual(extra, [], "证据矩阵里有 baselines.md 不存在的条款")
        self.assertEqual(dup, [], "同一术语出现多行（重复计数）")

    def test_citations_resolve(self):
        test_names = set()
        for fn in sorted(os.listdir(HERE)):
            if fn.startswith("test_") and fn.endswith(".py"):
                with open(os.path.join(HERE, fn), encoding="utf-8") as f:
                    test_names |= set(re.findall(r"def (test_\w+)\s*\(", f.read()))
        scripts = ""
        for dirpath, dirnames, filenames in os.walk(os.path.join(self.ROOT, "scripts")):
            dirnames[:] = [name for name in dirnames if name != "__pycache__"]
            for fn in filenames:
                if fn.endswith(".py"):
                    with open(os.path.join(dirpath, fn), encoding="utf-8") as f:
                        scripts += f.read()
        symbols = set(re.findall(r"^\s*(?:def|class)\s+([A-Za-z_]\w*)", scripts, re.M))
        symbols |= set(re.findall(r"^([A-Z][A-Z0-9_]*)\s*=", scripts, re.M))
        for clause, cells in self._rows().items():
            for tok in re.findall(r"(test|code|live|human):([^\s|`]+)", " ".join(cells)):
                kind, value = tok
                with self.subTest(clause=clause, kind=kind, value=value):
                    if kind == "test":
                        self.assertIn(value, test_names, "%s 引用了不存在的用例 %s" % (clause, value))
                    elif kind == "code":
                        self.assertIn(value.split(".")[-1], symbols,
                                      "%s 引用了不存在的符号 %s" % (clause, value))
                    elif kind == "live":
                        self.assertRegex(value, r"^\d{4}-\d{2}-\d{2}$")
                        self.assertLessEqual(value, time.strftime("%Y-%m-%d"),
                                             "%s 的实测日期在未来" % clause)
                    else:
                        self.assertTrue(value.strip(), "%s 的人判理由为空" % clause)

    def test_levels_are_consistent_with_evidence(self):
        """等级不是标签，得和证据类型对得上：FULL 必须有 test:，CODE_ONLY 不许有 test:。

        第九轮审查抓到的正是「有 test: 就算兜底」的高估；等级列必须能反过来约束证据。
        """
        allowed = {"FULL", "PARTIAL", "CODE_ONLY", "HUMAN"}
        for clause, cells in self._rows().items():
            joined = " ".join(cells)
            m = re.search(r"\*\*([A-Z_]+)\*\*", joined)
            with self.subTest(clause=clause):
                self.assertIsNotNone(m, "%s 缺少等级" % clause)
                level = m.group(1)
                self.assertIn(level, allowed)
                has_test = "test:" in joined
                has_code = "code:" in joined
                has_human = "human:" in joined
                if level == "FULL":
                    self.assertTrue(has_test, "FULL 必须有用例")
                elif level == "PARTIAL":
                    self.assertTrue(has_test or has_code, "PARTIAL 至少要有用例或符号")
                    self.assertTrue(has_human, "PARTIAL 必须写清缺哪一半")
                elif level == "CODE_ONLY":
                    self.assertTrue(has_code, "CODE_ONLY 必须有符号")
                    self.assertFalse(has_test, "CODE_ONLY 不该引用用例")
                else:
                    self.assertTrue(has_human, "HUMAN 必须给理由")

    def _level_of(self):
        out = {}
        for clause, cells in self._rows().items():
            m = re.search(r"\*\*([A-Z_]+)\*\*", " ".join(cells))
            out[clause] = m.group(1) if m else None
        return out

    def test_stats_table_matches_rows(self):
        """统计表与正文行必须逐条对得上。

        事故：统计是手写的，改了一条等级却忘了改表，于是「20 条 FULL」和表里
        列了 19 个 ID 长期并存——读者只信数字，不会去数。这里双向核：
        数字 == 列出的 ID 个数 == 正文里该等级的行数。
        """
        text = self._read("references", "evidence-matrix.md")
        level_of = self._level_of()
        stated = {}
        for line in text.splitlines():
            m = re.match(r"^\|\s*(FULL|PARTIAL|CODE_ONLY|HUMAN)\s*\|\s*(\d+)\s*\|(.*)$", line)
            if m:
                stated[m.group(1)] = (int(m.group(2)),
                                      m.group(3).replace("|", " ").split())
        self.assertEqual(sorted(stated), ["CODE_ONLY", "FULL", "HUMAN", "PARTIAL"],
                         "统计表解析失败：四个等级没找齐")
        for level, (count, ids) in stated.items():
            actual = sorted(c for c, v in level_of.items() if v == level)
            with self.subTest(level=level):
                self.assertEqual(count, len(ids), "%s 的条数与列出的 ID 个数不符" % level)
                self.assertEqual(sorted(ids), actual, "%s 的 ID 列表与正文行不符" % level)
        m = re.search(r"^\|\s*合计\s*\|\s*(\d+)\s*\|", text, re.M)
        self.assertIsNotNone(m, "统计表缺合计行")
        self.assertEqual(int(m.group(1)), len(level_of), "合计与正文行数不符")

    def test_prose_counts_match_rows(self):
        """正文里手写的「49 条 / FULL 20 条 / 32 条有离线用例」也必须对得上行。"""
        level_of = self._level_of()
        total = len(level_of)
        counts = {lv: sum(1 for v in level_of.values() if v == lv)
                  for lv in ("FULL", "PARTIAL", "CODE_ONLY", "HUMAN")}

        base = self._read("references", "baselines.md")
        for n in re.findall(r"当前分布（(\d+) 条", base):
            self.assertEqual(int(n), total, "baselines.md 的当前分布总数与矩阵行数不符")
        for level, n in re.findall(r"\*\*(FULL|PARTIAL|CODE_ONLY|HUMAN) (\d+) 条\*\*", base):
            self.assertEqual(int(n), counts[level],
                             "baselines.md 里 %s 的条数与矩阵不符" % level)

        matrix = self._read("references", "evidence-matrix.md")
        for n in re.findall(r"的 (\d+) 条判定口径", matrix):
            self.assertEqual(int(n), total, "evidence-matrix.md 开头声明的条款数与行数不符")
        m = re.search(r"(\d+) 条里 \*\*(\d+) 条（\d+%）真正机械化\*\*，(\d+) 条半机械化，"
                      r"(\d+) 条只有代码，(\d+) 条人判", matrix)
        self.assertIsNotNone(m, "矩阵结论段解析失败")
        self.assertEqual((int(m.group(1)), int(m.group(2)), int(m.group(3)),
                          int(m.group(4)), int(m.group(5))),
                         (total, counts["FULL"], counts["PARTIAL"],
                          counts["CODE_ONLY"], counts["HUMAN"]),
                         "矩阵结论段的四个数字与正文行不符")

        skill = self._read("SKILL.md")
        m = re.search(r"(\d+) 条有离线用例、(\d+) 条只有代码、(\d+) 条纯人判", skill)
        self.assertIsNotNone(m, "SKILL.md 的证据分布解析失败")
        self.assertEqual(int(m.group(1)), counts["FULL"] + counts["PARTIAL"],
                         "「有离线用例」应等于 FULL + PARTIAL")
        self.assertEqual(int(m.group(2)), counts["CODE_ONLY"])
        self.assertEqual(int(m.group(3)), counts["HUMAN"])

    def test_claimed_regression_count_matches_actual(self):
        """文档里写的「N 条回归」必须等于真实用例数。

        事故：一轮里改了三次用例数，`SKILL.md` 还写着 158、矩阵写 151——这种漂移
        人眼抓不住，只能让测试自己数 `def test_`。
        """
        seen_tests = set()
        for mod_file in HARDENING_SPLIT_FILES:
            mod_path = os.path.join(HERE, mod_file)
            if os.path.exists(mod_path):
                tests_src = open(mod_path, encoding="utf-8").read()
                seen_tests.update(re.findall(r"^\s+def (test_\w+)\s*\(", tests_src, re.M))
        actual = len(seen_tests)
        self.assertGreater(actual, 100, "用例数解析失败，规则可能没匹配上")
        claims = []
        files = (("SKILL.md", ("SKILL.md",)),
                 ("baselines.md", ("references", "baselines.md")),
                 ("evidence-matrix.md", ("references", "evidence-matrix.md")))
        pats = (r"当前回归 (\d+) 条", r"当前 (\d+) 条回归", r"全绿（当前 (\d+) 条）",
                r"离线回归（(\d+) 条）", r"(\d+) 条，覆盖 id 校验",
                r"会直接红。当前 (\d+) 条。")
        for label, parts in files:
            text = self._read(*parts)
            for pat in pats:
                for n in re.findall(pat, text):
                    claims.append((label, int(n)))
        self.assertTrue(claims, "一个回归条数声明都没找到，规则失效")
        for fn, n in claims:
            with self.subTest(file=fn, claimed=n):
                self.assertEqual(n, actual,
                                 "%s 声称 %d 条回归，实际 %d 条" % (fn, n, actual))

    def test_no_row_is_evidence_free(self):
        for clause, cells in self._rows().items():
            joined = " ".join(cells)
            with self.subTest(clause=clause):
                self.assertRegex(joined, r"(test|code|live|human):",
                                 "%s 没有任何证据标注" % clause)

class TestReviewLog(unittest.TestCase):
    """§F 审查记录自洽：轮数声明、轮次连续性、每轮有裁定。

    第六轮审查抓到过「轮次表不全」，第十四轮之后这条仍是手写的——手写就会漏。
    这里只做三件可判定的事：声明几轮 = 表里有几行；行号从 1 连续到 N；
    每行都写了裁定（`PASS` / `NEEDS-REVISION`），不许有「待裁定」蒙混。
    """

    ROOT = os.path.dirname(HERE)
    CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
          "七": 7, "八": 8, "九": 9, "十": 10}

    @classmethod
    def _cn2int(cls, s):
        if "十" not in s:
            return cls.CN[s]
        head, _, tail = s.partition("十")
        return (cls.CN[head] if head else 1) * 10 + (cls.CN[tail] if tail else 0)

    def _text(self):
        with open(os.path.join(self.ROOT, "references", "baselines.md"), encoding="utf-8") as f:
            return f.read()

    def _section(self):
        text = self._text()
        i = text.index("## F. 审查记录与未采纳项")
        j = text.index("## G. 证据矩阵")
        return text[i:j]

    def _rows(self):
        # 只在 §F 内找「| 数字 | 版本 | 裁定 |」的行：整篇扫描会把 C 类配方表也算进来
        return re.findall(r"^\|\s*(\d{1,2})\s*\|\s*(v[\d.]+[^|]*)\|([^|]*)\|([^|]*)\|",
                          self._section(), re.M)

    def test_declared_round_count_matches_table(self):
        text = self._text()
        m = re.search(r"经 ChatGPT 思考模式\*\*([一二三四五六七八九十]+)轮对外对抗审查", text)
        self.assertIsNotNone(m, "找不到「N 轮对外对抗审查」的声明")
        declared = self._cn2int(m.group(1))
        rows = self._rows()
        self.assertTrue(rows, "§F 轮次表一行都没解析到")
        nums = [int(r[0]) for r in rows]
        self.assertEqual(nums, list(range(1, len(nums) + 1)),
                         "轮次编号不连续或有重复：%s" % nums)
        self.assertEqual(declared, len(nums),
                         "开头声明 %d 轮，表里有 %d 行" % (declared, len(nums)))

    def test_every_round_has_verdict(self):
        for num, ver, _verdict, _note in self._rows():
            with self.subTest(round=num):
                self.assertRegex(ver, r"v\d\.\d", "第 %s 轮没写受审版本" % num)
                self.assertRegex(_verdict, r"PASS|NEEDS-REVISION",
                                 "第 %s 轮没写裁定" % num)


if __name__ == "__main__":
    unittest.main()
