# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

class CustodyError(Exception):
    """提取/校验不成立。调用方必须 exit 2，禁止把半成品当正文投递。"""
def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()
def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
def _lines_with_offsets(raw):
    """按 \\n 切行并保留每行起始字节偏移。只认 \\n，避免 splitlines 把 \\x0b 等也当换行。"""
    out, pos = [], 0
    while pos < len(raw):
        nl = raw.find(b"\n", pos)
        end = len(raw) if nl < 0 else nl + 1
        out.append((pos, raw[pos:end]))
        pos = end
    return out
def _trim_blank_lines(blob):
    """只裁掉首尾「整行只有空白」的行（A1 唯一允许的改动），其余字节一个不动。

    注意保留最后一行自身的换行：那是行终止符，不是多余空白。
    """
    rows = _lines_with_offsets(blob)
    keep = [i for i, (_, ln) in enumerate(rows) if ln.strip()]
    if not keep:
        return b""
    start = rows[keep[0]][0]
    last_off, last_ln = rows[keep[-1]]
    return blob[start:last_off + len(last_ln)]


def _locate_between_span(lines, begin, end):
    b, e = begin.encode("utf-8"), end.encode("utf-8")
    bi = [i for i, (_, ln) in enumerate(lines) if ln.strip() == b]
    ei = [i for i, (_, ln) in enumerate(lines) if ln.strip() == e]
    if len(bi) != 1 or len(ei) != 1:
        raise CustodyError("标记不唯一：begin=%d 处、end=%d 处（各须恰好 1 处）"
                           % (len(bi), len(ei)))
    if bi[0] >= ei[0]:
        raise CustodyError("标记顺序错：begin 在第 %d 行，end 在第 %d 行" % (bi[0] + 1, ei[0] + 1))
    start = lines[bi[0]][0] + len(lines[bi[0]][1])
    stop = lines[ei[0]][0]
    return start, stop, "between:%s..%s" % (begin, end)


def _collect_fence_spans(lines):
    spans, opened = [], None
    for off, ln in lines:
        s = ln.lstrip()
        if not (s.startswith(b"```") or s.startswith(b"~~~")):
            continue
        if opened is None:
            opened = off + len(ln)
        else:
            spans.append((opened, off))
            opened = None
    return spans


def _locate_fence_span(lines, fence):
    try:
        n = int(fence)
    except (TypeError, ValueError):
        raise CustodyError("--fence 需要正整数：%r" % (fence,))
    if n < 1:
        raise CustodyError("--fence 从 1 开始：%r" % (fence,))
    spans = _collect_fence_spans(lines)
    if len(spans) < n:
        raise CustodyError("围栏块不足：要求第 %d 个，实际 %d 个" % (n, len(spans)))
    start, stop = spans[n - 1]
    return start, stop, "fence:%d" % n


def extract_deliverable(src, begin=None, end=None, fence=None, out=None):
    """取出唯一交付块并以字节级落盘。

    定位器必须由调用方显式指定，脚本不做猜测：
      - ``between``：两行标记（strip 后整行相等），各必须恰好出现 1 次；
      - ``fence``：第 n 个围栏块（``` 或 ~~~，1 起）。
    这也正是 A2 的要求——按约定定位，不按「最长」定位。
    """
    # F-37：路径参数先过类型守卫——os.path.isfile(None/3.5) 抛 TypeError，
    # os.path.isfile(True) 更是把 True 当文件描述符 1（F-31b 同款陷阱）。
    # 契约是 CustodyError，不是 TypeError。
    if not isinstance(src, (str, bytes, os.PathLike)):
        raise CustodyError("源文件路径非法：%r" % (src,))
    if not os.path.isfile(src):
        raise CustodyError("源文件不存在：%s" % src)
    raw = open(src, "rb").read()
    if not raw:
        raise CustodyError("源文件为空：%s" % src)
    lines = _lines_with_offsets(raw)
    if begin is not None and end is not None:
        start, stop, locator = _locate_between_span(lines, begin, end)
    elif fence is not None:
        start, stop, locator = _locate_fence_span(lines, fence)
    else:
        raise CustodyError("必须显式指定定位器：--between <起> <止> 或 --fence <n>")
    body = _trim_blank_lines(raw[start:stop])
    if not body.strip():
        raise CustodyError("交付块为空（定位器 %s 命中空块）" % locator)
    out = out or (src + ".body")
    _atomic_write_bytes(out, body)
    return {"result": "ok", "locator": locator, "src": os.path.abspath(src),
            "src_sha256": _sha256_bytes(raw), "src_bytes": len(raw),
            "body": os.path.abspath(out), "bytes": len(body),
            "offset_start": start, "offset_end": stop,
            "sha256": _sha256_bytes(body)}
