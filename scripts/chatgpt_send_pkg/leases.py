# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

SLOT_CAP = 3          # 调度器全局并发上限（日志实测 concurrency=3）
LEASE_SEC = 60        # 默认租约秒数（B15）
HEARTBEAT_SEC = 15    # 心跳间隔（B15）
RUN_MAX_SEC = 3600    # 单次运行上限，超时记 TIMEOUT 并释放租约（B15）
def _slots_dir(base=None):
    return os.path.join(base or BASE, "slots")
def _lease_reclaimable(info, now=None, expect_run_id=None):
    """这份租约能否回收（B15 判定口径，纯函数便于回归）。

    返回 (bool, reason)。reason 取值：
      empty                空/损坏/无 run_id → 可回收
      lease_valid          租约未到期，别人在跑
      run_id_mismatch      文件里不是目标实例（不回收也不接管，调用方须 exit 1）
      process_gone         原进程确实不在了
      pid_reused           PID 存活但启动时间不符（被系统复用）
      identity_unreadable  进程身份读不到 → 禁止回收
      alive                原进程仍在且租约过期（长任务未续期）
    """
    now = time.time() if now is None else now
    if not isinstance(info, dict) or not info.get("run_id"):
        return True, "empty"
    if expect_run_id is not None and info.get("run_id") != expect_run_id:
        return False, "run_id_mismatch"
    until = _as_float(info.get("lease_until"), 0.0)   # F-30：OverflowError 不得穿出
    if now < until:
        return False, "lease_valid"
    # F-03：只有确认 DEAD 才算 process_gone；UNKNOWN（查不到）禁止回收
    state = _proc_state(info.get("pid"))
    if state == PROC_UNKNOWN:
        return False, "identity_unreadable"
    if state == PROC_DEAD:
        return True, "process_gone"
    cur = _proc_start_time(info.get("pid"))
    if cur is None:
        return False, "identity_unreadable"
    # F-10：存储的 process_start_time 先验格式。损坏值（bool/str/dict/NaN）
    # 不得当 pid_reused 证据——那等于把「身份不可读」错误升级成「允许回收」。
    stored_ok, stored = _parse_start_time(info.get("process_start_time"))
    if not stored_ok:
        return False, "identity_unreadable"
    if stored is not None:
        comparison = _compare_process_start_times(stored, cur)
        if comparison is None:
            return False, "identity_unreadable"
        if comparison is False:
            return True, "pid_reused"
    return False, "alive"
