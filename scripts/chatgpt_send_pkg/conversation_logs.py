# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

class ConvRef(str):
    """会话 id 引用——str 子类：默认呈现为目标会话 id。

    F-13：落点不一致（投递 A、服务器落在 B）时，**必须同时携带两个 id**。
    只回一个就把「回复实际落在哪个会话」这条关键信息丢了——而这正是下游
    继续操作时最需要的东西；把回复悄悄归档到 A 名下则更糟：会话身份与
    回复归属分裂，下游会拿着错误的 conversation id 继续往下走。

    F-17：id **歧义**分支（响应里出现多个不同 id）同样不能把诊断信息丢掉——
    候选 id 列表放在 `candidate_ids` 里，失败结果要能让机器调用方定位问题。
    """

    def __new__(cls, conv_id, actual_conv_id=None, mismatch=False, reason="",
                candidate_ids=None, evidence_complete=None, reply_complete=None,
                send_truncated=None):
        obj = super().__new__(cls, conv_id or "")
        obj.target_conv_id = conv_id or ""
        obj.actual_conv_id = actual_conv_id or ""
        obj.mismatch = bool(mismatch)
        obj.reason = reason
        obj.candidate_ids = list(candidate_ids or [])
        # evidence_complete=None = 不适用（非落点不一致分支）；
        # False = 隔离三件事有失败，机器调用方必须据此判「证据不完整」。
        obj.evidence_complete = evidence_complete
        obj.reply_complete = reply_complete
        # 发送时响应是否被截断/超时（SEND_TRUNCATED）。只有完整响应才允许算送达凭证，
        # 所以这个标记必须一路带到 CLI 退出码（exit 3），不能被 st=200 吞掉。
        obj.send_truncated = send_truncated
        return obj
LANDING_MISMATCH_STATUS = 409
QUARANTINE_DIR = "quarantine"
PENDING_CLAIMS_FILE = "pending-claims.jsonl"
def _record_pending_claim(base, record):
    """落点不一致的**待认领登记**（F-13）。

    服务器实际落点 ≠ 系统已确认该会话归属：自动 `record_conv(actual)` 会把
    一次异常投递变成正式会话关系。所以另记一份异常登记——含 target、actual、
    时间、隔离档案路径与原因——**人工确认后**再正式登记归属。

    第三十轮审查 N-02：JSONL 追加必须**跨进程互斥**，否则两个进程同时 append
    会让记录交错/截断（`write` 不是原子的，尤其 >PIPE_BUF 或跨进程缓冲）。
    复用锁子系统的 `_file_lock`（与状态文件同一把锁语义，fail-closed）。
    """
    path = os.path.join(base, PENDING_CLAIMS_FILE)
    try:
        with _file_lock(path, strict=True):
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
    except OSError as e:
        print("FAIL: 待认领登记写入失败（%s）——actual 会话可能无人认领" % e, flush=True)
        return False
    except LockTimeout as e:
        print("FAIL: 待认领登记加锁超时（%s）——actual 会话可能无人认领" % e, flush=True)
        return False
    return True
def _reserve_quarantine_slot(base, prefix):
    """使用内核级 O_EXCL 独占创建占名，避免并发覆盖隔离证据（F-21）。"""
    for seq in range(1000):
        name = prefix if seq == 0 else "%s-%d" % (prefix, seq)
        candidate = os.path.join(base, QUARANTINE_DIR, name + ".md")
        try:
            _atomic_create_exclusive(candidate, "")   # 原子占名，内容随后写
            return name, candidate
        except FileExistsError:
            continue
        except OSError as e:
            print("FAIL: 隔离档案占名失败（%s）——回复可能丢失！" % e, flush=True)
            return None
    print("FAIL: 隔离档案连续 1000 次占名冲突——回复可能丢失！", flush=True)
    return None
def _preserve_quarantine_response(resp_path, resp_text):
    """保全完整原始响应（F-18/N-01），返回 (resp_ok, resp_err)。"""
    try:
        _atomic_create_exclusive(resp_path, resp_text)
        return True, ""
    except OSError as e:
        print("FAIL: 原始响应保全失败（%s）——隔离证据不完整" % e, flush=True)
        return False, "%s: %s" % (type(e).__name__, e)
def _write_quarantine_file(path, body):
    """原子发布隔离档案，失败时清理占名空壳（N-02）。"""
    try:
        _atomic_write(path, body)
        return True
    except OSError as e:
        print("FAIL: 隔离档案写入失败（%s）——回复可能丢失！" % e, flush=True)
        try:
            os.remove(path)
        except OSError:
            pass
        return False
