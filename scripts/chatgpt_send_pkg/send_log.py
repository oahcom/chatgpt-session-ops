# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

NOT_SENT_MAX_BYTES = 200        # 旧判据：文件小于 200 字节
NOT_SENT_MIN_AGE_SEC = 300      # 旧判据：mtime 超过 5 分钟
INFLIGHT_BACKOFF_WINDOW = 3600  # api._retry_after 的退避上限＝最长零输出窗口
SEND_OK_RE = re.compile(r"^SEND .+ -> 200\b")
SEND_TRUNCATED_RE = re.compile(r"^SEND_TRUNCATED\b")
def read_log_text(path):
    """按 BOM 读日志：UTF-8（含 BOM）默认，UTF-16LE/BE 也认。

    为什么不能写死 utf-8：本机 PowerShell 重定向产出 UTF-16LE+BOM，按 utf-8 硬读时
    每个 ASCII 字节前都有 0x00，`SEND` 这类判据全部漏匹配（CB-B10 / DEF-ops-08）。
    """
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xff\xfe\x00\x00") or raw.startswith(b"\xff\xfe"):
        enc = "utf-16"
    elif raw.startswith(b"\xfe\xff"):
        enc = "utf-16-be"
    elif raw.startswith(b"\xef\xbb\xbf"):
        enc = "utf-8-sig"
    else:
        enc = "utf-8"
    return raw.decode(enc, "replace")
def _iter_proc_cmdlines():
    rows = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % entry, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        rows.append((int(entry),
                     raw.replace(b"\x00", b" ").decode("utf-8", "replace")))
    return rows
def _iter_psutil_cmdlines():
    try:
        import psutil
    except Exception:
        return None
    rows = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            info = proc.info
            cmd = info.get("cmdline") or []
            rows.append((info.get("pid"), " ".join(str(c) for c in cmd)))
        except Exception:
            continue
    return rows
