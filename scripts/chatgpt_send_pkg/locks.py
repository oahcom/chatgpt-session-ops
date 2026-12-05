# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

_LOCK_HELD = {}            # path -> 持有者线程 ident（重入短路）
_THREAD_LOCKS = {}         # path -> threading.Lock（同进程互斥）
_THREAD_LOCKS_GUARD = threading.Lock()
LOCK_STALE_SEC = 60        # 锁文件超过这个年龄视为残留（进程被杀）
LOCK_TIMEOUT_SEC = 3.0     # 临界区都在毫秒级；等 3s 足够，等 8s 只会在拥塞时放大停顿
def _thread_lock_for(path):
    """取（或建）path 对应的线程锁。建表操作本身用全局锁保护。"""
    with _THREAD_LOCKS_GUARD:
        lk = _THREAD_LOCKS.get(path)
        if lk is None:
            lk = threading.Lock()
            _THREAD_LOCKS[path] = lk
        return lk
PROC_DEAD = "DEAD"        # 确认进程不存在
PROC_ALIVE = "ALIVE"      # 确认进程存活
PROC_UNKNOWN = "UNKNOWN"  # 无权限 / 查询失败 / 身份无法确认
def _win_k32():
    """带显式原型声明的 kernel32 句柄（F-06）。

    ctypes 默认 restype 是 c_int（32 位），而 Windows HANDLE 是指针宽度——
    64 位下 OpenProcess 返回的句柄会被截断，后续 GetExitCodeProcess /
    CloseHandle / GetProcessTimes 全部拿到坏句柄：查询失败 → 被折叠成
    「进程不存在」→ 活锁被误删。必须显式声明 HANDLE/BOOL/DWORD 原型。
    """
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE,
                                    ctypes.POINTER(wintypes.FILETIME),
                                    ctypes.POINTER(wintypes.FILETIME),
                                    ctypes.POINTER(wintypes.FILETIME),
                                    ctypes.POINTER(wintypes.FILETIME)]
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32
def _win_open_error_to_state(err):
    """OpenProcess 失败原因分桶（F-03）：明确不存在 → DEAD，其余 → UNKNOWN。

    ERROR_INVALID_PARAMETER(87) / ERROR_NOT_FOUND(1168) = 进程不存在；
    ERROR_ACCESS_DENIED(5) 等 = 进程可能存在但查不了——那是 UNKNOWN，不是死亡。
    """
    if err in (87, 1168):
        return PROC_DEAD
    return PROC_UNKNOWN
def _parse_pid(pid):
    """严格解析 pid（F-07）：只认「正整数语义」的输入，其余一律 None。

    为什么不能用 int()：int(999999.9) == 999999、int(True) == 1——把非法身份
    折叠成合法 pid 再去查死活，等于替伪造数据开了一条回收通道（租约里写
    999999.9，查的是 999999 死不死，两回事）。收敛统一走 _as_int（F-34）：
      - int 且不是 bool（True 不是 pid 1）；
      - 纯十进制数字串（"4242" 可以，" 4242"/"42.2"/"0x10" 不行）。
    float、bool、None、垃圾串一律 None → 调用方走 UNKNOWN。
    """
    v = _as_int(pid, None)
    return v if (v is not None and v > 0) else None