def verify_copy(src, dst):
    """回灌前比对：两份文件必须字节一致（A1/A4）。不一致即禁止回灌。"""
    for p in (src, dst):
        if not os.path.isfile(p):
            raise CustodyError("文件不存在：%s" % p)
    a, b = _sha256_file(src), _sha256_file(dst)
    return {"result": "ok" if a == b else "mismatch", "src": os.path.abspath(src),
            "dst": os.path.abspath(dst), "src_sha256": a, "dst_sha256": b,
            "src_bytes": os.path.getsize(src), "dst_bytes": os.path.getsize(dst),
            "equal": a == b}
READONLY_SUFFIX = "（只读）"
READONLY_VERBS = ("查看", "列出", "收割", "校验", "盘点", "巡检", "比对", "读取")
WRITE_VERBS = ("投递", "新建", "写入", "切换", "重置", "删除", "归档", "修复",
               "设置", "处置", "执行", "补采")
READONLY_ARGV = ("--list", "--tail", "--owner", "--anon-list", "--anon-devices",
                 "--proxy-show", "--rotation", "--list-all",
                 "--log-search", "--log-list", "--log-show")
class ScheduleError(Exception):
    """命名/排程口径不成立。调用方必须 exit 2，禁止启用该 automation。"""
def split_name(name):
    """按空白分词，全角空格与半角一视同仁（B10 的段数判定依据）。"""
    return [p for p in str(name or "").replace("\u3000", " ").split() if p]
def check_automation_name(name, argv=None):
    """B10/B11：只读恰好 2 段且带「（只读）」后缀；写入恰好 3 段；动作词整段相等。"""
    segs = split_name(name)
    if len(segs) == 2 and segs[1].endswith(READONLY_SUFFIX):
        kind = "readonly"
        verb = segs[1][:-len(READONLY_SUFFIX)]
        if verb not in READONLY_VERBS:
            raise ScheduleError("只读名称的动作词不在读词表：%r（允许：%s）"
                                % (verb, "、".join(READONLY_VERBS)))
    elif len(segs) == 3:
        kind = "write"
        verb = segs[2]
        if verb not in WRITE_VERBS:
            raise ScheduleError("写入名称的动作词不在写词表：%r（允许：%s）"
                                % (verb, "、".join(WRITE_VERBS)))
    elif len(segs) == 2:
        raise ScheduleError("2 段但第 2 段缺少「%s」后缀：%r（只读要后缀，写入要 3 段）"
                            % (READONLY_SUFFIX, segs[1]))
    else:
        raise ScheduleError("段数 %d 不合法：只读恰好 2 段、写入恰好 3 段（对象名里不许有空格）"
                            % len(segs))
    cmds = [c for c in (argv or []) if c]
    if kind == "readonly":
        bad = [c for c in cmds if c not in READONLY_ARGV]
        if bad:
            raise ScheduleError("只读名称出现白名单外命令：%s（白名单：%s）"
                                % (", ".join(bad), " ".join(READONLY_ARGV)))
    return {"result": "ok", "name": name, "segments": segs, "kind": kind,
            "verb": verb, "argv": cmds}
_RRULE_PART_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*)=([^;\r\n]+)$")
_RRULE_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_RRULE_ALLOWED = ("FREQ", "INTERVAL")


