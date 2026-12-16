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


class TestStateFiles(TmpBase):
    def test_corrupt_json_is_quarantined_not_silently_lost(self):
        data = {("id%d" % i): {"account": "acct1"} for i in range(5)}
        m._save_json(m.CONV_MAP_FILE, data)
        with open(m.CONV_MAP_FILE, "w", encoding="utf-8") as f:
            f.write('{"broken": ')  # 模拟进程被杀写了一半

        got = m._load_json(m.CONV_MAP_FILE, {})
        self.assertEqual(got, {})
        bads = [n for n in os.listdir(self.tmp) if ".corrupt-" in n]
        self.assertEqual(len(bads), 1, "损坏文件应被隔离而不是直接覆盖")
        self.assertEqual(_read(os.path.join(self.tmp, bads[0])), '{"broken": ')

    def test_default_is_deep_copied(self):
        shared = {}
        first = m._load_json(os.path.join(self.tmp, "nope.json"), shared)
        first["polluted"] = 1
        second = m._load_json(os.path.join(self.tmp, "nope.json"), shared)
        self.assertEqual(second, {})
        self.assertEqual(shared, {}, "默认值不能被上一次调用改脏")

    def test_empty_file_is_not_quarantined(self):
        p = os.path.join(self.tmp, "empty.json")
        m._atomic_write(p, "")
        self.assertEqual(m._load_json(p, {"k": 1}), {"k": 1})
        self.assertFalse([n for n in os.listdir(self.tmp) if ".corrupt-" in n])

    def test_top_level_type_mismatch_is_quarantined(self):
        """F-34：合法 JSON 但顶层不是预期形状（手改成 []）＝损坏，与语法坏同罪。"""
        p = os.path.join(self.tmp, "shape.json")
        m._atomic_write(p, "[1, 2, 3]")
        got = m._load_json(p, {})
        self.assertEqual(got, {}, "顶层类型不符必须回落默认值，不得把 list 当 dict 返回")
        bads = [n for n in os.listdir(self.tmp) if n.startswith("shape.json.corrupt-")]
        self.assertEqual(len(bads), 1, "类型坏也要隔离，否则下一次写会静默覆盖旧内容")

    def test_anon_sessions_shape_pollution_never_escapes(self):
        """F-34：sessions/条目/顶层形状坏时，读写 API 全部确定性结局。"""
        cid = "44444444-5555-4666-7777-888888888888"
        for blob in ({"sessions": "x"}, {"sessions": {cid: "notadict"}}, [1, 2]):
            with self.subTest(blob=blob):
                m._atomic_write(m.ANON_SESSIONS_FILE, json.dumps(blob))
                self.assertIsInstance(m.load_anon_sessions().get("sessions"), dict)
                self.assertIsNone(m.anon_session(cid), "坏条目不算会话")
                m.record_anon_session(cid, tab="t1")
                m.mark_anon_archived(cid, reason="r")
                self.assertEqual(m.anon_session(cid).get("status"), "archived")

    def test_atomic_write_leaves_no_tmp(self):
        p = os.path.join(self.tmp, "sub", "a.json")
        m._atomic_write(p, '{"a": 1}')
        self.assertTrue(os.path.exists(p))
        self.assertFalse(os.path.exists(p + ".tmp"))

    def test_atomic_write_cleans_tmp_on_failure(self):
        target = os.path.join(self.tmp, "sub")
        os.makedirs(target)  # 目标是目录 → 写入/替换必失败
        with self.assertRaises(Exception):
            m._atomic_write(target, "x")
        self.assertFalse(os.path.exists(target + ".tmp"))

    def test_tmp_is_in_same_dir_and_fsync_failure_cleans_up(self):
        """A20：tmp 必须同目录（同文件系统才原子）；fsync 失败要清 tmp 并抛出。"""
        path = os.path.join(self.tmp, "sub", "fsync.json")
        seen = {}
        real_fsync = os.fsync

        def boom(fd):
            seen["called"] = True
            raise OSError("disk says no")

        os.fsync = boom
        try:
            with self.assertRaises(OSError):
                m._atomic_write(path, "{}")
        finally:
            os.fsync = real_fsync
        self.assertTrue(seen.get("called"), "必须真的调用过 fsync")
        self.assertEqual([f for f in os.listdir(os.path.dirname(path)) if ".tmp" in f], [],
                         "fsync 失败后没清 tmp")
        self.assertFalse(os.path.exists(path), "失败不该留下目标文件")

    def test_replace_failure_cleans_up_and_keeps_old_content(self):
        path = os.path.join(self.tmp, "keep.json")
        m._atomic_write(path, '{"v": 1}')
        real_replace = os.replace

        def boom(src, dst):
            raise PermissionError("locked by another process")

        os.replace = boom
        try:
            with self.assertRaises(PermissionError):
                m._atomic_write(path, '{"v": 2}')
        finally:
            os.replace = real_replace
        self.assertEqual([f for f in os.listdir(self.tmp) if ".tmp" in f], [], "失败后留了 tmp")
        self.assertEqual(json.load(open(path, encoding="utf-8"))["v"], 1, "旧内容必须完好")

    def test_tmp_is_created_in_target_directory(self):
        """A20：tmp 必须与目标同目录（同文件系统才谈得上原子 replace）。"""
        path = os.path.join(self.tmp, "nested", "same-dir.json")
        seen = {}
        real = os.replace

        def spy(src, dst):
            seen["src"] = src
            return real(src, dst)

        os.replace = spy
        try:
            m._atomic_write(path, "{}")
        finally:
            os.replace = real
        self.assertEqual(os.path.dirname(os.path.abspath(seen["src"])),
                         os.path.dirname(os.path.abspath(path)))

    @unittest.skipUnless(os.name == "posix", "Windows 无法 open 目录，目录 fsync 无对应语义")
    def test_atomic_write_fsyncs_parent_directory(self):
        """A20（仅 POSIX）：replace 后必须 fsync 目录，否则断电可能丢目录项。

        Windows 上 os.open(dir) 直接 PermissionError，实现按降级处理——这也是 A20 只能
        记 PARTIAL 的原因：跨平台持久化语义无法用离线单测证明。
        """
        path = os.path.join(self.tmp, "dir-sync.json")
        seen = []
        real = os.fsync

        def spy(fd):
            try:
                seen.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            except OSError:
                seen.append(None)
            return real(fd)

        os.fsync = spy
        try:
            m._atomic_write(path, "{}")
        finally:
            os.fsync = real
        self.assertIn(True, seen, "no directory fsync (seen=%r)" % (seen,))
        self.assertIn(False, seen, "no file fsync")

    def test_atomic_write_uses_unique_tmp_names(self):        # 事故：固定 `.tmp` 时同进程两个线程写同一个临时文件，Windows 上 os.replace
        # 抛 WinError 32，线程被打死、锁留在原地 → 4 线程 ×20 次只落 60 条。
        # 真实用法是「先取 A22 锁再写」，所以这里也按锁串行，只校验 tmp 名唯一。
        path = os.path.join(self.tmp, "uniq.json")
        seen = []
        real = os.replace

        def spy(src, dst):
            seen.append(src)
            return real(src, dst)

        def w(i):
            with m._file_lock(path):
                m._atomic_write(path, json.dumps({"i": i}))

        os.replace = spy
        try:
            ts = [threading.Thread(target=w, args=(i,)) for i in range(4)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        finally:
            os.replace = real
        self.assertEqual(len(seen), 4)
        self.assertEqual(len(set(seen)), len(seen), "临时文件名重复：%r" % (seen,))
        for s in seen:
            self.assertIn(".tmp-%d-" % os.getpid(), s)
        self.assertEqual([f for f in os.listdir(self.tmp) if ".tmp" in f], [], "留下临时文件")

    def test_lock_is_reentrant(self):
        p = os.path.join(self.tmp, "x.json")
        with m._file_lock(p):
            with m._file_lock(p):  # 重入不能自锁
                m._atomic_write(p, "{}")
        self.assertFalse(os.path.exists(p + ".lock"), "退出后应清掉锁文件")

    def test_stale_lock_is_reclaimed(self):
        p = os.path.join(self.tmp, "y.json")
        lock = p + ".lock"
        open(lock, "w").close()
        old = time.time() - (m.LOCK_STALE_SEC + 30)
        os.utime(lock, (old, old))
        t0 = time.time()
        with m._file_lock(p):
            m._atomic_write(p, "{}")
        self.assertLess(time.time() - t0, LOCK_WALL_CLOCK_GUARD_SEC,
                        "残留锁回收挂死（10s 挂死保护；正常应毫秒级，不该等满 timeout）")
        self.assertFalse(os.path.exists(lock))

    def test_lock_dead_holder_reclaimed_before_stale_age(self):
        """持有者确认已死 → 立即可回收，与锁的年龄无关。

        年龄门槛 LOCK_STALE_SEC=60 比等待上限 LOCK_TIMEOUT_SEC=3 大一个数量级，
        「先看年龄再看死活」等于「崩在 60 秒内留下的锁谁都回收不了」。
        """
        p = os.path.join(self.tmp, "young-dead.json")
        lock = p + ".lock"
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": 999999, "process_start_time": 1,
                       "created_at": time.time()}, f)   # 刚创建，远未满 60s
        self.assertTrue(m._lock_holder_stale(lock),
                        "确认已死的锁与年龄无关，必须可回收")
        t0 = time.time()
        with m._file_lock(p, timeout=2, strict=True):
            pass
        self.assertLess(time.time() - t0, LOCK_WALL_CLOCK_GUARD_SEC,
                        "回收已死的锁挂死（10s 挂死保护；正常应毫秒级）")
        self.assertFalse(os.path.exists(lock))

    @unittest.skipUnless(os.name == "nt", "WinError 32（共享冲突）是 Windows 独有")
    def test_lock_released_while_waiter_holds_it_open_is_reclaimable(self):
        """事故复现：释放的瞬间恰好有等待者 open 着锁文件。

        `_lock_holder_stale` 每次抢锁失败都会 open(lock) 读身份——等待者的句柄
        让 `os.remove` 抛 WinError 32。旧实现 `except OSError: pass` 吞掉它，
        留下「活 pid + 匹配启动时间」的锁：判定永远为活，之后每次抢锁都要等满
        timeout 抛 LockTimeout，跨进程永久死锁（不是等 60 秒就能好）。
        """
        p = os.path.join(self.tmp, "hold.json")
        lock = p + ".lock"
        opened, done = threading.Event(), threading.Event()

        def waiter():                     # 与 _lock_holder_stale 的读法一致
            while not os.path.exists(lock):
                time.sleep(0.001)
            with open(lock, "r", encoding="utf-8") as f:
                opened.set()
                done.wait(1.0)            # 把句柄横跨整个释放过程
                f.read()

        t = threading.Thread(target=waiter)
        t.start()
        try:
            with m._file_lock(p, timeout=5, strict=True):
                self.assertTrue(opened.wait(2.0), "等待者应已打开锁文件")
                time.sleep(0.05)
            # 删不掉也必须放弃持有者身份，否则就是永久死锁
            self.assertTrue(m._lock_holder_stale(lock),
                            "删不掉的残留锁必须立刻可回收，而不是继续宣称活持有者")
        finally:
            done.set()
            t.join()
        t0 = time.time()
        with m._file_lock(p, timeout=2, strict=True):
            pass
        self.assertLess(time.time() - t0, LOCK_WALL_CLOCK_GUARD_SEC,
                        "释放后重新抢锁挂死（10s 挂死保护；正常应毫秒级，不该等满 timeout）")
        self.assertFalse(os.path.exists(lock), "重新抢锁并释放后不该残留锁文件")

    def test_concurrent_updates_do_not_lose_writes(self):
        p = os.path.join(self.tmp, "cnt.json")
        m._save_json(p, {"n": 0})

        def worker():
            for _ in range(20):
                m._update_json(p, lambda d: d.__setitem__("n", d["n"] + 1), {"n": 0})

        ts = [threading.Thread(target=worker) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(m._load_json(p, {})["n"], 80)

    def test_thread_lock_serialises_same_process(self):
        """同进程两线程必须由 threading.Lock 串行——不依赖文件锁（Windows 上 O_EXCL+fsync 太慢）。"""
        p = os.path.join(self.tmp, "tl.json")
        lk1 = m._thread_lock_for(p)
        lk2 = m._thread_lock_for(p)
        self.assertIs(lk1, lk2, "同路径应返回同一个线程锁")
        self.assertTrue(lk1.acquire(blocking=False))
        self.assertFalse(lk2.acquire(blocking=False), "第一个线程持有时第二个不该拿到")
        lk1.release()
        self.assertTrue(lk2.acquire(blocking=False), "释放后应可获取")
        lk2.release()

    def test_strict_update_raises_locktimeout_not_silent(self):
        """strict=True 超时必须抛 LockTimeout，绝不「跳过加锁继续写」。"""
        p = os.path.join(self.tmp, "st.json")
        m._save_json(p, {"n": 0})
        lk = m._thread_lock_for(p)
        lk.acquire()
        try:
            with self.assertRaises(m.LockTimeout):
                m._update_json(p, lambda d: d.__setitem__("n", 1), {"n": 0},
                               timeout=0.2, retries=1)
        finally:
            lk.release()
        self.assertEqual(m._load_json(p, {})["n"], 0, "超时后不该写入")

    def test_strict_save_raises_locktimeout_not_silent(self):
        """strict=True 的 _save_json 超时必须抛 LockTimeout，绝不无锁写。"""
        p = os.path.join(self.tmp, "ss.json")
        m._save_json(p, {"n": 0})
        lk = m._thread_lock_for(p)
        lk.acquire()
        try:
            with self.assertRaises(m.LockTimeout):
                m._save_json(p, {"n": 99}, timeout=0.2)
        finally:
            lk.release()
        self.assertEqual(m._load_json(p, {})["n"], 0, "超时后不该写入")

    def test_file_lock_defaults_to_strict(self):
        """默认必须 fail-closed：业务代码不显式写 strict=False 就拿不到宽松路径（误用边界）。"""
        import inspect
        sig = inspect.signature(m._file_lock)
        self.assertIs(sig.parameters["strict"].default, True,
                      "_file_lock 默认应为 strict=True")

    def test_proc_state_three_way_semantics(self):
        """F-03：进程判定必须三态。查不到（UNKNOWN）≠ 死了（DEAD）。"""
        self.assertEqual(m._proc_state(os.getpid()), m.PROC_ALIVE, "自己应判 ALIVE")
        self.assertEqual(m._proc_state(999999), m.PROC_DEAD, "不存在的 pid 应判 DEAD")
        self.assertEqual(m._proc_state("garbage"), m.PROC_UNKNOWN, "不可解析 pid 应判 UNKNOWN")
        self.assertEqual(m._proc_state(None), m.PROC_UNKNOWN)
        self.assertEqual(m._proc_state(-5), m.PROC_UNKNOWN, "非法 pid 应判 UNKNOWN")
        # Windows 错误码映射：明确不存在 → DEAD，无权限等 → UNKNOWN
        self.assertEqual(m._win_open_error_to_state(87), m.PROC_DEAD)    # ERROR_INVALID_PARAMETER
        self.assertEqual(m._win_open_error_to_state(1168), m.PROC_DEAD)  # ERROR_NOT_FOUND
        self.assertEqual(m._win_open_error_to_state(5), m.PROC_UNKNOWN)  # ERROR_ACCESS_DENIED
        self.assertEqual(m._win_open_error_to_state(0), m.PROC_UNKNOWN)  # 意外值保守处理

    def test_linux_proc_stat_start_time_parses_field_22(self):
        """Linux comm may contain spaces and ')'; starttime is stat field 22."""
        fields = ["S"] + ["0"] * 18 + ["98765"]
        raw = "4242 (worker ) with parens) " + " ".join(fields)
        self.assertEqual(m._parse_linux_proc_stat_start_ticks(raw), 98765)
        self.assertEqual(m._parse_linux_proc_stat_start_ticks(raw, expected_pid=4242), 98765)
        self.assertIsNone(m._parse_linux_proc_stat_start_ticks(raw, expected_pid=4343))
        self.assertIsNone(m._parse_linux_proc_stat_start_ticks("4242 (broken"))
        self.assertIsNone(m._parse_linux_proc_stat_start_ticks("4242 (x) S 1 2"))
        self.assertIsNone(m._parse_linux_proc_stat_start_ticks(
            "4242 worker) " + " ".join(fields)))
        self.assertIsNone(m._parse_linux_proc_stat_start_ticks(
            "4242 ) " + " ".join(fields)))
        invalid = fields[:]
        invalid[19] = "not-a-tick"
        self.assertIsNone(m._parse_linux_proc_stat_start_ticks(
            "4242 (worker) " + " ".join(invalid)))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux procfs identity")
    def test_proc_start_time_uses_boot_id_and_stat_starttime(self):
        pid = os.getpid()
        with open("/proc/%d/stat" % pid, encoding="ascii") as f:
            raw = f.read()
        ticks = m._parse_linux_proc_stat_start_ticks(raw)
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
            boot_id = f.read().strip()
        expected = "linux-proc-stat-v1:%s:%d" % (boot_id, ticks)
        self.assertEqual(m._linux_proc_start_identity(pid, raw, boot_id), expected)
        self.assertEqual(m._proc_start_time(pid), expected)
        self.assertIsNone(m._linux_proc_start_identity(pid, raw, None))
        self.assertIsNone(m._linux_proc_start_identity(pid, raw, "malformed-boot-id"))
        self.assertIsNone(m._linux_proc_start_identity(pid + 1, raw, boot_id))
        real_open = open
        def missing_proc_stat(path, *args, **kwargs):
            if path == "/proc/%d/stat" % pid:
                raise FileNotFoundError(path)
            return real_open(path, *args, **kwargs)
        def missing_boot_id(path, *args, **kwargs):
            if path == "/proc/sys/kernel/random/boot_id":
                raise PermissionError(path)
            return real_open(path, *args, **kwargs)
        with mock.patch("builtins.open", side_effect=missing_proc_stat):
            self.assertIsNone(m._proc_start_time(pid))
        with mock.patch("builtins.open", side_effect=missing_boot_id):
            self.assertIsNone(m._proc_start_time(pid))
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertIsNone(m._proc_start_time(pid), "non-Linux POSIX must fail closed")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux procfs identity")
    def test_legacy_proc_directory_mtime_is_not_pid_reuse_evidence(self):
        """Old numeric /proc/<pid> st_mtime records must fail closed during migration."""
        pid = os.getpid()
        legacy = os.stat("/proc/%d" % pid).st_mtime
        lock = os.path.join(self.tmp, "legacy-proc-mtime.lock")
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": pid, "process_start_time": legacy}, f)
        self.assertFalse(m._lock_holder_stale(lock))
        ok, why = m._lease_reclaimable({
            "run_id": "legacy", "lease_until": 0, "pid": pid,
            "process_start_time": legacy,
        }, now=time.time())
        self.assertFalse(ok)
        self.assertEqual(why, "identity_unreadable")
        current = m._proc_start_time(pid)
        prefix, boot_id, ticks = current.rsplit(":", 2)
        self.assertTrue(m._compare_process_start_times(current, current))
        self.assertFalse(m._compare_process_start_times(
            current, "%s:%s:%d" % (prefix, boot_id, int(ticks) + 1)))
        self.assertFalse(m._compare_process_start_times(
            current, "%s:12345678-1234-1234-1234-123456789abc:%s" % (prefix, ticks)))
        self.assertIsNone(m._compare_process_start_times(legacy, current))

    def test_proc_state_unknown_blocks_lock_reclaim(self):
        """F-03 事故路径：查询失败被当成死亡 → 活锁被误删。UNKNOWN 绝不能触发回收。"""
        p = os.path.join(self.tmp, "f03.json")
        lock = p + ".lock"
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": 4242, "process_start_time": 7,
                       "created_at": time.time() - 999}, f)
        real_state = m._proc_state
        m._proc_state = lambda pid: m.PROC_UNKNOWN   # 模拟无权限/查询失败
        try:
            self.assertFalse(m._lock_holder_stale(lock),
                             "UNKNOWN 不是死亡证据，不得判 stale")
            self.assertFalse(m._try_reclaim_stale(lock),
                             "UNKNOWN 状态下回收必须失败")
            self.assertTrue(os.path.exists(lock), "活锁被误删 = 跨进程互斥失效")
        finally:
            m._proc_state = real_state

    def test_proc_state_unknown_blocks_lease_reclaim(self):
        """F-03 租约同款：UNKNOWN 不得按 process_gone 回收。"""
        real_state = m._proc_state
        m._proc_state = lambda pid: m.PROC_UNKNOWN
        try:
            ok, why = m._lease_reclaimable({
                "run_id": "r1", "lease_until": time.time() - 1,
                "pid": 4242, "process_start_time": 7})
        finally:
            m._proc_state = real_state
        self.assertFalse(ok, "UNKNOWN 状态的租约禁止回收")
        self.assertEqual(why, "identity_unreadable")

    def test_proc_state_unknown_blocks_force_release(self):
        """F-03 强制恢复同款：UNKNOWN 无独立确认依据时必须拒绝。"""
        path = os.path.join(self.tmp, "lease-f03.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"pid": 4242, "process_start_time": 7, "run_id": "rid"}, f)
        approval = os.path.join(self.tmp, "approve-f03.json")
        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "looks dead"}, f)
        real_state = m._proc_state
        m._proc_state = lambda pid: m.PROC_UNKNOWN
        try:
            ok, why = m.lease_force_release(path, approval)
        finally:
            m._proc_state = real_state
        self.assertFalse(ok, "UNKNOWN 状态不得凭批准放行")
        self.assertEqual(why, "identity_unconfirmed")
        self.assertTrue(os.path.exists(path))

    def test_lock_pid_field_falsy_not_reclaimed_by_mtime(self):
        """F-04：pid 字段存在但假值（0/空串/None）= 新格式损坏，不得借 mtime 逃生。"""
        for bad in (0, "", None):
            lock = os.path.join(self.tmp, "f04-%s.lock" % bad)
            with open(lock, "w", encoding="utf-8") as f:
                json.dump({"pid": bad, "process_start_time": 7,
                           "created_at": time.time() - 999}, f)
            old = time.time() - (m.LOCK_STALE_SEC + 30)
            os.utime(lock, (old, old))   # mtime 很老，旧逻辑会直接判 stale
            self.assertFalse(m._lock_holder_stale(lock),
                             "假值 pid=%r 不得按 mtime 判 stale" % (bad,))
            self.assertFalse(m._try_reclaim_stale(lock))
            self.assertTrue(os.path.exists(lock), "假值 pid 锁被误删")

    def test_lock_pid_field_garbage_not_reclaimed(self):
        """F-04：pid 字段不可解析（字符串垃圾）→ UNKNOWN，不回收。"""
        lock = os.path.join(self.tmp, "f04-g.lock")
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": "not-a-pid", "process_start_time": 7,
                       "created_at": time.time() - 999}, f)
        old = time.time() - (m.LOCK_STALE_SEC + 30)
        os.utime(lock, (old, old))
        self.assertFalse(m._lock_holder_stale(lock))
        self.assertTrue(os.path.exists(lock))

    def test_lock_no_pid_field_uses_mtime(self):
        """老格式（无 pid 字段）仍走 mtime 判据——F-04 只堵「字段在但值坏」。"""
        lock = os.path.join(self.tmp, "f04-legacy.lock")
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"created_at": 1}, f)   # 有内容但无 pid 字段
        old = time.time() - (m.LOCK_STALE_SEC + 30)
        os.utime(lock, (old, old))
        self.assertTrue(m._lock_holder_stale(lock), "老格式应按 mtime 判 stale")

    def test_force_release_missing_pid_needs_identity_evidence(self):
        """F-05：可读租约但 pid 缺失——不得用 if pid 短路跳过身份确认。"""
        path = os.path.join(self.tmp, "lease-f05.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"run_id": "rid"}, f)   # 可读但无 pid
        approval = os.path.join(self.tmp, "approve-f05.json")
        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "looks dead"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertFalse(ok, "无 pid 的可读租约必须先要独立确认依据")
        self.assertEqual(why, "identity_unconfirmed")
        self.assertTrue(os.path.exists(path))
        # 带独立确认依据后按正常闸口放行
        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "looks dead",
                       "identity_evidence": "ps snapshot 2026-11-19"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertTrue(ok)
        self.assertEqual(why, "quarantined")

    def test_force_release_pid_zero_needs_identity_evidence(self):
        """F-05：pid=0 假值同款——不得绕过身份确认。"""
        path = os.path.join(self.tmp, "lease-f05b.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"pid": 0, "run_id": "rid"}, f)
        approval = os.path.join(self.tmp, "approve-f05b.json")
        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "looks dead"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertFalse(ok)
        self.assertEqual(why, "identity_unconfirmed")

    @unittest.skipIf(os.name != "nt", "Windows-only ctypes 原型")
    def test_win_k32_declares_handle_prototypes(self):
        """F-06：OpenProcess restype 必须是 HANDLE（指针宽度），否则 64 位截断句柄。"""
        import ctypes
        from ctypes import wintypes
        k32 = m._win_k32()
        self.assertIs(k32.OpenProcess.restype, wintypes.HANDLE,
                      "restype 必须 HANDLE，c_int 会在 64 位截断")
        self.assertIs(k32.GetExitCodeProcess.restype, wintypes.BOOL)
        self.assertIs(k32.CloseHandle.restype, wintypes.BOOL)
        self.assertIs(k32.GetProcessTimes.restype, wintypes.BOOL)
        # 真实句柄往返：拿当前进程、查退出码、拿启动时间、关闭——任何一步截断即炸
        h = k32.OpenProcess(0x1000, False, os.getpid())
        self.assertTrue(h)
        try:
            code = wintypes.DWORD()
            self.assertTrue(k32.GetExitCodeProcess(h, ctypes.byref(code)))
            self.assertEqual(code.value, 259)   # STILL_ACTIVE
        finally:
            self.assertTrue(k32.CloseHandle(h))
        self.assertIsNotNone(m._proc_start_time(os.getpid()),
                             "启动时间读取失败多半是句柄截断")

    def test_parse_pid_rejects_lossy_coercion(self):
        """F-07：int() 折叠通道全部封死——999999.9 不是 999999，True 不是 1。"""
        self.assertIsNone(m._parse_pid(999999.9), "float 截断会把非法 pid 变合法")
        self.assertIsNone(m._parse_pid(True), "bool 是 int 子类，int(True)==1")
        self.assertIsNone(m._parse_pid(False))
        self.assertIsNone(m._parse_pid(123.0), "整数值 float 也不收")
        self.assertIsNone(m._parse_pid(" 4242"), "带空白的串不是规范 pid")
        self.assertIsNone(m._parse_pid("42.2"))
        self.assertIsNone(m._parse_pid("0x10"))
        self.assertIsNone(m._parse_pid(""))
        self.assertIsNone(m._parse_pid(None))
        self.assertIsNone(m._parse_pid(-5))
        self.assertIsNone(m._parse_pid(0))
        self.assertEqual(m._parse_pid(4242), 4242, "合法正整数照常收")
        self.assertEqual(m._parse_pid("4242"), 4242, "纯数字串照常收")

    def test_parse_pid_overflow_string_returns_none(self):
        """F-07 残留（第二十三轮）：超长十进制串 int() 抛 ValueError/OverflowError 不得逃逸。"""
        huge = "9" * 5000   # Python 3.11+ int() 十进制串有位数限制
        self.assertIsNone(m._parse_pid(huge), "超长数字串必须返回 None，不得抛异常")
        # _proc_state 同样不得炸
        self.assertEqual(m._proc_state(huge), m.PROC_UNKNOWN,
                         "超长 pid 串查进程状态必须 UNKNOWN，不得异常穿透")
        # _lock_holder_stale 不回收
        lock = os.path.join(self.tmp, "f07-overflow.lock")
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": huge, "process_start_time": 7,
                       "created_at": time.time() - 999}, f)
        self.assertFalse(m._lock_holder_stale(lock),
                         "超长 pid 串的锁不得被回收")
        # _lease_reclaimable 返回 identity_unreadable
        info = {"run_id": "r1", "pid": huge,
                "lease_until": 0, "process_start_time": 7}
        ok, why = m._lease_reclaimable(info, now=time.time())
        self.assertFalse(ok)
        self.assertEqual(why, "identity_unreadable")

    def test_proc_state_rejects_float_and_bool_pid(self):
        """F-07：float/bool pid 必须 UNKNOWN，不得借 int() 折叠后查到 DEAD。"""
        self.assertEqual(m._proc_state(999999.9), m.PROC_UNKNOWN,
                         "int(999999.9)==999999 不存在会误判 DEAD")
        self.assertEqual(m._proc_state(True), m.PROC_UNKNOWN,
                         "int(True)==1 多半是活进程，会误判 ALIVE 放行另一侧")
        self.assertEqual(m._proc_state(False), m.PROC_UNKNOWN)

    def test_lock_float_pid_not_reclaimed(self):
        """F-07 事故复现：pid=999999.9 的锁，旧逻辑截断成 999999 判 DEAD 后误删。"""
        lock = os.path.join(self.tmp, "f07.lock")
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": 999999.9, "process_start_time": 7,
                       "created_at": time.time() - 999}, f)
        old = time.time() - (m.LOCK_STALE_SEC + 30)
        os.utime(lock, (old, old))
        self.assertFalse(m._lock_holder_stale(lock),
                         "float pid 不得被截断成整数后判死")
        self.assertTrue(os.path.exists(lock))

    def test_lock_corrupt_json_not_reclaimed_by_mtime(self):
        """F-08：非空损坏内容不是老格式，mtime 过期也不得借兼容路径回收。"""
        lock = os.path.join(self.tmp, "f08a.lock")
        with open(lock, "w", encoding="utf-8") as f:
            f.write("{broken")
        old = time.time() - (m.LOCK_STALE_SEC + 30)
        os.utime(lock, (old, old))
        self.assertFalse(m._lock_holder_stale(lock),
                         "损坏 JSON 不是「无 pid 字段」，不得走 mtime")
        self.assertFalse(m._try_reclaim_stale(lock))
        self.assertTrue(os.path.exists(lock))

    def test_lock_non_dict_json_not_reclaimed(self):
        """F-08：可解析但顶层不是字典（数组/标量）同样保守不回收。"""
        for raw in ("[1, 2]", "42", '"str"'):
            lock = os.path.join(self.tmp, "f08b-%s.lock" % abs(hash(raw)))
            with open(lock, "w", encoding="utf-8") as f:
                f.write(raw)
            old = time.time() - (m.LOCK_STALE_SEC + 30)
            os.utime(lock, (old, old))
            self.assertFalse(m._lock_holder_stale(lock),
                             "非字典内容 %r 不得回收" % raw)

    def test_lock_unreadable_not_reclaimed(self):
        """F-08：读取失败（路径是目录）≠ 旧格式，保守不回收。"""
        lock = os.path.join(self.tmp, "f08c.lock")
        os.makedirs(lock, exist_ok=True)   # open() 读目录必失败
        self.assertFalse(m._lock_holder_stale(lock),
                         "读不出来不得当老格式判 stale")

    def test_reclaim_removes_only_stale_lock(self):
        """确认已死的残留锁：回收成功，且只删这一份。"""
        p = os.path.join(self.tmp, "rc1.json")
        lock = p + ".lock"
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": 999999, "process_start_time": 1,
                       "created_at": time.time() - 999}, f)
        self.assertTrue(m._try_reclaim_stale(lock))
        self.assertFalse(os.path.exists(lock), "stale 锁应被删除")
        self.assertTrue(os.path.exists(lock + ".reclaim"),
                        "守卫文件是内核锁载体，必须常驻")

    def test_reclaim_does_not_delete_fresh_lock(self):
        """F-02 本质：迟到的回收者不得删掉「先删后建」的新锁（活锁）。"""
        p = os.path.join(self.tmp, "rc2.json")
        lock = p + ".lock"
        with m._file_lock(p):
            # 进程 A 持有新锁（活锁）。进程 B 按旧判定（stale）来回收——
            # 守卫内重新判定必须看到活锁，拒绝删除。
            self.assertFalse(m._try_reclaim_stale(lock),
                             "活锁绝不能被回收")
            self.assertTrue(os.path.exists(lock), "新锁必须原样存活")
        self.assertFalse(os.path.exists(lock), "退出后正常清理")

    def test_reclaim_race_two_threads_never_double_enter(self):
        """两线程同时抢一份 stale 锁：恰好一个回收成功，临界区绝不重叠。"""
        p = os.path.join(self.tmp, "rc3.json")
        lock = p + ".lock"
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": 999999, "process_start_time": 1,
                       "created_at": time.time() - 999}, f)
        events = []
        ev_lock = threading.Lock()

        def worker():
            with m._file_lock(p, timeout=15, strict=True):
                with ev_lock:
                    events.append(("ENTER", time.time()))
                time.sleep(0.05)
                with ev_lock:
                    events.append(("LEAVE", time.time()))

        ts = [threading.Thread(target=worker) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(events), 4, "两线程都应进过临界区")
        events.sort(key=lambda e: e[1])
        self.assertEqual([e[0] for e in events], ["ENTER", "LEAVE", "ENTER", "LEAVE"],
                         "临界区必须严格串行，绝不重叠")
        self.assertFalse(os.path.exists(lock))

    def test_reclaim_race_multi_process_mutual_exclusion(self):
        """真多进程竞争（审查 F-02 要求）：两进程同时回收同一份 stale 锁，
        全程最多一个进程在临界区内，且先取得新锁后另一进程不得删掉它。"""
        p = os.path.join(self.tmp, "rc4.json")
        lock = p + ".lock"
        log = os.path.join(self.tmp, "rc4.log")
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": 999999, "process_start_time": 1,
                       "created_at": time.time() - 999}, f)
        worker = os.path.join(self.tmp, "rc4_worker.py")
        gate = os.path.join(self.tmp, "rc4.gate")
        with open(worker, "w", encoding="utf-8") as f:
            f.write(
                "import os, sys, time, importlib.util\n"
                "spec = importlib.util.spec_from_file_location('cgs', sys.argv[1])\n"
                "m = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(m)\n"
                "path, log, n, gate = sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5]\n"
                "while not os.path.exists(gate):\n"   # 启动屏障：两进程同时起跑才构成真实竞争
                "    time.sleep(0.005)\n"
                "for i in range(n):\n"
                "    with m._file_lock(path, timeout=15, strict=True):\n"
                "        open(log, 'a', encoding='utf-8').write('ENTER %s %f\\n' % (os.getpid(), time.time()))\n"
                "        time.sleep(0.05)\n"
                "        open(log, 'a', encoding='utf-8').write('LEAVE %s %f\\n' % (os.getpid(), time.time()))\n"
            )
        procs = []
        err_logs = []
        for i in range(2):
            ef = open(os.path.join(self.tmp, "rc4_err%d.log" % i), "wb")
            err_logs.append(ef)
            procs.append(subprocess.Popen(
                [sys.executable, worker, os.path.abspath(SCRIPT), p, log, "2", gate],
                stdout=subprocess.DEVNULL, stderr=ef))
        open(gate, "w").close()   # 两进程都起来后放行
        for ef in err_logs:
            ef.close()
        errs = ""
        for i, pr in enumerate(procs):
            rc = pr.wait(timeout=60)
            if rc != 0:
                with open(os.path.join(self.tmp, "rc4_err%d.log" % i), "rb") as f:
                    errs += f.read().decode("utf-8", "replace")[-800:]
            self.assertEqual(rc, 0, "worker 不应异常退出：%s" % errs)
        with open(log, encoding="utf-8") as f:
            ev = [ln.split() for ln in f if ln.strip()]
        self.assertEqual(len(ev), 8, "2 进程 × 2 次 = 8 条事件（丢了更新就是互斥破了）")
        ev.sort(key=lambda e: float(e[2]))
        depth = 0
        for kind, _pid, _ts in ev:
            if kind == "ENTER":
                depth += 1
                self.assertLessEqual(depth, 1, "同一时刻最多一个进程在临界区内")
            else:
                depth -= 1
                self.assertGreaterEqual(depth, 0, "LEAVE 不得多于 ENTER")
        self.assertEqual(depth, 0)
        self.assertFalse(os.path.exists(lock))


if __name__ == "__main__":
    unittest.main()
