# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

PROXY_FILE = os.path.join(BASE, "proxy.json")
PROXY_AUTODETECT_PORTS = (7890, 7897, 10809, 1080, 8888)
PROXY_BYPASS_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")
PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")
_PROXY_CACHE = {}
_PROXY_CACHE_FILE_SIGNATURE = object()
_UNSET = object()
_ACCOUNT_PROXY_CACHE = {}
_ACCOUNT_PROXY_LOCK = threading.RLock()
_POOL_PROBE_CACHE = {}
_POOL_PROBE_LOCK = threading.RLock()
_POOL_PORT_LOCKS = {}
_POOL_PROBE_GEN = 0
_POOL_PROBE_TTL = 2.0
import threading as _proxy_threading
import time as _proxy_time
import math as _proxy_math
_PROXY_COOLDOWN_SECONDS = 300.0
_PROXY_COOLDOWN_MAX_SECONDS = 3600.0
_PROXY_COOLDOWNS = {}
_PROXY_COOLDOWNS_LOCK = _proxy_threading.RLock()
def _sanitize_proxy_url(url):
    """Return a proxy URL without username/password credentials."""
    if not isinstance(url, str):
        return "<invalid-proxy-url>"
    try:
        parts = urllib.parse.urlsplit(
            url if "://" in url else "http://" + url
        )
        hostname = parts.hostname
        if not hostname:
            return "<invalid-proxy-url>"
        if ":" in hostname and not hostname.startswith("["):
            hostname = "[" + hostname + "]"
        try:
            port = parts.port
        except ValueError:
            port = None
        netloc = hostname
        if port is not None:
            netloc += ":%d" % port
        scheme = parts.scheme.lower()
        if scheme == "http" and "://" not in url:
            return netloc
        return urllib.parse.urlunsplit(
            (scheme, netloc, parts.path, parts.query, parts.fragment)
        )
    except Exception:
        return "<invalid-proxy-url>"
def _proxy_cooldown_reset():
    """Clear failover state. Intended for tests and controlled recovery."""
    with _PROXY_COOLDOWNS_LOCK:
        _PROXY_COOLDOWNS.clear()
    _invalidate_proxy_cache()
def _proxy_cooldown_remaining(url, now=None):
    """Return remaining cooldown seconds, or zero when the URL is healthy."""
    if not url:
        return 0.0
    if now is None:
        now = _proxy_time.monotonic()
    with _PROXY_COOLDOWNS_LOCK:
        expires = _PROXY_COOLDOWNS.get(url)
        if expires is None:
            return 0.0
        remaining = expires - now
        if remaining <= 0:
            _PROXY_COOLDOWNS.pop(url, None)
            return 0.0
        return remaining
def _proxy_mark_cooldown(url, reason="proxy failure", duration=None):
    """Temporarily suppress a failed proxy and invalidate its cached choice."""
    if not url:
        return
    if (
        duration is None
        or isinstance(duration, bool)
    ):
        duration = _PROXY_COOLDOWN_SECONDS
    try:
        duration = float(duration)
    except (TypeError, ValueError, OverflowError):
        duration = _PROXY_COOLDOWN_SECONDS
    if not _proxy_math.isfinite(duration):
        duration = _PROXY_COOLDOWN_SECONDS
    duration = max(0.0, duration)
    duration = min(duration, _PROXY_COOLDOWN_MAX_SECONDS)
    if duration <= 0:
        return
    with _PROXY_COOLDOWNS_LOCK:
        _PROXY_COOLDOWNS[url] = _proxy_time.monotonic() + duration
    _invalidate_proxy_cache()
    print(
        "代理进入冷却 %.0f 秒：%s（%s）"
        % (duration, _sanitize_proxy_url(url), reason),
        file=sys.stderr,
        flush=True,
    )
def _proxy_config_candidates(cfg):
    """Validate and return the ordered proxy.json candidate list."""
    try:
        primary = normalize_proxy(cfg.get("url") or "")
    except ValueError:
        raise ValueError(
            "proxy.json 的 url 非法：%s"
            % _sanitize_proxy_url(cfg.get("url") or "")
        ) from None
    fallback = cfg.get("fallback_urls", [])
    if not isinstance(fallback, list):
        raise ValueError("proxy.json 的 fallback_urls 必须是字符串数组")
    candidates = [primary] if primary else []
    seen = set(candidates)
    for index, raw in enumerate(fallback):
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(
                "proxy.json 的 fallback_urls[%d] 必须是非空字符串" % index
            )
        try:
            candidate = normalize_proxy(raw)
        except ValueError as exc:
            raise ValueError(
                "proxy.json 的 fallback_urls[%d] 非法：%s"
                % (index, _sanitize_proxy_url(raw))
            ) from None
        if not candidate:
            raise ValueError(
                "proxy.json 的 fallback_urls[%d] 不能为空" % index
            )
        if candidate not in seen:
            candidates.append(candidate)
            seen.add(candidate)
    return candidates