def _proc_state(pid):
    """进程存活三态判定（F-03）：DEAD / ALIVE / UNKNOWN。

    为什么三态：旧版 `_proc_alive` 只返回 bool，把「进程不存在」与「无权限查询、
    系统调用失败」折叠成同一个 False。`_lock_holder_stale` 一看 False 就判死回收，
    于是「查不到」被当成「死了」——活锁会被误删，跨进程互斥失效（第十六轮审查 F-03）。
    现在只有确认 DEAD 才允许回收；UNKNOWN 一律按「可能还活着」保守处理。

    返回值语义：
      DEAD    —— 系统明确说进程不存在（ESRCH / ERROR_INVALID_PARAMETER 等）；
      ALIVE   —— 系统确认进程存活（后续还要比对启动时间防 PID 复用）；
      UNKNOWN —— 无权限（EPERM / ERROR_ACCESS_DENIED）、查询失败、pid 非法
                 （F-07：bool/float/垃圾串不得借 int() 折叠成合法 pid）。
    """
    pid = _parse_pid(pid)
    if pid is None:
        return PROC_UNKNOWN   # 身份不可解析 ≠ 死亡
    try:
        if os.name == "nt":
            import ctypes
            k32 = _win_k32()                      # F-06：显式 HANDLE 原型，防 64 位截断
            h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return _win_open_error_to_state(ctypes.get_last_error())
            try:
                code = ctypes.c_ulong()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return PROC_UNKNOWN               # 查询失败 ≠ 死亡
                return PROC_ALIVE if code.value == 259 else PROC_DEAD   # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        import errno
        try:
            os.kill(pid, 0)
            return PROC_ALIVE
        except OSError as e:
            # ESRCH=明确不存在；EPERM=存在但无权限信号（POSIX 语义），其余同 UNKNOWN
            return PROC_DEAD if e.errno == errno.ESRCH else PROC_UNKNOWN
    except Exception:
        return PROC_UNKNOWN   # 意外异常同样不能当死亡证据
def _proc_start_time(pid):
    """Return a stable process identity timestamp, or None when it is unreadable.

    Windows uses the kernel creation FILETIME. Linux uses the boot ID plus field 22
    (starttime) from /proc/<pid>/stat. A /proc PID directory's st_mtime is not a
    process-start timestamp and must never be used for PID-reuse decisions.

    The Linux value is tagged so legacy numeric st_mtime values fail closed instead
    of being compared with the new clock-tick identity and treated as PID reuse.
    """
    pid = _parse_pid(pid)   # F-07：同款严格解析，不给 int() 折叠留通道
    if pid is None:
        return None
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k32 = _win_k32()                      # F-06：同款显式原型
            h = k32.OpenProcess(0x1000, False, pid)
            if not h:
                return None
            try:
                c, e, k, u = (wintypes.FILETIME() for _ in range(4))
                if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e),
                                          ctypes.byref(k), ctypes.byref(u)):
                    return None
                return (c.dwHighDateTime << 32) | c.dwLowDateTime
            finally:
                k32.CloseHandle(h)
        if not sys.platform.startswith("linux"):
            return None  # Other POSIX platforms have no defined Linux procfs identity.
        stat_path = "/proc/%d/stat" % pid
        boot_id_path = "/proc/sys/kernel/random/boot_id"
        with open(stat_path, "r", encoding="ascii") as f:
            raw_stat = f.read()
        with open(boot_id_path, "r", encoding="ascii") as f:
            boot_id = f.read().strip()
        return _linux_proc_start_identity(pid, raw_stat, boot_id)
    except Exception:
        return None
def _linux_proc_start_identity(pid, raw_stat, boot_id):
    """Build a versioned Linux process identity; unreadable components mean UNKNOWN."""
    pid = _parse_pid(pid)
    if pid is None:
        return None
    ticks = _parse_linux_proc_stat_start_ticks(raw_stat, expected_pid=pid)
    if ticks is None or not isinstance(boot_id, str):
        return None
    try:
        normalized_boot_id = str(uuid.UUID(boot_id.strip()))
    except (ValueError, TypeError, AttributeError):
        return None
    return "linux-proc-stat-v1:%s:%d" % (normalized_boot_id, ticks)
def _parse_linux_proc_stat_start_ticks(raw, expected_pid=None):
    """Extract stat field 22 despite spaces or ')' inside comm; optionally verify PID."""
    if not isinstance(raw, str):
        return None
    pid_text, separator, _ = raw.partition(" ")
    if not separator or not pid_text.isdecimal():
        return None
    if expected_pid is not None and pid_text != str(expected_pid):
        return None
    open_paren = len(pid_text) + 1
    if raw[open_paren:open_paren + 1] != "(":
        return None
    close = raw.rfind(")")
    if close < open_paren:
        return None
    fields = raw[close + 1:].split()  # field 3 (state) is index 0
    if len(fields) <= 19 or not fields[19].isdecimal():
        return None
    try:
        return int(fields[19], 10)
    except (TypeError, ValueError, OverflowError):
        return None