def _quarantine_reply(api, target_conv, actual_conv, reply, resp, status, pfile):
    """落点不一致的回复隔离归档：保全，但不归属。

    为什么必须隔离而不是直接归档到目标会话：回复实际落在 actual_conv，
    归档到 target_conv 会让下游把别的会话的回复当成本会话的回复继续操作
    （A10/F-13：会话身份与回复归属分裂）。隔离档案带完整证据——两个 id、
    HTTP 状态、原始响应全文与 sha256、回复全文与 sha256——供人工判定归属。

    隔离目录刻意放在 **`replies/` 之外**（与 `replies/` 同级）：下游按
    `replies/**` 递归扫描也够不到它——不靠文件名 glob 兜底（F-13 第 3 问）。

    返回 `(path, evidence_complete)`：
    - `evidence_complete=False` 表示三件事（完整响应、隔离档案、待认领登记）
      有任一失败——调用方**必须**把它当成「证据不完整」，不得报告为完整隔离保全
      （F-18/F-25：WARN 不是状态，机器调用方要能判定）。
    """
    base = getattr(api, "base_dir", BASE)
    try:
        api._last_reply_text = reply or ""     # 隔离件也要进会话日志，别留空白轮次
    except Exception:
        pass
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    prefix = "quarantine-reply-%s-%s-%s" % (id8(target_conv), id8(actual_conv), stamp)
    resp_text = resp or ""
    resp_sha = hashlib.sha256(resp_text.encode("utf-8")).hexdigest()
    reply_text = reply or ""
    reserved = _reserve_quarantine_slot(base, prefix)
    if reserved is None:
        return None, False
    name, path = reserved
    rel = os.path.join(QUARANTINE_DIR, name + ".md")
    resp_rel = os.path.join(QUARANTINE_DIR, name + ".resp.txt")
    resp_path = os.path.join(base, resp_rel)
    resp_ok, resp_err = _preserve_quarantine_response(resp_path, resp_text)
    header = {
        "type": "landing_mismatch_quarantine",
        "target_conv_id": target_conv,
        "actual_conv_id": actual_conv,
        "reason": "投递目标会话与服务器返回的会话不一致；未静默改归属，回复隔离保全待人工判定",
        "http_status": status,
        "prompt_file": pfile,
        "quarantined_at": datetime.now().isoformat(timespec="seconds"),
        "reply_chars": len(reply_text),
        "reply_sha256": hashlib.sha256(reply_text.encode("utf-8")).hexdigest(),
        "resp_preserved": resp_ok,
        "resp_path": resp_rel.replace("\\", "/") if resp_ok else "",
        "resp_chars": len(resp_text) if resp_ok else 0,
        "resp_sha256": resp_sha if resp_ok else "",
        "resp_error": resp_err,
        "resp_head": resp_text[:800],
    }
    # N-01：声明随保全结果变化，三种状态明确区分（已保全 / 保全失败 / 未验证）
    if resp_ok:
        resp_line = "> **完整原始响应已保全**于 `%s`（%d 字符，sha256=%s）。\n" % (
            resp_rel.replace("\\", "/"), len(resp_text), resp_sha)
    else:
        resp_line = ("> ⚠️ **完整原始响应保全失败**（%s）——下方仅有前 800 字符速览，"
                     "不得当作完整证据；需人工重取。\n" % resp_err)
    body = (
        "# ⚠️ 隔离归档：落点不一致（landing_mismatch）\n\n"
        "> 这条回复**不是** `%s` 的正常会话回复——服务器实际把它落在 `%s`。\n"
        "> 本文件只用于保全与人工判定；下游不得把它当成 `%s` 的会话回复，"
        "也不得据此认为 `%s` 已经回完。\n"
        "%s\n"
        "```json\n%s\n```\n\n"
        "## 原始响应摘要（前 800 字符）\n\n```\n%s\n```\n\n"
        "## 回复全文（保全）\n\n%s\n"
    ) % (target_conv, actual_conv, target_conv, target_conv,
         resp_line, json.dumps(header, ensure_ascii=False, indent=2),
         resp_text[:800], reply_text)
    if not _write_quarantine_file(path, body):
        return None, False
    claimed = _record_pending_claim(base, {
        "target_conv_id": target_conv,
        "actual_conv_id": actual_conv,
        "quarantined_at": header["quarantined_at"],
        "quarantine_path": rel.replace("\\", "/"),
        "resp_path": resp_rel.replace("\\", "/") if resp_ok else "",
        "resp_preserved": resp_ok,
        "resp_error": resp_err,
        "resp_chars": len(resp_text) if resp_ok else 0,
        "resp_sha256": resp_sha if resp_ok else "",
        "reply_chars": len(reply_text),
        "reason": header["reason"],
        "claim_status": "pending_human_review",
    })
    evidence_complete = bool(resp_ok and claimed)
    if not evidence_complete:
        print("FAIL: 隔离证据不完整（响应保全=%s 待认领登记=%s）——"
              "不得报告为完整隔离保全" % (resp_ok, claimed), flush=True)
    return path, evidence_complete