def _proxy_file_signature():
    try:
        stat = os.stat(PROXY_FILE)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)
def _invalidate_proxy_cache(signature=_UNSET):
    global _PROXY_CACHE_FILE_SIGNATURE
    global _POOL_PROBE_GEN
    _PROXY_CACHE.clear()
    with _ACCOUNT_PROXY_LOCK:
        _ACCOUNT_PROXY_CACHE.clear()
    with _POOL_PROBE_LOCK:
        _POOL_PROBE_CACHE.clear()
        _POOL_PROBE_GEN += 1
    if signature is _UNSET:
        signature = _proxy_file_signature()
    _PROXY_CACHE_FILE_SIGNATURE = signature
def normalize_proxy(url):
    """补 scheme 并校验形态；空串表示「不配代理」。"""
    u = (url or "").strip()
    if not u:
        return ""
    if "://" not in u:
        u = "http://" + u           # 只给 host:port 时按 http 代理处理
    scheme = u.split("://", 1)[0].lower()
    if scheme not in PROXY_SCHEMES:
        raise ValueError("不支持的代理类型 %r（只支持 http/https/socks5/socks5h）" % scheme)
    parts = urllib.parse.urlsplit(u)
    if not parts.hostname:
        raise ValueError("代理地址缺少主机名：%r" % url)
    # F-35：端口在这里就要验——否则坏端口（99999 / notaport）一路潜到
    # _parse_socks_proxy 的 u.port 才炸，错误出处变成 urllib 内部而非配置非法。
    try:
        parts.port
    except ValueError:
        raise ValueError("代理端口非法：%r（须为 0-65535 的整数）" % url)
    return u
def load_proxy_config():
    """proxy.json 只放出口配置；损坏时按默认处理，不让它挡住发送。"""
    cfg = _load_json(PROXY_FILE, {})
    if not isinstance(cfg, dict):
        cfg = {}
    return cfg
def _tcp_alive(host, port, timeout=0.4):
    """探测 TCP 端口通不通；任何不可信输入一律 False（F-35，永不抛异常）。"""
    p = _as_int(port, None)
    if p is None or not (0 < p < 65536):
        return False
    try:
        with socket.create_connection((host, p), timeout):
            return True
    except OSError:
        return False
def _proxy_alive(url, host="chatgpt.com", port=443, timeout=6):
    """真连一次：CONNECT / SOCKS 隧道 + TLS 握手。

    只测端口通不通会踩坑：本机常见「端口还在听、上游节点已死」的代理，
    CONNECT 返回 200 后立刻断流，选错就等于整条链路全废（实测 7890 死 / 7897 活）。
    """
    try:
        u = normalize_proxy(url)
        scheme = u.split("://", 1)[0].lower()
        if scheme.startswith("socks"):
            raw = _socks5_open(_parse_socks_proxy(u), host, port, timeout)
        else:
            hp = urllib.parse.urlsplit(u)
            raw = socket.create_connection((hp.hostname, hp.port or 8080), timeout)
            raw.settimeout(timeout)
            lines = ["CONNECT %s:%d HTTP/1.1" % (host, port), "Host: %s:%d" % (host, port)]
            if hp.username:
                cred = "%s:%s" % (urllib.parse.unquote(hp.username),
                                  urllib.parse.unquote(hp.password or ""))
                lines.append("Proxy-Authorization: Basic "
                             + base64.b64encode(cred.encode("utf-8")).decode("ascii"))
            raw.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin1"))
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = raw.recv(4096)
                if not chunk:
                    raise OSError("代理在 CONNECT 阶段直接断开")
                head += chunk
            status = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
            if " 200" not in status:
                raise OSError("代理拒绝 CONNECT：%s" % status)
        t = CTX.wrap_socket(raw, server_hostname=host)
        t.close()
        return True, ""
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)
def _parse_proxy_port_pool(raw):
    match = re.fullmatch(
        r"(https?|socks5h?)://(\[[0-9a-fA-F:]+\]|[^:/?#]+):([0-9]+)-([0-9]+)",
        (raw or "").strip(),
    )
    if not match:
        raise ValueError("invalid port pool")
    scheme, host, first, last = match.groups()
    import ipaddress
    if host.startswith("["):
        try:
            address = ipaddress.ip_address(host[1:-1])
        except ValueError:
            raise ValueError("invalid pool host") from None
        if address.version != 6:
            raise ValueError("invalid pool host")
        netloc = host
        host = host[1:-1]
    else:
        labels = host.split(".")
        if (not re.fullmatch(r"[A-Za-z0-9.-]+", host)
                or any(not re.fullmatch(
                    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label
                ) for label in labels)):
            raise ValueError("invalid pool host")
        netloc = host
    first, last = int(first), int(last)
    if not (1 <= first <= last <= 65535) or last - first > 255:
        raise ValueError("invalid port range")
    try:
        normalize_proxy("%s://%s:%d" % (scheme, netloc, first))
    except ValueError:
        raise ValueError("invalid pool host") from None
    return scheme, host.strip("[]"), list(range(first, last + 1))