def _parse_start_time(value):
    """验证存储的 process_start_time 合法性（F-10）。

    返回 (valid, normalized_value)。
    None       → (True, None)   旧格式兼容，视为未记录启动时间。
    bool/非 int|float/非版本化 Linux 身份/NaN/±inf/负数 → (False, None) 字段损坏——不得当
                  pid_reused 证据，调用方应按 identity_unreadable 处理（禁止回收）。
    非负 int / 有限非负 float → (True, value)  原值返回。**不转 float**——
                  Windows FILETIME 是 17 位大整数，float() 丢精度会把同一个值
                  判成不等（误报 pid_reused）。
    linux-proc-stat-v1:<boot-id>:<ticks> → (True, value)，包含本次启动 ID 与内核启动 tick。
    """
    if value is None:
        return True, None
    if isinstance(value, str):
        try:
            prefix, boot_id, ticks = value.split(":", 2)
            if prefix != "linux-proc-stat-v1" or not ticks.isdecimal():
                return False, None
            normalized = str(uuid.UUID(boot_id))
            return True, "linux-proc-stat-v1:%s:%d" % (normalized, int(ticks, 10))
        except (ValueError, TypeError, OverflowError):
            return False, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, None
    if isinstance(value, float):
        # 拒 NaN / ±inf / 负数——都不是合法的进程启动时间戳
        if value != value or value in (float("inf"), float("-inf")) or value < 0:
            return False, None
    elif value < 0:
        return False, None
    return True, value
def _compare_process_start_times(stored, current):
    """Return True (same), False (different), or None (unreadable/incompatible)."""
    if stored is None or current is None:
        return None
    if isinstance(stored, str) and isinstance(current, str):
        return stored == current
    if (isinstance(stored, (int, float)) and not isinstance(stored, bool)
            and isinstance(current, (int, float)) and not isinstance(current, bool)):
        return stored == current
    return None
def _write_all(fd, data):
    """完整写入，处理短写（F-09）。返回写入字节数；失败抛 OSError。"""
    written = 0
    while written < len(data):
        n = os.write(fd, data[written:])
        if n <= 0:
            raise OSError("write returned %d" % n)
        written += n
    return written
def _rename_no_overwrite(src, dst):
    """目标不覆盖的归档移动（R7 不覆盖，F-11）——不是原子重命名。

    Windows: os.rename 天然拒绝覆盖已存在目标（单步原子）。
    POSIX:   os.link + os.remove 两步——硬链接成功后、删除源前崩溃会留下两个
             路径指向同一 inode（不丢数据、不覆盖归档，但不是单步原子）。
    目标已存在时抛 FileExistsError。src/dst 必须同盘（归档名派生自原路径，恒满足）。
    """
    if os.name == "nt":
        os.rename(src, dst)
    else:
        os.link(src, dst)
        os.remove(src)
