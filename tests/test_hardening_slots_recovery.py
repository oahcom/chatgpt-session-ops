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


class TestSlotsAndLeaseRecovery(TmpBase):
    """B8 原子领槽 + B15 租约回收回归（第 1 部分：锁与损坏槽恢复）。"""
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

    def test_00_proc_start_time_stable_after_process_churn(self):
        """After earlier test classes, fd/child churn must not make this live lock stale."""
        pid = os.getpid()
        before = m._proc_start_time(pid)
        self.assertIsNotNone(before)
        lock = os.path.join(self.tmp, "proc-start-stable.lock")
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": pid, "process_start_time": before,
                       "created_at": time.time() - 999}, f)

        for _ in range(32):
            fd = os.open(os.devnull, os.O_RDONLY)
            os.close(fd)
        for _ in range(5):
            subprocess.run([sys.executable, "-c", "pass"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        after = m._proc_start_time(pid)
        self.assertEqual(after, before, "进程身份不能随 fd/子进程活动改变")
        self.assertEqual(m._proc_state(pid), m.PROC_ALIVE)
        self.assertFalse(m._try_reclaim_stale(lock), "活进程持有的锁不得被回收")
        self.assertTrue(os.path.exists(lock), "活锁必须保留")
    def test_release_slot_non_path_returns_false(self):
        """F-37：slot_path 不是路径时返回 False（契约值），不得让 os.path 炸 TypeError。"""
        for bad in ([1], True, float("inf"), {"p": 1}, object()):
            with self.subTest(bad=bad):
                self.assertIs(m.release_slot(bad, run_id="r1"), False)
    def test_strict_lock_raises_instead_of_skipping(self):
        # 事故：超时后打印 WARN 并「跳过加锁继续跑」，导致 6 进程抢槽全部拿到槽位。
        target = os.path.join(self.tmp, "slots", ".slots")
        self._hold_lock(target)
        with self.assertRaises(m.LockTimeout):
            with m._file_lock(target, timeout=0.3, strict=True):
                self.fail("严格模式下不该进入临界区")
    def test_acquire_slot_fails_closed_on_lock_timeout(self):
        self._hold_lock(os.path.join(self.tmp, "slots", ".slots"))
        slot, _rid = m.acquire_slot("race", base=self.tmp, lock_timeout=0.3)
        self.assertIsNone(slot)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "slots", "slot-1.slot")),
                         "抢不到锁却占了槽位")
    def test_fresh_empty_slot_file_is_not_reclaimed(self):
        # 别人刚 os.open 还没写完时读到空 json，旧逻辑会把它当死槽删掉 → 同一槽位发两张票
        d = os.path.join(self.tmp, "slots")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "slot-1.slot"), "w", encoding="utf-8"):
            pass
        slot, _rid = m.acquire_slot("race", base=self.tmp)
        self.assertTrue(slot and slot.endswith("slot-2.slot"), slot)
        self.assertTrue(os.path.exists(os.path.join(d, "slot-1.slot")), "活槽被误删")
    def test_partial_slot_json_is_not_quarantined(self):
        # 事故根因：读的人用 _load_json，把「别人正在写」的半截 json 当损坏隔离改名，
        # 文件名一空出来，第二个进程就能占同一个槽位 → 同一槽位发两张票。
        d = os.path.join(self.tmp, "slots")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "slot-1.slot"), "w", encoding="utf-8") as f:
            f.write('{"task_id": "race", "run_id"')      # 半截
        slot, _rid = m.acquire_slot("race", base=self.tmp)
        self.assertTrue(slot and slot.endswith("slot-2.slot"), slot)
        self.assertTrue(os.path.exists(os.path.join(d, "slot-1.slot")), "半截槽位被改名/删掉")
        self.assertEqual([f for f in os.listdir(d) if ".corrupt-" in f], [])
    def test_lease_reclaim_refuses_unreadable_identity(self):
        path = os.path.join(self.tmp, "lease-unreadable.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("not json at all")
        ok, why = m.lease_reclaim(path)
        self.assertFalse(ok)
        self.assertEqual(why, "identity_unreadable")
        self.assertTrue(os.path.exists(path), "身份读不懂却把租约删了")
    def test_lease_acquire_refuses_unreadable_lease(self):
        path = os.path.join(self.tmp, "lease-busy.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("")
        self.assertIsNotNone(m.lease_acquire(path, "t1"))   # 空文件=无租约，可领
        with open(path, "w", encoding="utf-8") as f:
            f.write("{broken")
        self.assertIsNone(m.lease_acquire(path, "t2"))      # 读不懂=当有人在跑
    def test_lease_ops_never_run_unlocked(self):
        """B15：租约类操作抢不到锁必须拒绝，不允许「无锁进临界区」。"""
        path = os.path.join(self.tmp, "lease.json")
        self._hold_lock(path)
        self.assertIsNone(m.lease_acquire(path, "t1", lock_timeout=0.3))
        ok, why = m.lease_reclaim(path, lock_timeout=0.3)
        self.assertFalse(ok)
        self.assertEqual(why, "lock_timeout")
        self.assertFalse(m.lease_heartbeat(path, "rid", lock_timeout=0.3))
        self.assertFalse(m.lease_release(path, "rid", lock_timeout=0.3))
    def test_unreadable_nonempty_slot_is_never_auto_reclaimed(self):
        """身份不明 ≠ 死槽。旧版「非空但读不懂 + 超过 5s」就删，等于拿文件年龄冒充进程死亡。"""
        d = os.path.join(self.tmp, "slots")
        os.makedirs(d, exist_ok=True)
        sp = os.path.join(d, "slot-1.slot")
        with open(sp, "w", encoding="utf-8") as f:
            f.write("{broken json")
        old = time.time() - 3600
        os.utime(sp, (old, old))
        slot, _rid = m.acquire_slot("race", base=self.tmp, lock_timeout=1.0)
        self.assertTrue(slot and slot.endswith("slot-2.slot"), slot)
        self.assertTrue(os.path.exists(sp), "身份不明的槽位被自动删除了")
    def test_empty_slot_older_than_ttl_is_reclaimed(self):
        d = os.path.join(self.tmp, "slots")
        os.makedirs(d, exist_ok=True)
        sp = os.path.join(d, "slot-1.slot")
        open(sp, "w", encoding="utf-8").close()
        old = time.time() - 3600
        os.utime(sp, (old, old))
        slot, _rid = m.acquire_slot("race", base=self.tmp, lock_timeout=1.0)
        self.assertTrue(slot and slot.endswith("slot-1.slot"), slot)
    def test_corrupt_lease_needs_approval_to_release(self):
        """B15：损坏租约只能经「独立批准标记」隔离，不能自动删、也不能凭口头放行。"""
        path = os.path.join(self.tmp, "lease-c.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{broken")
        approval = os.path.join(self.tmp, "approve.json")
        ok, why = m.lease_force_release(path, approval)
        self.assertFalse(ok)
        self.assertEqual(why, "no_approval")
        self.assertTrue(os.path.exists(path), "没有批准就动了租约")

        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": "deadbeef"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertFalse(ok)
        self.assertEqual(why, "approval_incomplete", "缺批准人/原因/时间就是口头放行")

        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": "deadbeef", "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "test"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertFalse(ok)
        self.assertEqual(why, "sha256_mismatch")
        self.assertTrue(os.path.exists(path))

        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "holder confirmed dead",
                       "identity_evidence": "process snapshot + B7 state check #4512"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertTrue(ok, why)
        self.assertEqual(why, "quarantined")
        self.assertFalse(os.path.exists(path))
        left = [f for f in os.listdir(self.tmp) if ".corrupt-" in f]
        self.assertEqual(len(left), 1, "隔离文件必须保留原字节")
    def test_process_alive_blocks_force_release(self):
        """R3/R4：文件坏了不等于进程死了；持有者还活着就不许恢复。"""
        path = os.path.join(self.tmp, "lease-alive.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(),
                       # 即使启动身份不匹配，只要 PID 仍活着，force-release 也必须拒绝。
                       "process_start_time": _different_start_time(
                           m._proc_start_time(os.getpid()), 1),
                       "run_id": "rid"}, f)
        approval = os.path.join(self.tmp, "approve-alive.json")
        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "looks dead"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertFalse(ok)
        self.assertEqual(why, "process_alive")
        self.assertTrue(os.path.exists(path))
    def test_corrupt_slot_is_registered(self):
        """损坏槽位不能静默占坑：必须进 corrupt-registry.jsonl，带 sha256 便于事后核对。"""
        d = os.path.join(self.tmp, "slots")
        os.makedirs(d, exist_ok=True)
        sp = os.path.join(d, "slot-1.slot")
        with open(sp, "w", encoding="utf-8") as f:
            f.write("{broken")
        m.acquire_slot("race", base=self.tmp, lock_timeout=1.0)
        reg = os.path.join(self.tmp, "corrupt-registry.jsonl")
        self.assertTrue(os.path.exists(reg), "损坏槽位没有登记")
        row = json.loads(open(reg, encoding="utf-8").read().splitlines()[0])
        self.assertEqual(row["kind"], "slot")
        self.assertEqual(row["why"], "identity_unreadable")
        self.assertEqual(row["sha256"], m._sha256_file(sp))
        self.assertEqual(row["size"], os.path.getsize(sp))
    def test_force_release_refuses_without_lock(self):
        """R2：恢复必须在严格锁内完成；抢不到锁就拒绝，避免 TOCTOU。"""
        path = os.path.join(self.tmp, "lease-toctou.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{broken")
        approval = os.path.join(self.tmp, "approve-toctou.json")
        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "approved"}, f)
        self._hold_lock(path)
        ok, why = m.lease_force_release(path, approval)
        self.assertFalse(ok)
        self.assertEqual(why, "lock_timeout")
        self.assertTrue(os.path.exists(path))
    def test_force_release_needs_identity_evidence_when_unreadable(self):
        """R3：读不出 pid 不等于进程死了；批准人必须给出独立确认依据。"""
        path = os.path.join(self.tmp, "lease-id.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{broken")
        approval = os.path.join(self.tmp, "approve-id.json")
        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "assume dead"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertFalse(ok)
        self.assertEqual(why, "identity_unconfirmed")
        self.assertTrue(os.path.exists(path))
    def test_rejected_recovery_leaves_no_fake_audit_row(self):
        """被拒绝的恢复不许留下「已批准恢复」记录——先登记后检查等于谎报一次恢复。"""
        path = os.path.join(self.tmp, "lease-nofake.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(),
                       "process_start_time": m._proc_start_time(os.getpid()),
                       "run_id": "rid"}, f)
        approval = os.path.join(self.tmp, "approve-nofake.json")
        with open(approval, "w", encoding="utf-8") as f:
            json.dump({"sha256": m._sha256_file(path),
                       "approved_at": "2026-11-19T16:00:00+08:00",
                       "approver": "owner", "reason": "looks dead",
                       "identity_evidence": "snapshot"}, f)
        ok, why = m.lease_force_release(path, approval)
        self.assertFalse(ok)
        self.assertEqual(why, "process_alive")
        reg = os.path.join(self.tmp, "corrupt-registry.jsonl")
        if os.path.exists(reg):
            kinds = [json.loads(l)["kind"] for l in open(reg, encoding="utf-8").read().splitlines()]
            self.assertNotIn("lease-recovery", kinds, "被拒绝的恢复留下了批准记录")



if __name__ == "__main__":
    unittest.main()