def _usable_pool_ports(scheme, host, ports, refresh=False):
    now = _proxy_time.monotonic()
    usable = []
    for port in ports:
        netloc = "[%s]" % host if ":" in host else host
        url = "%s://%s:%d" % (scheme, netloc, port)
        if _proxy_cooldown_remaining(url, now) > 0:
            continue
        key = (scheme, host, port)
        with _POOL_PROBE_LOCK:
            port_lock = _POOL_PORT_LOCKS.setdefault(key, threading.Lock())
        with port_lock:
            with _POOL_PROBE_LOCK:
                cached = _POOL_PROBE_CACHE.get(key)
                gen = _POOL_PROBE_GEN
            check_now = _proxy_time.monotonic()
            if not refresh and cached and cached[0] > check_now:
                alive = cached[1]
            else:
                alive = _tcp_alive(host, port)
                with _POOL_PROBE_LOCK:
                    if _POOL_PROBE_GEN == gen:
                        _POOL_PROBE_CACHE[key] = (
                            _proxy_time.monotonic() + _POOL_PROBE_TTL, alive
                        )
        if alive and _proxy_cooldown_remaining(url) <= 0:
            usable.append(url)
    return usable
_POOL_ACCOUNT_NUM_RE = re.compile(r"^acct(\d+)$")
def _account_pool_primary_index(account, known_accounts, port_count):
    match = (
        _POOL_ACCOUNT_NUM_RE.fullmatch(account)
        if isinstance(account, str) else None
    )
    if match:
        num = int(match.group(1))
        if num >= 1:
            return (num - 1) % port_count
    return known_accounts.index(account) % port_count
def _resolve_account_pool_proxy_info(refresh=False, account=None):
    raw = os.environ.get("CHATGPT_PROXY_PORT_POOL")
    if not raw:
        return None
    try:
        scheme, host, ports = _parse_proxy_port_pool(raw)
    except (TypeError, ValueError):
        print("CHATGPT_PROXY_PORT_POOL 配置非法（须为 scheme://host:first-last）",
              file=sys.stderr, flush=True)
        raise SystemExit(3)
    # account=None 用于全局 CLI：仍校验池配置，但不分配账号槽位。
    if account is None:
        return None
    try:
        account = normalize_account_identity(account)
    except ValueError:
        return None
    try:
        state = load_rotation()
        disabled = set(_as_seq(state.get("operator_disabled", []))) | set(
            _env_disabled_accounts()
        )
        known_accounts = [
            a for a in sorted(set(_rotation_primary()), key=_account_sort_key)
            if a not in disabled
        ]
    except ValueError:
        raise
    except Exception:
        return None
    # Keep temporarily unavailable (e.g. 429-cooled) accounts pinned to their
    # dedicated acctN proxy port so in-flight harvest/read calls never collapse
    # onto the shared global proxy. Exclude only operator-disabled accounts.
    if account not in known_accounts:
        return None
    usable = _usable_pool_ports(scheme, host, ports, refresh=refresh)
    if not usable:
        return None
    port_count = len(ports)
    primary_index = _account_pool_primary_index(
        account, known_accounts, port_count
    )
    occupied_indices = {
        _account_pool_primary_index(known, known_accounts, port_count)
        for known in known_accounts
    }
    reserve_indices = [
        idx for idx in range(port_count) if idx not in occupied_indices
    ]
    candidate_indices = [primary_index]
    if reserve_indices:
        reserve_start = primary_index % len(reserve_indices)
        candidate_indices.extend(
            reserve_indices[(reserve_start + offset) % len(reserve_indices)]
            for offset in range(len(reserve_indices))
        )
    seen_indices = set(candidate_indices)
    for offset in range(1, port_count):
        idx = (primary_index + offset) % port_count
        if idx not in seen_indices:
            candidate_indices.append(idx)
            seen_indices.add(idx)
    usable_set = set(usable)
    netloc = "[%s]" % host if ":" in host else host
    url = next(
        (
            "%s://%s:%d" % (scheme, netloc, ports[idx])
            for idx in candidate_indices
            if "%s://%s:%d" % (scheme, netloc, ports[idx]) in usable_set
        ),
        None,
    )
    if url is None:
        return None
    return {
        "url": url,
        "source": "env:CHATGPT_PROXY_PORT_POOL",
        "config": load_proxy_config(),
        "_multi_proxy": len(usable) > 1,
    }