def _lock_holder_stale(lock):
    """锁能否回收：租约过期 + 原持有者确认不在（或 PID 已被复用）。

    判定顺序（A22）：
      0. 读取失败（OSError）→ **不可回收**（F-08：权限/瞬时读错误 ≠ 旧格式）；
         非空但 JSON 解析失败 / 顶层不是字典 → **不可回收**（F-08：损坏内容
         不得借 mtime 兼容路径逃生）；
         空文件/纯空白 → 老格式锁的字面形态（旧实现 O_EXCL 建锁后不写身份），
         走 mtime 判据（LOCK_STALE_SEC 内视为正在写身份的新锁）。**注意**：
         mtime 兼容是历史格式的退化恢复机制，不具备三态身份验证的同等保证
         （第十九轮审查口径：不得把两者等同描述）；
      0'. 内容为 `{"released": true}`（持有者释放时删不掉锁文件，主动改写的
         终态，见 `_release_lock_file`）→ **可回收**，与年龄/存活无关；
      1. 成功解析的字典里没有 pid **字段**（真·老格式）→ 退化为 mtime 判据；
         pid 字段**存在但假值/非法**（0/None/空串/float/bool/垃圾串）→ 身份损坏，
         按 UNKNOWN 处理，**不回收**（F-04/F-07：假值 pid 不得借 mtime 逃生）；
      2. 原 PID 确认不存在（DEAD）→ **可回收，与年龄无关**——LOCK_TIMEOUT_SEC(3)
         比 LOCK_STALE_SEC(60) 小一个数量级，按年龄先卡的话，崩在 60 秒内留下的
         锁任何调用方都等不到可回收的那一刻（等于永久死锁）；
      3. UNKNOWN（无权限/查询失败）→ **不可回收**（F-03：查不到 ≠ 死了）；
      4. 存活但启动时间读不到 → **不可回收**（宁可等超时，也不误删活锁）；
      5. 存活但启动时间与记录不一致 → PID 被复用，可回收；
      6. 否则不可回收。

    F-31b：`lock` 必须是路径字符串。`open(True)` 在 Python 里等价于 `open(1)`
    ——**把 stdout 当文件读**（fuzz 时实测会挂住读终端）；`open(10**400)` 抛
    `OverflowError`（既不是 OSError 也不是 ValueError）。本函数的契约是路径，
    入口先验类型，不合契约一律「不可回收」（保守，绝不动锁）。
    """
    if not isinstance(lock, (str, bytes, os.PathLike)):
        return False
    try:
        with open(lock, "r", encoding="utf-8") as f:
            raw = f.read()
    except (OSError, ValueError, OverflowError):
        # F-08：读不出内容（权限/瞬时错误/非法 UTF-8 均属读取失败），保守不回收。
        # UnicodeDecodeError 是 ValueError 子类，必须在这里拦住，否则异常会穿过
        # _try_reclaim_stale 炸掉 _file_lock，而不是走「不可回收」路径。
        return False
    if not raw.strip():
        # 老格式锁的字面形态：空文件（旧实现建锁后不写身份）。超龄才算残留。
        try:
            return time.time() - os.path.getmtime(lock) > LOCK_STALE_SEC
        except OSError:
            return False
    try:
        info = json.loads(raw)
    except ValueError:
        return False            # F-08：非空损坏内容 = 新格式损坏，保守不回收
    if not isinstance(info, dict):
        return False            # F-08：非字典内容保守不回收
    if info.get("released"):
        # 持有者已放弃锁但删不掉文件（Windows 共享冲突），见 _release_lock_file。
        # 与年龄、pid 无关：立刻允许回收，否则残留的活 pid 会造成永久死锁。
        return True
    if "pid" not in info:
        # 字典但无 pid 字段（老格式）→ mtime 判据
        try:
            return time.time() - os.path.getmtime(lock) > LOCK_STALE_SEC
        except OSError:
            return False
    pid = info.get("pid")
    # 死活先于年龄：确认 DEAD 的持有者不会因为锁只创建了几秒就「还年轻」而
    # 不可回收（LOCK_TIMEOUT_SEC 3s < LOCK_STALE_SEC 60s，先看年龄 = 崩在窗口内
    # 的锁永远等不到）。年龄已不参与判定：UNKNOWN 本来就禁止回收，ALIVE 只看
    # 启动时间是否一致。
    # F-03：只有确认 DEAD 才可回收。UNKNOWN（无权限查询/系统调用失败）绝不当死亡
    # ——「查不到」不是「死了」，UNKNOWN 回收活锁 = 跨进程互斥失效。
    state = _proc_state(pid)
    if state == PROC_DEAD:
        return True
    if state == PROC_UNKNOWN:
        return False
    cur = _proc_start_time(pid)
    if cur is None:
        return False
    # F-10：存储的启动时间必须先验格式——损坏值（"corrupted"/bool/dict/NaN）
    # 不得当 pid_reused 证据，否则存活进程的锁会被误回收。
    stored_ok, stored = _parse_start_time(info.get("process_start_time"))
    if not stored_ok:
        return False
    return _compare_process_start_times(stored, cur) is False
class LockTimeout(RuntimeError):
    """抢锁超时。strict 模式下必须抛出，绝不「跳过加锁继续跑」。"""
class LockReleaseError(RuntimeError):
    """账号级文件锁无法完成释放时抛出；调用方不得把它当作成功。"""