def log_root():
    return os.path.join(BASE, "logs")
def log_dir():
    """已确认 conv_id 的会话日志。按 BASE 惰性解析——测试改 BASE 即自动隔离。"""
    return os.path.join(log_root(), "conversations")
def log_pending_dir():
    """新会话尚未拿到真实 conv_id 时的暂存区。取得真实 id 后整轮迁移过去。"""
    return os.path.join(log_root(), "pending")
def log_unassigned_dir():
    """身份不可用且无法归属的轮次。按原始标识分文件，绝不合并到同一个桶。"""
    return os.path.join(log_root(), "unassigned")
_CONV_ID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
def _safe_conv_id(value):
    """规范化会话 id，三态返回（R381-02）：

    - ``""``  历史缺失（None 或空串）
    - ``str`` 合法会话 id
    - ``None`` 畸形身份（非空但不合法、或非字符串）

    旧版把"畸形"也归一成 ``""``，于是它与"历史缺失"完全不可区分——
    A 层会把它当历史空值放行，诊断信息丢失。审计这类问题必须能分辨
    "没有身份"和"身份是坏的"。
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        return None
    if value == "":
        return ""
    return value if _CONV_ID_RE.fullmatch(value) else None
def _sanitize_segment(raw):
    """把任意原始标识压成可做文件名的片段（保留可辨识性，去掉路径字符）。"""
    txt = str(raw or "")
    keep = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in txt)[:48]
    digest = hashlib.sha256(txt.encode("utf-8")).hexdigest()[:8]
    return "%s-%s" % (keep or "empty", digest)
def conversation_log_path(conv_id):
    """合法 conv_id -> 日志文件。非法 id 一律抛错，由调用方走 unassigned 分文件。

    R373-03：旧版把所有非法 id 塞进 _unassigned.jsonl，等于把互不相干的会话
    合并成一个无法区分的桶，且丢失原始标识。现在非法即拒绝，绝不静默归并。
    """
    cid = _safe_conv_id(conv_id)
    if cid is None:
        raise ValueError("会话日志收到畸形 conv_id：%r" % (conv_id,))
    if not cid:
        raise ValueError("会话日志缺少 conv_id：%r" % (conv_id,))
    return os.path.join(log_dir(), cid + ".jsonl")
def pending_log_path(turn_id):
    return os.path.join(log_pending_dir(), _sanitize_segment(turn_id) + ".jsonl")
def unassigned_log_path(raw_id):
    return os.path.join(log_unassigned_dir(), _sanitize_segment(raw_id) + ".jsonl")
def _ensure_trailing_newline(f, path):
    """若 JSONL 尾字节不是换行，先补一个换行以隔离旧残行（R388-A1）。"""
    f.seek(0, os.SEEK_END)
    if not f.tell():
        return
    f.seek(-1, os.SEEK_END)
    if f.read(1) == b"\n":
        return
    f.seek(0, os.SEEK_END)
    f.write(b"\n")
    print(
        "WARN: JSONL 尾部缺少换行，已隔离旧残行：%s" % path,
        file=sys.stderr,
        flush=True,
    )
def _log_write(path, record):
    """追加一行并确保落盘；隔离历史上的不完整尾行（R388-A1）。

    JSONL 的一条记录必须以 ``\n`` 收尾。若上一次写入被截断（崩溃/短写残留），
    直接 append 会把新记录**拼进残行**，整行变成非法 JSON —— 该文件中从残行起
    的所有记录（含这条 begin 的 prompt）在读取视图里全部消失。
    所以写前先看最后一个字节：不是换行就先补一个，把旧残行隔离出去。
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")

    with _file_lock(path, timeout=max(LOCK_TIMEOUT_SEC, 5.0)):
        with open(path, "a+b") as f:
            _ensure_trailing_newline(f, path)

            f.seek(0, os.SEEK_END)
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    return path
def _read_jsonl(path):
    """读 JSONL。**读失败返回 None**，与「文件不存在/确实是空」区分开（R376-04）。

    三种情况必须分开，否则调用方无法判断能否继续：
      - 文件不存在   → []      （正常：还没写过）
      - 文件存在且空 → []      （正常：写过但没内容）
      - 读不出来     → None    （异常：权限/编码/IO；不得当成"没有"）
    旧版一律返回 []，于是 pending 读失败被当空文件删掉（唯一副本丢失），
    target 读失败则 existing 被当成空字典，无法判断是否已有同键。
    """
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except (OSError, UnicodeDecodeError):
        return None
    out = []
    for lineno, raw in enumerate(lines, 1):
        terminated = raw.endswith("\n")
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            # R388-A1：末行未换行且解析失败 = 被截断的残行；其余 = 中间坏行。
            # 两者都不静默——损坏证据必须可见，否则"读不到"会被误当"没有"。
            kind = ("truncated tail"
                    if lineno == len(lines) and not terminated
                    else "corrupt line")
            print("WARN: JSONL %s: %s:%d" % (kind, path, lineno),
                  file=sys.stderr, flush=True)
            continue
        if isinstance(rec, dict):
            out.append(rec)
        else:
            print("WARN: JSONL non-object record: %s:%d" % (path, lineno),
                  file=sys.stderr, flush=True)
    return out
