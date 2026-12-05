# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

ROTATION_FALLBACK = ("nologin",)
ROTATION_PRIMARY = None  # Optional runtime allowlist supplied by ChatGPTDirectClient
AUTH_BASE = None  # Adapter-owned credential root; keeps legacy env overrides out of MCP runtime
ROTATION_FILE = os.path.normcase(
    os.path.abspath(os.path.join(BASE, "account-rotation.json"))
)
CONV_MAP_FILE = os.path.join(BASE, "conv-accounts.json")
ANON_SESSIONS_FILE = os.path.join(BASE, "anon-sessions.json")
UNAVAILABLE_TTL = 6 * 3600  # 不可用标记有效期：过期后容许再试一次（凭据可能已刷新）
COOLDOWN_429 = 180          # 429 只是临时限速，短冷却后重新纳入轮转
COOLDOWN_403 = 900          # 403 多为 PoW/风控或隐性限速，15 分钟后允许重试
COOLDOWN_5XX = 30           # transient upstream failure; do not starve a healthy pool
def compute_account_cooldown(
    status,
    *,
    stage=None,
    retry_after=None,
    healthy_pool_size=None,
):
    """Return an account cooldown without conflating rate limits and outages.

    429 and 403 retain their established policies. Transient 5xx and
    pre-submit transport failures receive short cooldowns. A small healthy
    pool gets a tighter cap so one transient outage cannot starve rotation.
    """
    if status == 429:
        try:
            value = float(retry_after)
        except (TypeError, ValueError, OverflowError):
            value = float(COOLDOWN_429)
        if not math.isfinite(value) or value <= 0:
            value = float(COOLDOWN_429)
        return int(max(5.0, min(value, 3600.0)))

    if status == 403:
        return COOLDOWN_403

    if status == 0:
        cooldown = 15
    elif type(status) is int and status >= 500:
        cooldown = COOLDOWN_5XX
    else:
        return 0

    if (
        isinstance(healthy_pool_size, int)
        and not isinstance(healthy_pool_size, bool)
        and healthy_pool_size > 0
        and healthy_pool_size <= 3
    ):
        cooldown = min(cooldown, 15)
    return cooldown
def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
def safe_id(value, what="id"):
    """校验外部传入的会话 id / 设备号；不合法直接抛错，不留给下游拼接。

    F-37：契约是「不合法 → ValueError」，不是 AttributeError——非 str
    （int/float/bool/list/…）一律走同一条拒绝路径，不得借 `.strip` 炸出别样异常。
    """
    v = value.strip() if isinstance(value, str) else ""
    if not _ID_RE.match(v):
        raise ValueError("%s 非法：%r（只允许字母数字与 _-，长度 1-80）" % (what, value))
    return v
def id8(conv_id, fallback="new"):
    """取 8 位短前缀做文件名；非法 id 退化为哈希，绝不拼出路径分隔符。

    F-37：永不抛异常——非 str/bytes 先经 _as_text 收敛（没有可解析内容 → fallback）。
    """
    v = _as_text(conv_id).strip()
    if not v:
        return fallback
    if _ID_RE.match(v):
        return v[:8]
    return hashlib.sha1(v.encode("utf-8", "replace")).hexdigest()[:8]
def cli_id(value):
    """CLI 入口校验：打印人话并返回 None，调用方据此 return 2。"""
    try:
        return safe_id(value, "conv_id")
    except ValueError as e:
        print("ERROR: %s" % e, flush=True)
        print("提示：conv_id 形如 11111111-2222-4333-8444-555555555555，只含字母数字与 _-", flush=True)
        return None