def resolve_proxy_info(refresh=False, account=None):
    if account is not None:
        _env_disabled_accounts()
    raw = os.environ.get("CHATGPT_ACCOUNT_PROXY_MAP")
    if account and raw:
        try:
            mapping = json.loads(raw)
            if not isinstance(mapping, dict):
                raise ValueError
            for name, value in mapping.items():
                if (not isinstance(name, str) or not name.strip()
                        or not isinstance(value, str) or not value.strip()
                        or "://" not in value):
                    raise ValueError
                normalize_proxy(value)
        except (ValueError, TypeError):
            print("CHATGPT_ACCOUNT_PROXY_MAP 配置非法（须为账号到有效代理 URL 的 JSON 对象）",
                  file=sys.stderr, flush=True)
            raise SystemExit(3)
        map_account = account if account in mapping else None
        if map_account is None:
            try:
                canonical = normalize_account_identity(account)
            except ValueError:
                canonical = None
            if canonical in mapping:
                map_account = canonical
            elif canonical == "acct1" and "default" in mapping:
                map_account = "default"
        if map_account is not None:
            key = (map_account, raw, _proxy_file_signature())
            with _ACCOUNT_PROXY_LOCK:
                if refresh:
                    _ACCOUNT_PROXY_CACHE.pop(key, None)
                if key not in _ACCOUNT_PROXY_CACHE:
                    _ACCOUNT_PROXY_CACHE[key] = {
                        "url": normalize_proxy(mapping[map_account]),
                        "source": "env:CHATGPT_ACCOUNT_PROXY_MAP",
                        "config": load_proxy_config(), "_multi_proxy": False,
                    }
                return dict(_ACCOUNT_PROXY_CACHE[key])
    pooled = _resolve_account_pool_proxy_info(refresh, account)
    if pooled is not None:
        return pooled
    return _resolve_global_proxy_info(refresh)