def _parse_rrule_parts(raw):
    parts = {}
    for chunk in raw.split(";"):
        if not chunk:
            raise ScheduleError("rrule 含空 rule part（分号多写）：%r" % raw)
        m = _RRULE_PART_RE.match(chunk)
        if not m:
            raise ScheduleError("rrule 的 rule part 必须是 NAME=VALUE：%r" % chunk)
        name, value = m.group(1).upper(), m.group(2)
        if name in parts:
            raise ScheduleError("rrule 含重复 rule part %s（RFC 5545 §3.3.10 禁止重复；"
                                "不同解析器会取到不同的那一个）：%r" % (name, raw))
        parts[name] = value
    return parts


def _validate_rrule_interval(iv):
    if iv is None:
        return 1                      # RFC 5545：INTERVAL 缺省即 1
    if len(iv) > 32:
        raise ScheduleError("INTERVAL 过长（%d 位）：%r" % (len(iv), iv[:32]))
    if not _RRULE_INT_RE.match(iv):
        raise ScheduleError("INTERVAL 不是 RFC 十进制整数：%r" % iv)
    # **不调用 int()**：Python 3.11+ 对超长十进制串会抛 ValueError
    # （位数上限 4300），从 check_schedule 里逃逸出去就是异常逃逸
    # （与 F-07 同型）。这里直接比数字串，零转换、零溢出。
    body = iv[1:] if iv[:1] in ("+", "-") else iv
    norm_digits = body.lstrip("0") or "0"
    if iv.startswith("-") or norm_digits != "1":
        raise ScheduleError("INTERVAL 必须为 1：%r（高频也不能用 INTERVAL<1 表示）"
                            % iv)
    return 1


def check_schedule(rrule):
    """B1：周期任务固定 1 小时。天维度、INTERVAL≠1（含用 0 表示高频）一律拒绝。

    F-14（第二十七轮审查口径）——三条硬约束，缺一条就等于「校验语义 ≠ 下发语义」：

    1. **重复 rule part 一律拒绝**（RFC 5545 §3.3.10：rule part 不得重复）。
       旧版用字典解析，同名 key 取最后一个：`FREQ=DAILY;FREQ=HOURLY` 校验时读到
       HOURLY 判通过，下发时却发原始串——调度器若取第一个就变成 DAILY，
       「周期固定 1 小时」被确定性绕过。
    2. **下发规范化 RRULE**：只用**已验证字段**重新构造（`FREQ=HOURLY;INTERVAL=1`），
       绝不再把用户原始字符串直接下发——原始串就是重复属性与内部空白的入口。
    3. **枚举值大小写不敏感**（RFC 5545 §2：enumerated property values are
       case-insensitive）：`freq=hourly` 合法，接受后规范化为 `HOURLY`。
       大小写本身不是 RFC 违规，不能拿它当拒绝理由。

    另外两条防御：拒绝内部空白（旧版 `.replace(" ", "")` 会把 `FREQ=HO URLY`
    悄悄修补成合法输入，等于替用户改输入）；拒绝 FREQ/INTERVAL 之外的 rule part
    （`BYxxx`/`UNTIL`/`COUNT` 会改变触发语义，不得静默忽略后照样下发）。
    """
    # F-22（第三十轮审查）：必须在 .strip() **之前**检查 CR/LF——
    # 旧版先 strip() 再查 \s，`FREQ=HOURLY\n` / `\nFREQ=HOURLY` 的换行被
    # strip 吃掉，绕过「换行一律畸形」的契约。预处理不能替输入消除违规字符。
    if "\r" in str(rrule or "") or "\n" in str(rrule or ""):
        raise ScheduleError("rrule 含换行（CR/LF 一律畸形，不参与首尾 strip 清理）")
    raw = str(rrule or "").strip()
    if not raw:
        raise ScheduleError("rrule 为空")
    if re.search(r"\s", raw):
        raise ScheduleError("rrule 含空白字符（内部空格会让 'FREQ=HO URLY' 被悄悄"
                            "修补成合法输入，等于替用户改了输入）：%r" % raw)
    parts = _parse_rrule_parts(raw)
    unsupported = [k for k in parts if k not in _RRULE_ALLOWED]
    freq = parts.get("FREQ")
    if freq is None:
        raise ScheduleError("rrule 缺 FREQ")
    if freq.upper() != "HOURLY":
        raise ScheduleError("FREQ 必须 HOURLY（周期固定 1 小时），收到 %r" % freq)
    interval = _validate_rrule_interval(parts.get("INTERVAL"))
    if unsupported:
        raise ScheduleError("rrule 含未支持的 rule part %s：B1 只允许 FREQ 与 INTERVAL"
                            "（BYxxx/UNTIL/COUNT 会改变触发语义，不得静默忽略）"
                            % ",".join(sorted(unsupported)))
    # 下发用规范化串：由**已验证字段**重新构造，不含用户原始串里的任何杂质。
    # 契约：**唯一可执行字段是 `rrule`**；`original_input_for_audit_only`
    # 只留档审计，任何下游都不得拿它去排程。
    canonical = "FREQ=HOURLY;INTERVAL=%d" % interval
    return {"result": "ok", "rrule": canonical,
            "original_input_for_audit_only": raw,
            "executable_field": "rrule",
            "freq": "HOURLY", "interval": interval}