def _all_log_files():
    """三个桶的全部日志文件（枚举失败只告警，不炸）。"""
    files = []
    for d in (log_dir(), log_pending_dir(), log_unassigned_dir()):
        try:
            files += [os.path.join(d, n) for n in sorted(os.listdir(d))
                      if n.endswith(".jsonl")]
        except OSError as e:
            print("WARN: 无法枚举日志目录 %s: %s" % (d, e),
                  file=sys.stderr, flush=True)
            continue
    return files
def _merge_scalar(slot, key, value):
    """把 value 合并进 slot[key]，遵循 R389-02/R389-03 的身份规则。

    - 空值（""/None）不能覆盖已有有效值；
    - 两个不同有效值 → 打 WARN 标冲突，保留先到的，不静默采用最后一个。
    """
    old = slot.get(key)
    old_empty = old is None or old == ""
    new_empty = value is None or value == ""

    if new_empty and not old_empty:
        return                      # R389-02：空不能覆盖有效
    if old_empty and not new_empty:
        slot[key] = value
        return
    if old_empty and new_empty:
        slot.setdefault(key, value)
        return
    if old == value:
        return
    # R389-03：两个不同有效值
    if key == "conv_id":
        slot["_conv_id_conflict"] = True
        print("WARN: 同一轮出现不同 conv_id（%r vs %r）——保留先到者，冲突可见"
              % (old, value), file=sys.stderr, flush=True)
        return
    slot[key] = value               # 非身份字段：后到者优先（如 end 的 reply）
_TURN_PROMPT_KEYS = ("prompt", "prompt_chars", "prompt_sha256")
_TURN_REPLY_KEYS = ("reply", "reply_chars", "reply_sha256", "reply_state",
                    "reply_file", "status", "error")
_TURN_META_KEYS = frozenset(("_file", "_files"))
_TURN_BEGIN_SKIP_KEYS = frozenset(_TURN_REPLY_KEYS) | _TURN_META_KEYS
_TURN_END_SKIP_KEYS = frozenset(_TURN_PROMPT_KEYS) | _TURN_META_KEYS
def _merge_record_fields(slot, rec, skip_keys):
    for k, v in rec.items():
        if k in skip_keys:
            continue
        _merge_scalar(slot, k, v)
def _merge_turn_record(merged, order, fp, file_index, row_index, rec):
    tid = str(rec.get("turn_id") or "")
    # 没有 turn_id 的历史记录不能意外合并。
    key = tid or "__legacy__%d_%d" % (file_index, row_index)
    slot = merged.get(key)
    if slot is None:
        slot = {"_file": fp, "_files": [fp]}
        merged[key] = slot
        order.append(key)
    elif fp not in slot["_files"]:
        slot["_files"].append(fp)     # R389-04：记录全部来源

    phase = rec.get("phase") or "turn"
    if phase == "begin":
        _merge_record_fields(slot, rec, _TURN_BEGIN_SKIP_KEYS)
    elif phase == "end":
        _merge_record_fields(slot, rec, _TURN_END_SKIP_KEYS)
    else:
        # 兼容历史单行格式。
        _merge_record_fields(slot, rec, _TURN_META_KEYS)
        slot["reply_state"] = _reply_state_of(
            rec.get("status"), rec.get("reply"), None)

    slot.setdefault("reply_state", "unrecorded")
    if slot.get("status", "__missing__") == "__missing__":
        slot["status"] = None
    slot.setdefault("error", "")
