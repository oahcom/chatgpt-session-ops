# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

def _update_json(path, mutate, default, timeout=LOCK_TIMEOUT_SEC, retries=3):
    """锁内读-改-写，杜绝并发丢更新。mutate(data) 就地修改，返回 False 表示无需落盘。

    抢不到锁时绝不无锁进临界区（strict=True，对齐 B8/B15 fail-closed 口径）：
    非 strict 超时后「跳过加锁继续跑」会让多个线程同时读-改-写，互相覆盖 = 丢更新。
    短暂重试后仍失败才抛 LockTimeout——调用方必须把 LockTimeout 当「本轮状态未更新」处理。
    mutate 被设计为幂等（每次对全新加载的 data 调用），重试安全。
    落盘直接用 _atomic_write（不再嵌套 _save_json 的 _file_lock）——临界区已持锁。
    """
    last = None
    for _ in range(retries):
        try:
            with _file_lock(path, timeout=timeout, strict=True):
                data = _load_json(path, default)
                before = dict(data) if isinstance(data, dict) else data
                if mutate(data) is False:
                    return data
                _registry_guard(path, before, data)
                _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))
                _registry_commit_baseline(path, data)
                return data
        except LockTimeout as e:
            last = e
            time.sleep(0.05)
    raise last
def _normalize_rotation(st):
    """把轮转状态收敛成合法形状，**永不抛异常**（F-34）。

    状态文件是不可信输入：语法坏由 _load_json 隔离，但「合法 JSON、字段类型坏」
    （cursor="abc" / created="x" / order=5）会原样穿进来。旧版直接
    `int(st.get("cursor") or 0)`、`st["created"].setdefault(...)`——ValueError /
    OverflowError / TypeError / AttributeError 一路穿出 load_rotation，调用方
    拿到的不是「可用状态」而是崩溃。且 `int(3.5)==3`、`int(True)==1` 违反 F-07
    「不许把非法折叠成合法」。
    现在逐字段收敛：形状不符就当「没有这个值」，绝不抛异常。
    """
    if not isinstance(st, dict):
        st = {}
    primary = _rotation_primary()
    stored_order = [
        a for a in _as_seq(st.get("order"))
        if a == "nologin" or _is_account_identity(a)
    ]
    order = list(dict.fromkeys(stored_order + primary + ["nologin"]))
    st["order"] = order
    st["cursor"] = _as_int(st.get("cursor"), 0) % max(len(primary), 1)
    created, failures = _as_dict(st.get("created")), _as_dict(st.get("failures"))
    for a in order:
        created[a] = _as_int(created.get(a), 0)
        failures[a] = _as_int(failures.get(a), 0)
    st["created"], st["failures"] = created, failures
    # unavailable：每项必须是 dict，数值字段走 _as_float（is_unavailable/
    # purge_expired/mark_unavailable 都按这个形状读写）
    clean = {}
    for k, v in _as_dict(st.get("unavailable")).items():
        if k != "nologin" and not _is_account_identity(k):
            continue
        info = _as_dict(v)
        clean[k] = {
            "reason": _as_text(info.get("reason")),
            "at": _as_text(info.get("at")),
            "epoch": _as_float(info.get("epoch"), 0.0),
            "ttl": _as_float(info.get("ttl"), UNAVAILABLE_TTL),
        }
    disabled = {
        a for a in _as_seq(st.get("operator_disabled"))
        if a == "nologin" or _is_account_identity(a)
    }
    for account, info in list(clean.items()):
        if "manually disabled" in _as_text(info.get("reason")):
            disabled.add(account)
            clean.pop(account, None)
    st["operator_disabled"] = sorted(disabled, key=_account_sort_key)
    st["unavailable"] = clean
    st["fallback_uses"] = _as_int(st.get("fallback_uses"), 0)
    return st
def _validate_rotation_admission_state(st):
    """Reject malformed fields that control account eligibility before normalization."""
    if not isinstance(st, dict):
        raise ValueError("rotation state root must be an object")
    disabled = st.get("operator_disabled", [])
    if not isinstance(disabled, list):
        raise ValueError("rotation operator_disabled must be a list")
    for account in disabled:
        if account != "nologin" and not _is_account_identity(account):
            raise ValueError("rotation operator_disabled contains an invalid account")
    unavailable = st.get("unavailable", {})
    if not isinstance(unavailable, dict):
        raise ValueError("rotation unavailable must be an object")
    for account, item in unavailable.items():
        if account != "nologin" and not _is_account_identity(account):
            raise ValueError("rotation unavailable contains an invalid account")
        if not isinstance(item, dict):
            raise ValueError("rotation unavailable entry must be an object")
        for field in ("reason", "at"):
            if field in item and not isinstance(item[field], str):
                raise ValueError("rotation unavailable %s must be text" % field)
        for field, default in (("epoch", 0.0), ("ttl", UNAVAILABLE_TTL)):
            value = item.get(field, default)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise ValueError("rotation unavailable %s must be finite numeric" % field)
        if float(item.get("ttl", UNAVAILABLE_TTL)) <= 0:
            raise ValueError("rotation unavailable ttl must be positive")