def check_oneshot(scheduled_at, now=None):
    """B4/B5：一次性任务必须带时区、必须落在未来 1 小时内。

    事故：盘点出 4 个早已过点却仍 ACTIVE 的 one-shot，没人负责归档。
    所以「建之前」就把已过去与过远的两头堵住，而不是等事后巡检。

    F-29（第三十五轮）——与 B1 的 F-14 同一条契约「**校验语义必须等于下发语义**」：
    `fromisoformat` 接受空格分隔、紧凑 `20261119T181819+0000`、无秒等多种写法，
    旧版把这些**原始串**回显成 `scheduled_at` 让下游拿去排程——同一个时刻有多种
    字符串表示，下游按字符串比较/透传就会错。改为：回显**规范化后的 ISO 串**
    （`dt.isoformat()`），原始输入只留在 `original_input_for_audit_only` 供审计，
    与 `check_schedule` 的字段命名一致。
    """
    raw = str(scheduled_at or "").strip()
    if not raw:
        raise ScheduleError("scheduledAt 为空")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ScheduleError("scheduledAt 不是 ISO 8601：%r" % raw)
    if dt.tzinfo is None:
        raise ScheduleError("scheduledAt 缺时区偏移（必须形如 2026-11-19T16:00:00+08:00）：%r" % raw)
    # F-28（第三十五轮）：`now` 是库 API 参数，naive datetime 或非 datetime 会让
    # `dt - base` 抛 TypeError 逃逸——与 F-07（超长 int 让 int() 抛 ValueError）
    # 同型：调用方只 catch ScheduleError，异常一逃逸就等于「校验器自己崩了」。
    # 校验器对任何输入都只允许两种结局：返回结果，或抛 ScheduleError。
    base = now if now is not None else datetime.now(dt.tzinfo)
    if not isinstance(base, datetime):
        raise ScheduleError("now 必须是 datetime（收到 %s）：不得让 TypeError 逃逸"
                            % type(base).__name__)
    if base.tzinfo is None or base.utcoffset() is None:
        raise ScheduleError("now 必须带时区偏移（naive datetime 无法与 scheduledAt 比较）：%r"
                            % (base,))
    delta = (dt - base).total_seconds()
    if delta <= 0:
        raise ScheduleError("scheduledAt 已过去（%s）：不得建成 ACTIVE，先按 B5 归档" % raw)
    if delta > 3600:
        raise ScheduleError("scheduledAt 距今 %.0f 分钟 > 60 分钟：改走每小时条件巡检（B2）"
                            % (delta / 60.0))
    return {"result": "ok", "scheduled_at": dt.isoformat(),
            "original_input_for_audit_only": raw,
            "executable_field": "scheduled_at",
            "seconds_from_now": int(delta), "lifetime_ok": True}
