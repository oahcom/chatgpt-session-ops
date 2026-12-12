# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

def _parse_socks_proxy(url):
    u = urllib.parse.urlsplit(normalize_proxy(url))
    return {
        "host": u.hostname or "127.0.0.1",
        "port": u.port or 1080,
        "user": urllib.parse.unquote(u.username or ""),
        "password": urllib.parse.unquote(u.password or ""),
        # socks5h = 由代理解析域名（远端 DNS），跨境场景必需；socks5 = 本地解析
        "rdns": u.scheme.lower() == "socks5h",
    }
def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("SOCKS5 连接被对端关闭")
        buf += chunk
    return buf
def _socks5_authenticate(sock, cfg):
    sock.sendall(b"\x05\x02\x00\x02" if cfg["user"] else b"\x05\x01\x00")
    ver, method = _recv_exact(sock, 2)
    if ver != 5:
        raise OSError("SOCKS5 握手失败：版本字节 %d" % ver)
    if method == 0:
        return
    if method != 2:
        raise OSError("SOCKS5 没有可用的认证方式（method=%d）" % method)
    if not cfg["user"]:
        raise OSError("SOCKS5 代理要求用户名密码，但地址里没带")
    u = cfg["user"].encode("utf-8")
    pw = cfg["password"].encode("utf-8")
    sock.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(pw)]) + pw)
    _v, status = _recv_exact(sock, 2)
    if status != 0:
        raise OSError("SOCKS5 认证失败（status=%d）" % status)
def _socks5_connect_target(sock, cfg, host, dst_port):
    if cfg["rdns"]:
        addr, atyp = host.encode("utf-8"), 3
    else:
        try:
            addr, atyp = socket.inet_aton(host), 1
        except OSError:
            addr, atyp = host.encode("utf-8"), 3
    head = bytes([atyp]) if atyp == 1 else bytes([atyp, len(addr)])
    sock.sendall(b"\x05\x01\x00" + head + addr + struct.pack(">H", dst_port))
    rep = _recv_exact(sock, 4)
    if rep[1] != 0:
        raise OSError("SOCKS5 CONNECT 被拒（code=%d，4=主机不可达 5=连接被拒）" % rep[1])
    if rep[3] == 1:
        _recv_exact(sock, 4)
    elif rep[3] == 3:
        _recv_exact(sock, _recv_exact(sock, 1)[0])
    elif rep[3] == 4:
        _recv_exact(sock, 16)
    _recv_exact(sock, 2)
def _socks5_open(cfg, host, port, timeout=None):
    """建立到 host:port 的 SOCKS5 隧道（RFC1928 + 用户名密码认证）。

    urllib 的 ProxyHandler 只认 http 代理：`socks5h://` 塞进去会直接
    「unknown url type」。所以 socks 走自定义连接类，而不是靠 ProxyHandler。
    F-36：端口字段先收敛再用——垃圾端口抛 OSError（本函数的失败契约），
    绝不让 int()/struct.pack 的 TypeError/OverflowError 穿出。
    """
    dst_port = _as_int(port, None)
    if dst_port is None or not (0 < dst_port < 65536):
        raise OSError("目标端口非法：%r" % (port,))
    proxy_port = _as_int(_as_dict(cfg).get("port"), None)
    if proxy_port is None or not (0 < proxy_port < 65536):
        raise OSError("SOCKS 代理端口非法：%r" % (_as_dict(cfg).get("port"),))
    if host in PROXY_BYPASS_HOSTS:
        return socket.create_connection((host, dst_port), timeout)   # 本机直连
    s = socket.create_connection((_as_dict(cfg).get("host") or "127.0.0.1", proxy_port), timeout)
    try:
        if timeout:
            s.settimeout(timeout)
        _socks5_authenticate(s, cfg)
        _socks5_connect_target(s, cfg, host, dst_port)
        return s
    except Exception:
        try:
            s.close()
        except OSError:
            pass
        raise