def _aggregate_turns(files):
    """把若干日志文件按 turn_id 聚合；返回 (merged, order)。"""
    merged = {}
    order = []

    for file_index, fp in enumerate(files):
        rows = _read_jsonl(fp)
        if rows is None:
            print("WARN: 会话日志读不出来（%s）——本次跳过" % fp,
                  file=sys.stderr, flush=True)
            continue

        for row_index, rec in enumerate(rows):
            _merge_turn_record(merged, order, fp, file_index, row_index, rec)

    return merged, order
def iter_turns(conv_id=None):
    """按 turn_id 聚合后输出；可按 conv_id 或 turn_id 过滤（R389-01）。

    旧版先到先胜 + 只查单个桶，会让迁移中间态丢 prompt（pending 有 begin、
    conversations 有 end）。现在先跨全部文件聚合，再按入口 ID 过滤——
    两种入口都能找全同一轮的所有片段。
    """
    merged, order = _aggregate_turns(_all_log_files())

    if conv_id:
        cid = _safe_conv_id(conv_id)
        if cid:
            # UUID 入口：聚合后按 conv_id 匹配（pending 的 begin conv_id 为空，
            # 但合并后该轮已从 end 取得 cid，所以能命中）。
            keys = [k for k in order if merged[k].get("conv_id") == cid]
        else:
            # turn_id 入口：按 turn_id 精确匹配（含 conversations 里的同 turn）。
            keys = [k for k in order if k == str(conv_id)]
    else:
        keys = order

    for key in reversed(keys):
        rec = merged[key]
        rec.pop("phase", None)
        yield rec
def iter_log_records(conv_id=None):
    """兼容旧名：等价于 iter_turns（已跨文件聚合）。"""
    for rec in iter_turns(conv_id):
        yield rec
def log_begin(api, target_conv, prompt_file, prompt_text):
    """发送**之前**固化本轮提示词。返回 (turn_id, path)。

    调用方必须把抛出的异常当成"不许发送"——提示词没能落盘就发出去，
    等于用户要求留存的内容已被使用却无任何记录（R373-02 A）。
    """
    turn_id = "%s-%s" % (datetime.now().strftime("%Y%m%d%H%M%S"), uuid.uuid4().hex[:8])
    ptext = prompt_text or ""
    rec = {
        "turn_id": turn_id,
        "phase": "begin",
        "ts": datetime.now().isoformat(timespec="seconds"),
        "target_conv": str(target_conv or ""),
        "account": getattr(api, "account", "") or "",
        "prompt_file": os.path.basename(prompt_file or ""),
        "prompt": ptext,
        "prompt_chars": len(ptext),
        "prompt_sha256": hashlib.sha256(ptext.encode("utf-8")).hexdigest() if ptext else "",
        "reply": "",
        "reply_chars": 0,
        "reply_sha256": "",
        "reply_state": "unrecorded",
        "reply_file": "",
        "status": None,
        "error": "",
    }
    cid = _safe_conv_id(target_conv)
    if cid:
        rec["conv_id"] = cid
        path = _log_write(conversation_log_path(cid), rec)
    else:
        # 新会话此刻还不知道真实 id：先落 pending，拿到 id 后整轮迁移（R373-03）
        rec["conv_id"] = ""
        path = _log_write(pending_log_path(turn_id), rec)
    return turn_id, path
def _turn_payload(rec):
    """比较同键记录内容是否等价（忽略迁移时会改写的 conv_id）。"""
    return {k: v for k, v in rec.items() if k != "conv_id"}
def _validate_migrate_inputs(begin_path, real_conv):
    """校验迁移入参合法性，返回 (cid, target) 或 (None, None)。"""
    cid = _safe_conv_id(real_conv)
    if cid is None:
        print("FAIL: 迁移目标 conv_id 畸形（%r）——pending 保留" % (real_conv,), flush=True)
        return None, None
    if not begin_path:
        return None, None
    if not cid:
        print("FAIL: 迁移目标 conv_id 缺失——pending 保留", flush=True)
        return None, None
    if os.path.dirname(os.path.abspath(begin_path)) != os.path.abspath(log_pending_dir()):
        return None, None
    return cid, conversation_log_path(cid)
