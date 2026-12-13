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


class TestSlotsAndLeaseLifecycle(TmpBase):
    """B8 原子领槽 + B15 租约回收回归（第 2 部分：租约生命周期与并发竞争）。"""

    def _now(self):
        return time.time()


    def _hold_lock(self, path):
        """造一把「活人持有」的锁：当前 pid 存活、created_at 新鲜，因此不可回收。"""
        lock = path + ".lock"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(lock, "w", encoding="utf-8") as f:
            f.write(json.dumps({"pid": os.getpid(),
                                "process_start_time": m._proc_start_time(os.getpid()),
                                "created_at": time.time(), "thread": 0}))
        return lock


    def test_force_release_archive_conflict_many(self):
        """多个同名归档冲突时逐个追加序号，绝不覆盖。"""
        path = os.path.join(self.tmp, "lease-f11b.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{broken-b")
        ts = time.strftime("%Y%m%d-%H%M%S")
        for i in range(3):
            p = "%s.corrupt-%s" % (path, ts) if i == 0 else "%s.corrupt-%s.%d" % (path, ts, i)
            with open(p, "w", encoding="utf-8") as f:
                f.write("OLD-%d" % i)
        approval = os.path.join(self.tmp, "approve-f11b.json")
        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "dead",
                       "identity_evidence": "ps snapshot"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertTrue(ok)
        self.assertEqual(why, "quarantined")
        # 三个旧归档都完好
        for i in range(3):
            p = "%s.corrupt-%s" % (path, ts) if i == 0 else "%s.corrupt-%s.%d" % (path, ts, i)
            with open(p, encoding="utf-8") as f:
                self.assertEqual(f.read(), "OLD-%d" % i, "旧归档 %d 被覆盖了" % i)


    def test_rename_no_overwrite_conflict_raises(self):
        """_rename_no_overwrite 基础契约：目标存在时抛 FileExistsError。"""
        src = os.path.join(self.tmp, "rn-src.txt")
        dst = os.path.join(self.tmp, "rn-dst.txt")
        with open(src, "w") as f:
            f.write("new")
        with open(dst, "w") as f:
            f.write("old")
        with self.assertRaises(FileExistsError):
            m._rename_no_overwrite(src, dst)
        with open(dst, encoding="utf-8") as f:
            self.assertEqual(f.read(), "old", "目标不得被覆盖")
        with open(src, encoding="utf-8") as f:
            self.assertEqual(f.read(), "new", "源不得被搬走")


    def test_rejected_recovery_leaves_no_audit_row_for_hash_and_identity(self):
        """被 sha256/身份依据拒绝的恢复，同样不许留下「已批准恢复」的假记录。"""
        cases = []

        def broken(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write("{broken")

        # (1) 哈希不匹配
        p1 = os.path.join(self.tmp, "lease-h1.json")
        broken(p1)
        a1 = os.path.join(self.tmp, "a-h1.json")
        with open(a1, "w", encoding="utf-8") as f:
            json.dump({"sha256": "0" * 64,
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "test",
                       "identity_evidence": "snapshot"}, f)
        cases.append((p1, a1, "sha256_mismatch"))

        # (2) 身份读不出来且没有独立依据
        p2 = os.path.join(self.tmp, "lease-h2.json")
        broken(p2)
        a2 = os.path.join(self.tmp, "a-h2.json")
        with open(a2, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(p2),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "assume dead"}, f)
        cases.append((p2, a2, "identity_unconfirmed"))

        for p, a, want in cases:
            ok, why = m.lease_force_release(p, a)
            self.assertFalse(ok, want)
            self.assertEqual(why, want)
            self.assertTrue(os.path.exists(p), "%s：被拒绝却动了租约" % want)
        reg = os.path.join(self.tmp, "corrupt-registry.jsonl")
        if os.path.exists(reg):
            kinds = [json.loads(l)["kind"]
                     for l in open(reg, encoding="utf-8").read().splitlines() if l.strip()]
            self.assertNotIn("lease-recovery", kinds, "被拒绝的恢复留下了批准记录")


    def test_heartbeat_and_release_timeout_keep_lease_bytes(self):
        """B15：抢不到锁时，心跳/释放都必须什么都不做——文件与字节都不许变。"""
        path = os.path.join(self.tmp, "lease-keep.json")
        m._atomic_write(path, json.dumps({
            "task_id": "t", "run_id": "rid", "pid": os.getpid(),
            "process_start_time": m._proc_start_time(os.getpid()),
            "started_at": time.time(), "heartbeat_at": time.time(),
            "lease_until": time.time() + 60}, ensure_ascii=False, indent=2))
        before = open(path, "rb").read()
        self._hold_lock(path)
        self.assertFalse(m.lease_heartbeat(path, "rid", lock_timeout=0.2))
        self.assertFalse(m.lease_release(path, "rid", lock_timeout=0.2))
        self.assertTrue(os.path.exists(path), "lease file removed by timeout path")
        self.assertEqual(open(path, "rb").read(), before, "lease content changed")


    def test_lease_conflict_logs_reason(self):
        """审计要能分辨「有人在跑」与「抢不到锁」。"""
        path = os.path.join(self.tmp, "lease-log.json")
        m._atomic_write(path, json.dumps({
            "task_id": "t", "run_id": "other", "pid": os.getpid(),
            "process_start_time": m._proc_start_time(os.getpid()),
            "lease_until": time.time() + 60}))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertIsNone(m.lease_acquire(path, "t2"))
        self.assertIn("租约冲突", buf.getvalue())


    def test_lease_valid_blocks_reclaim(self):
        ok, why = m._lease_reclaimable({
            "run_id": "r1", "lease_until": self._now() + 60,
            "pid": os.getpid(), "process_start_time": m._proc_start_time(os.getpid())})
        self.assertFalse(ok)
        self.assertEqual(why, "lease_valid")


    def test_lease_expired_process_gone(self):
        ok, why = m._lease_reclaimable({
            "run_id": "r1", "lease_until": self._now() - 1,
            "pid": 999999, "process_start_time": 1})
        self.assertTrue(ok)
        self.assertEqual(why, "process_gone")


    def test_lease_pid_reused(self):
        real_start = m._proc_start_time(os.getpid())
        ok, why = m._lease_reclaimable({
            "run_id": "r1", "lease_until": self._now() - 1,
            "pid": os.getpid(), "process_start_time": _different_start_time(real_start, 999)})
        self.assertTrue(ok)
        self.assertEqual(why, "pid_reused")


    def test_lease_identity_unreadable_keeps(self):
        state, start = m._proc_state, m._proc_start_time
        try:
            m._proc_state = lambda pid: m.PROC_ALIVE
            m._proc_start_time = lambda pid: None
            ok, why = m._lease_reclaimable({
                "run_id": "r1", "lease_until": self._now() - 1,
                "pid": 4242, "process_start_time": 7})
        finally:
            m._proc_state, m._proc_start_time = state, start
        self.assertFalse(ok)
        self.assertEqual(why, "identity_unreadable")


    def test_lease_run_id_mismatch_refused(self):
        ok, why = m._lease_reclaimable({
            "run_id": "r1", "lease_until": self._now() - 1, "pid": 999999},
            expect_run_id="r2")
        self.assertFalse(ok)
        self.assertEqual(why, "run_id_mismatch")


    def test_lease_lifecycle(self):
        p = os.path.join(self.tmp, "lease.json")
        rid = m.lease_acquire(p, "task-A", run_id="run-A", lease_sec=1)
        self.assertEqual(rid, "run-A")
        self.assertIsNone(m.lease_acquire(p, "task-A"), "有效租约在，不得二次领取")
        self.assertFalse(m.lease_heartbeat(p, "run-B"), "只有持有者能续期")
        self.assertTrue(m.lease_heartbeat(p, "run-A"))
        self.assertFalse(m.lease_release(p, "run-B"), "只有持有者能释放")
        self.assertTrue(m.lease_release(p, "run-A"))
        self.assertEqual(m.lease_acquire(p, "task-A", run_id="run-A2"), "run-A2")


    def test_lease_reclaim_removes_file(self):
        p = os.path.join(self.tmp, "lease2.json")
        m._atomic_write(p, json.dumps({"run_id": "x", "lease_until": 1, "pid": 999999}))
        ok, why = m.lease_reclaim(p)
        self.assertTrue(ok)
        self.assertEqual(why, "process_gone")
        self.assertFalse(os.path.exists(p))


    def _disk_full(self):
        """模拟磁盘满：_atomic_write 与 os.remove 都失败。"""
        def boom(*a, **k):
            raise OSError(28, "No space left on device")
        return boom


    def test_lease_heartbeat_write_failure_returns_false(self):
        """文档承诺返回 bool。OSError 穿出去 = 心跳线程静默死亡、租约悄悄过期。"""
        p = os.path.join(self.tmp, "lease-f32a.json")
        m._atomic_write(p, json.dumps({"run_id": "r1", "pid": os.getpid(),
                                       "lease_until": time.time() + 999}))
        real = m._atomic_write
        m._atomic_write = self._disk_full()
        try:
            self.assertFalse(m.lease_heartbeat(p, "r1"))
        finally:
            m._atomic_write = real


    def test_lease_release_write_failure_returns_false(self):
        """释放失败按「租约仍在」处理：宁可留僵尸等人工闸口，也不谎报已释放。"""
        p = os.path.join(self.tmp, "lease-f32b.json")
        m._atomic_write(p, json.dumps({"run_id": "r1", "pid": os.getpid(),
                                       "lease_until": time.time() + 999}))
        real_w, real_rm = m._atomic_write, m.os.remove
        m._atomic_write = self._disk_full()
        m.os.remove = self._disk_full()
        try:
            self.assertFalse(m.lease_release(p, "r1"))
        finally:
            m._atomic_write, m.os.remove = real_w, real_rm


    def test_lease_reclaim_write_failure_returns_stable_reason(self):
        """回收是自动化巡检入口：写失败必须落成枚举 (False,'write_failed')，
        而不是抛异常把整轮巡检崩掉。租约必须过期，否则走不到写分支。"""
        p = os.path.join(self.tmp, "lease-f32c.json")
        m._atomic_write(p, json.dumps({"run_id": "r2", "pid": 999999,
                                       "lease_until": time.time() - 10,
                                       "process_start_time": 1.0}))
        real_w, real_rm = m._atomic_write, m.os.remove
        m._atomic_write = self._disk_full()
        m.os.remove = self._disk_full()
        try:
            ok, why = m.lease_reclaim(p)
        finally:
            m._atomic_write, m.os.remove = real_w, real_rm
        self.assertFalse(ok)
        self.assertEqual(why, "write_failed")
        self.assertTrue(os.path.exists(p), "写失败却把租约弄丢了")
        self.assertIn("write_failed", (m.lease_reclaim.__doc__ or "") + why,
                      "reason 必须是稳定枚举，不得混入异常文本")


    def test_lease_acquire_write_failure_returns_none(self):
        """没写成 = 没拿到租约。返回 None 让调用方按冲突退出，绝不带病继续跑。"""
        p = os.path.join(self.tmp, "lease-f32d.json")
        real = m._atomic_write
        m._atomic_write = self._disk_full()
        try:
            self.assertIsNone(m.lease_acquire(p, "task-x"))
        finally:
            m._atomic_write = real


    def assert_lease_released(self, path):
        """租约已释放：文件不存在，或内容是空租约 `{}`（含空白）。

        `_lease_release_locked` 在 os.remove 抛 OSError（Windows 共享冲突
        WinError 32/5）时，会把内容改写成 `{}` 并保留文件——这是**有意降级**：
        抢锁者读到空租约立即回收，避免「活 pid + 匹配启动时间」的锁变成永久死锁。
        因此断言只接受「不存在 / 空租约」两种终态；内容非空必须失败并打印原文，
        不能让一次瞬时 OSError 把用例误红。
        """
        if not os.path.exists(path):
            return
        try:
            raw = _read(path)
        except OSError as e:
            self.fail("租约文件存在但读不到：%r（%s）" % (path, e))
        if not raw.strip():
            return
        try:
            info = json.loads(raw)
        except ValueError:
            info = raw
        self.assertEqual(info, {}, "租约未释放：文件仍存在且内容非空（%r）" % (raw,))


    def test_lease_run_done(self):
        p = os.path.join(self.tmp, "run1.json")
        val, st = m.lease_run(p, "t", lambda: 42, lease_sec=0.5, heartbeat_sec=0.1, max_sec=5)
        self.assertEqual((val, st), (42, "DONE"))
        self.assert_lease_released(p)


    def test_lease_release_degrades_to_empty_when_remove_fails(self):
        """os.remove 持续失败（WinError 32/5）时，租约降级为 `{}` 且结果仍是 DONE。

        这条自测覆盖 helper 的「空租约」分支：没有它，helper 放宽后可能永远
        走不到降级路径，等于把断言改松却没证明降级仍然发生。
        """
        p = os.path.join(self.tmp, "run-degraded.json")
        real_remove = os.remove

        def locked(target):
            # 只让「租约文件」的删除失败：真实场景是别的进程 open 着租约
            # （WinError 32），锁文件本身仍可回收。若把 os.remove 全打挂，
            # _file_lock 自己就抢不到锁，走不到 _lease_release_locked 的降级分支。
            if os.path.abspath(target) == os.path.abspath(p):
                raise PermissionError(13, "simulated sharing violation", target)
            return real_remove(target)

        os.remove = locked
        try:
            val, st = m.lease_run(p, "t", lambda: 42, lease_sec=0.5,
                                  heartbeat_sec=0.1, max_sec=5)
        finally:
            os.remove = real_remove
        self.assertEqual((val, st), (42, "DONE"))
        self.assertTrue(os.path.exists(p), "删除被拒时应保留文件并降级，而不是假装删掉")
        self.assert_lease_released(p)
        self.assertEqual(json.loads(_read(p)), {}, "降级终态必须是空租约")


    def test_heartbeat_keeps_lease_alive(self):
        """运行时长超过租约时，心跳必须续期（否则会被判过期而重复启动）。"""
        p = os.path.join(self.tmp, "run2.json")
        seen = {}

        def body():
            time.sleep(1.2)                     # 远超 lease_sec=0.4
            # 心跳线程正在 os.replace 时，Windows 会让目标文件短暂「删除挂起」，
            # 此刻 open 抛 PermissionError（不是租约丢了）。读的是同一个瞬时文件，
            # 有界重试即可，不能让这类瞬时共享冲突把用例误红。
            last_err = None
            for _ in range(20):
                try:
                    with open(p, encoding="utf-8") as f:
                        info = json.load(f)
                    break
                except OSError as e:
                    last_err = e
                    time.sleep(0.01)
            else:
                raise last_err
            seen["alive"], seen["why"] = m._lease_reclaimable(info)
            seen["identity"] = info.get("process_start_time")
            return "ok"

        val, st = m.lease_run(p, "t", body, lease_sec=0.4, heartbeat_sec=0.1, max_sec=10)
        self.assertEqual(st, "DONE")
        self.assertFalse(seen.get("alive"), "心跳续期后租约不应可回收：%r" % (seen,))
        self.assertEqual(seen.get("identity"), m._proc_start_time(os.getpid()),
                         "心跳不得降级或改写进程身份")


    def test_lease_run_timeout_cancels_body(self):
        """超时后执行体必须真的停了：收到 cancel 就返回，且不再产生副作用。"""
        p = os.path.join(self.tmp, "run3.json")
        hits = {"stopped": False, "side_effects": 0}

        def body(cancel):
            while True:
                if cancel.is_set():
                    hits["stopped"] = True
                    return "stopped"
                hits["side_effects"] += 1     # 模拟副作用
                time.sleep(0.02)

        val, st = m.lease_run(p, "t", body, lease_sec=5, heartbeat_sec=1,
                              max_sec=0.2, grace_sec=2)
        self.assertEqual((val, st), (None, "TIMEOUT"))
        self.assertTrue(hits["stopped"], "超时后必须通知执行体停止")
        self.assert_lease_released(p)
        n = hits["side_effects"]
        time.sleep(0.2)
        self.assertEqual(hits["side_effects"], n, "返回后不得再有副作用")


    def test_lease_run_timeout_orphan_keeps_lease(self):
        """执行体不响应取消：保留租约，绝不放开第二个实例（双跑比僵尸更危险）。"""
        p = os.path.join(self.tmp, "run3b.json")
        val, st = m.lease_run(p, "t", lambda: time.sleep(1.5), lease_sec=30,
                              heartbeat_sec=1, max_sec=0.2, grace_sec=0.1)
        self.assertEqual((val, st), (None, "TIMEOUT_ORPHAN"))
        self.assertTrue(os.path.exists(p), "执行体仍在跑时必须保留租约")
        other, ost = m.lease_run(p, "t", lambda: 1, lease_sec=30)
        self.assertEqual((other, ost), (None, "LEASE_BUSY"))


    def test_lease_run_busy(self):
        p = os.path.join(self.tmp, "run4.json")
        rid = m.lease_acquire(p, "t", run_id="other", lease_sec=60)
        self.assertEqual(rid, "other")
        val, st = m.lease_run(p, "t", lambda: 1, lease_sec=60)
        self.assertEqual((val, st), (None, "LEASE_BUSY"))


    def test_run_max_defaults(self):
        """超时上限与心跳间隔是常量，不是散落的魔法数。"""
        self.assertEqual(m.HEARTBEAT_SEC, 15)
        self.assertEqual(m.RUN_MAX_SEC, 3600)
        self.assertEqual(m.LEASE_SEC, 60)
        self.assertEqual(m.SLOT_CAP, 3)


    def test_slot_cap_sequential(self):
        base = os.path.join(self.tmp, "slots")
        got = [m.acquire_slot("t%d" % i, base=base) for i in range(4)]
        self.assertTrue(all(g[0] for g in got[:3]))
        self.assertIsNone(got[3][0], "第 4 个必须满员")
        self.assertEqual(len(set(g[0] for g in got[:3])), 3, "槽位必须互异")
        for sp, rid in got[:3]:
            self.assertTrue(m.release_slot(sp, rid))


    def _spawn_race_child(self, argv, attempts=3):
        """Popen 有界重试：冷启动/AV 扫描下偶发 OSError 不该让用例直接 ERROR。"""
        last_err = None
        for i in range(attempts):
            try:
                return subprocess.Popen(argv, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)
            except OSError as e:
                last_err = e
                if i + 1 < attempts:
                    time.sleep(0.2 * (i + 1))
        self.fail("Popen 连续 %d 次失败（最后一次 OSError：%r；进程从未启动，无 stderr）"
                  % (attempts, last_err))


    def test_slot_cap_under_process_race(self):
        """6 个进程同时抢，有效槽位任何时刻都不得超过 3（B8 的核心断言）。"""
        base = os.path.join(self.tmp, "slots-race")
        script = (
            "import sys, time\n"
            "sys.path.insert(0, %r)\n"
            "import chatgpt_send as C\n"
            "time.sleep(float(sys.argv[1]))\n"
            "sp, rid = C.acquire_slot('race', base=sys.argv[2], lease_sec=300)\n"
            "print(sp or 'FULL')\n"
        ) % (os.path.dirname(os.path.abspath(m.__file__)),)
        procs, results = [], []
        try:
            for _ in range(6):
                procs.append(self._spawn_race_child(
                    [sys.executable, "-c", script, "0.15", base]))
            for p in procs:
                try:
                    out, err = p.communicate(timeout=120)
                except subprocess.TimeoutExpired:
                    p.kill()
                    out, err = p.communicate()
                    self.fail("抢槽子进程 120s 未退出（stderr=%r）"
                              % ((err or "").strip(),))
                results.append((p.returncode, (out or "").strip(), (err or "").strip()))
        finally:
            for p in procs:                  # 超时/断言中断后也必须回收，不留僵尸
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait(timeout=5)
        outs = [out for _rc, out, _err in results]
        # 子进程可能先打印 WARN 再打印结果：只认最后一行，且必须是槽位路径
        got = [o.strip().splitlines()[-1] for o in outs
               if o and o.strip().splitlines() and o.strip().splitlines()[-1].endswith(".slot")]
        ctx = "results=%r" % (results,)
        self.assertLessEqual(len(got), 3, "超发槽位：%s" % ctx)
        self.assertEqual(len(set(got)), len(got), "同一槽位被两个进程同时持有：%s" % ctx)



if __name__ == "__main__":
    unittest.main()
