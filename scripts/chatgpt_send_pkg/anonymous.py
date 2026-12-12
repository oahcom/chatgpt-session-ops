# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

class AnonBrowser:
    """匿名（无登录）会话的浏览器通道。

    匿名态建会话必须过 Cloudflare Turnstile：纯 API 的
    POST /backend-anon/conversation 恒返回 403 "Unusual activity"，
    而真实浏览器里 UI 可正常建会话（落点 https://chatgpt.com/uc/<id>）。
    因此：建/发走 UI，收割走 API（backend-anon GET 带页面 cookie 可用）。

    依赖：browser-automation-cdp 的 cdp.py，且浏览器须以调试端口启动：
        python start_chrome.py --temp --port 9333
    """

    COMPOSER = "#mobile-composer-prompt, #prompt-textarea"

    def __init__(self, port=None, cdp_dir=None):
        # F-36：端口是不可信配置（参数/环境变量）——int() 的 TypeError/ValueError/
        # OverflowError 不得穿出构造器。变量写错不该让匿名通道起不来（与
        # CHATGPT_REPLY_MAX_CHARS「变量写错不该让整次收割白跑」同口径：降级 + WARN）。
        raw = port or os.environ.get("CHATGPT_ANON_CDP_PORT") or 9333
        p = _as_int(raw, None)
        if p is None or not (0 < p < 65536):
            print("WARN: CDP 端口非法：%r（回退默认 9333）" % (raw,), flush=True)
            p = 9333
        self.port = p
        self.cdp_dir = cdp_dir or os.environ.get("CHATGPT_CDP_DIR") or os.path.join(
            os.path.expanduser("~"), ".workbuddy", "skills", "browser-automation-cdp", "scripts")
        self._client = None
        self.last_cid = None   # 最近一次成功发送落到的会话 id（供异常时登记，避免孤儿会话）
        self.last_tab = None
        # 浏览器也必须走同一个出口：API 走代理、页面裸连等于把设备身份从直连暴露出去
        self.proxy = require_proxy()

    # ---------- 连接 ----------
    def _autostart(self):
        """CDP 未就绪时自动拉起临时 profile 的有头浏览器（CHATGPT_ANON_AUTOSTART=0 可关）。"""
        if os.environ.get("CHATGPT_ANON_AUTOSTART", "1") == "0":
            return False
        script = os.path.join(self.cdp_dir, "start_chrome.py")
        if not os.path.exists(script):
            return False
        # 每个端口独立 profile：`--temp` 的目录是固定的，多端口并存时第二实例会被
        # Edge/Chrome 的单实例机制吞掉（实测：CDP 永不就绪）。
        prof = os.path.join(tempfile.gettempdir(), "cdp-anon-%d" % self.port)
        cmd = [sys.executable, script, "--profile", prof, "--port", str(self.port),
               # A23：WebRTC 走 UDP，--proxy-server 管不住。开关名是
               # `--webrtc-ip-handling-policy`（实测 2026-11-19：Edge 157 认这个；
               # 带 `force-` 前缀的旧名字被忽略，仍会漏出公网 IPv4/IPv6）。
               "--chrome-arg=--webrtc-ip-handling-policy=disable_non_proxied_udp",
               "--chrome-arg=--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
        if self.proxy:
            cmd += ["--proxy", self.proxy]   # 与 API 同一出口，宁可起不来也不要裸连
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            print("autostart 浏览器失败：%s" % e, flush=True)
            return False
        end = time.time() + 30
        from cdp import CDPClient as _C
        while time.time() < end:
            time.sleep(2)
            try:
                if _C(port=self.port, timeout=5).is_alive():
                    return True
            except Exception:
                continue
        return False

    def _cdp(self):
        """导入 cdp.CDPClient（顺手把技能目录塞进 sys.path）。

        别在方法里直接 `from cdp import ...`：egress_ip 曾因此拿不到模块，
        报 "No module named 'cdp'" 而不是真正去连浏览器。
        """
        if self.cdp_dir not in sys.path:
            sys.path.insert(0, self.cdp_dir)
        try:
            from cdp import CDPClient
        except Exception as e:
            raise RuntimeError("CDP 客户端不可用（%s）：%s" % (self.cdp_dir, e))
        return CDPClient

    def client(self):
        if self._client is None:
            CDPClient = self._cdp()
            cl = CDPClient(port=self.port, timeout=90)
            if not cl.is_alive() and self._autostart():
                cl = CDPClient(port=self.port, timeout=90)
            if not cl.is_alive():
                raise RuntimeError(
                    "CDP 端口 %d 未就绪：先运行 python start_chrome.py --temp --port %d" % (self.port, self.port))
            try:
                cl.ensure_page(url_contains="chatgpt.com")
            except Exception:
                cl.ensure_page()  # 刚启动的实例只有 about:blank
                cl.navigate("https://chatgpt.com/", timeout=60)
            # 未显示的窗口会让页面 visibilityState=hidden，应用会挂起发送
            cl.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
            self._client = cl
        return self._client

    def _js(self, expr):
        r = self.client().evaluate(expr)
        return r.get("value") if isinstance(r, dict) else r

    # ---------- 设备身份（oai-did）----------
    def cookie_jar(self):
        """浏览器侧完整 cookie（含 HttpOnly）。

        document.cookie 读不到 HttpOnly，而匿名会话的设备身份与 CF 系列 cookie
        恰恰可能落在这些上面 —— 只存 JS 可见的那部分，换 profile 后就会 404。
        故优先走 CDP Storage.getCookies，失败才退化为 document.cookie。
        """
        try:
            if self.cdp_dir not in sys.path:
                sys.path.insert(0, self.cdp_dir)
            from cdp import CDPClient
            b = CDPClient(port=self.port, timeout=20)
            try:
                b.connect_browser()
                res = b.send("Storage.getCookies", {})
            finally:
                try:
                    b.close()
                except Exception:
                    pass
            jar = []
            for ck in (res or {}).get("cookies") or []:
                # DECISION-156：导入侧同样只收 OpenAI 自有域（精确匹配，不做包含）。
                if not _cookie_domain_allowed(ck.get("domain")):
                    continue
                jar.append({k: ck[k] for k in
                            ("name", "value", "domain", "path", "expires", "httpOnly",
                             "secure", "sameSite") if ck.get(k) is not None})
            if jar:
                return jar
        except Exception:
            pass
        return [{"name": k, "value": v}
                for k, v in parse_cookie_header(self._js("document.cookie") or "").items()]

    def cookie(self):
        jar = self.cookie_jar()
        return cookie_header(jar) or (self._js("document.cookie") or "")

    def identity(self):
        """把当前浏览器的设备身份落盘，返回设备号。

        建会话流程一启动就调用：哪怕后面发送失败，设备号也已留存，
        不会出现「会话建出来了但没人知道它属于哪台设备」的死档。
        """
        return save_device_cookie(self.cookie_jar())

    def restore_identity(self, did):
        """把留存设备身份回灌到当前浏览器（换 profile 后找回同一个 oai-did）。

        只回灌 cookie，不负责找回标签页 —— 匿名会话的可写通道仍然是原标签页。
        """
        jar = load_device_jar(did)
        if not jar:
            return 0
        cl = self.client()
        cookies = []
        for ck in jar:
            item = {"name": ck.get("name"), "value": ck.get("value"),
                    "domain": ck.get("domain") or ".chatgpt.com",
                    "path": ck.get("path") or "/"}
            if ck.get("expires"):
                item["expires"] = ck["expires"]
            if ck.get("httpOnly"):
                item["httpOnly"] = True
            if ck.get("secure"):
                item["secure"] = True
            if ck.get("sameSite"):
                item["sameSite"] = ck["sameSite"]
            if item["name"]:
                cookies.append(item)
        if not cookies:
            return 0
        try:
            cl.send("Network.enable", {})
        except Exception:
            pass
        cl.send("Network.setCookies", {"cookies": cookies})
        return len(cookies)

    # ---------- 出口校验 ----------
    def egress_ip(self, timeout=25):
        """开一次性标签页问出口 IP：验证浏览器这一侧真的走了代理。

        不导航当前页：当前页可能是正在续聊的 /uc/<id>，导航它等于毁掉可写通道。
        """
        CDPClient = self._cdp()
        self.client()          # 没起就按统一出口自动拉起（--proxy 由 _autostart 带上）
        tid, res = "", None
        try:
            b = CDPClient(port=self.port, timeout=timeout)
            try:
                b.connect_browser()
                res = b.send("Target.createTarget",
                             {"url": "https://api.ipify.org/?format=text"})
            finally:
                try:
                    b.close()
                except Exception:
                    pass
            tid = (res or {}).get("targetId") or ""
        except Exception as e:
            raise RuntimeError("无法新建校验标签页：%s" % e)
        if not tid:
            raise RuntimeError("无法新建校验标签页：%r" % (res,))
        ip = ""
        try:
            cl = CDPClient(port=self.port, timeout=timeout)
            cl.connect_page(tid)
            end = time.time() + timeout
            while time.time() < end:
                time.sleep(1.5)
                got = cl.evaluate("document.body ? document.body.innerText.trim() : ''")
                txt = (got or {}).get("value") if isinstance(got, dict) else got
                if txt and _IP_RE.match(txt):
                    ip = txt
                    break
            try:
                cl.close()
            except Exception:
                pass
        finally:
            try:
                b2 = CDPClient(port=self.port, timeout=15)
                b2.connect_browser()
                b2.send("Target.closeTarget", {"targetId": tid})
                b2.close()
            except Exception:
                pass
        return ip

    def webrtc_probe(self, proxy_ip=None, timeout=25):
        """A23：WebRTC 走 UDP 直连，`--proxy-server` 管不住它 —— 唯一的隐蔽泄漏面。

        在一次性标签页里跑真实 ICE，返回
          status: clean（没拿到任何候选/IP）/ private_only / via_proxy /
                  leaked（拿到公网 IP 且不是代理出口）/ public_unknown / unverified
        `unverified` 必须当作「没验成」，不得报告全链路出口通过。
        """
        CDPClient = self._cdp()
        self.client()
        tid = ""
        try:
            b = CDPClient(port=self.port, timeout=timeout)
            try:
                b.connect_browser()
                res = b.send("Target.createTarget", {"url": "about:blank"})
            finally:
                try:
                    b.close()
                except Exception:
                    pass
            tid = (res or {}).get("targetId") or ""
        except Exception as e:
            return {"status": "unverified", "error": "无法新建探测标签页：%s" % e, "ips": []}
        if not tid:
            return {"status": "unverified", "error": "无 targetId：%r" % (res,), "ips": []}
        try:
            cl = CDPClient(port=self.port, timeout=timeout)
            cl.connect_page(tid)
            r = cl.send("Runtime.evaluate", {"expression": JS_WEBRTC,
                                             "awaitPromise": True,
                                             "returnByValue": True,
                                             "userGesture": True},
                        timeout=timeout + 10)
            val = ((r or {}).get("result") or {}).get("value") or ""
            data = json.loads(val) if val else {}
            if data.get("status") != "ok":
                return {"status": "unverified",
                        "error": data.get("error") or data.get("status") or "无返回值", "ips": []}
            ips = [str(x) for x in (data.get("ips") or [])]
        except Exception as e:
            return {"status": "unverified",
                    "error": "%s: %s" % (type(e).__name__, e), "ips": []}
        finally:
            try:
                b2 = CDPClient(port=self.port, timeout=15)
                b2.connect_browser()
                b2.send("Target.closeTarget", {"targetId": tid})
                b2.close()
            except Exception:
                pass
        return _classify_webrtc(ips, proxy_ip)

    # ---------- 页面动作 ----------
    def _wait(self, expr, timeout=30, interval=0.6):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self._js(expr):
                    return True
            except Exception:
                pass
            time.sleep(interval)
        return False

    def _clear_composer(self):
        self._js("""(() => {
            const t = document.querySelector('%s');
            if (!t) return false;
            t.focus();
            const d = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value');
            if (d && t.tagName === 'TEXTAREA') {
                d.set.call(t, '');
                t.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'deleteContentBackward'}));
            } else {
                document.execCommand('selectAll', false, null);
                document.execCommand('delete', false, null);
            }
            return true;
        })()""" % self.COMPOSER)

    def _send_button(self):
        return self._js("""(() => {
            const bs = [...document.querySelectorAll('button')].filter(b =>
                /发送消息|Send message/i.test(b.getAttribute('aria-label') || '') ||
                b.getAttribute('data-testid') === 'send-button');
            for (const b of bs) {
                const r = b.getBoundingClientRect();
                if (r.width > 10 && r.height > 10 && b.getAttribute('aria-disabled') !== 'true') {
                    return {x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2)};
                }
            }
            return null;
        })()""")

    def _idle(self):
        """停止生成按钮消失 + 文本长度连续 3 次不变。

        预算默认 900 秒，可用 CHATGPT_ANON_IDLE_SEC 覆盖（长回复可调大）。
        """
        stable, last = 0, -1
        try:
            budget = int(os.environ.get("CHATGPT_ANON_IDLE_SEC") or 900)
        except ValueError:
            budget = 900
        end = time.time() + max(budget, 30)
        while time.time() < end:
            state = self._js("""(() => ({
                generating: [...document.querySelectorAll('button')].some(b =>
                    /停止生成|Stop generating|stop streaming/i.test(b.getAttribute('aria-label') || '')),
                len: (document.body.innerText || '').length
            }))()""")
            if not state:
                return False
            if not state.get("generating") and state.get("len") == last:
                stable += 1
                if stable >= 3:
                    return True
            else:
                stable = 0
            last = state.get("len")
            time.sleep(3)
        return False

    def _conv_id(self):
        u = self.client().page_url() or ""
        for key in ("/uc/", "/c/"):
            if key in u:
                cid = u.split(key, 1)[1].split("?")[0].split("/")[0]
                if len(cid) >= 8:
                    return cid
        return None

    # ---------- 标签页定位（匿名会话只在原标签页内可写） ----------
    def probe_tabs(self):
        """只读探测标签页，不自动拉起浏览器（供 --anon-list 使用）。"""
        cl = None
        try:
            if self.cdp_dir not in sys.path:
                sys.path.insert(0, self.cdp_dir)
            from cdp import CDPClient
            cl = CDPClient(port=self.port, timeout=10)
            if not cl.is_alive():
                return []
            return [t for t in cl.targets() if t.get("type") == "page"]
        except Exception:
            return []
        finally:
            if cl is not None:
                try:
                    cl.close()
                except Exception:
                    pass


    def find_tab(self, conv_id):
        """按 URL（/uc/<id>）找仍然存活的匿名会话标签页。

        只探测不自动拉起浏览器：浏览器都没起，那条会话的标签页必然也没了，
        去 autostart 一个空浏览器只会白等 30 秒并让调用方误判。
        """
        for t in self.probe_tabs():
            if "/uc/" + conv_id in (t.get("url") or ""):
                return t
        return None

    def alive(self):
        """CDP 端口是否可连（不触发自动拉起）。"""
        try:
            if self.cdp_dir not in sys.path:
                sys.path.insert(0, self.cdp_dir)
            from cdp import CDPClient
            return CDPClient(port=self.port, timeout=8).is_alive()
        except Exception:
            return False

    def _attach(self, target_id):
        from cdp import CDPClient
        if self._client is not None:
            try:
                self._client.close()  # 换页时关掉旧 ws，避免长跑进程堆积连接
            except Exception:
                pass
        cl = CDPClient(port=self.port, timeout=90)
        cl.connect_page(target_id)
        cl.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        self._client = cl
        return cl

    def _new_tab(self, url="https://chatgpt.com/"):
        """另开一个标签页并附上去。

        必须另开而不是导航现有页：匿名会话只在**创建它的标签页**内可写，
        把已有 /uc/<id> 页导航到首页等于永久毁掉那条会话的可写通道。
        """
        from cdp import CDPClient
        b = CDPClient(port=self.port, timeout=90)
        try:
            b.connect_browser()
            res = b.send("Target.createTarget", {"url": url})
        finally:
            b.close()
        tid = (res or {}).get("targetId")
        if not tid:
            raise RuntimeError("新建标签页失败：%r" % (res,))
        time.sleep(1.0)
        return self._attach(tid)

    def _prepare_send_tab(self, conv_id):
        if conv_id:
            tab = self.find_tab(conv_id)
            if not tab:
                if not self.alive():
                    # 浏览器没起 ≠ 会话丢失：别顺手把对照表标成 archived
                    raise RuntimeError(
                        "CDP 端口 %d 未运行，无法确认匿名会话 %s 的标签页：先启动浏览器"
                        "（python scripts/start_chrome.py --temp --port %d）再试；"
                        "若浏览器确实重启过，该标签页已丢失，会话仍可用 `--anon-read %s` 读取。"
                        % (self.port, conv_id[:8], self.port, conv_id))
                mark_anon_archived(conv_id, "标签页已不存在（匿名会话无法重开，直接访问 /uc/ 会重定向）")
                raise RuntimeError(
                    "匿名会话 %s 的标签页已不存在，无法续聊：匿名会话只在创建它的标签页内可写，"
                    "重新打开 /uc/<id> 会被重定向到首页。可用 `--anon-read %s` 从 API 读取全文，"
                    "或改用登录态账号重建该会话。" % (conv_id[:8], conv_id))
            return self._attach(tab["id"])
        cl = self.client()
        cur = cl.page_url() or ""
        if "/uc/" in cur or "/c/" in cur:
            # 当前页正挂着一条匿名会话：导航走就永久失去它的可写标签页 → 另开新页
            print("anon: 当前页是既有匿名会话，另开标签页建新会话", flush=True)
            return self._new_tab("https://chatgpt.com/")
        cl.navigate("https://chatgpt.com/", timeout=60)
        return cl

    def _submit_prompt_and_wait_cid(self, cl, text):
        if not self._wait("!!document.querySelector('%s')" % self.COMPOSER, timeout=45):
            raise RuntimeError("匿名页输入框未出现（可能是 Cloudflare 质询，重启浏览器实例一次）")
        self._clear_composer()
        cl.evaluate("(() => { const t = document.querySelector('%s'); t && t.focus(); return true; })()" % self.COMPOSER)
        cl.send("Input.insertText", {"text": text})
        btn = None
        for _ in range(30):
            btn = self._send_button()
            if btn:
                break
            time.sleep(0.6)
        if not btn:
            raise RuntimeError("发送按钮不可用（输入可能未进 React 状态）")
        for kind in ("mousePressed", "mouseReleased"):
            cl.send("Input.dispatchMouseEvent",
                    {"type": kind, "x": btn["x"], "y": btn["y"], "button": "left", "clickCount": 1})
        cid = None
        end = time.time() + 120
        while time.time() < end:
            cid = self._conv_id()
            if cid:
                break
            time.sleep(1.5)
        if not cid:
            raise RuntimeError("发送后未拿到匿名会话 ID（/uc/<id>）")
        if not _ID_RE.match(cid):
            raise RuntimeError("发送后拿到的会话 ID 不合规（%r），可能是页面异常" % (cid,))
        return cid

    def send(self, text, conv_id=None):
        """匿名会话发消息：返回 (conv_id, reply_text, tab_target_id)。

        关键实测结论：匿名会话只在**创建它的那个标签页**内可写；
        重新导航/新标签页打开 /uc/<id> 会被重定向回首页。
        因此有 conv_id 时只复用存活标签页，不重新导航。
        """
        cl = self._prepare_send_tab(conv_id)
        cid = self._submit_prompt_and_wait_cid(cl, text)
        # 先记下来：万一后面等待/收割异常，上层还能把这条会话登记进对照表（避免孤儿会话）
        self.last_cid, self.last_tab = cid, (cl.target_id or "")
        if conv_id and cid != conv_id:
            raise RuntimeError("匿名会话续接失败：目标 %s 实际落入 %s（请改用登录态账号重建）"
                               % (conv_id[:8], cid[:8]))
        if not self._idle():
            print("WARN: %s 秒内未确认生成结束，按当前 DOM 内容收割（回复可能不完整，可用 --anon-read 补读）"
                  % os.environ.get("CHATGPT_ANON_IDLE_SEC", "900"), flush=True)
        reply = self._js("""(() => {
            const nodes = [...document.querySelectorAll('[data-message-author-role="assistant"]')];
            const last = nodes[nodes.length - 1];
            return last ? (last.innerText || '').trim() : '';
        })()""") or ""
        return cid, reply, (cl.target_id or "")
def anon_archive_path(conv_id):
    """归档文件路径：默认 id8，若该前缀已被别的会话占用则加后缀，避免互相覆盖。

    文件名只由 id8() 产出的安全短 id 拼成，非法 conv_id 会退化为哈希，
    因此 `--anon-read ../../x` 之类不会在工作目录外写出文件。
    """
    short = id8(conv_id, "unknown")
    base = os.path.join(BASE, "anon-sessions", short)
    path = base + ".md"
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                head = f.readline()
        except OSError:
            head = ""
        if conv_id not in head:
            path = base + "-" + short[-4:] + ".md"
    return path
def _read_device_order(recorded, devices=None, limit=DEVICE_TRY_MAX):
    """读匿名会话时该按什么顺序试设备身份：先是登记的那台，再是其余留存快照（新→旧）。"""
    order = []
    if recorded and _ID_RE.match(recorded):
        order.append(recorded)
    for did in (list_device_ids(limit=limit * 2) if devices is None else devices):
        if did and _ID_RE.match(did) and did not in order:
            order.append(did)
        if len(order) >= limit:
            break
    return order
def _fetch_anon_conversation(api, conv_id, recorded, devices):
    order = _read_device_order(recorded, devices)
    st, body, used, tried = 0, "", "", []
    for did in order:
        snap = load_device_cookie(did)
        if not snap:
            continue
        api.cookie = snap  # 用会话所属设备的身份读；浏览器换 profile 后新 cookie 会 404
        tried.append(did)
        st, body = api.req("GET", API_BASE + "/backend-api/conversation/" + conv_id, timeout=90)
        if st == 200:
            used = did
            break
        if st in (0, 429) or st >= 500:
            break  # 通道问题：换设备也一样，别把余下快照全试一遍
        print("anon-read: 设备 %s 读不到（HTTP %s），换下一个留存设备"
              % (did[:8], st), flush=True)
    if st != 200 and not tried:
        # 一份快照都没有（首次在新机器上读旧会话）：退回当前浏览器/最新快照再试
        try:
            api.cookie = ""
            api.ensure_device_cookie()
        except Exception:
            pass
        st, body = api.req("GET", API_BASE + "/backend-api/conversation/" + conv_id, timeout=90)
        used = api._device_id()
    return st, body, used


def _archive_anon_transcript(conv_id, transcript, t_complete, last, device):
    # 全文留存在本地：服务端不给历史，这是唯一归档手段。
    # 先写 tmp 再 replace —— 崩在半路也不能留个截断的归档（那是唯一副本）。
    path = anon_archive_path(conv_id)
    chunks = ["# 匿名会话 %s（%s）\n\n" % (conv_id, _now())]
    if not t_complete:
        # 留存不完整必须能被识别：mapping 有畸形节点/时间戳不可用，
        # 归档头部明确标注，不得让「尽力而为」的留存冒充完整对话
        # （第二十六轮审查口径）。
        chunks.append("> ⚠️ 留存不完整：服务端返回的 mapping 有畸形节点或不可用时间戳，"
                      "以下内容为尽力而为的抢救结果，不保证完整。\n\n")
    for role, text in transcript:
        chunks.append("## %s\n\n%s\n\n" % (role, text))
    _atomic_write(path, "".join(chunks))
    record_anon_session(conv_id, reply=last, device=device)


def read_anon(api, conv_id, save=True, devices=None):
    """按 id 读取匿名会话全文（API 侧仍可读，即便标签页已丢失）。

    设备身份对不上会 404 conversation_inaccessible。记录里的设备若已失效（换了
    profile、快照被清），依次试其他留存设备；命中就自动把归属修好，省得人工比对。
    """
    conv_id = safe_id(conv_id, "conv_id")
    info = anon_session(conv_id) or {}
    recorded = info.get("device") or ""
    st, body, used = _fetch_anon_conversation(api, conv_id, recorded, devices)
    if st != 200:
        return st, "", []
    if used and used != recorded:
        print("anon-read: 设备归属已修正 %s -> %s（原记录缺失或设备已换）"
              % ((recorded or "-")[:8], used[:8]), flush=True)
    transcript, t_complete = api.harvest_transcript_checked(body)
    last = ""
    for role, text in reversed(transcript):
        if role == "assistant":
            last = text
            break
    if save and transcript:
        _archive_anon_transcript(
            conv_id, transcript, t_complete, last, used or api._device_id()
        )
    return st, last, transcript
def probe_anon(api, conv_id, tries=2):
    """探测匿名会话是否还可访问：区分「会话真失效」与「限速/网络抖动」。

    只有 404（conversation_inaccessible）和 403 才说明会话不可用；
    429/0/5xx 是通道问题，重试后再报「暂时读不到」，绝不误判成会话丢失。
    """
    st = 0
    for i in range(tries):
        st, _ = api.req("GET", API_BASE + "/backend-api/conversation/" + conv_id, timeout=60)
        if st == 200:
            return 200, None
        if st in (403, 404):
            return st, "会话不可访问"
        if st in (0, 429, 500, 502, 503, 504) and i + 1 < tries:
            time.sleep(5)
            continue
        break
    return st, "通道异常"
def _ensure_anon_conv_accessible(api, conv_id):
    # 先确认会话仍可访问：匿名会话绑定设备身份，失效后无法续接（404 conversation_inaccessible）
    snap = load_device_cookie((anon_session(conv_id) or {}).get("device") or "")
    if snap:
        api.cookie = snap
    probe, kind = probe_anon(api, conv_id)
    if probe == 200:
        return
    if kind == "会话不可访问":
        raise RuntimeError(
            "匿名会话 %s 不可访问（HTTP %s）：匿名会话与设备身份绑定、不入历史，"
            "换设备或清 profile 后即失效；可用 `--anon-read %s` 按留存设备快照重试，"
            "或改用登录态账号重建该会话" % (conv_id[:8], probe, conv_id))
    raise RuntimeError(
        "匿名会话 %s 暂时读不到（HTTP %s：限速或网络抖动），**不代表会话已丢失**；"
        "等几分钟重试，或用 --anon-read 直接读取" % (conv_id[:8], probe))


def _record_failed_anon_send(api, br, prompt_file, did):
    # 发送流程中途异常时会话可能已经建成：登记下来，别让它变成查不到的孤儿会话。
    # 设备号必须取浏览器侧的（api.cookie 此时可能为空，取它等于把归属丢了）。
    if not getattr(br, "last_cid", None):
        return
    try:
        did = save_device_cookie(br.cookie_jar()) or did
    except Exception:
        pass
    record_anon_session(br.last_cid, tab=getattr(br, "last_tab", None),
                        prompt=prompt_file, device=did or api._device_id())
    print("WARN: 匿名会话 %s 已建立但发送流程异常，已登记到对照表（status=live 需确认，device=%s）"
          % (br.last_cid[:8], (did or "-")[:8]), flush=True)


def _sync_anon_browser_cookies(api, br, did):
    try:
        jar = br.cookie_jar()
        api.cookie = cookie_header(jar) or api.cookie
        did = save_device_cookie(jar) or did
    except Exception:
        pass
    if not api.cookie:
        api.cookie = load_device_cookie(did)
    return did


def _harvest_anon_reply(api, cid, dom_reply):
    reply = ""
    st, body = api.req("GET", API_BASE + "/backend-api/conversation/" + cid, timeout=90)
    if st == 200:
        reply, acomplete = api.harvest_mapping_checked(body)
        if reply and not acomplete:
            print("WARN: 匿名会话 mapping 收割不完整——按尽力而为处理", flush=True)
    if not reply:
        reply = dom_reply
    return st, reply


def send_anon(api, conv_id, prompt_file, text):
    """匿名态投递：浏览器发送 + API 收割（backend-anon GET 已验证可用）。"""
    if conv_id:
        conv_id = safe_id(conv_id, "conv_id")
    br = api.anon or AnonBrowser()
    api.anon = br
    # 先留存浏览器当前的设备身份：后面无论发送成功还是中途炸掉，
    # 这条会话的 oai-did 都已经在本地，不会变成「建出来了但读不回来」的死档。
    did = ""
    try:
        did = br.identity()
    except Exception as e:
        print("WARN: 设备身份留存失败（%s），继续投递" % e, flush=True)
    if conv_id:
        _ensure_anon_conv_accessible(api, conv_id)
    try:
        cid, dom_reply, tab = br.send(text, conv_id)
    except Exception:
        _record_failed_anon_send(api, br, prompt_file, did)
        raise
    did = _sync_anon_browser_cookies(api, br, did)
    st, reply = _harvest_anon_reply(api, cid, dom_reply)
    path = api.save_reply(cid, os.path.basename(prompt_file), reply)
    record_anon_session(cid, tab=tab, prompt=prompt_file, reply=reply,
                        device=did or api._device_id())
    print("ANON_SEND %s -> %s replyLen=%d tab=%s device=%s"
          % (cid[:8], st, len(reply or ""), (tab or "-")[:8], (did or "-")[:8]), flush=True)
    return (200 if reply else st or 0), path, cid