_ACCOUNT_SUBMIT_METRICS_GUARD = threading.Lock()
_ACCOUNT_SUBMIT_METRICS = {
    "acquire": 0,
    "release": 0,
    "timeout": 0,
    "stale_reclaim": 0,
    "release_failure": 0,
}
def _account_submit_key(account):
    """把账号身份映射为稳定、跨进程一致的锁键。"""
    if account in ("auto", "create_rotation"):
        return "create_rotation"
    if account == "default":
        return "acct1"
    if account == "nologin":
        return "nologin"
    if not isinstance(account, str) or not _is_account_identity(account):
        raise ValueError("invalid account identity for submit lock")
    return account
def account_submit_lock_path(account):
    """返回跨进程共享的规范化账号锁路径。

    锁路径从 ROTATION_FILE 所在目录派生，避免不同工作目录产生不同锁。
    _file_lock 会在该路径后追加 .lock。
    """
    key = _account_submit_key(account)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    rotation_path = os.path.abspath(os.fspath(ROTATION_FILE))
    directory = os.path.dirname(rotation_path)
    filename = os.path.basename(rotation_path) + ".account-submit-" + digest
    return os.path.normcase(os.path.abspath(os.path.join(directory, filename)))
def _is_account_submit_lock_path(path):
    """识别账号锁的 _file_lock 基础路径或其 .lock 文件。"""
    value = os.path.normcase(os.path.abspath(os.fspath(path)))
    return ".account-submit-" in os.path.basename(value)
def account_submit_lock_snapshot():
    """返回观测计数的独立快照，不暴露内部可变字典。"""
    with _ACCOUNT_SUBMIT_METRICS_GUARD:
        return dict(_ACCOUNT_SUBMIT_METRICS)
def _account_submit_metric(name):
    with _ACCOUNT_SUBMIT_METRICS_GUARD:
        _ACCOUNT_SUBMIT_METRICS[name] += 1
@contextlib.contextmanager
def account_submit_lock(account, timeout=LOCK_TIMEOUT_SEC):
    """同账号跨线程、跨进程互斥；超时与释放失败均向调用方抛出。"""
    path = account_submit_lock_path(account)
    key = _account_submit_key(account)
    started = time.monotonic()

    try:
        with _file_lock(path, timeout=timeout, strict=True):
            _account_submit_metric("acquire")
            print(
                "ACCOUNT_SUBMIT_LOCK acquire account=%s path=%s wait_ms=%.1f"
                % (key, path, (time.monotonic() - started) * 1000),
                flush=True,
            )
            try:
                yield
            finally:
                # _file_lock 的退出阶段负责真正释放；若释放失败，它会抛出
                # LockReleaseError，本函数不能将它折叠成正常退出。
                pass
    except LockTimeout:
        _account_submit_metric("timeout")
        print(
            "ACCOUNT_SUBMIT_LOCK timeout account=%s path=%s wait_ms=%.1f"
            % (key, path, (time.monotonic() - started) * 1000),
            flush=True,
        )
        raise
    except LockReleaseError:
        _account_submit_metric("release_failure")
        print(
            "ACCOUNT_SUBMIT_LOCK release_failure account=%s path=%s"
            % (key, path),
            flush=True,
        )
        raise
    else:
        _account_submit_metric("release")
        print(
            "ACCOUNT_SUBMIT_LOCK release account=%s path=%s"
            % (key, path),
            flush=True,
        )
@contextlib.contextmanager
def rotation_state_lock():
    """跨进程保护轮转计划读取、账号尝试及 cursor/last 更新的整体临界区。

    必须使用 ROTATION_FILE 本身作为 _file_lock path：
    _update_json(ROTATION_FILE, ...) 也使用这个 path，因而锁内读改写
    会按 _LOCK_HELD 的原始 path 字符串正确重入。
    """
    path = os.path.abspath(os.fspath(ROTATION_FILE))
    if os.name == "nt":
        path = os.path.normcase(path)

    # ROTATION_FILE 在模块初始化时就是绝对路径。为保证 _update_json
    # 与本锁的重入键逐字节相同，若 Windows 需要大小写规范化，应同时
    # 在 ROTATION_FILE 定义处规范化，而不是只在这里单边规范化。
    if path != ROTATION_FILE:
        raise RuntimeError(
            "ROTATION_FILE is not canonical; refusing unsafe rotation lock path"
        )

    with _file_lock(path, timeout=LOCK_TIMEOUT_SEC, strict=True):
        yield