def _record_corruption(kind, path, why):
    """损坏登记（append-only JSONL）：所有发现瞬时文件损坏的入口都往这里写。

    为什么必须集中登记：槽位与租约「读不懂就不动」是安全的，但如果没人记，
    就会出现「任务永远排队、永远没人知道为什么」。登记里带 sha256，是为了让
    后续人工恢复（B15-R）能核对「批准的是不是同一个文件」。
    """
    try:
        digest = _sha256_file(path)
    except OSError:
        digest = "?"
    row = {"at": datetime.now().astimezone().isoformat(timespec="seconds"),
           "kind": kind, "path": os.path.abspath(path), "why": why,
           "size": _size_of(path), "sha256": digest}
    ok = True
    try:
        with open(os.path.join(BASE, "corrupt-registry.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
    except OSError as e:
        ok = False
        print("WARN: 损坏登记写入失败（%s）：%s" % (os.path.basename(path), e), flush=True)
    print("WARN: %s 不可用（%s）：%s size=%d sha256=%s；按占用处理，见 corrupt-registry.jsonl"
          % (kind, why, os.path.basename(path), row["size"], digest[:16]), flush=True)
    return row if ok else None
def _log_corrupt_lease(path, why):
    return _record_corruption("lease", path, why)
def lease_acquire(path, task_id, run_id=None, lease_sec=LEASE_SEC, lock_timeout=LOCK_TIMEOUT_SEC):
    """领租约。成功返回 run_id；已有有效租约返回 None（调用方 exit 1，不得起第二个实例）。

    strict 锁：抢不到锁就按「租约冲突」处理（B15），绝不无锁进临界区。
    """
    run_id = run_id or uuid.uuid4().hex[:12]
    now = time.time()
    try:
        with _file_lock(path, timeout=lock_timeout, strict=True):
            info, readable = _read_ephemeral(path)
            if not readable and _size_of(path) > 0:
                # 读不懂的租约宁可判「有人在跑」，也不能放第二个实例进来（B15 身份不可读禁回收）
                _log_corrupt_lease(path, "identity_unreadable")
                return None
            ok, why = _lease_reclaimable(info)
            if not ok:
                # 审计要能分辨「有人在跑」与「抢不到锁」：两者都拒绝启动，但原因不同
                print("WARN: 租约冲突（%s），不启动第二个实例：%s"
                      % (why, os.path.basename(path)), flush=True)
                return None
            _atomic_write(path, json.dumps({
                "task_id": task_id,
                "run_id": run_id,
                "pid": os.getpid(),
                "process_start_time": _proc_start_time(os.getpid()),
                "started_at": now,
                "heartbeat_at": now,
                "lease_until": now + lease_sec,
            }, ensure_ascii=False, indent=2))
    except LockTimeout:
        print("WARN: 租约锁等待超时 → 按 B15 判冲突（调用方 exit 1），不启动第二个实例", flush=True)
        return None
    except OSError as e:
        # F-32：写租约失败 → 没拿到租约。返回 None 让调用方按 LEASE_BUSY 退出，
        # 绝不带着「以为领到了」的状态继续跑（那会绕过 B15 的单实例保证）。
        _diag("写租约失败，不启动（按冲突处理）", path, e)
        return None
    return run_id
def lease_heartbeat(path, run_id, lease_sec=LEASE_SEC, lock_timeout=LOCK_TIMEOUT_SEC):
    """续期（B15：每 15s 一次）。返回 False 说明租约已不属于自己（或抢不到锁）。

    F-32：文档承诺「返回 bool」，所以**任何**失败都必须落成 False——
    旧版只 catch LockTimeout，`_atomic_write` 的 OSError（磁盘满/权限/只读盘）
    会直接穿出去。心跳线程里若没包 try 就是线程静默死亡（租约悄悄过期）；
    包了 try 也只是把异常吞掉，调用方仍拿不到「本次续期失败」这个信息。
    """
    try:
        return _lease_heartbeat_locked(path, run_id, lease_sec, lock_timeout)
    except LockTimeout:
        print("WARN: 心跳抢不到租约锁，本次续期失败（按不属于自己处理）", flush=True)
        return False
    except OSError as e:
        _diag("心跳写入失败，本次续期失败（租约可能因此过期）", path, e)
        return False
def _lease_heartbeat_locked(path, run_id, lease_sec, lock_timeout):
    with _file_lock(path, timeout=lock_timeout, strict=True):
        info, _readable = _read_ephemeral(path)
        if info.get("run_id") != run_id:
            return False
        now = time.time()
        info["heartbeat_at"] = now
        info["lease_until"] = now + lease_sec
        _atomic_write(path, json.dumps(info, ensure_ascii=False, indent=2))
    return True
def lease_release(path, run_id, lock_timeout=LOCK_TIMEOUT_SEC):
    """主动释放：只有持有者能释放。抢不到锁 → 不释放（返回 False，让调用方记 orphan）。

    F-32：同 `lease_heartbeat`——承诺返回 bool，OSError 不得逃逸。
    释放失败按「租约仍在」处理（调用方记 TIMEOUT_ORPHAN），这是保守方向：
    宁可留僵尸租约等人工闸口，也不谎报已释放。
    """
    try:
        return _lease_release_locked(path, run_id, lock_timeout)
    except LockTimeout:
        print("WARN: 释放租约抢不到锁，保留租约（按 TIMEOUT_ORPHAN 处理）", flush=True)
        return False
    except OSError as e:
        _diag("释放租约失败，保留租约（按 TIMEOUT_ORPHAN 处理）", path, e)
        return False
def _lease_release_locked(path, run_id, lock_timeout):
    with _file_lock(path, timeout=lock_timeout, strict=True):
        info, _readable = _read_ephemeral(path)
        if info.get("run_id") != run_id:
            return False
        try:
            os.remove(path)
        except OSError:
            _atomic_write(path, "{}")
    return True
def _lease_reclaim_locked(path, expect_run_id, lock_timeout):
    with _file_lock(path, timeout=lock_timeout, strict=True):
        info, readable = _read_ephemeral(path)
        if not readable and _size_of(path) > 0:
            # 身份读不懂 → 不回收（B15）。旧版会把它当空租约直接删掉，等于放第二个实例进来。
            _log_corrupt_lease(path, "identity_unreadable")
            return False, "identity_unreadable"
        ok, why = _lease_reclaimable(info, expect_run_id=expect_run_id)
        if ok:
            try:
                os.remove(path)
            except OSError:
                _atomic_write(path, "{}")
        return ok, why
def lease_reclaim(path, expect_run_id=None, lock_timeout=LOCK_TIMEOUT_SEC):
    """按 B15 口径回收。返回 (是否回收, reason)。抢不到锁 → 不回收（lock_timeout）。

    F-32：承诺返回 (bool, 稳定枚举)，OSError 不得逃逸——回收是**自动化巡检**
    的入口，异常穿出去会让巡检脚本崩掉整轮，而不是跳过这一个租约继续看下一个。
    写入失败时返回 (False, "write_failed")：明确「没回收成」，不是「回收了但没写」。
    """
    try:
        return _lease_reclaim_locked(path, expect_run_id, lock_timeout)
    except LockTimeout:
        return False, "lock_timeout"
    except OSError as e:
        _diag("回收租约失败，保留租约", path, e)
        return False, "write_failed"
FORCE_RELEASE_REASONS = (
    "absent", "no_approval", "approval_incomplete", "unreadable",
    "sha256_mismatch", "process_alive", "identity_unconfirmed",
    "audit_registration_failed", "quarantine_failed", "lock_timeout",
    "quarantined",
)
def _diag(what, path, detail):
    """诊断细节只进日志，绝不拼进返回值。

    为什么：reason 是给机器做等值比较的**稳定枚举**。一旦写成
    "quarantine_failed:WinError 32"，调用方既没法用 `== "quarantine_failed"` 分流，
    也把内部异常文本泄进了对外契约——换个 Python 版本错误消息变了，判定就跟着变。
    """
    print("WARN: %s（%s）：%s" % (what, os.path.basename(path), detail), flush=True)
def lease_force_release(path, approval_path):
    """B15-R：损坏租约的人工恢复闸口（R1–R8）。

    租约读不懂就永不自动回收 → 可能永久占位。解法不是加 TTL（年龄不等于死亡），
    而是留一条**需要人明确批准、且留痕**的通道。批准文件字段：
        {"sha256": "<损坏租约的哈希>", "approved_at": "<ISO8601>",
         "approver": "<谁批的>", "reason": "<为什么批>"}
    返回 (ok, reason)。reason 只能是 FORCE_RELEASE_REASONS 之一（稳定枚举，
    不含异常文本；细节走 _diag 落日志）：
        absent / no_approval / approval_incomplete / unreadable / sha256_mismatch /
        process_alive / identity_unconfirmed / audit_registration_failed /
        quarantine_failed / lock_timeout / quarantined
    """
    if not os.path.exists(path):
        return True, "absent"
    # R2：整段恢复在同一把 strict 锁内完成，避免「校验时是 A、改名时已被替换成 B」的 TOCTOU
    try:
        with _file_lock(path, strict=True):
            return _force_release_locked(path, approval_path)
    except LockTimeout:
        return False, "lock_timeout"
def _validate_force_release_approval(path, approval_path):
    try:
        with open(approval_path, encoding="utf-8") as f:
            approval = json.load(f)
    except (OSError, ValueError):
        return None, "no_approval"
    if not isinstance(approval, dict):
        return None, "no_approval"
    want = str(approval.get("sha256") or "").strip().lower()
    # R6：批准必须可追溯到人、时间、原因，缺一项就是「口头放行」
    if (not want or not approval.get("approved_at")
            or not approval.get("approver") or not approval.get("reason")):
        return None, "approval_incomplete"
    try:
        got = _sha256_file(path)
    except OSError as e:
        _diag("租约存在但读不出哈希，无法核对批准的是不是同一个文件", path, e)
        return None, "unreadable"
    if got != want:
        return None, "sha256_mismatch"
    return approval, None
def _check_force_release_identity(path, approval):
    # R3/R4：能读出 pid 且进程还活着 → 不许恢复（文件坏了不代表进程死了）。
    # F-03/F-05：三态判定对可读租约**无条件执行**——pid 缺失/假值同样落入
    # UNKNOWN（_proc_state 对 None/0/不可解析都返回 UNKNOWN），不得用 if pid
    # 隐式短路：那会让身份不完整的可读租约只凭 approval 就跳过证据要求。
    # UNKNOWN 不是死亡证据，走 identity_unconfirmed 同款口径（必须有独立确认依据），
    # 绝不因「查不到」放行。
    info, readable = _read_ephemeral(path)
    has_evidence = bool(str(approval.get("identity_evidence") or "").strip())
    if not readable:
        # 身份读不出来 ≠ 原实例已死。必须由批准人给出独立确认依据（例如进程表快照、
        # 子进程检查、B7 状态核对结果），否则拒绝——不能让「批准」替「证据」。
        return None if has_evidence else "identity_unconfirmed"
    state = _proc_state(info.get("pid"))
    if state == PROC_ALIVE:
        return "process_alive"
    if state == PROC_UNKNOWN and not has_evidence:
        return "identity_unconfirmed"
    return None
def _quarantine_corrupt_lease(path):
    bad = "%s.corrupt-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
    # F-11 / R7：隔离归档绝不覆盖已有归档。os.replace 会覆盖目标——旧归档
    # （同一秒二次恢复/预存同名文件）会被静默销毁。改用 _rename_no_overwrite，
    # 冲突时追加序号找唯一名。
    n = 0
    while True:
        try:
            _rename_no_overwrite(path, bad)
            break
        except FileExistsError:
            n += 1
            if n > 100:
                _diag("归档名冲突重试超限", path, bad)
                _record_corruption("lease-recovery-failed", path, "quarantine_failed")
                return False, "quarantine_failed"
            bad = "%s.corrupt-%s.%d" % (path, time.strftime("%Y%m%d-%H%M%S"), n)
        except OSError as e:
            _diag("租约隔离改名失败，原文件仍在", path, e)
            # 登记行已经写成「已批准恢复」，但隔离没成——必须补一条失败行，否则审计上
            # 只看到 approved_recovery、看不到恢复其实没落地，等于谎报一次已完成的恢复。
            _record_corruption("lease-recovery-failed", path, "quarantine_failed")
            return False, "quarantine_failed"
    # R8：隔离后确认原路径确实空出来了，别把别人的新租约当成自己的战果
    if os.path.exists(path):
        _diag("隔离改名返回成功但原路径仍存在", path, path)
        _record_corruption("lease-recovery-failed", path, "path_still_present")
        return False, "quarantine_failed"
    print("WARN: 损坏租约已按批准隔离 %s -> %s（原字节保留，可复查）"
          % (os.path.basename(path), os.path.basename(bad)), flush=True)
    return True, "quarantined"
def _force_release_locked(path, approval_path):
    approval, err = _validate_force_release_approval(path, approval_path)
    if err is not None:
        return False, err
    identity_err = _check_force_release_identity(path, approval)
    if identity_err is not None:
        return False, identity_err
    # R1：**前置检查全部通过后**才登记恢复事件。先登记后检查会在「被拒绝」时留下
    # 「已批准恢复」的假记录，审计上等于谎报一次恢复。
    if _record_corruption("lease-recovery", path, "approved_recovery") is None:
        return False, "audit_registration_failed"
    return _quarantine_corrupt_lease(path)
def _call_body(body, cancel):
    """按签名决定传不传 cancel（零参 body 照旧可用）。"""
    try:
        params = [p for p in inspect.signature(body).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
                  and p.default is p.empty]
        if len(params) >= 1:
            return body(cancel)
    except (TypeError, ValueError):
        pass
    return body()
def lease_run(path, task_id, body, run_id=None, lease_sec=LEASE_SEC,
              heartbeat_sec=HEARTBEAT_SEC, max_sec=RUN_MAX_SEC, grace_sec=5):
    """领租约 → 后台按 heartbeat_sec 续期 → 执行 body → 释放。

    返回 (value, status)，status ∈ DONE / TIMEOUT / TIMEOUT_ORPHAN / LEASE_BUSY。

    超时语义（B15）：
      - 先把 cancel 置位，给执行体 grace_sec 收尾；执行体确实停了才释放租约，记 TIMEOUT。
      - 执行体不响应取消（仍在跑）→ 记 TIMEOUT_ORPHAN 并**保留租约**：
        这时释放租约等于允许第二个实例起来，正好造成双跑——比留下僵尸实例危险得多。
    body 可选地接受一个参数（threading.Event），在中途检查它并尽快返回。
    """
    rid = lease_acquire(path, task_id, run_id=run_id, lease_sec=lease_sec)
    if not rid:
        return None, "LEASE_BUSY"
    stop = threading.Event()

    def _beat():
        while not stop.wait(heartbeat_sec):
            try:
                lease_heartbeat(path, rid, lease_sec)
            except Exception:
                pass

    th = threading.Thread(target=_beat, daemon=True)
    th.start()
    box = {}
    cancel = threading.Event()

    def _wrap():
        try:
            box["value"] = _call_body(body, cancel)
        except BaseException as e:      # noqa: BLE001 - 原样回抛给调用方
            box["error"] = e

    runner = threading.Thread(target=_wrap, daemon=True)
    runner.start()
    runner.join(max_sec)
    timed_out = runner.is_alive()
    if timed_out:
        cancel.set()
        runner.join(grace_sec)
    stop.set()
    if runner.is_alive():
        return None, "TIMEOUT_ORPHAN"   # 租约故意不释放
    try:
        lease_release(path, rid)        # 执行体已停：释放租约
    except Exception:
        pass
    if timed_out:
        return None, "TIMEOUT"
    if "error" in box:
        raise box["error"]
    return box.get("value"), "DONE"
def _slot_file_age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return 0.0
def _slot_is_reclaimable(sp):
    info, readable = _read_ephemeral(sp)
    if not readable:
        # 空文件（size=0）才是「占名未写」的中间态：超 5s 仍空 → 创建者已死，可回收。
        # 非空但读不懂 = 身份不明 → **永不自动回收**（B15 身份不可读禁回收），
        # 旧版按 mtime 超过 5s 就删，等于用「文件年龄」冒充「进程死亡」。
        if _size_of(sp) > 0:
            _record_corruption("slot", sp, "identity_unreadable")
            return False
        return _slot_file_age(sp) > 5
    ok, why = _lease_reclaimable(info)
    if ok and why == "empty":
        return _slot_file_age(sp) > 5
    return ok
def _reclaim_dead_slots(slots_dir):
    for fn in sorted(os.listdir(slots_dir)):
        if not fn.endswith(".slot"):
            continue
        sp = os.path.join(slots_dir, fn)
        if _slot_is_reclaimable(sp):
            try:
                os.remove(sp)
            except OSError:
                pass
def _claim_free_slot(slots_dir, task_id, run_id, cap, lease_sec):
    for i in range(1, int(cap) + 1):
        sp = os.path.join(slots_dir, "slot-%d.slot" % i)
        try:
            fd = os.open(sp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            continue
        now = time.time()
        try:
            os.write(fd, json.dumps({
                "task_id": task_id,
                "run_id": run_id,
                "pid": os.getpid(),
                "process_start_time": _proc_start_time(os.getpid()),
                "started_at": now,
                "heartbeat_at": now,
                "lease_until": now + lease_sec,
            }, ensure_ascii=False, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        return sp
    return None
def acquire_slot(task_id, run_id=None, cap=SLOT_CAP, base=None, lease_sec=LEASE_SEC,
                 lock_timeout=LOCK_TIMEOUT_SEC):
    """B8：原子领取全局并发槽位。

    读当前 RUNNING 数 + 占槽在同一次跨进程加锁内完成，所以两个任务不可能
    同时读到 2 再一起启动。返回 (slot_path, run_id)；满员返回 (None, run_id)，
    调用方必须记 QUEUED，不得当已执行。
    """
    d = _slots_dir(base)
    os.makedirs(d, exist_ok=True)
    run_id = run_id or uuid.uuid4().hex[:12]
    try:
        # strict=True：抢不到锁就**不启动**（fail-closed）。旧版超时后跳过加锁继续跑，
        # 6 进程抢槽实测出现 6 个槽位全被占——「WARN 不等于阻断」在并发上限上是致命的。
        with _file_lock(os.path.join(d, ".slots"), timeout=lock_timeout, strict=True):
            # 先回收死槽（进程没了 / PID 复用），再占位
            _reclaim_dead_slots(d)
            sp = _claim_free_slot(d, task_id, run_id, cap, lease_sec)
            if sp is not None:
                return sp, run_id
    except LockTimeout as e:
        print("WARN: 抢不到槽位锁，本轮按 QUEUED 处理（不启动）：%s" % e, flush=True)
        return None, run_id
    return None, run_id
def release_slot(slot_path, run_id=None):
    """释放槽位（只有持有者能释放）。F-37：非路径一律 False，不让 os.path 炸 TypeError。"""
    if not isinstance(slot_path, (str, bytes, os.PathLike)):
        return False
    if not slot_path or not os.path.exists(slot_path):
        return False
    if run_id is not None:
        info, _readable = _read_ephemeral(slot_path)
        if info.get("run_id") not in (None, run_id):
            return False
    try:
        os.remove(slot_path)
        return True
    except OSError:
        return False