def _socks_conn_classes(cfg):
    """按目标主机生成 http/https 连接类：connect() 先打 SOCKS 隧道再交回上层。"""
    class _HTTP(http.client.HTTPConnection):
        def connect(self):
            self.sock = _socks5_open(cfg, self.host, self.port, self.timeout)

    class _HTTPS(http.client.HTTPSConnection):
        def connect(self):
            raw = _socks5_open(cfg, self.host, self.port, self.timeout)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)

    return _HTTP, _HTTPS
class _BypassProxyHandler(urllib.request.ProxyHandler):
    """http 代理：本机地址（CDP / 本地闸口）不代理，其余全走代理。"""

    def proxy_open(self, req, proxy, type):
        host = urllib.parse.urlsplit(req.full_url).hostname or ""
        if host in PROXY_BYPASS_HOSTS:
            return None
        return super().proxy_open(req, proxy, type)
class _SocksHandler(urllib.request.HTTPSHandler):
    """socks 代理：http 与 https 都走自定义连接类。"""

    def __init__(self, proxy_url, context=None):
        super().__init__(context=context)
        self._cfg = _parse_socks_proxy(proxy_url)

    def http_open(self, req):
        cls = _socks_conn_classes(self._cfg)[0]
        return self.do_open(cls, req)

    def https_open(self, req):
        cls = _socks_conn_classes(self._cfg)[1]
        return self.do_open(cls, req, context=self._context)
def build_opener_for(proxy, context=None, extra=()):
    """按出口构造 opener；proxy 为空时显式禁用环境代理，保证行为可预期。

    extra 用于附加 CookieProcessor 之类的 handler —— 别处再 build 一个
    裸 opener 就等于绕开出口（warm_cookies 曾这么干过）。
    """
    ctx = context or CTX
    handlers = [urllib.request.HTTPSHandler(context=ctx)]
    handlers.extend(extra)
    url = normalize_proxy(proxy)
    if not url:
        handlers.insert(0, urllib.request.ProxyHandler({}))
        return urllib.request.build_opener(*handlers)
    if url.split("://", 1)[0].lower().startswith("socks"):
        handlers.insert(0, _SocksHandler(url, context=ctx))
    else:
        handlers.insert(0, _BypassProxyHandler({"http": url, "https": url}))
    return urllib.request.build_opener(*handlers)
IP_ECHO_ENDPOINTS = ("https://api.ipify.org", "https://ifconfig.me/ip", "https://ipinfo.io/ip")
_IP_RE = re.compile(r"^(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-fA-F]*:[0-9a-fA-F:.]*)$")
def _http_get_text(url, proxy, timeout=10):
    opener = build_opener_for(proxy)
    rq = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/plain"})
    with opener.open(rq, timeout=timeout) as resp:
        return resp.status, resp.read(4096).decode("utf-8", "replace").strip()
def _webrtc_status(ips, pub, proxy_ip):
    if not ips:
        return "clean"                 # 被策略屏蔽，或只拿到 mDNS 名
    if not pub:
        return "private_only"
    if not proxy_ip:
        return "public_unknown"
    if proxy_ip in pub:
        return "via_proxy"
    return "leaked"
def _classify_webrtc(ips, proxy_ip=None):
    """ICE 候选 → 泄漏结论（A23 判定口径，纯函数便于回归）。"""
    ips = [str(x) for x in (ips or [])]
    pub = [ip for ip in ips if _is_public_ip(ip)]
    status = _webrtc_status(ips, pub, proxy_ip)
    out = {"status": status, "ips": ips, "public_ips": pub}
    if status == "leaked":
        out["error"] = "WebRTC 泄漏：公网候选 %s 与代理出口 %s 不一致" % (pub, proxy_ip)
    elif status == "public_unknown":
        out["error"] = "拿到公网候选 %s，但没有代理出口 IP 可比对" % (pub,)
    return out