def _kernel_lock(fd, timeout):
    """内核文件锁（Windows: msvcrt.locking / POSIX: fcntl.flock）。

    为什么需要它（F-02）：stale 锁回收的「判定」与「删除」若不互斥，两个进程
    同时判定可回收 → 先删后建的新锁会被迟到者按旧判定删掉，跨进程互斥失效。
    回收互斥不能再用 O_EXCL 锁文件（其自身的 stale 回收就是同一个坑，递归无解），
    而内核锁在持有进程死亡时自动释放——天然没有 stale 问题。
    """
    end = time.time() + timeout
    while True:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.time() >= end:
                return False
            time.sleep(0.01)
def _kernel_unlock(fd):
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
def _try_reclaim_stale(lock):
    """回收确认已死的残留锁。判定与删除必须同处内核锁守卫内（F-02）。

    守卫文件（lock + '.reclaim'）**永不删除**：它是内核锁的载体，删了重建会
    让两个进程各锁一个 inode，互斥悄悄失效。空文件常驻无害。
    拿不到守卫（或平台不支持内核锁）→ 不回收，宁可等超时也不冒险删活锁。
    """
    if not isinstance(lock, (str, bytes, os.PathLike)):
        return False            # F-31b：契约是路径，非路径一律不回收
    guard = lock + ".reclaim"
    try:
        fd = os.open(guard, os.O_CREAT | os.O_RDWR)
    except OSError:
        return False
    try:
        if not _kernel_lock(fd, timeout=min(LOCK_TIMEOUT_SEC, 1.0)):
            return False
        try:
            # 守卫内重新判定：迟到的回收者此刻看到的是「先删后建」的新锁（活锁），
            # 判定为不可回收 —— 这正是 F-02 的修复点，绝不能按守卫外的旧判定删。
            if not _lock_holder_stale(lock):
                return False
            try:
                os.remove(lock)
            except OSError:
                return False
            return True
        finally:
            _kernel_unlock(fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
_try_reclaim_stale_without_account_metrics = _try_reclaim_stale
def _try_reclaim_stale(lock):
    reclaimed = _try_reclaim_stale_without_account_metrics(lock)
    if reclaimed and _is_account_submit_lock_path(lock):
        _account_submit_metric("stale_reclaim")
        print(
            "ACCOUNT_SUBMIT_LOCK stale_reclaim path=%s"
            % os.path.abspath(os.fspath(lock)),
            flush=True,
        )
    return reclaimed
def _release_lock_file(lock, *, strict=False):
    """释放锁文件；strict 模式下删除和终态标记都失败则抛出。

    `{"released": true}` 是成功释放的逻辑终态：即使 Windows 文件共享
    冲突导致不能删除，等待者仍可立即识别并回收。
    """
    last_error = None
    for attempt in range(4):
        if attempt:
            time.sleep(0.01)
        try:
            os.remove(lock)
            return "removed"
        except FileNotFoundError:
            return "already_removed"
        except OSError as exc:
            last_error = exc

    try:
        if os.path.exists(lock):
            with open(lock, "w", encoding="utf-8") as f:
                f.write('{"released": true}')
                f.flush()
            return "marked_released"
    except OSError as exc:
        last_error = exc

    if os.path.exists(lock):
        message = "锁文件无法删除也无法标记已释放（%s）" % os.path.basename(lock)
        print("WARN: " + message, flush=True)
        if strict:
            raise LockReleaseError(message) from last_error
        return "release_failed"

    return "already_removed"
@contextlib.contextmanager
def _file_lock(path, timeout=LOCK_TIMEOUT_SEC, strict=True):
    """默认 strict=True（fail-closed）：超时抛 LockTimeout，绝不「跳过加锁继续跑」。

    strict=False 仅限测试基建的宽松探测路径；业务代码误用请在评审里拦下——
    宽松模式超时后无锁进临界区，等价于裸奔（事故库 A22 / F-02 反复证明过）。
    """
    me = threading.get_ident()
    if _LOCK_HELD.get(path) == me:  # 同线程重入：直接放行（避免自锁）
        yield
        return
    # 第一层：同进程线程互斥（零 I/O，O(1)，不会因 Windows fsync 排队）
    tlock = _thread_lock_for(path)
    if not tlock.acquire(timeout=timeout):
        if strict:
            raise LockTimeout("线程锁等待超时（%s）" % os.path.basename(path))
        print("WARN: 线程锁等待超时，跳过加锁（%s）" % os.path.basename(path), flush=True)
        yield
        return
    # Account submit locks also take a permanent advisory-flock sidecar.
    # A15 reconciliation takes this same flock nonblocking, so GET recovery
    # and submit POST work share one kernel-enforced account critical section.
    lock = path + ".lock"
    end = time.time() + timeout
    fd = None
    flock_fd = None
    try:
        if _is_account_submit_lock_path(path):
            # Runtime directories are lazily created by the service and may
            # not yet exist when the first account-scoped operation is admitted.
            os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
            flock_fd = os.open(
                lock + ".flock",
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            os.fchmod(flock_fd, 0o600)
            while True:
                try:
                    fcntl.flock(flock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.time() >= end:
                        raise LockTimeout("账号 flock 等待超时（%s）" % os.path.basename(path))
                    time.sleep(0.01)
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                # 锁里写持有者身份：只靠 mtime 会在 PID 复用/长任务时误判（A22）
                # F-09：身份必须完整写入才算加锁成功。短写/OSError 都不得进临界区
                # ——空锁会走 mtime 兼容被其他进程回收，等于没锁。
                payload = json.dumps({
                    "pid": os.getpid(),
                    "process_start_time": _proc_start_time(os.getpid()),
                    "created_at": time.time(),
                    "thread": me,
                    "path": os.path.basename(path),
                }).encode("utf-8")
                try:
                    _write_all(fd, payload)
                except OSError as e:
                    # 清理半成品锁，绝不把空锁/残锁留给 mtime 兼容路径
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    fd = None
                    try:
                        os.remove(lock)
                    except OSError:
                        pass
                    raise LockTimeout("锁身份写入失败（%s）：%s" % (os.path.basename(path), e))
                break
            except FileExistsError:
                # F-02：判定与删除必须同处内核锁守卫内。旧代码「_lock_holder_stale()
                # 判定 → os.remove()」两步间，另一进程可能已删旧建新；迟到者会把
                # **新锁**按旧判定删掉，跨进程互斥失效。
                if _try_reclaim_stale(lock):
                    continue
                if time.time() >= end:
                    if strict:
                        raise LockTimeout("文件锁等待超时（%s）" % os.path.basename(path))
                    print("WARN: 状态文件锁等待超时，跳过加锁（%s）" % os.path.basename(path), flush=True)
                    break
                time.sleep(0.01)   # 10ms 轮询：高频读-改-写时 100ms 会错过释放窗口
            except OSError as e:
                if strict:
                    raise LockTimeout("加锁失败（%s）：%s" % (os.path.basename(path), e))
                print("WARN: 状态文件加锁失败（%s）：%s" % (os.path.basename(path), e), flush=True)
                break
        _LOCK_HELD[path] = me
        try:
            yield
        finally:
            _LOCK_HELD.pop(path, None)
            if fd is not None:
                account_lock = _is_account_submit_lock_path(path)
                close_error = None
                try:
                    os.close(fd)
                except OSError as exc:
                    if account_lock:
                        close_error = exc

                _release_lock_file(lock, strict=account_lock)

                if close_error is not None:
                    raise LockReleaseError(
                        "账号锁文件描述符关闭失败（%s）" % os.path.basename(path)
                    ) from close_error
    finally:
        if flock_fd is not None:
            try:
                fcntl.flock(flock_fd, fcntl.LOCK_UN)
            finally:
                os.close(flock_fd)
        tlock.release()
def _save_json(path, data, timeout=LOCK_TIMEOUT_SEC):
    """锁内原子写。抢不到锁绝不无锁写（strict=True，对齐 B8/B15 fail-closed 口径）。

    超时抛 LockTimeout——调用方必须把 LockTimeout 当「本次写入未落盘」处理。
    不做重试：写入是单步操作，调用方有 _update_json 的重试兜底；独立调用方自行决定重试。
    """
    with _file_lock(path, timeout=timeout, strict=True):
        _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))