def _copy_pending_rows(source, target, cid, existing):
    """幂等复制 pending 行至目标文件，遇同键冲突或写失败返回 False。"""
    for rec in source:
        key = (rec.get("turn_id"), rec.get("phase") or "turn")
        prev = existing.get(key)
        if prev is not None:
            if _turn_payload(prev) != _turn_payload(rec):
                print("FAIL: 迁移发现同键冲突 %r（内容不同）——保留 pending 待人工处理"
                      % (key,), flush=True)
                return False
            continue
        try:
            moved = dict(rec)
            moved["conv_id"] = cid
            _log_write(target, moved)
            existing[key] = moved          # 写成功才登记
        except Exception as e:
            print("FAIL: 迁移写入失败（%s）——pending 保留，可重试" % e, flush=True)
            return False
    return True
def _check_target_rows_ownership(verify_rows, cid):
    """A. 归属校验（R378-01）：目标里任何一条记录的 conv_id 均不得畸形或属于异会话。"""
    for r in verify_rows:
        rid = _safe_conv_id(r.get("conv_id"))
        if rid is None:
            print("FAIL: 目标记录 conv_id 畸形 %r——pending 保留"
                  % ((r.get("turn_id"), r.get("phase") or "turn"),), flush=True)
            return False
        if rid and rid != cid:
            print("FAIL: 目标记录 conv_id 与本次迁移不符 %r（期望 %s，实际 %s）——pending 保留"
                  % ((r.get("turn_id"), r.get("phase") or "turn"), cid, rid), flush=True)
            return False
    return True
def _dedup_verified_rows(verify_rows, cid):
    """C-1. 同键去重并校验 payload 一致，优先保留带本次 cid 的记录（R379）。"""
    verified = {}
    for r in verify_rows:
        k = (r.get("turn_id"), r.get("phase") or "turn")
        rid = _safe_conv_id(r.get("conv_id"))
        if rid is None:
            print("FAIL: 目标记录 conv_id 畸形 %r——pending 保留"
                  % (k,), flush=True)
            return None
        prev = verified.get(k)
        if prev is None:
            verified[k] = r
            continue
        if _turn_payload(prev) != _turn_payload(r):
            print("FAIL: 目标存在重复键且内容冲突 %r——pending 保留" % (k,), flush=True)
            return None
        # 已有记录身份不对（空或别人），但本条是本次 cid → 换成它
        if _safe_conv_id(prev.get("conv_id")) != cid and rid == cid:
            verified[k] = r
    return verified
def _verify_migrated_source_rows(source, verified, cid):
    """B + C-2. 校验每条 source 均已落盘、内容一致且归属本次 cid（R377-02/R379）。"""
    for rec in source:
        key = (rec.get("turn_id"), rec.get("phase") or "turn")
        actual = verified.get(key)
        if actual is None:
            print("FAIL: 迁移后缺行 %r——pending 保留，可重试" % (key,), flush=True)
            return False
        if _turn_payload(actual) != _turn_payload(rec):
            print("FAIL: 迁移后内容不一致 %r——pending 保留" % (key,), flush=True)
            return False
        _aid = _safe_conv_id(actual.get("conv_id"))
        if _aid is None:
            print("FAIL: 迁移凭据身份畸形 %r——空/畸形/异会话记录不得冒充"
                  % (key,), flush=True)
            return False
        if _aid != cid:
            print("FAIL: 迁移凭据身份不明 %r（期望 %s，实际 %r）——空/异会话记录不得冒充"
                  % (key, cid, actual.get("conv_id")), flush=True)
            return False
    return True