def _is_public_ip(ip):
    """是否公网 IP（WebRTC 泄漏只关心公网地址）。"""
    try:
        a = ipaddress.ip_address(str(ip).strip("[]"))
    except ValueError:
        return False
    return not (a.is_private or a.is_loopback or a.is_link_local
                or a.is_multicast or a.is_reserved or a.is_unspecified)
JS_WEBRTC = r"""
new Promise((resolve) => {
  const out = {status: "ok", ips: []};
  const done = () => resolve(JSON.stringify(out));
  if (!window.RTCPeerConnection) { out.status = "unsupported"; return done(); }
  const ips = new Set();
  let pc;
  try {
    pc = new RTCPeerConnection({iceServers: [{urls: "stun:stun.l.google.com:19302"}]});
  } catch (e) { out.status = "error"; out.error = String(e); return done(); }
  try { pc.createDataChannel("probe"); } catch (e) {}
  pc.onicecandidate = (e) => {
    const c = e.candidate && e.candidate.candidate;
    if (!c) return;
    const m = /([0-9]{1,3}(?:\.[0-9]{1,3}){3}|[0-9a-f]{1,4}(?::[0-9a-f]{0,4}){2,7})/i.exec(c);
    if (m) ips.add(m[1]);
  };
  pc.createOffer().then(o => pc.setLocalDescription(o)).catch(() => {});
  setTimeout(() => { try { pc.close(); } catch (e) {} out.ips = Array.from(ips); done(); }, 5000);
})
"""
SITE_PROBE_URL = "https://chatgpt.com/"
def _fetch_site_probe(url, timeout):
    opener = build_opener_for(url)
    rq = urllib.request.Request(SITE_PROBE_URL, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml"})
    try:
        with opener.open(rq, timeout=timeout) as resp:
            return resp.status, resp.read(65536).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read(65536).decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body
def _classify_site_probe(st, body):
    low = body.lower()
    if st == 200:
        return "ok", True, ""
    if st == 403 and "unable to load site" in low:
        return "blocked_vpn", False, "出口 IP 被按 VPN 封；换节点，不要在 cookie/PoW 上白折腾"
    if st == 403 and any(k in low for k in ("just a moment", "challenge-platform",
                                            "cf_chl", "enable javascript", "cf-mitigated")):
        return "challenge", True, "CF 挑战页：浏览器侧可过，API 直连仍可能 403"
    if st == 403:
        return "forbidden", False, ""
    return "http_%d" % st, False, ""
def probe_site(proxy=None, timeout=25):
    """A26：不只量 IP，要验**目标站本身**。量 IP 通但站点回 403 是真实事故形态。

    判定：
      ok           200
      challenge    403 + Cloudflare 挑战页（浏览器能过，说明出口本身没被封）
      blocked_vpn  403 + "Unable to load site ... turn it off"：出口 IP 被按 VPN 封
      forbidden    403 但非已知页型（附正文前 160 字，别猜）
      http_<code>  其他状态码
      unreachable  连不上（隧道断/超时/TLS 失败）
    """
    url = resolve_proxy() if proxy is None else normalize_proxy(proxy)
    out = {"url": SITE_PROBE_URL, "status": None, "verdict": "", "note": "", "ok": False}
    try:
        st, body = _fetch_site_probe(url, timeout)
    except Exception as e:
        out["verdict"] = "unreachable"
        out["note"] = "%s: %s" % (type(e).__name__, e)
        return out

    out["status"] = st
    out["verdict"], out["ok"], out["note"] = _classify_site_probe(st, body)
    if not out["note"] and not out["ok"]:
        vis = re.sub(r"(?s)<(script|style).*?</\1>", " ", body)
        out["note"] = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", vis)).strip()[:160]
    return out
def _probe_egress_endpoints(endpoints, proxy, timeout, label, errors, *, record_http_errors):
    for ep in endpoints:
        try:
            st, txt = _http_get_text(ep, proxy, timeout)
            if st == 200 and _IP_RE.match(txt):
                return txt
            if record_http_errors:
                errors.append("%s %s -> HTTP %s" % (label, ep, st))
        except Exception as e:
            errors.append("%s %s: %s" % (label, ep, e))
    return None
def _egress_verdict(url, proxy_ip, direct_ip):
    if not url:
        return None, "未配置代理：当前所有动作直连"
    if not proxy_ip:
        return None, "代理不可用：请求发不出去（检查地址/认证/服务是否在跑）"
    if direct_ip and direct_ip == proxy_ip:
        return True, "代理未生效：代理出口与直连出口是同一个 IP"
    return False, "代理生效"
def check_egress(proxy=None, timeout=10):
    """量出口：代理侧 IP vs 直连侧 IP。两者相同即说明代理没生效。"""
    url = resolve_proxy() if proxy is None else normalize_proxy(proxy)
    out = {"proxy": url, "proxy_ip": None, "direct_ip": None, "same": None,
           "verdict": "", "errors": []}
    if url:
        out["proxy_ip"] = _probe_egress_endpoints(
            IP_ECHO_ENDPOINTS, url, timeout, "proxy", out["errors"], record_http_errors=True)
    # 直连对照：超时要短，避免国内环境白等
    out["direct_ip"] = _probe_egress_endpoints(
        IP_ECHO_ENDPOINTS[:2], "", min(timeout, 6), "direct", out["errors"], record_http_errors=False)
    out["same"], out["verdict"] = _egress_verdict(url, out["proxy_ip"], out["direct_ip"])
    return out
def cookie_header(jar):
    """[{'name','value',...}] → "k=v; k2=v2"（保持顺序，同名只留第一个）。
    F-37：jar 不可迭代/不是 list 时按空处理（_as_seq），不抛 TypeError。"""
    pairs, seen = [], set()
    for ck in _as_seq(jar):
        if not isinstance(ck, dict):
            continue
        k = (ck.get("name") or "").strip()
        if not k or k in seen:
            continue
        seen.add(k)
        pairs.append("%s=%s" % (k, ck.get("value", "")))
    return "; ".join(pairs)
def device_id_from_cookie(cookie):
    return parse_cookie_header(cookie).get("oai-did", "")
def _device_txt(did):
    return os.path.join(anon_device_dir(), did + ".txt")
def _device_jar(did):
    return os.path.join(anon_device_dir(), did + ".json")
def _sanitize_jar(jar):
    """剔除登录态凭据类 cookie 与非 OpenAI 域 cookie，只留设备身份与 CF 系列。

    浏览器若恰好处于登录态（用户手动开过这个 profile），把整包 jar 写盘
    等于把 session token 存进 nologin 目录。宁可不留，也不落凭据。
    域判定同样在此 fail-closed：本函数是落盘信任边界，不能依赖调用方先过滤。
    """
    out, dropped, foreign = [], [], []
    for ck in jar or []:
        if not isinstance(ck, dict) or not ck.get("name"):
            continue
        name = ck["name"]
        if AUTH_COOKIE_RE.search(name):
            dropped.append(name)
            continue
        if not _cookie_domain_allowed(ck.get("domain")):
            foreign.append("%s@%s" % (name, ck.get("domain") or ""))
            continue
        out.append({k: ck[k] for k in
                    ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
                    if ck.get(k) is not None})
    if dropped:
        print("WARN: 设备快照丢弃登录态 cookie（%s）：匿名通道不需要，且不该落盘"
              % ", ".join(sorted(set(dropped))), flush=True)
    if foreign:
        print("WARN: 设备快照丢弃非 OpenAI 域 cookie（%s）：凭据只存自有域"
              % ", ".join(sorted(set(foreign))), flush=True)
    return out
def save_device_cookie(cookie):
    """把设备身份落盘（Cookie 头字符串或 cookie dict 列表都接受）。

    返回设备号（oai-did）；拿不到合法设备号就不落分档快照，避免拼出非法文件名。
    """
    if not cookie:
        return ""
    if isinstance(cookie, str):
        jar = _sanitize_jar([{"name": k, "value": v, "domain": ".chatgpt.com", "path": "/"}
                             for k, v in parse_cookie_header(cookie).items()])
        header = cookie_header(jar)
    else:
        jar = _sanitize_jar(cookie)
        header = cookie_header(jar)
    did = device_id_from_cookie(header)
    if not _ID_RE.match(did or ""):
        return ""
    try:
        os.makedirs(anon_device_dir(), exist_ok=True)
        _atomic_write(os.path.join(BASE, "accounts", "nologin", "device-cookie.txt"), header)
        if jar:
            _atomic_write(_device_jar(did), json.dumps(jar, ensure_ascii=False, indent=2))
        _atomic_write(_device_txt(did), header)
    except OSError as e:
        print("WARN: 设备快照落盘失败：%s" % e, flush=True)
    return did
def load_device_jar(did):
    """完整 jar；只有 .txt 的老快照按 Cookie 头重建（会缺 HttpOnly，但身份可用）。"""
    if not did or not _ID_RE.match(did):
        return []
    try:
        with open(_device_jar(did), encoding="utf-8") as f:
            jar = json.load(f)
        if isinstance(jar, list) and jar:
            return jar
    except (OSError, json.JSONDecodeError):
        pass
    return [{"name": k, "value": v, "domain": ".chatgpt.com", "path": "/"}
            for k, v in parse_cookie_header(_read_text(_device_txt(did))).items()]
def load_device_cookie(did):
    """取设备 Cookie 头：优先 .txt；只有 jar 时从 jar 重建，老快照同样读得回。"""
    if not did or not _ID_RE.match(did):
        return ""
    txt = _read_text(_device_txt(did)).strip()
    if txt:
        return txt
    return cookie_header(load_device_jar(did))
def list_device_ids(limit=50):
    """已留存设备号，按快照时间倒序（新→旧）。"""
    try:
        names = os.listdir(anon_device_dir())
    except OSError:
        return []
    stamps = {}
    for n in names:
        base, ext = os.path.splitext(n)
        if ext not in (".txt", ".json") or not _ID_RE.match(base):
            continue
        try:
            mt = os.path.getmtime(os.path.join(anon_device_dir(), n))
        except OSError:
            continue
        stamps[base] = max(stamps.get(base, 0), mt)
    ordered = sorted(stamps.items(), key=lambda kv: kv[1], reverse=True)
    return [d for d, _ in ordered[:max(1, limit)]]
def device_summary():
    """--anon-devices 用：留存了哪些设备身份、各自绑了几条会话。"""
    sessions = (load_anon_sessions().get("sessions") or {})
    counts = {}
    for s in sessions.values():
        d = (s or {}).get("device")
        if d:
            counts[d] = counts.get(d, 0) + 1
    current = device_id_from_cookie(
        _read_text(os.path.join(BASE, "accounts", "nologin", "device-cookie.txt")))
    rows = []
    for did in list_device_ids(limit=200):
        jar = load_device_jar(did)
        full = os.path.exists(_device_jar(did))
        txt = load_device_cookie(did)
        try:
            p = _device_txt(did) if os.path.exists(_device_txt(did)) else _device_jar(did)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(p)))
        except OSError:
            stamp = ""
        rows.append({
            "device": did,
            "cookies": len(jar) or len(parse_cookie_header(txt)),
            "full_jar": full,
            "sessions": counts.get(did, 0),
            "current": did == current,
            "snapshot_at": stamp,
        })
    return {"count": len(rows), "devices": rows,
            "note": ("current=最新快照（新浏览器会拿它当默认身份）；"
                     "full_jar=false 表示该快照由 Cookie 头重建，缺 HttpOnly 项")}