def _resolve_global_proxy_info(refresh=False):
    """返回 {url, source}；url 为空表示没有可用出口。结果进程内缓存。"""
    signature = _proxy_file_signature()
    if refresh or signature != _PROXY_CACHE_FILE_SIGNATURE:
        _invalidate_proxy_cache(signature)
    if _PROXY_CACHE and not refresh and not _PROXY_CACHE.get("_multi_proxy"):
        cached_url = _PROXY_CACHE.get("url") or ""
        if (
            cached_url
            and _proxy_cooldown_remaining(cached_url) == 0
        ):
            return dict(_PROXY_CACHE)
    cfg = load_proxy_config()
    url, source = "", ""
    multi_proxy = False
    for key in ("CHATGPT_PROXY", "CHATGPT_PROXY_URL"):
        if os.environ.get(key):
            try:
                url, source = normalize_proxy(os.environ[key]), "env:" + key
            except ValueError as e:
                print("%s 配置非法：%s" % (key, e), file=sys.stderr, flush=True)
                raise SystemExit(3)
            break
    if not url and cfg.get("url"):
        candidates = _proxy_config_candidates(cfg)
        multi_proxy = len(candidates) > 1
        if not multi_proxy:
            # Backwards compatibility: the historical single-URL path must
            # not perform an additional TCP/TLS probe.
            if candidates:
                candidate = candidates[0]
                remaining = _proxy_cooldown_remaining(candidate)
                if remaining > 0:
                    print(
                        "跳过冷却中的代理 %s（剩余 %.0f 秒）"
                        % (_sanitize_proxy_url(candidate), remaining),
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    url, source = candidate, "proxy.json"
        else:
            now = _proxy_time.monotonic()
            for candidate in candidates:
                remaining = _proxy_cooldown_remaining(candidate, now)
                if remaining > 0:
                    print(
                        "跳过冷却中的代理 %s（剩余 %.0f 秒）"
                        % (_sanitize_proxy_url(candidate), remaining),
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                ok, why = _proxy_alive(
                    candidate, timeout=cfg.get("autodetect_timeout", 5)
                )
                if not ok:
                    _proxy_mark_cooldown(
                        candidate, "TCP/TLS 探测失败：%s" % why
                    )
                    continue
                # A concurrent repair/403 handler may have cooled this
                # candidate while the network probe was running. Recheck
                # using a fresh monotonic timestamp before selecting it.
                if _proxy_cooldown_remaining(candidate) > 0:
                    continue
                url, source = candidate, "proxy.json"
                break
    # An explicit proxy.json URL is authoritative. If every configured
    # candidate is unhealthy or cooling down, do not silently resurrect the
    # primary through inherited proxy environment variables or autodetect.
    # This is particularly important for geo-blocked egress: autodetect may
    # discover the same local listener that produced the original 403.
    file_proxy_configured = bool(cfg.get("url"))
    if not url and not file_proxy_configured:
        for key in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY",
                    "all_proxy", "ALL_PROXY"):
            v = os.environ.get(key)
            if v and "://" in v:
                try:
                    url, source = normalize_proxy(v), "env:" + key
                except ValueError:
                    continue
                break
    if not url and not file_proxy_configured and cfg.get("autodetect", True):
        ports = cfg.get("autodetect_ports") or PROXY_AUTODETECT_PORTS
        probe = cfg.get("autodetect_probe", True)
        for p in ports:
            p = _as_int(p, None)   # F-35：int(inf) 的 OverflowError 不得穿出；True 不折叠成 1
            if p is None or not (0 < p < 65536):
                continue
            if not _tcp_alive("127.0.0.1", p):
                continue
            cand = "http://127.0.0.1:%d" % p
            if probe:
                # 端口开着不代表能用：必须真握手一次（死节点会 CONNECT 200 后断流）
                ok, why = _proxy_alive(cand, timeout=cfg.get("autodetect_timeout", 5))
                if not ok:
                    # 走 stderr：这条提示会出现在每次解析里，不能弄脏 --proxy-show 的 JSON
                    print("跳过本机代理 %d（探测失败：%s）" % (p, why),
                          file=sys.stderr, flush=True)
                    continue
            url, source = cand, "autodetect:%d" % p
            break
    _PROXY_CACHE.update({
        "url": url,
        "source": source,
        "config": cfg,
        "_multi_proxy": multi_proxy,
    })
    return _PROXY_CACHE
def resolve_proxy(refresh=False, account=None):
    return resolve_proxy_info(refresh, account=account)["url"]
def allow_direct():
    """显式放行直连的口子：只用于本机调试，默认关闭。"""
    if os.environ.get("CHATGPT_ALLOW_DIRECT") == "1":
        return True
    return bool(load_proxy_config().get("allow_direct"))
def require_proxy(refresh=False, account=None):
    """取出口；取不到就拒绝联网（fail-closed），并给出三条可用配法。"""
    info = resolve_proxy_info(refresh, account=account)
    if info["url"]:
        return info["url"]
    if allow_direct():
        print("WARN: 没有可用代理，CHATGPT_ALLOW_DIRECT=1 放行直连（出口 IP 会暴露，仅限调试）",
              flush=True)
        return ""
    print("未配置出口代理，拒绝直连（fail-closed）。任选一种配法：\n"
          "  1) 环境变量：CHATGPT_PROXY=http://127.0.0.1:7890\n"
          "  2) 写入配置：python chatgpt_send.py --proxy-set socks5h://user:pass@1.2.3.4:1080\n"
          "  3) 临时放行：CHATGPT_ALLOW_DIRECT=1（真实 IP 会暴露，仅调试用）\n"
          "配完用 python chatgpt_send.py --proxy-check 验证出口。",
          file=sys.stderr, flush=True)
    # 固定 3：编排层要能区分「参数错(2)」「未满足联网条件(3)」「业务失败(1)」
    raise SystemExit(3)
def save_proxy_config(url):
    """把出口写进 proxy.json（含凭据，落盘即 600）。"""
    cfg = load_proxy_config()
    if url:
        cfg["url"] = normalize_proxy(url)
    else:
        cfg.pop("url", None)
    _atomic_write(PROXY_FILE, json.dumps(cfg, ensure_ascii=False, indent=2))
    try:
        if os.name == "posix":
            os.chmod(PROXY_FILE, 0o600)
    except OSError:
        pass
    _invalidate_proxy_cache()
    return cfg