def _migrate_pending(turn_id, begin_path, real_conv):
    """把 pending 的整轮复制进真实会话文件，**确认目标已完整**后才删 pending。

    R376-03 的根因是：靠写入顺序逼近事务性，只能移动崩溃窗口、不能消除它。
    这里改成「以目标文件的实际内容为准」：
      1) 复制 pending 的所有行进目标（(turn_id, phase) 幂等去重）
      2) 回读目标，确认该 turn_id 的 begin + end **都在**
      3) 两者都确认后，才删 pending
    任何一步失败或中途崩溃 → pending 仍在（它持有唯一完整副本）→ 下次重试补齐。
    读不出来一律中止且不删，绝不把"读不到"当成"没有"。
    """
    cid, target = _validate_migrate_inputs(begin_path, real_conv)
    if not cid:
        return None

    source = _read_jsonl(begin_path)
    if source is None:
        print("FAIL: pending 读不出来（%s）——保留，不删" % begin_path, flush=True)
        return None
    if not source:
        print("FAIL: pending 为空（%s）——保留，不删" % begin_path, flush=True)
        return None

    target_rows = _read_jsonl(target)
    if target_rows is None:
        # R376-04：目标读不出来就无法判断是否已有同键，继续写可能造成重复，
        # 更可能让后面"回读确认"误判。直接中止，pending 保留。
        print("FAIL: 目标日志读不出来（%s）——迁初中止，pending 保留" % target, flush=True)
        return None

    existing = {(r.get("turn_id"), r.get("phase") or "turn"): r for r in target_rows}
    if not _copy_pending_rows(source, target, cid, existing):
        return None

    # 回读确认：目标里该 turn_id 的 begin 与 end 都必须在
    verify_rows = _read_jsonl(target)
    if verify_rows is None:
        print("FAIL: 迁移后回读目标失败（%s）——pending 保留" % target, flush=True)
        return None
    if not _check_target_rows_ownership(verify_rows, cid):
        return None
    verified = _dedup_verified_rows(verify_rows, cid)
    if verified is None:
        return None
    if not _verify_migrated_source_rows(source, verified, cid):
        return None

    try:
        os.remove(begin_path)
    except OSError:
        pass          # 删不掉不算失败：读取端按 turn_id 去重合并
    return target
def log_end(api, turn_id, begin_path, target_conv, real_conv, status, reply_path,
            reply_state, error=""):
    """发送之后补写回复。失败会抛出——调用方必须显式报告"回复未留存"。

    R376-03：不再靠"写入顺序"逼近事务性（那只移动崩溃窗口，不消除它）。
    改为：pending 先持有**完整一轮**（begin + end），再整体迁移，
    由 `_migrate_pending` 回读确认目标已含两个 phase 之后才删 pending。
    这样任何一步崩溃，待迁移的那一轮都完整留在 pending 里，可重试。
    """
    reply = getattr(api, "_last_reply_text", None)
    reply = "" if reply is None else reply
    reply_file = ""
    if reply_path:
        try:
            reply_file = os.path.relpath(reply_path, BASE).replace("\\", "/")
        except ValueError:      # Windows 跨盘符
            reply_file = str(reply_path).replace("\\", "/")
    rec = {
        "turn_id": turn_id,
        "phase": "end",
        "ts": datetime.now().isoformat(timespec="seconds"),
        "conv_id": _safe_conv_id(real_conv) or "",
        "reply": reply,
        "reply_chars": len(reply),
        "reply_sha256": hashlib.sha256(reply.encode("utf-8")).hexdigest() if reply else "",
        "reply_state": reply_state,
        "reply_source": getattr(api, "reply_source", "api"),
        "reply_file": reply_file,
        "status": status,
        "error": error or "",
    }
    # 归属优先级：服务器实际落点 > 投递目标。
    # 413/异常时 real_conv 为空，但 target_conv 是已知的——这一轮确实属于它，
    # 落到 unassigned 反而会把已知身份的轮次丢掉（R373-03 的"不得伪装"不等于"一律丢弃"）。
    _rid, _tid = _safe_conv_id(real_conv), _safe_conv_id(target_conv)
    if _rid is None or _tid is None:
        # 畸形身份不能当成"没有身份"往下走——那会把这一轮错误归到 unassigned。
        print("FAIL: conv_id 畸形（real=%r target=%r）——不归属，保留原有记录"
              % (real_conv, target_conv), flush=True)
        return None
    cid = _rid or _tid
    from_pending = bool(begin_path) and (
        os.path.dirname(os.path.abspath(begin_path)) == os.path.abspath(log_pending_dir()))
    if cid:
        rec["conv_id"] = cid
        target = conversation_log_path(cid)
        if from_pending:
            # 先让 pending 变成"完整一轮"，再整体迁移。
            # 顺序反了就会留下"目标有 begin、pending 没了、end 没写"的最坏形态。
            try:
                _log_write(begin_path, rec)
            except Exception as e:
                print("FAIL: end 写入 pending 失败（%s）——本轮回复未留存" % e, flush=True)
                return None
            moved = _migrate_pending(turn_id, begin_path, cid)
            if moved is None:
                print("FAIL: 迁移未完成——完整一轮仍在 pending（%s），可重试"
                      % begin_path, flush=True)
                return begin_path
            return moved
        _log_write(target, rec)      # 非 pending：直接追加，天然是一轮
        return target
    # 真实 id 与目标都不可用：按原始标识单独成文件（R373-03）。
    # 如果本轮 begin 已在 pending，必须保留唯一的 prompt 副本（R381-01）。
    if from_pending and begin_path:
        rec["conv_id"] = ""
        rec["raw_conv_id"] = str(target_conv or "")

        # begin 和 end 必须留在同一个 pending 文件中。
        # _log_write 失败时异常向上传播，原 begin 不受影响。
        _log_write(begin_path, rec)
        return begin_path

    target = unassigned_log_path(target_conv or turn_id)
    rec["conv_id"] = ""
    rec["raw_conv_id"] = str(target_conv or "")
    _log_write(target, rec)

    # 不允许在没有确认 prompt 已安全保存到其他位置时删除 begin。
    # 本分支不再删除 begin_path。
    return target