def load_rotation():
    # A genuinely absent first-run file may use defaults. An existing but
    # unreadable/corrupt file or malformed admission field must fail closed:
    # losing disabled/cooldown entries could re-enable an unavailable account.
    state = _load_json(ROTATION_FILE, {}, fail_closed=True)
    _validate_rotation_admission_state(state)
    normalized = _normalize_rotation(state)
    env_disabled = _env_disabled_accounts()
    if env_disabled:
        merged = set(normalized.get("operator_disabled", [])) | set(env_disabled)
        normalized["operator_disabled"] = sorted(merged, key=_account_sort_key)
    return normalized
def mutate_rotation(fn):
    """锁内读-改-写轮转状态；fn(st) 就地修改。并发建会话时计数/游标不会互相覆盖。"""
    out = {}

    def mutate(st):
        _normalize_rotation(st)
        fn(st)
        st["updated"] = _now()
        out.update(st)

    try:
        _update_json(ROTATION_FILE, mutate, {})
    except LockTimeout as e:
        # 锁超时 = 本轮状态未更新；返回 out（空或部分），调用方拿到的就是「没改上」的信号
        print("WARN: 轮转状态更新失败（锁超时，本轮状态未变更）：%s" % e, flush=True)
    return _normalize_rotation(out)
def save_rotation(st):
    st["updated"] = _now()
    try:
        _save_json(ROTATION_FILE, st)
    except LockTimeout as e:
        print("WARN: 轮转状态保存失败（锁超时，本次写入未落盘）：%s" % e, flush=True)
def mark_unavailable(st, account, reason, ttl=None):
    unav = _as_dict(st.get("unavailable"))
    unav[account] = {
        "reason": _as_text(reason), "at": _now(), "epoch": time.time(),
        "ttl": UNAVAILABLE_TTL if ttl is None else _as_float(ttl, UNAVAILABLE_TTL),
    }
    st["unavailable"] = unav
def is_unavailable(st, account):
    info = _as_dict(_as_dict(st.get("unavailable")).get(account))
    if not info:
        return False
    ttl = _as_float(info.get("ttl"), UNAVAILABLE_TTL)          # F-30
    return time.time() - _as_float(info.get("epoch"), 0.0) <= ttl
def purge_expired(st):
    """清掉过期的不可用标记（is_unavailable 只读，不再隐式改状态）。"""
    changed = False
    unav = _as_dict(st.get("unavailable"))
    for a in list(unav):
        info = _as_dict(unav.get(a))
        ttl = _as_float(info.get("ttl"), UNAVAILABLE_TTL)      # F-30
        if time.time() - _as_float(info.get("epoch"), 0.0) > ttl:
            unav.pop(a, None)
            changed = True
    if changed:
        st["unavailable"] = unav
    return changed
def rotation_plan(st, primary_pool=None):
    """轮转当前凭证根目录中有效的 acctN；冷却账号排到末尾。"""
    st = _as_dict(st)
    primary = _rotation_primary(primary_pool=primary_pool)
    if not primary:
        return []
    cur = _as_int(st.get("cursor"), 0) % len(primary)
    seq = [primary[(cur + i) % len(primary)] for i in range(len(primary))]
    disabled = set(_as_seq(st.get("operator_disabled"))) | set(_env_disabled_accounts())
    seq = [a for a in seq if a not in disabled]
    return [a for a in seq if not is_unavailable(st, a)] + [
        a for a in seq if is_unavailable(st, a)
    ]
def anon_fallback_block_reason(st, outcomes):
    """兜底放行条件：全部登录态**都**因 429（本次命中或 429 冷却中）失败。

    outcomes: {account: 状态码或 "SKIP:<原因>"}
    返回 None 表示放行；否则返回一句人话说明为什么没放行。
    """
    if os.environ.get("CHATGPT_ANON_FALLBACK", "1") == "0":
        return "CHATGPT_ANON_FALLBACK=0（匿名兜底被环境变量禁用）"
    if not outcomes:
        return "没有任何登录态尝试结果，不启用兜底"
    if not all("429" in str(v) for v in outcomes.values()):
        return "登录态并非全部 429（401=凭据失效、403=风控，都不该用匿名顶）"
    info = _as_dict(_as_dict(st.get("unavailable")).get("nologin"))
    if "nologin" in set(_as_seq(st.get("operator_disabled"))) or "manually disabled" in _as_text(info.get("reason")):
        return "nologin 已被手动禁用（--rotation-enable nologin 解封）"
    if is_unavailable(st, "nologin"):
        ttl = _as_float(info.get("ttl"), UNAVAILABLE_TTL)      # F-30
        left = int(ttl - (time.time() - _as_float(info.get("epoch"), 0.0)))
        return "匿名通道冷却中（%s），约 %d 秒后可重试" % (info.get("reason") or "unknown", max(left, 0))
    return None
def anon_fallback_ready(st, outcomes):
    return anon_fallback_block_reason(st, outcomes) is None
