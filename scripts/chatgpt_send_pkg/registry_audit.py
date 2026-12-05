# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

class RegistryShrinkRefused(RuntimeError):
    """注册表写入试图删除既有会话 ID（DECISION-143/144：删除阈值 0）。"""
class RegistryBaselineUnavailable(RuntimeError):
    """高水位基准缺失/损坏/不可写，跨进程保护失效，拒绝写入（DECISION-144 D2-C）。"""
def _baseline_path(path):
    return str(path) + ".highwater.json"
def _read_baseline(baseline_path):
    """返回 (ids_set, error)。error 非空即「存在但不可用」，属 D2-C。"""
    if not os.path.exists(baseline_path):
        return None, None                      # D2-A：不存在，交给调用方初始化
    try:
        with open(baseline_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        return None, "unreadable: %s" % exc
    if not isinstance(data, dict) or not isinstance(data.get("ids"), list):
        return None, "malformed: missing ids list"
    try:
        return set(safe_id(i, "baseline id") for i in data["ids"]), None
    except (TypeError, ValueError) as exc:
        return None, "malformed id: %s" % exc
def _write_baseline(baseline_path, ids):
    """原子落盘高水位。独立 tmp+replace，不占用「注册表每次 mutation 只写一次」的配额。"""
    tmp = baseline_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(
            {"ids": sorted(ids), "count": len(ids), "updated": _now()},
            f, ensure_ascii=False, indent=2,
        )
    os.replace(tmp, baseline_path)
def _probe_baseline_writable(baseline_path):
    """写前探针：确认基准可写。写不成就在动注册表之前失败（D2-C）。"""
    probe = baseline_path + ".probe"
    try:
        with open(probe, "w", encoding="utf-8") as f:
            f.write("{}")
        os.remove(probe)
    except OSError as exc:
        raise RegistryBaselineUnavailable(
            "baseline not writable (%s): %s" % (baseline_path, exc)
        )
def _registry_guard(path, before, after):
    """写前检查：既有 ID 一个都不许消失，且高水位基准必须可用（DECISION-144 D2）。

    单次写入保护（第一层）：before/after 的 ID 集合差。
    跨进程保护（第二层）：对照高水位基准，防止别的进程已经提前删掉。

    D2 四态：
      A 基准缺失 → 用当前注册表初始化（不初始化成空集），然后放行
      B 基准有效 → 正常比对
      C 基准损坏/不可写 → RegistryBaselineUnavailable，拒绝 mutation
      D 基准领先注册表（ids - after 非空）→ 拒绝，不自动降级；
        人工核验后用 CHATGPT_REGISTRY_HIGHWATER_RECONCILE=1 重建基准

    提交顺序：本函数只做检查与初始化，基准推进由 _registry_commit_baseline()
    在注册表真正落盘之后执行——保证基准永不领先于磁盘上的注册表。
    """
    if not isinstance(before, dict) or not isinstance(after, dict):
        return
    if os.path.basename(str(path)) != "conv-accounts.json":
        return  # 只管注册表本体，轮转/匿名等状态文件不受此约束

    lost = set(before) - set(after)
    if lost:
        raise RegistryShrinkRefused(
            "registry write would delete %d existing conversation id(s): %s"
            % (len(lost), sorted(lost)[:5])
        )

    baseline_path = _baseline_path(path)
    known, error = _read_baseline(baseline_path)

    if error:
        reason = _reconcile_reason()
        if reason is None:
            raise RegistryBaselineUnavailable(
                "baseline %s %s; set CHATGPT_REGISTRY_HIGHWATER_RECONCILE=1 "
                "(and CHATGPT_REGISTRY_RECONCILE_REASON) after manual verification "
                "to rebuild" % (baseline_path, error)
            )
        _append_registry_audit(path, {
            "result": "attempted",
            "basis": reason,
            "cause": "baseline_unavailable: %s" % error,
            "baseline_before": {"path": baseline_path,
                                "sha256": _sha256_or_none(baseline_path),
                                "count": None},
            "registry": {"count": len(after),
                         "sha256": _sha256_or_none(path)},
            "lost_ids": [],
            "git_sha": _git_sha(),
        })
        print("WARN: 高水位基准损坏（%s），按人工核验要求重建" % error, flush=True)
        _write_baseline(baseline_path, set(after))
        return

    if known is None:                          # D2-A 首次初始化
        if not after:
            raise RegistryBaselineUnavailable(
                "refusing to initialize baseline from an empty registry: %s"
                % baseline_path
            )
        _probe_baseline_writable(baseline_path)
        _write_baseline(baseline_path, set(after))
        return

    vanished = known - set(after)              # D2-D 基准领先
    if vanished:
        reason = _reconcile_reason()
        if reason is None:
            raise RegistryShrinkRefused(
                "registry lost %d previously committed id(s) (cross-process): %s; "
                "set CHATGPT_REGISTRY_HIGHWATER_RECONCILE=1 "
                "(and CHATGPT_REGISTRY_RECONCILE_REASON) after manual "
                "verification to rebuild the baseline"
                % (len(vanished), sorted(vanished)[:5])
            )
        # 审计先落盘再重建：中途崩溃也能查出「谁在什么时候放弃了哪些 ID」。
        _append_registry_audit(path, {
            "result": "attempted",
            "basis": reason,
            "cause": "baseline_ahead",
            "baseline_before": {"path": baseline_path,
                                "sha256": _sha256_or_none(baseline_path),
                                "count": len(known)},
            "registry": {"count": len(after), "sha256": _sha256_or_none(path)},
            "lost_ids": sorted(vanished),
            "git_sha": _git_sha(),
        })
        print(
            "WARN: 人工核验放行，重建高水位基准（丢弃 %d 个历史 ID）: %s"
            % (len(vanished), sorted(vanished)[:5]), flush=True,
        )
        _write_baseline(baseline_path, set(after))
        return

    _probe_baseline_writable(baseline_path)
def _registry_commit_baseline(path, after):
    """注册表落盘成功后推进高水位。失败不回滚注册表（基准滞后是安全方向），
    但必须显式报错，不能静默。"""
    if not isinstance(after, dict):
        return
    if os.path.basename(str(path)) != "conv-accounts.json":
        return
    try:
        _write_baseline(_baseline_path(path), set(after))
    except OSError as exc:
        raise RegistryBaselineUnavailable(
            "registry committed but baseline update failed: %s" % exc
        )
def _audit_path(path):
    return str(path) + ".audit.jsonl"
def _sha256_or_none(path):
    """读不到返回 None——审计里如实写 null，不编造哈希。"""
    try:
        return _sha256_file(path)
    except OSError:
        return None
def _git_sha():
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=os.path.dirname(os.path.abspath(__file__)),
            # text=True 会按本机代码页解码（中文 Windows = cp936）；显式 UTF-8
            # 才能与本仓库的编码约定一致，坏字节按 replace 保留而不是抛异常。
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None
def _append_registry_audit(path, record):
    """DECISION-145 Q2：高水位重建属数据安全动作，必须持久化留痕，不能只靠 stdout。

    追加式 JSONL + fsync：崩溃也不会丢已写记录，且永不被注册表写入覆盖。
    落盘失败不吞——审计写不成就不该声称「已留痕」。
    """
    record = dict(record)
    record.setdefault("ts_utc", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    record.setdefault("op", "HIGHWATER_RECONCILE")
    line = json.dumps(record, ensure_ascii=False, sort_keys=True)
    with open(_audit_path(path), "a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())
_RECONCILE_CONSUMED = []
def _reconcile_reason():
    """一次性人工授权：读得到就消费掉，同进程第二次调用返回 None。

    DECISION-145：不得成为永久宽松模式。env 只能解释为「这一次核验后重建」，
    所以同一进程内用一次即失效；跨进程由基线重建本身消解（重建后不再有差集）。
    """
    if os.environ.get("CHATGPT_REGISTRY_HIGHWATER_RECONCILE") != "1":
        return None
    if _RECONCILE_CONSUMED:
        return None
    _RECONCILE_CONSUMED.append(True)
    return (os.environ.get("CHATGPT_REGISTRY_RECONCILE_REASON") or "").strip() \
        or "unspecified (CHATGPT_REGISTRY_RECONCILE_REASON not set)"
def registry_audit(path=None):
    """DECISION-145 Q3：只读一致性审计。绝不修改注册表、绝不修改基准、
    绝不把审计结果自动转成恢复动作。
    """
    path = path or CONV_MAP_FILE
    baseline_path = _baseline_path(path)
    res = {
        "registry_path": os.path.abspath(path),
        "baseline_path": os.path.abspath(baseline_path),
        "registry_ids": 0,
        "baseline_ids": None,
        "baseline_error": None,
        "missing_from_registry": [],   # baseline - registry：基准领先
        "new_in_registry": [],         # registry - baseline：基准滞后（安全方向）
        "consistency": "UNKNOWN",
        "mutation": "NONE",
        "recovery": None,
        "registry_sha256": _sha256_or_none(path),
        "baseline_sha256": _sha256_or_none(baseline_path),
    }
    try:
        with open(path, "r", encoding="utf-8") as f:
            reg = json.load(f)
        if not isinstance(reg, dict):
            raise ValueError("registry is not a JSON object")
    except (OSError, ValueError) as exc:
        res["consistency"] = "REGISTRY_UNREADABLE"
        res["baseline_error"] = "registry: %s" % exc
        return res
    reg_ids = set(reg)
    res["registry_ids"] = len(reg_ids)

    known, error = _read_baseline(baseline_path)
    if error:
        res["consistency"] = "BASELINE_UNREADABLE"
        res["baseline_error"] = error
        return res
    if known is None:
        res["consistency"] = "BASELINE_MISSING"
        return res

    res["baseline_ids"] = len(known)
    missing = sorted(known - reg_ids)
    new = sorted(reg_ids - known)
    res["missing_from_registry"] = missing
    res["new_in_registry"] = new
    if missing:
        res["consistency"] = "BASELINE_AHEAD"
        res["recovery"] = "MANUAL_REVIEW_REQUIRED"
    elif new:
        res["consistency"] = "REGISTRY_AHEAD"
    else:
        res["consistency"] = "CONSISTENT"
    return res
def format_registry_audit(res):
    """人读格式（裁决要求含完整差集，不能只给数量）。"""
    L = ["Registry Audit", "",
         "Registry:           %s" % res["registry_path"],
         "Baseline:           %s" % res["baseline_path"],
         "Registry IDs:       %d" % res["registry_ids"],
         "Baseline IDs:       %s" % ("n/a" if res["baseline_ids"] is None
                                     else res["baseline_ids"]), ""]
    if res["baseline_error"]:
        L.append("Error:              %s" % res["baseline_error"])
        L.append("")
    L.append("Baseline - Registry (missing): %d" % len(res["missing_from_registry"]))
    for i in res["missing_from_registry"]:
        L.append("  - %s" % i)
    L.append("")
    L.append("Registry - Baseline (new):     %d" % len(res["new_in_registry"]))
    for i in res["new_in_registry"]:
        L.append("  + %s" % i)
    L += ["",
          "Consistency:        %s" % res["consistency"],
          "Mutation:           NONE"]
    if res["recovery"]:
        L.append("Recovery:           %s" % res["recovery"])
    return "\n".join(L)