def _harden_perms(path):
    """凭据/状态文件在 POSIX 上收成 0600；Windows 无此语义，静默跳过。"""
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
def _replace_with_bounded_retry(tmp, path):
    """
    Replace path atomically, retrying transient Windows sharing/access
    failures with a strictly bounded delay budget.

    Only WinError 5 and 32 are retryable. Lock acquisition and lock
    timeout behavior are deliberately outside this function.
    """
    retry_delays = (0.05, 0.10, 0.20, 0.40, 0.80, 1.00)
    max_attempts = len(retry_delays) + 1

    for attempt in range(max_attempts):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            winerror = getattr(exc, "winerror", None)
            retryable = winerror in (5, 32)

            if not retryable or attempt >= len(retry_delays):
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
                except OSError as cleanup_error:
                    raise OSError(
                        "atomic replace failed and temporary-file cleanup "
                        "also failed: tmp=%r path=%r cleanup_error=%r"
                        % (tmp, path, cleanup_error)
                    ) from exc
                raise

            time.sleep(retry_delays[attempt])
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            except OSError as cleanup_error:
                raise OSError(
                    "atomic replace failed and temporary-file cleanup "
                    "also failed: tmp=%r path=%r cleanup_error=%r"
                    % (tmp, path, cleanup_error)
                )
            raise
def _atomic_write(path, text):
    """tmp → fsync → replace。状态 json 与匿名归档都只有这一份副本，写半截就全丢。

    tmp 名必须**唯一**（pid + 线程）：固定 `.tmp` 时，同进程两个线程会写同一个临时文件，
    Windows 上 os.replace 直接 WinError 32（另一个程序正在使用此文件），线程被打死、
    锁留在原地，后面的人等 8s 超时后「跳过加锁」继续写——实测 4 线程 ×20 次只落 60 条。
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_bounded_retry(tmp, path)
        # 目录 fsync：rename 只保证「目录项变更」可见，不保证断电后仍在（POSIX 语义）
        try:
            dfd = os.open(parent or ".", os.O_RDONLY)
        except OSError:
            dfd = None
        if dfd is not None:
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    _harden_perms(path)
def _atomic_create_exclusive(path, text):
    """原子独占创建并写入：文件已存在则抛 FileExistsError，**绝不覆盖**。

    F-21：`_atomic_write` 用 `os.replace`，语义是**覆盖**；靠「先检查不存在再写」
    找唯一名是 TOCTOU——两个线程/进程可以同时通过检查、同时写同一个路径，
    后写的覆盖先写的证据。隔离档案是异常证据的**唯一副本**，覆盖即永久丢失。
    这里用内核级 `O_CREAT|O_EXCL` 把「占名 + 判重」合成一个原子操作。
    写入失败时文件已占名（空壳），调用方应换名重试；已存在则抛 FileExistsError。
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    _harden_perms(path)
def _atomic_create_exclusive_at(directory_fd, name, text):
    """Create an archive relative to an already validated directory handle.

    O_EXCL makes name allocation atomic across threads/processes; dir_fd keeps
    the write anchored to the directory that was validated by the caller even
    if its pathname is concurrently renamed or replaced.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(name, flags, 0o600, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("new reply archive has unexpected type or link count")
        os.fchmod(fd, 0o600)
        # Keep the original inode pinned until save_reply has verified that
        # the directory entry still names this exact file. closefd=False is
        # essential: closing here permits immediate inode-number reuse.
        with os.fdopen(
            fd, "w", encoding="utf-8", newline="", closefd=False
        ) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.fsync(directory_fd)
        return (info.st_dev, info.st_ino), fd
    except BaseException:
        if fd >= 0:
            os.close(fd)
        # POSIX has no atomic compare-and-unlink-by-inode operation. A
        # stat-then-unlink cleanup could delete a same-UID replacement made
        # between those calls. Keep any failed partial archive private
        # (0600) for later reconciliation rather than unlinking by name.
        raise
def _atomic_write_bytes(path, data):
    """二进制原子写。用于交付正文字节级落盘——不能经过文本层，否则 CRLF 会被改写。"""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_bounded_retry(tmp, path)
        # 目录 fsync：rename 只保证「目录项变更」可见，不保证断电后仍在（POSIX 语义）
        try:
            dfd = os.open(parent or ".", os.O_RDONLY)
        except OSError:
            dfd = None
        if dfd is not None:
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    _harden_perms(path)