def search_logs(term, conv_id=None, limit=20):
    """在会话日志里按子串检索（大小写不敏感），返回命中记录（新 -> 旧）。"""
    needle = (term or "").lower()
    hits = []
    for rec in iter_turns(conv_id):
        blob = ((rec.get("prompt") or "") + "\n" + (rec.get("reply") or "")).lower()
        if needle in blob:
            hits.append(rec)
            if limit and len(hits) >= limit:
                break
    return hits
def _log_excerpt(text, term, width=80):
    """命中位置前后各取半个窗口做摘要（换行压成空格，便于单行显示）。"""
    text = text or ""
    i = text.lower().find((term or "").lower())
    if i < 0:
        return text[:width].replace("\n", " ")
    a = max(0, i - width // 2)
    b = min(len(text), i + len(term) + width // 2)
    return (("…" if a else "") + text[a:b].replace("\n", " ") +
            ("…" if b < len(text) else ""))
_BIDI_CONTROL_CODEPOINTS = frozenset(
    list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A)))
def _bidi_name(cp):
    return "U+%04X" % cp
def validate_prompt_text(text, prompt_file):
    """校验提示词正文。拒绝损坏/无实质内容，避免把垃圾当指令发出去（R377-03）。

    为什么必须显式拒绝：`"\x00".strip()` 仍等于 `"\x00"`，
    旧版 `if not text.strip()` 拦不住纯 NUL 文件——8141 个 NUL 会直接发送，
    还会在日志里留下"正常提示词"的 sha256，事后看不出是损坏。

    判据（Owner 口径）：拒绝任何 NUL；拒绝除 \r\n\t 外的 Cc 控制字符；
    并要求至少存在一个可见非空白字符。
    """
    if not text:
        raise RuntimeError("提示词文件为空：%s" % prompt_file)
    if "\x00" in text:
        raise RuntimeError("提示词文件含 NUL 字符，疑似损坏：%s" % prompt_file)
    for ch in text:
        if unicodedata.category(ch) == "Cc" and ch not in "\r\n\t":
            raise RuntimeError("提示词文件含非法控制字符：%s" % prompt_file)
    if not any(ch.isprintable() and not ch.isspace() for ch in text):
        raise RuntimeError("提示词文件不含可见正文：%s" % prompt_file)
    # R381-06：Bidi 控制符可改变文本视觉顺序（审计欺骗），逐个码点拒绝并报出位置。
    for i, ch in enumerate(text):
        cp = ord(ch)
        if cp in _BIDI_CONTROL_CODEPOINTS:
            raise RuntimeError(
                "提示词含双向控制字符 %s（位置 %d），疑似审计欺骗：%s"
                % (_bidi_name(cp), i, prompt_file))
    return text
def load_prompt_text(prompt_file):
    """读取、校验并规整提示词，返回**实际会被发送**的正文。

    R373-07：发送前由调用方取一次，之后整轮都用这一份不可变文本——
    绝不允许"发送后重新读文件"来补写日志（文件可能已被改写或删除）。
    R377-03：校验必须在写 begin **之前**完成；校验失败不产生 begin 记录。
    """
    try:
        with open(prompt_file, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise RuntimeError("读不到提示词文件 %s：%s" % (prompt_file, e))
    validate_prompt_text(text, prompt_file)
    text = text.strip()
    if not any(not l.strip().startswith("#") for l in text.splitlines()):
        raise RuntimeError("提示词没有正文（只有注释行）：%s" % prompt_file)
    return text
