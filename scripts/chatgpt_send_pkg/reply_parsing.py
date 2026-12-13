# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

def _size_of(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0
def _read_ephemeral(path):
    """读瞬时状态文件（槽位/租约），返回 (info, readable)，**绝不改文件**。

    为什么不用 `_load_json`：它会把「解析失败的非空文件」隔离改名。槽位与租约是
    「先 O_EXCL 占名、再写内容」的，读的人完全可能读到半截 JSON；一旦被隔离，
    文件名就空出来了，第二个进程立刻能占同一个槽位——实测表现就是同一个槽位
    发给两个进程（并发超发）。瞬时文件的正确姿态是：读不懂就当它还在，不回收。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return {}, False
    if size == 0:
        return {}, False
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}, False
    if not isinstance(data, dict):
        return {}, False
    return data, True
def _as_dict(obj):
    """把任意值收敛成 dict；不是 dict 一律返回空 dict（F-12）。

    为什么需要：解析网络响应时，「JSON 解析成功」不等于「形状符合预期」。
    服务端返回 `null`、数组、或字段类型变了，下一行 `.get()` 就是 AttributeError。
    这些解析器本来都写了 `except Exception: return None` 来优雅降级「解析失败」，
    但对「解析成功、形状不符」漏了守卫——同一份不可信输入两种待遇。
    统一用本函数收敛，形状不符就当「没有这一层」，绝不抛异常。
    """
    return obj if isinstance(obj, dict) else {}
def _as_seq(obj):
    """把任意值收敛成 list；不是 list/tuple 一律返回空 list（F-12）。"""
    return list(obj) if isinstance(obj, (list, tuple)) else []
def _as_float(value, default=0.0):
    """把不可信状态文件里的数值字段收敛成 float，**永不抛异常**（F-30）。

    为什么需要：`float()` 对超大整数抛的是 `OverflowError`（ArithmeticError
    子类），而历史上六处调用点只写了 `except (TypeError, ValueError)`——
    `{"created_at": 10**400}` 这类损坏字段会让异常直接逃逸出 `_file_lock`，
    调用方拿到的不是 LockTimeout 而是 OverflowError。更糟的是它出现在**锁判定**
    路径上：判定器一崩，互斥就没了确定性结局。

    与 `_as_dict`/`_as_seq` 同一原则：状态文件是不可信输入，任何字段损坏都应
    降级成「没有这个值」，而不是让异常穿过临界区。
    """
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if out != out or out in (float("inf"), float("-inf")):
        return default
    return out
def _as_text(value):
    """把不可信响应体裁成 str；不是可文本化类型就返回空串（F-31）。

    为什么需要：同一份不可信输入不能两种待遇——`reply_digest`/
    `harvest_mapping_checked` 走 `json.loads` 的 `except Exception`，任意类型
    都降级成 None；而 `_scan_sse`/`_sse_conv_ids` 直接 `(raw or "").splitlines()`，
    收到 bytes 抛 `TypeError: startswith first arg must be bytes`、收到 int 抛
    `AttributeError`。当前 HTTP 层统一 `.decode("utf-8","replace")` 后再传入，
    所以不可达；但只要哪天上层改流式/二进制读取，异常就会从解析器穿出去。

    bytes/bytearray 解码（HTTP 体本就是字节）；其余非 str 一律空串——
    「没有可解析内容」是保守结论（不完整），不是猜测。
    """
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8", "replace")
        except Exception:
            return ""
    return ""
def _as_int(value, default=0):
    """把不可信状态文件里的整数字段收敛成 int，**永不抛异常**（F-34）。

    F-07 口径：绝不借 `int()` 把非法折叠成合法——`int(True) == 1`、
    `int(3.5) == 3`，会让「不是下标/计数的东西」悄悄变成下标/计数。
    只认两种形态：
      - int 且不是 bool（True 不是 1）；
      - 纯十进制数字串（"42" 可以，" 42"/"4.2"/"0x2a" 不行；超长串在
        3.11+ 会让 int() 抛 ValueError，一并降级成 default）。
    float/bool/None/其余类型一律 default——「没有这个值」是保守结论。
    """
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value and all(c in "0123456789" for c in value):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return default
    return default
def _as_ctime(value):
    """规范化 create_time，返回 (ok, number)。

    ok=False 表示这个时间值**不可用**——记录无效，不得靠它参与排序，
    否则「顺序」就是编出来的。
    缺失（None）返回 (True, 0.0)：记录本身没坏，只是没有时间戳，视为最旧，
    内容照收，不影响「取最新」的选择。

    F-12c：数值必须**有限**（拒 NaN / ±inf），且**不得在 float64 精确整数
    范围外转 float**——那会静默丢精度，把一个 10^18 的时间戳变成一个
    「相近但不同」的数；精度不可信时宁可判不可用，也不猜。
    """
    if value is None:
        return True, 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, 0.0
    if isinstance(value, int):
        if value > 9007199254740991 or value < -9007199254740991:
            return False, 0.0        # 大整数：float() 会丢精度 → 判不可用
        return True, float(value)
    if value != value:
        return False, 0.0            # NaN：非有限数参与排序没有意义
    if value == float("inf") or value == float("-inf"):
        return False, 0.0            # ±inf
    # F-12c（第三十轮审查）：float 分支此前只查有限性，整数值型 float
    # 超 ±2^53−1（如 9007199254740992.0、1e20）照样放行——与文档声明的
    # 「不得在精度范围外转 float」矛盾：这个 float 本身就不能精确表示整数，
    # 排序结果不可信。非整数型 float（如 1.5）保留，有限数足以排序。
    if abs(value) <= 9007199254740991 and value == int(value):
        return True, float(value)     # 安全范围内的整数值型 float：精确
    if abs(value) > 9007199254740991 and value == int(value):
        return False, 0.0            # 大整数值型 float：精度不可信，拒
    return True, float(value)        # 非整数型 float（如 1.5）：有限数足以排序
def _part_is_structured(part):
    """part 是不是「合法但不可文本化」的结构化 part（如多模态图片对象）。

    ChatGPT 的 `content.parts` 不保证每项都是字符串：图片/音频/视频会以
    `{"content_type": ..., ...}` 的对象形式出现。这类 part **不是畸形**——
    把它当畸形会把正常的多模态用户消息误报成「assistant 回复残缺」（F-19）；
    但它也确实**不是文本**，直接 join 会让内容凭空消失（F-12a）。
    所以必须把「合法但非文本」和「非法」分开认，不能一刀切。
    """
    return isinstance(part, dict) and isinstance(part.get("content_type"), str)
def _split_parts(parts):
    """把 parts 拆成 (texts, structured, malformed)。

    - `texts`：字符串 part 的列表（唯一能拼成文本的部分）
    - `structured`：结构化 part 的个数（合法但不可文本化）
    - `malformed`：True = 含**非法** part（既不是字符串，也不是可识别的结构化 part）
    """
    texts = []
    structured = 0
    malformed = False
    for p in parts:
        if isinstance(p, str):
            texts.append(p)
        elif _part_is_structured(p):
            structured += 1
        else:
            malformed = True
    return texts, structured, malformed
def _assistant_text(texts):
    """把 assistant 的文本 parts 拼成**唯一可比对口径**：拼接后 strip。

    落盘文本（`_scan_mapping` → `harvest_mapping_checked`）与完整性对账
    （`reply_digest`）必须对同一份 body 得到**同一个字符串**，否则 F-24 的
    「digest.sha256 == sha256(full)」比的是两个不同口径的拼接：合法完整回复
    只要首尾带空白（LLM 输出极常见），digest 算未 strip、full 是 strip，
    两者永不相等 → 被误标「完整性未证明」，门禁失去区分度（F-26）。

    收敛在**一个函数**里，杜绝两处各自拼接再次漂移。
    """
    return "".join(texts).strip()
def _scan_sse(raw_text):
    """扫描 SSE 文本，返回 (text, complete, detail)。

    降级姿态（第二十六轮审查口径）：坏事件只跳过、继续处理后续事件，
    但**必须被记录**——否则「部分流」会被当成完整回复落盘。

    complete = 没出现畸形事件 且 流以 [DONE] 正常收尾。
    detail 说明差在哪（坏事件数 / 是否见到 [DONE]）。

    F-15：显式 `message: null` 与「根本没有 message 字段」必须分开——前者是
    畸形事件（计入坏事件），后者是合法的非消息事件。旧版 `msg is None` 两者
    一视同仁，畸形事件能混进「complete=True」里。
    F-16：`[DONE]` 是**解析终点**，其后的数据一律不采信。
    F-19：结构化（非文本）part 合法但不可文本化——按角色区分：非 assistant
    角色属正常多模态内容，不算坏事件；assistant 角色的结构化 part 意味着
    「抽出来的文本只是投影」，按不完整处理。
    """
    blocks = []
    bad = 0
    saw_done = False
    for line in _as_text(raw_text).splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            saw_done = True
            break                      # F-16：[DONE] 是终点，之后的事件不采信
        if not payload:
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            bad += 1
            continue
        if not isinstance(obj, dict):
            bad += 1
            continue
        if "message" not in obj:
            continue                   # 事件里没有 message（如 conversation_id）——正常
        msg = obj["message"]
        if not isinstance(msg, dict):
            bad += 1                   # F-15：显式 message: null / 非 dict → 畸形
            continue
        # F-12b：带 message 却没有合法 author 的事件是**畸形**——必须计入坏事件。
        # 旧版把 role 取成 None 就静默跳过，坏事件不进计数，complete 照样报 True，
        # 于是一段残缺流被当成完整回复落盘。
        author = msg.get("author")
        if not isinstance(author, dict):
            bad += 1
            continue
        role = author.get("role")
        content = msg.get("content")
        if content is None:
            parts = []
        elif isinstance(content, dict):
            parts = content.get("parts")
            if parts is None:
                parts = []
            elif not isinstance(parts, list):
                bad += 1
                continue
        else:
            bad += 1
            continue
        texts, structured, malformed = _split_parts(parts)
        if malformed:
            bad += 1                   # F-12a：非法 part → 该段内容会凭空消失
            continue
        if structured and role == "assistant":
            bad += 1                   # F-19：assistant 回复含非文本内容 → 文本是投影
            continue
        txt = "".join(texts)
        if role == "user":
            blocks.clear()
            continue
        if role == "assistant" and txt.strip():
            recipient = msg.get("recipient")
            if recipient is not None and recipient != "all":
                continue
            ctype = content.get("content_type") if isinstance(content, dict) else None
            if ctype in ("thoughts", "reasoning_recap"):
                continue
            mid = msg.get("id")
            end_turn_ok = ("end_turn" not in msg) or (msg.get("end_turn") is True)
            if isinstance(mid, str) and mid:
                for idx, (existing_id, _, _) in enumerate(blocks):
                    if existing_id == mid:
                        blocks[idx] = (mid, txt, end_turn_ok)
                        break
                else:
                    blocks.append((mid, txt, end_turn_ok))
            else:
                if blocks and blocks[-1][0] is None:
                    blocks[-1] = (None, txt, end_turn_ok)
                else:
                    blocks.append((None, txt, end_turn_ok))
    last = "\n\n".join(t for _, t, _ in blocks) if blocks else ""
    end_turn_complete = bool(blocks) and blocks[-1][2]
    detail = "坏事件 %d 个、%s%s" % (
        bad,
        "见到 [DONE]" if saw_done else "未见 [DONE]",
        "" if end_turn_complete else "、末段未 end_turn",
    )
    return last, (bad == 0 and saw_done and end_turn_complete), detail
def _sse_conv_ids(raw_text):
    """按出现顺序取出 SSE 里的 conversation_id。

    返回 (first, uniq)：first = **首个**能解析出 id 的 data 事件里的 id；
    uniq = 全部出现过的 id（去重保序）。

    F-13：旧版解析 conversation_id 是「一路往后找，找到就用」，还会在整包
    JSON、正文正则里继续捞——等于「响应里出现过什么 id 就用哪个」。一旦后面
    出现另一个 id，落点判定就建立在一个无法确认归属的 id 上。
    现在只认**首个**事件的 id；一旦发现多个不同 id 就失败关闭。

    F-16：`[DONE]` 是**解析终点**——其后的数据一律不采信。否则一个
    「先 [DONE]、后补一个别的 id」的响应会把结束标记之后的 id 拿来做落点证明。
    """
    first = None
    uniq = []
    for line in _as_text(raw_text).splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break                       # F-16：结束标记之后的事件不参与身份判断
        if not payload:
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue                        # 坏事件跳过，不拿它当 id 来源
        if not isinstance(obj, dict):
            continue
        cid = obj.get("conversation_id")
        if not isinstance(cid, str) or not cid.strip():
            continue
        cid = cid.strip()
        if first is None:
            first = cid
        if cid not in uniq:
            uniq.append(cid)
    return first, uniq
def _scan_mapping(raw_body):
    """扫描会话 mapping，返回 (rows, complete)。

    rows = [(ctime, role, text), ...] 按时间升序。complete=False 表示 body 里有
    畸形节点或不可用的时间戳——采到的是「尽力而为」，**不得当作完整 mapping**
    （第二十六轮审查口径：跳过坏 node ≠ 证明 mapping 完整）。
    """
    try:
        data = json.loads(raw_body)
    except Exception:
        return [], False
    if not isinstance(data, dict):
        return [], False
    mapping = data.get("mapping")
    if not isinstance(mapping, dict):
        return [], False
    complete = True
    rows = []
    for node in mapping.values():
        if not isinstance(node, dict):
            complete = False
            continue
        m = node.get("message")
        if m is None:
            continue                     # 非消息节点（根节点等）——正常
        if not isinstance(m, dict):
            complete = False
            continue
        author = m.get("author")
        if not isinstance(author, dict):
            complete = False
            continue
        content = m.get("content")
        if content is None:
            parts = []
        elif isinstance(content, dict):
            parts = content.get("parts")
            if parts is None:
                # 新会话（gpt-6）assistant 消息用 content_type=code，正文在 text 字段，
                # 没有 parts 列表 → 旧逻辑恒采到空正文（误判为「内容未生成」）。
                ct = content.get("content_type")
                if ct in ("code", "text") and isinstance(content.get("text"), str):
                    parts = [content["text"]]
                else:
                    parts = []
            elif not isinstance(parts, list):
                complete = False
                continue
        else:
            complete = False
            continue
        texts, structured, malformed = _split_parts(parts)
        if malformed:
            complete = False       # F-12a：非法 part → 内容会凭空消失，跳过该节点
            continue
        role = author.get("role")
        if structured and role == "assistant":
            complete = False       # F-19：assistant 回复含非文本内容 → 文本是投影，不是全文
            continue
        ok, ct = _as_ctime(m.get("create_time"))
        if not ok:
            complete = False             # 时间戳不可用 → 顺序不可信
        text = _assistant_text(texts)
        if role in ("user", "assistant") and text:
            rows.append((ct, role, text))
    rows.sort(key=lambda x: x[0])
    return rows, complete
def reply_digest(raw_body):
    """A12：把一条 assistant 消息的 parts 统计出来，用于核对「GET 全文是否完整」。

    返回 {message_id, parts, chars, sha256}；**核不了就返回 None**。
    为什么要有它：流被截断时 SSE 可能是半截，GET 回来的 mapping 也可能缺 part，
    只看「长度变长了」会把缺 part 的回复当完整——必须按 part 数与拼接 SHA-256 对账。

    降级姿态（第二十六轮审查口径）：这是**完整性证明器**，不是内容提取器。
    只要 body 里有一处畸形（mapping/node/message/author/content/parts 形状不对、
    或时间戳不可用），就**整体判定不可用 → None**；绝不能跳过坏 node 后拿剩余
    part 算一个「看起来正常」的摘要——那正好把缺失的 part 藏进一个可信的外观里。
    """
    try:
        data = json.loads(raw_body)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None            # F-12：解析成功但不是 dict → 核不了
    mapping = data.get("mapping")
    if not isinstance(mapping, dict):
        return None
    best = None
    # order = mapping 插入序号，作为 ct 相同时的 tiebreaker。
    for order, (node_id, node) in enumerate(mapping.items()):
        if not isinstance(node, dict):
            return None        # 有一个坏 node → 整体不可用（不得跳过）
        msg = node.get("message")
        if msg is None:
            continue            # 非消息节点（根节点等）——正常，不影响完整性
        if not isinstance(msg, dict):
            return None
        author = msg.get("author")
        if not isinstance(author, dict):
            return None
        content = msg.get("content")
        if content is None:
            parts = []
        elif isinstance(content, dict):
            parts = content.get("parts")
            if parts is None:
                parts = []
            elif not isinstance(parts, list):
                return None
        else:
            return None
        ok, ct = _as_ctime(msg.get("create_time"))
        if not ok:
            return None        # 时间戳不可用 → 顺序不可信，核不了
        # D-01（第31轮审查）：**所有角色**先做 part 合法性检查——文档承诺
        # 「body 里有一处畸形就整体 None」，user 节点也不能例外。旧版把
        # `_split_parts` 放在 assistant 判断之后，user 的非法 part 被 continue
        # 跳过，摘要仍对一份含畸形节点的 mapping 出具可信外观。
        # 注意：用户**合法结构化 part**（多模态）不算畸形，照常放行（F-19）。
        texts, structured, malformed = _split_parts(parts)
        if malformed:
            return None    # 任何节点的非法 part → 摘要不再对应真实内容
        if author.get("role") != "assistant":
            continue        # 非 assistant 节点不参与对账（含用户多模态消息，F-19）
        if structured:
            return None    # F-19：assistant 消息含非文本内容 → 核不了全文
        if not texts or not _assistant_text(texts):
            continue
        # F-27（第34轮终检自检）：选「最新 assistant」的口径必须与
        # harvest_mapping_checked 完全一致。后者经 _scan_mapping 做
        # `rows.sort(key=ct)`（**稳定排序**）再 reversed 取第一个 assistant，
        # 即：ct 最大者；**ct 相同则取 mapping 插入序最后的那个**。
        # 旧版这里用 (ct, str(id)) 当 key，ct 相同时按 id 字典序选——与
        # 插入序无关。多条 assistant 共用 ct（如都缺 create_time→归 0）时，
        # digest 选中 id 字典序最大者、harvest 选中插入序最后者，算出两个
        # 不同 sha → 「digest.sha == sha256(full)」永不成立 → 合法完整回复
        # 被误标「完整性未证明」（与 F-26 同为 F-24 门禁的口径分裂）。
        # 改用 (ct, order)：ct 最大、ct 同取插入序最后，与稳定排序对齐。
        key = (ct, order)
        if best is None or key > best[0]:
            best = (key, msg, texts)
    if best is None:
        return None
    _key, msg, texts = best
    # F-26：对账口径必须与 harvest_mapping_checked 落盘的 full 完全一致——
    # 两者都走 _assistant_text（拼接 + strip）。旧版 digest 算未 strip、full
    # 是 strip，合法回复首尾带空白时 sha/chars 永不相等，完整回复被误标不完整。
    text = _assistant_text(texts)
    return {"message_id": msg.get("id") or "",
            "parts": [len(p) for p in texts],
            "chars": len(text),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
def _load_json(path, default, *, fail_closed=False):
    """读状态 json。安全状态可要求严格路径/文件类型校验。

    静默返回空最危险的地方在于：下一次 _save_json 会把原来的内容永久覆盖掉
    （conv-accounts 最多 500 条归属记录会一次性清空）。
    「损坏」含两种（F-34）：语法坏（JSONDecodeError）与**顶层类型坏**（合法
    JSON 但不是预期形状，如手改成 `[]`/`"x"`）。两者同等隔离重建——否则
    同一份不可信输入两种待遇：conv_owner 对非 dict 有守卫，record_conv 没有。
    """
    state_fd = None
    if fail_closed:
        if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
            raise RuntimeError("security-sensitive state requires POSIX O_NOFOLLOW and permission semantics")
        try:
            state_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError as e:
            if os.path.lexists(path):
                raise RuntimeError("security-sensitive state path is a dangling or replaced link: %s" % path) from e
            return copy.deepcopy(default)
        except OSError as e:
            raise RuntimeError("security-sensitive state path cannot be opened safely: %s" % path) from e
        try:
            info = os.fstat(state_fd)
        except OSError as e:
            os.close(state_fd)
            state_fd = None
            raise RuntimeError("security-sensitive state file cannot be inspected: %s" % path) from e
        expected_uid = os.geteuid()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != expected_uid
                or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            os.close(state_fd)
            state_fd = None
            raise RuntimeError("security-sensitive state file has unsafe type/owner/mode: %s" % path)
    try:
        if state_fd is not None:
            with os.fdopen(state_fd, "r", encoding="utf-8") as f:
                state_fd = None
                data = json.load(f)
        else:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        if type(data) is not type(default):
            raise ValueError("顶层类型不符：期望 %s，实际 %s"
                             % (type(default).__name__, type(data).__name__))
        return data
    except FileNotFoundError as e:
        if state_fd is not None:
            os.close(state_fd)
            state_fd = None
        if fail_closed and os.path.lexists(path):
            raise RuntimeError(
                "security-sensitive state path disappeared during read: %s" % path
            ) from e
        return copy.deepcopy(default)
    except (OSError, ValueError) as e:   # JSONDecodeError 是 ValueError 子类
        if state_fd is not None:
            os.close(state_fd)
            state_fd = None
        if fail_closed:
            # Security-sensitive state (account rotation/disable/cooldown) must
            # never degrade to an empty healthy state. Keep the original file
            # untouched so an operator can inspect and repair it.
            raise RuntimeError(
                "security-sensitive state file is unreadable or corrupt: %s" % path
            ) from e
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size > 0:
            bad = "%s.corrupt-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
            try:
                os.replace(path, bad)
                print("WARN: 状态文件损坏已隔离 %s -> %s（后续按空状态重建，旧内容在隔离文件里）"
                      % (os.path.basename(path), os.path.basename(bad)), flush=True)
                return copy.deepcopy(default)
            except OSError:
                pass
        print("WARN: 读取 %s 失败：%s" % (os.path.basename(path), e), flush=True)
        return copy.deepcopy(default)
