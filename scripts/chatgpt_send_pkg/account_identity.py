# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

_ACCOUNT_ID_RE = re.compile(r"^acct[1-9][0-9]*$")
def _is_account_identity(account):
    return isinstance(account, str) and bool(_ACCOUNT_ID_RE.fullmatch(account))
def _account_sort_key(account):
    if isinstance(account, str):
        match = _ACCOUNT_ID_RE.fullmatch(account)
        if match:
            return (0, int(account[4:]))
        if account == "nologin":
            return (1, 0)
    return (2, repr(account))
def _auth_base():
    """Credential root for CLI calls; runtime state remains under BASE."""
    return AUTH_BASE or os.environ.get("CHATGPT_AUTH_DIR") or BASE
def _auth_root(base_dir=None):
    return os.path.abspath(base_dir or _auth_base())
def _account_credentials_dir(account, root=None):
    root = _auth_root(root)
    acct1_dir = os.path.join(root, "accounts", "acct1")
    if account in ("default", "acct1"):
        # The unified vault stores acct1 with the other accounts. Keep the
        # historical root-level layout only as a local compatibility fallback.
        return acct1_dir if os.path.lexists(acct1_dir) else root
    return os.path.join(root, "accounts", account)
def _account_credentials_valid(account, root=None):
    if not _is_account_identity(account):
        return False
    required = ("O_NOFOLLOW", "O_DIRECTORY")
    if (os.name != "posix" or any(not hasattr(os, name) for name in required)
            or os.open not in os.supports_dir_fd
            or os.stat not in os.supports_dir_fd
            or os.stat not in os.supports_follow_symlinks):
        return False

    root_fd = accounts_fd = account_fd = None
    directory_fd = None
    try:
        root = _auth_root(root)
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        account_name = "acct1" if account == "default" else account

        try:
            accounts_info = os.stat("accounts", dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            if account_name != "acct1":
                return False
            directory_fd = root_fd  # legacy root-level acct1 layout
        else:
            if not stat.S_ISDIR(accounts_info.st_mode):
                return False
            accounts_fd = os.open("accounts", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
            try:
                account_info = os.stat(account_name, dir_fd=accounts_fd, follow_symlinks=False)
            except FileNotFoundError:
                if account_name != "acct1":
                    return False
                directory_fd = root_fd  # legacy root-level acct1 layout
            else:
                if not stat.S_ISDIR(account_info.st_mode):
                    return False
                account_fd = os.open(account_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=accounts_fd)
                directory_fd = account_fd

        values = {}
        for filename in ("cookies.json", "access_token.txt"):
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    return False
                with os.fdopen(fd, "r", encoding="utf-8") as handle:
                    fd = -1
                    values[filename] = json.load(handle) if filename == "cookies.json" else handle.read().strip()
            finally:
                if fd >= 0:
                    os.close(fd)
        cookies = values["cookies.json"]
        token = values["access_token.txt"]
    except FileNotFoundError:
        return False
    except PermissionError as exc:
        raise PermissionError("cannot read account credentials for %s" % account) from exc
    except (OSError, ValueError, TypeError):
        return False
    finally:
        if account_fd is not None:
            os.close(account_fd)
        if accounts_fd is not None:
            os.close(accounts_fd)
        if root_fd is not None:
            os.close(root_fd)
    if not isinstance(cookies, list) or not token:
        return False
    return any(
        isinstance(cookie, dict)
        and isinstance(cookie.get("name"), str) and bool(cookie.get("name"))
        and isinstance(cookie.get("value"), str) and bool(cookie.get("value"))
        and _cookie_domain_allowed(cookie.get("domain"))
        for cookie in cookies
    )
def discover_configured_accounts(root=None):
    """发现凭证有效的 acctN；不依赖固定名单，也不做网络认证探测。"""
    root = _auth_root(root)
    found = ["acct1"] if _account_credentials_valid("acct1", root) else []
    accounts_dir = os.path.join(root, "accounts")
    try:
        with os.scandir(accounts_dir) as entries:
            candidates = sorted(
                (entry.name for entry in entries
                 if entry.is_dir(follow_symlinks=False)
                 and entry.name != "acct1" and _is_account_identity(entry.name)),
                key=_account_sort_key,
            )
    except FileNotFoundError:
        candidates = []
    except PermissionError as exc:
        raise PermissionError(
            "cannot enumerate account credential directory: %s" % accounts_dir
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            "cannot enumerate account credential directory: %s" % accounts_dir
        ) from exc
    found.extend(a for a in candidates if _account_credentials_valid(a, root))
    return found
def _env_disabled_accounts():
    """Parse operator-disabled accounts from env; fail closed on malformed entries."""
    disabled = set()
    for env_key in ("SO_MCP_DISABLED_ACCOUNTS", "CHATGPT_DISABLED_ACCOUNTS"):
        raw = os.environ.get(env_key, "")
        if not raw or not raw.strip():
            continue
        for token in re.split(r"[\s,]+", raw.strip()):
            if not token:
                continue
            if token != "nologin" and not _is_account_identity(token):
                raise ValueError(
                    "%s contains invalid account identity: %r" % (env_key, token)
                )
            disabled.add(token)
    return frozenset(disabled)
def _rotation_primary(primary_pool=None):
    env_disabled = _env_disabled_accounts()
    discovered = discover_configured_accounts()
    configured = ROTATION_PRIMARY if primary_pool is None else primary_pool
    if configured is None:
        return [a for a in discovered if a not in env_disabled]
    allowed = [
        a for a in configured
        if _is_account_identity(a) and a not in env_disabled
    ]
    matched = [a for a in discovered if a in set(allowed)]
    if matched or primary_pool is None:
        return matched
    # When ChatGPTDirectClient passes a vault-validated primary_pool, runtime_dir
    # holds read-only symlinks to the vault credentials (rejected by O_NOFOLLOW in
    # discover_configured_accounts). Accept entries whose runtime credential files exist.
    root = _auth_root()
    return [
        a for a in allowed
        if os.path.isfile(os.path.join(_account_credentials_dir(a, root), "cookies.json"))
        and os.path.isfile(os.path.join(_account_credentials_dir(a, root), "access_token.txt"))
    ]
def normalize_account_identity(account):
    """
    Validate an account identity and return its comparison identity.

    "default" and "acct1" share the same credential root and therefore
    compare as the same identity. Other account identities remain distinct.
    """
    if account not in ("default", "nologin") and not _is_account_identity(account):
        raise ValueError("invalid account identity")
    if account == "default":
        return "acct1"
    return account
def validate_account_identity(account):
    """Return True only for a configured account identity."""
    try:
        normalize_account_identity(account)
        return True
    except ValueError:
        return False
def lookup_conversation_owner(conv_id):
    """Resolve a conversation's stored account ownership.

    Returns:
        {"status": "known", "account": <account>} when ownership is valid.
        {"status": "unknown", "account": None} when no record exists.
        {"status": "invalid", "account": None} when the ID or record is invalid.
        {"status": "conflict", "account": None} when account assertions disagree.

    Legacy bare-string records are invalid until migrate_conv_accounts()
    converts them to canonical dictionary records. The optional "owner"
    field is free-form metadata unless it exactly names a valid account
    identity; in that case it is treated as a legacy account assertion.
    """
    try:
        conv_id = safe_id(conv_id, "conversation id")
    except (TypeError, ValueError):
        return {"status": "invalid", "account": None}

    try:
        with open(CONV_MAP_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"status": "unknown", "account": None}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {"status": "invalid", "account": None}

    if not isinstance(data, dict):
        return {"status": "invalid", "account": None}

    if conv_id not in data:
        return {"status": "unknown", "account": None}

    record = data[conv_id]

    # Legacy bare-string records are not trusted for routing.
    # migrate_conv_accounts() is the only supported conversion path.
    if not isinstance(record, dict):
        return {"status": "invalid", "account": None}

    account = record.get("account")
    if not validate_account_identity(account):
        return {"status": "invalid", "account": None}

    # "owner" is normally free-form run/instance metadata.
    # For compatibility with the Stage 1 contract, recognize it as
    # an account assertion only when it exactly names a valid identity.
    owner = record.get("owner")
    if validate_account_identity(owner):
        try:
            if normalize_account_identity(owner) != normalize_account_identity(account):
                return {"status": "conflict", "account": None}
        except (TypeError, ValueError):
            return {"status": "invalid", "account": None}

    return {"status": "known", "account": account}
def resolve_conversation_account(conv_id, explicit_account=None):
    """
    Central conversation/account resolver.

    explicit_account=None means the caller did not explicitly select an
    account. A valid explicit account permits access to an unknown-owner
    conversation, but never overrides a known or contradictory registry entry.

    Return:
        {"status": ..., "account": ...}
    """
    if explicit_account is not None:
        if not validate_account_identity(explicit_account):
            return {"status": "invalid", "account": None}

    result = lookup_conversation_owner(conv_id)
    status = result["status"]

    if status == "known":
        registered_account = result["account"]

        if explicit_account is not None:
            if (
                normalize_account_identity(explicit_account)
                != normalize_account_identity(registered_account)
            ):
                return {"status": "conflict", "account": None}
            return {"status": "known", "account": explicit_account}

        return {"status": "known", "account": registered_account}

    if status == "unknown":
        if explicit_account is not None:
            return {"status": "unknown", "account": explicit_account}
        return {"status": "unknown", "account": None}

    return {"status": status, "account": None}
def conversation_owner_cli_result(raw_conv_id):
    """
    Produce the stable --owner JSON payload and exit status.

    Invalid input is never echoed. Unknown, invalid, and conflicting
    ownership all fail closed with exit status 2.
    """
    try:
        conv_id = safe_id(raw_conv_id, "conversation id")
    except (TypeError, ValueError):
        return {
            "conv_id": None,
            "account": None,
            "known": False,
            "status": "invalid",
        }, 2

    result = lookup_conversation_owner(conv_id)
    status = result["status"]

    if status == "known":
        account = result["account"]
        return {
            "conv_id": conv_id,
            "account": account,
            "known": True,
            "status": "known",
        }, 0

    return {
        "conv_id": conv_id,
        "account": None,
        "known": False,
        "status": status,
    }, 2
def conv_owner(conv_id):
    # F-12：_load_json 成功但文件内容不是 dict（手改成 [] 等）时不得直接 .get
    info = _as_dict(_as_dict(_load_json(CONV_MAP_FILE, {})).get(conv_id))
    return info.get("account")
def load_anon_sessions():
    """读匿名会话表并收敛形状（F-34）：sessions 必须是 dict[str, dict]。

    「合法 JSON、字段类型坏」（sessions="x"、条目="notadict"）不得让
    .setdefault/.get 变成 AttributeError——形状不符的条目就当没有这一层。
    """
    data = _as_dict(_load_json(ANON_SESSIONS_FILE, {}))
    sessions = {}
    for cid, s in _as_dict(data.get("sessions")).items():
        info = _as_dict(s)
        if info:
            sessions[cid] = info
    data["sessions"] = sessions
    return data
def save_anon_sessions(data):
    data["updated"] = _now()
    try:
        _save_json(ANON_SESSIONS_FILE, data)
    except LockTimeout as e:
        print("WARN: 匿名会话保存失败（锁超时，本次写入未落盘）：%s" % e, flush=True)
def record_anon_session(conv_id, tab=None, prompt="", reply="", device=""):
    """登记/更新匿名会话：conv_id -> 标签页、prompt、最后回复、设备号、可读状态。"""
    if not conv_id:
        return None
    if not _ID_RE.match(conv_id):
        print("WARN: 拒绝登记非法匿名会话 id：%r" % (conv_id,), flush=True)
        return None
    if device and not _ID_RE.match(device):
        device = ""  # 设备号也会拼进 devices/<did>.txt，非法值直接丢弃
    out = {}

    def mutate(data):
        sessions = _as_dict(data.get("sessions"))
        s = _as_dict(sessions.get(conv_id))
        s.setdefault("created", _now())
        s["updated"] = _now()
        if tab:
            s["tab"] = tab
        if prompt:
            s["prompt"] = os.path.basename(prompt)
        if reply:
            s["reply_excerpt"] = reply.strip().replace("\n", " ")[:200]
            s["replied"] = _now()
        if device:
            s["device"] = device
        s["status"] = "live" if tab else s.get("status", "archived")
        sessions[conv_id] = s
        data["sessions"] = sessions
        out.update(s)

    try:
        _update_json(ANON_SESSIONS_FILE, mutate, {"sessions": {}})
    except LockTimeout as e:
        print("WARN: 匿名会话登记失败（锁超时，本次未写入）：%s" % e, flush=True)
    return out
def anon_session(conv_id):
    info = _as_dict(_as_dict(load_anon_sessions().get("sessions")).get(conv_id))
    return info or None
def mark_anon_archived(conv_id, reason=""):
    def mutate(data):
        sessions = _as_dict(data.get("sessions"))
        s = _as_dict(sessions.get(conv_id))
        if not s:
            return False
        s["status"] = "archived"
        s["archived_reason"] = reason
        s["updated"] = _now()
        sessions[conv_id] = s
        data["sessions"] = sessions

    try:
        _update_json(ANON_SESSIONS_FILE, mutate, {"sessions": {}})
    except LockTimeout as e:
        print("WARN: 匿名会话归档失败（锁超时，本次未写入）：%s" % e, flush=True)
AUTH_COOKIE_RE = re.compile(
    r"(?i)(session[-_]?token|authjs|next-auth|access[-_]?token|refresh[-_]?token)")
DEVICE_TRY_MAX = 8          # 一次读取最多试几个设备快照：别把 429 配额烧在遍历上
def anon_device_dir():
    return os.path.join(BASE, "accounts", "nologin", "devices")
def _read_text(path, default=""):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return default
def parse_cookie_header(cookie):
    """Cookie 头 → {name: value}；坏片段直接丢弃，不抛错（F-37：非 str 经 _as_text 收敛）。"""
    out = {}
    for part in _as_text(cookie).split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out
