# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.


class ChatGPTAPICoreMixin:
    def __init__(self, base_dir=None, account="default"):
        # Credentials may live in a read-only vault; runtime artifacts must
        # remain under the writable runtime root.
        root = os.path.abspath(base_dir or _auth_base())
        if account not in ("default", "nologin") and not _is_account_identity(account):
            raise ValueError("account must be default, nologin, or acctN")

        cred_dir = _account_credentials_dir(account, root)

        if base_dir is not None:
            # Explicit base_dir preserves standalone CLI and test semantics.
            runtime_dir = cred_dir
        elif AUTH_BASE and os.path.abspath(AUTH_BASE) != os.path.abspath(BASE):
            runtime_dir = os.path.join(
                os.path.abspath(BASE), "accounts", account
            )
        elif (os.environ.get("CHATGPT_RUNTIME_DIR", "").strip()
              or os.environ.get("CHATGPT_SESSION_OPS_RUNTIME_DIR", "").strip()):
            # Explicit runtime roots are writable state, never the credential vault.
            runtime_root = (
                os.environ.get("CHATGPT_RUNTIME_DIR", "").strip()
                or os.environ.get("CHATGPT_SESSION_OPS_RUNTIME_DIR", "").strip()
            )
            runtime_dir = os.path.join(os.path.abspath(runtime_root), "accounts", account)
        else:
            runtime_dir = cred_dir

        self.account = account
        self.base_dir = runtime_dir
        self.is_anon = account == "nologin"
        self.anon = None

        if account == "nologin":
            self.cookies, self.token, self.cookie = [], "", ""
        else:
            ck_path = os.path.join(cred_dir, "cookies.json")
            tk_path = os.path.join(cred_dir, "access_token.txt")
            with open(ck_path, encoding="utf-8") as f:
                self.cookies = json.load(f)
            with open(tk_path, encoding="utf-8") as f:
                self.token = f.read().strip()
            if not isinstance(self.cookies, list):
                raise ValueError("%s 格式不对：应为 cookie 数组" % ck_path)
            self.cookie = "; ".join(
                "%s=%s" % (ck["name"], ck["value"])
                for ck in self.cookies
                if isinstance(ck, dict) and _cookie_domain_allowed(ck.get("domain"))
            )
        # 出口：全部网络动作统一从 CHATGPT_PROXY / proxy.json 取，取不到就拒绝联网。
        # 支持 http/https/socks5/socks5h；本机地址（CDP、本地闸口）自动绕过。
        info = resolve_proxy_info(account=account)
        self.proxy = require_proxy(account=account)
        self.proxy_source = info.get("source", "")
        self._opener = build_opener_for(self.proxy, CTX)
        self.last_headers = {}
        self.last_body = ""
        self.last_status = 0
        self.last_requirements_failure = None
        self.last_failure_stage = None
        self.last_failure_submitted = None
        self.last_failure_status = None
        self.quota = {}  # 观测用：最近一次响应的限速相关头
        self.last_truncated = False   # 上一次响应是否被截断（IncompleteRead / 超时）
        self.last_partial_path = None  # 截断/超时已收内容的落盘路径（无则 None）
        self.last_partial_bytes = 0    # 截断/超时实际收到的原始字节数（SEND_TRUNCATED 用）
    def device_cookie_path(self):
        return os.path.join(BASE, "accounts", "nologin", "device-cookie.txt")
    def ensure_device_cookie(self, refresh=False):
        """匿名态的 cookie 来源：优先当前浏览器，其次上次落盘的 device-cookie.txt。"""
        if self.cookie and not refresh:
            return self.cookie
        saved = "" if refresh else _read_text(self.device_cookie_path()).strip()
        if saved and not refresh:
            self.cookie = saved
            return self.cookie
        try:
            br = self.anon or AnonBrowser()
            self.anon = br
            jar = br.cookie_jar()
            live = cookie_header(jar)
        except Exception:
            live, jar = "", []
        self.cookie = live or saved
        if live:
            save_device_cookie(jar or live)
        return self.cookie
    def _device_id(self):
        for part in (self.cookie or "").split(";"):
            part = part.strip()
            if part.startswith("oai-did="):
                return part.split("=", 1)[1]
        return ""
    def warm_cookies(self):
        """补齐 Cloudflare 侧 cookie（__cf_bm/_cfuvid/__cflb）。

        凭据只存了 session-token 的身份（如 acct2 提取时只拿到 2 个 cookie），GET 一切正常，
        但 POST /conversation 会被判 403 "Unusual activity"——缺的正是首页下发的那几个 CF cookie。
        做法：用现有 cookie 访问首页接收 Set-Cookie，合并后回写 cookies.json。
        """
        if self.is_anon:
            return False
        try:
            import http.cookiejar
            jar = http.cookiejar.CookieJar()
            # 必须复用统一出口：这里自己 build 一个裸 opener 就会直连 chatgpt.com
            opener = build_opener_for(self.proxy, CTX,
                                      extra=[urllib.request.HTTPCookieProcessor(jar)])
            for ck in self.cookies:
                jar.set_cookie(http.cookiejar.Cookie(
                    0, ck["name"], ck["value"], None, False,
                    ck.get("domain") or ".chatgpt.com", False, False, "/", True,
                    False, None, False, None, None, {}))
            # CF cookie 只在站点根下发；API_BASE 可能指向本地闸口（127.0.0.1:xxxx），
            # 对闸口发请求拿不到 __cf_bm，所以这里固定打真实站点。
            host = API_BASE.split("//", 1)[-1].split("/", 1)[0]
            warm_url = (API_BASE + "/") if "chatgpt.com" in host else "https://chatgpt.com/"
            with opener.open(urllib.request.Request(warm_url, headers={"User-Agent": UA}), timeout=45) as r:
                r.read()
        except Exception as e:
            print("warm_cookies failed: %s" % e, flush=True)
            return False
        known = {c["name"]: c for c in self.cookies}
        changed = []
        for ck in jar:
            if ck.name not in known:
                self.cookies.append({"name": ck.name, "value": ck.value,
                                     "domain": ck.domain or ".chatgpt.com"})
                changed.append(ck.name)
            elif ck.value != known[ck.name].get("value"):
                known[ck.name]["value"] = ck.value
                changed.append(ck.name + "(更新)")
        if not changed:
            return False
        # DECISION-156：回写前先过持久化边界。混进来的非 OpenAI 域 cookie
        # （实测见过整包 Google 会话：accounts.google.com / .google.com /
        # .youtube.com / .google.co.jp / .google.com.hk）不得被反复落盘。
        # 内存与磁盘同步收敛，避免两者不一致。
        before = len(self.cookies)
        self.cookies = _filter_openai_cookies(self.cookies)
        dropped = before - len(self.cookies)
        try:
            _save_json(os.path.join(self.base_dir, "cookies.json"), self.cookies)
        except (OSError, LockTimeout):
            pass
        if dropped:
            print("warm_cookies: 丢弃 %d 条非 OpenAI 域 cookie（持久化边界）" % dropped,
                  flush=True)
        self.cookie = "; ".join(
            "%s=%s" % (c["name"], c["value"])
            for c in self.cookies
            if _cookie_domain_allowed(c.get("domain"))
        )
        print("warm_cookies: 补充 %s" % ", ".join(changed), flush=True)
        return True
    @staticmethod
    def _quota_from_headers(headers):
        """摘出限速相关响应头，仅作观测，不做调度。"""
        out = {}
        for k, v in headers.items():
            if "ratelimit" in k or k in ("retry-after", "x-request-id"):
                out[k] = v
        return out
    def _retry_after(self, default, body=None):
        """限速退避时长（用户裁定 2026-11-19）：按返回体/头里的真实时限，不搞固定秒数。

        取值顺序：① 响应体限速字段（resets_in / retry_after / resets_in_seconds /
        rate_limit.reset 等）→ ② Retry-After 头 → ③ 都没有才用 default 并注明。
        服务端声明值夹在 [5, 3600]；仅 default 兜底沿用 [5, 180] 旧口径。
        """
        raw = body if body is not None else getattr(self, "last_body", None)
        if raw:
            try:
                d = json.loads(raw)
            except Exception:
                d = None
            val = self._rate_seconds_from(d)
            if val is not None:
                return int(max(5, min(val, 3600)))
        raw = (self.last_headers or {}).get("retry-after")
        # F-30：`float("9"*400)` 得 inf，`float(None)` 得 TypeError——统一走
        # _as_float，非有限值/非数值都退回默认，绝不让 inf 参与退避计算。
        val = _as_float(raw, None)
        if val is None:
            print("限速响应未提供时限，按默认 %ss 退避" % default, flush=True)
            return int(max(5, min(float(default), 180)))
        return int(max(5, min(val, 3600)))
    @staticmethod
    def _rate_candidate_dicts(d):
        cands = [d]
        for key in ("detail", "error", "rate_limit", "rateLimit"):
            v = d.get(key)
            if not isinstance(v, dict):
                continue
            cands.append(v)
            for k2 in ("rate_limit", "rateLimit", "reset"):
                v2 = v.get(k2)
                if isinstance(v2, dict):
                    cands.append(v2)
        return cands
    @staticmethod
    def _rate_seconds_in_candidate(c):
        for key in ("resets_in", "resets_in_seconds", "retry_after", "retry_after_seconds"):
            # F-30：服务端响应体是不可信输入，超大整数会让 float(v) 抛
            # OverflowError。走 _as_float 降到 None 就当「没这个字段」。
            v = _as_float(c.get(key), None)
            if v is not None and v >= 0:
                return v
        for key in ("reset", "resets_at", "retry_at"):
            v = _as_float(c.get(key), None)      # F-30：超大整数参与减法同样会 OverflowError
            if v is None:
                continue
            # >1e9 视为 epoch
            if v > 1e9:
                return max(0.0, v - time.time())
            if v >= 0:
                return v
        return None
    @staticmethod
    def _rate_seconds_from(d):
        """从响应体挖限速重置秒数；挖不到返回 None。绝对 epoch 也换算成秒。"""
        if not isinstance(d, dict):
            return None
        # 常见形态：{"detail":{"rate_limit":{"resets_in":N}}} / {"resets_in":N} / {"retry_after":N}
        for c in ChatGPTAPICoreMixin._rate_candidate_dicts(d):
            val = ChatGPTAPICoreMixin._rate_seconds_in_candidate(c)
            if val is not None:
                return val
        return None
    @staticmethod
    def classify_failure(status, body):
        """失败定性（用户裁定 2026-11-19）：先分清代理/网络问题还是上游限速/风控。

        返回 'proxy' | 'ratelimit' | 'risk' | 'other'。
        - proxy：连接层失败（SSL EOF、重置、超时、status 0）→ 修代理，不计时死等。
        - ratelimit：429 或响应体带限速字段 → 按返回体时限退避。
        - risk：403 Unusual activity 等风控 → 补 cookie/PoW 流程。
        """
        if status == 0:
            return "proxy"
        if status == 401:
            return "auth"
        b = body or ""
        if b.startswith("EXC"):
            return "proxy"
        if status == 429:
            return "ratelimit"
        if status == 403 and "Unusual activity" in b:
            return "risk"
        if status == 403 and b.lstrip().startswith("<html"):
            return "risk"  # Cloudflare 质询页 = 出口/指纹被拦，但归属风控处置链
        return "other"
    def repair_proxy(self):
        """代理问题跟进修复：重新探测出口并重建 opener。返回新出口 url（可能为空）。"""
        print("定性=代理/网络问题 —— 重新探测出口并重建连接（不盲等）", flush=True)
        failed_url = self.proxy or ""
        if failed_url:
            _proxy_mark_cooldown(failed_url, "repair_proxy transport failure")
        try:
            info = resolve_proxy_info(
                refresh=True, account=getattr(self, "account", None)
            )
            url = info.get("url") or ""
        except SystemExit:
            url = ""
        self.proxy = url
        if url:
            self._opener = build_opener_for(url, CTX)
            print(
                "代理已切换/恢复：%s（%s）"
                % (_sanitize_proxy_url(url), info.get("source")),
                flush=True,
            )
        else:
            print("代理探测仍无可用出口，需人工跟进代理工具（--proxy-check 诊断）", flush=True)
        return url
    @staticmethod
    def _decompress_gzip_streaming(data):
        # Streaming fallback for truncated gzip SSE peeks (missing CRC/ISIZE trailer).
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = dec.decompress(data)
        try:
            out += dec.flush()
        except Exception:
            pass
        return out if out else data
    @staticmethod
    def _decompress_gzip(data):
        try:
            return gzip.decompress(data)
        except Exception:
            return ChatGPTAPICoreMixin._decompress_gzip_streaming(data)
    @staticmethod
    def _decompress_deflate(data):
        try:
            return zlib.decompress(data)
        except zlib.error:
            return zlib.decompress(data, -zlib.MAX_WBITS)
    @staticmethod
    def _decompress(data, enc):
        """按 Content-Encoding 解压；不认识的编码原样返回，绝不让解压失败吞掉响应。"""
        enc = (enc or "").lower()
        if not data or not enc:
            return data
        try:
            if enc == "gzip":
                return ChatGPTAPICoreMixin._decompress_gzip(data)
            if enc == "deflate":
                return ChatGPTAPICoreMixin._decompress_deflate(data)
        except Exception:
            pass
        return data