def _iter_wmic_cmdlines():
    try:
        done = subprocess.run(
            ["wmic", "process", "get", "ProcessId,CommandLine", "/format:csv"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    rows = []
    for row in csv.reader(done.stdout.decode("utf-8", "replace").splitlines()):
        if len(row) >= 3 and row[-1].strip().isdigit():
            rows.append((int(row[-1]), ",".join(row[1:-1])))
    return rows
def _iter_process_cmdlines():
    """枚举 (pid, 命令行) 的尽力而为实现；返回 None 表示**枚举能力不可用**。

    None ≠ 没有进程：读不到就按「可能还活着」处理（fail-closed），否则一次权限/工具
    缺失就会把在飞投递判死并触发重投。顺序：/proc（精确、零依赖）→ psutil → wmic。
    """
    if os.path.isdir("/proc"):
        return _iter_proc_cmdlines()
    psutil_rows = _iter_psutil_cmdlines()
    if psutil_rows is not None:
        return psutil_rows
    if os.name == "nt":
        return _iter_wmic_cmdlines()
    return None
def live_senders(prompt_file):
    """命令行里提到该 pfile 的存活 pid 列表；None = 枚举不可用（当作「可能活着」）。"""
    if not prompt_file:
        return []
    target = os.path.basename(str(prompt_file))
    rows = _iter_process_cmdlines()
    if rows is None:
        return None
    me = os.getpid()
    out = []
    for pid, cmdline in rows:
        # 必须排除自己：判定器常以 `--check-send-log <log> --prompt <pfile>` 被调用，
        # 自己的命令行里就含着 pfile——不排除的话每次都「找到存活进程」，
        # NOT_SENT 永远判不出来（恒 IN_FLIGHT 的假红变假绿）。
        if pid == me:
            continue
        if target and target in (cmdline or ""):
            out.append(pid)
    return out
def _classify_send_log(
    has_send, has_truncated, size, age, alive, alive_unknown, window_open
):
    if has_send:
        return "SENT", ["send_line"]
    if has_truncated:
        return "TRUNCATED", ["send_truncated_line"]
    if size >= NOT_SENT_MAX_BYTES:
        return "IN_FLIGHT", ["log_has_bytes"]
    if age <= NOT_SENT_MIN_AGE_SEC:
        return "IN_FLIGHT", ["log_is_fresh"]
    if alive:
        reason = "sender_process_alive" if not alive_unknown else "liveness_unknown"
        return "IN_FLIGHT", [reason]
    if window_open:
        return "IN_FLIGHT", ["inside_backoff_window"]
    return "NOT_SENT", ["no_send_line", "log_empty", "log_stale", "no_sender_process"]
def judge_send_log(log_path, prompt_file=None, now=None, live_pids=None):
    """判定一次投递日志：SENT / TRUNCATED / IN_FLIGHT / NOT_SENT。

    顺序是有意为之，每一步都在堵一个已实测的假绿/假红：
      ① `SEND ... -> 200` → SENT（唯一送达凭证；`SEND_TRUNCATED` 不匹配这个正则）
      ② `SEND_TRUNCATED` → TRUNCATED（已发但完整性未证明，不能算 SENT，也不该重投）
      ③ 三合取不成立（有 SEND/够大/够新）→ IN_FLIGHT（还可能成功）
      ④ 三合取成立 → **先查进程死活**：
         - 同 pfile 的进程还在 → IN_FLIGHT（静默期，最长 3600s）
         - 枚举不到进程时按「可能活着」→ IN_FLIGHT（fail-closed）
         - mtime 仍在 3600s 退避窗口内且首行是 `timeout:` → IN_FLIGHT
         - 以上都不成立 → NOT_SENT（真的死了，可以重投）
    `live_pids` 是给测试/调用方注入「已知存活 pid」的口子；None = 现场枚举。
    """
    if not os.path.isfile(log_path):
        raise FileNotFoundError(log_path)
    text = read_log_text(log_path)
    lines = text.splitlines()
    size = os.path.getsize(log_path)
    mtime = os.path.getmtime(log_path)
    base_now = time.time() if now is None else float(now)
    age = max(0.0, base_now - mtime)

    has_send = any(SEND_OK_RE.match(ln.strip()) for ln in lines)
    has_truncated = any(SEND_TRUNCATED_RE.match(ln.strip()) for ln in lines)
    first_line = ""
    for ln in lines:
        if ln.strip():
            first_line = ln.strip()
            break
    window_open = age <= INFLIGHT_BACKOFF_WINDOW and first_line.startswith("timeout:")

    pids = live_senders(prompt_file) if live_pids is None else list(live_pids)
    alive_unknown = pids is None
    alive = alive_unknown or bool(pids)

    verdict, reasons = _classify_send_log(
        has_send, has_truncated, size, age, alive, alive_unknown, window_open
    )

    return {
        "verdict": verdict,
        "sent": verdict == "SENT",
        "truncated": verdict == "TRUNCATED",
        "not_sent": verdict == "NOT_SENT",
        "in_flight": verdict == "IN_FLIGHT",
        "bytes": size,
        "age_sec": int(age),
        "first_line": first_line,
        "live_pids": [] if pids is None else pids,
        "liveness_unknown": alive_unknown,
        "reasons": reasons,
        "log": os.path.abspath(log_path),
        "prompt_file": os.path.abspath(prompt_file) if prompt_file else None,
    }
def _send_exit_code(status, conv=None):
    """投递类命令的退出码：截断优先于 200（SEND_TRUNCATED 绝不能以 0 收场）。

    只判 conv 上的 send_truncated 标记，不判完整性：GET 之后 reply_complete 可能变 True，
    但「发送时被截断」是既成事实，送达凭证已经缺失，exit 0 会让门禁假绿。
    """
    if getattr(conv, "send_truncated", False):
        return 3
    return 0 if status == 200 else 1
