class _DeferredSSEDrain:
    """Owns an open HTTP 200 SSE response so submit locks can be released before draining to [DONE]."""

    def __init__(self, api, resp, sink, content_encoding, deadline, raw_ctx=None):
        self._api = api
        self._resp = resp
        self._raw_ctx = raw_ctx if raw_ctx is not None else resp
        self._sink = sink
        self._content_encoding = content_encoding
        self._deadline = deadline
        self._closed = False

    def drain(self):
        if self._closed:
            return ""
        try:
            try:
                self._api._read_stream_until_ack(
                    self._resp, self._sink, deadline=self._deadline, until_done=True
                )
            except Exception:
                pass
            if self._sink:
                try:
                    data = self._api._decompress(
                        b"".join(self._sink), self._content_encoding
                    )
                    text = data.decode("utf-8", "replace")
                    self._api.last_body = text
                    return text
                except Exception:
                    pass
            return ""
        finally:
            self.close()

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                if hasattr(self._raw_ctx, "__exit__"):
                    self._raw_ctx.__exit__(None, None, None)
                elif hasattr(self._resp, "close"):
                    self._resp.close()
            except Exception:
                pass


# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

class ChatGPTAPITransportMixin:
    def req(
        self, method, url, body=None, extra_headers=None, timeout=120,
        total_timeout=None, on_response_headers=None, return_after_headers=False,
        connect_timeout=None, read_timeout=None, defer_sse_drain=False,
    ):
        if self.is_anon:
            if not self.cookie:
                self.ensure_device_cookie()
            url = url.replace("/backend-api/", "/backend-anon/")
        self.last_truncated = False
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        rq = urllib.request.Request(url, data=raw, method=method)
        rq.add_header("User-Agent", UA)
        rq.add_header("Accept", "application/json, text/event-stream")
        rq.add_header("Accept-Encoding", "gzip, deflate")
        if self.cookie:
            rq.add_header("Cookie", self.cookie)
        if self.token:
            rq.add_header("Authorization", "Bearer " + self.token)
        if self.is_anon:
            dev = self._device_id()
            rq.add_header("OAI-Device-Id", dev or str(uuid.uuid4()))
            rq.add_header("OAI-Language", "zh-CN")
        rq.add_header("Origin", "https://chatgpt.com")
        rq.add_header("Referer", "https://chatgpt.com/")
        if raw is not None:
            rq.add_header("Content-Type", "application/json")
        for k, v in (extra_headers or {}).items():
            rq.add_header(k, v)
        t0 = time.time()
        total_deadline = (
            time.monotonic() + max(0.0, float(total_timeout))
            if total_timeout is not None
            else None
        )
        timeout_budget = (
            min(float(timeout), float(total_timeout))
            if total_timeout is not None
            else timeout
        )
        # 已收到的原始字节：超时/断流时这是唯一副本，必须边读边留（旧版 resp.read() 一次读完，
        # 中途超时异常里没有已读字节 → 已收内容全丢，19 次卡死全部零留存）。
        sink = []
        self.last_partial_path = None
        self.last_partial_bytes = 0
        self.last_failure_retry_after = None
        self._pending_sse_drain = None
        try:
            raw_resp = self._opener.open(rq, timeout=(connect_timeout if connect_timeout is not None else timeout))
            resp = raw_resp.__enter__() if hasattr(raw_resp, "__enter__") else raw_resp
            keep_open = False
            try:
                if read_timeout is not None:
                    sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
                    if sock is not None:
                        sock.settimeout(float(read_timeout))
                # Persist acceptance evidence at the HTTP response-header
                # boundary, before any potentially long SSE body read.
                self.last_headers = {k.lower(): v for k, v in resp.headers.items()}
                self.quota = self._quota_from_headers(self.last_headers)
                self.last_status = resp.status
                if callable(on_response_headers):
                    on_response_headers(resp.status, self.last_headers)
                if return_after_headers and method == "POST" and 200 <= resp.status < 300:
                    url_clean = url.split("?", 1)[0].rstrip("/")
                    if url_clean.endswith("/backend-api/conversation") or url_clean.endswith("/backend-anon/conversation"):
                        peek_deadline = time.monotonic() + 20.0
                        if total_deadline is not None:
                            peek_deadline = min(peek_deadline, total_deadline)
                        if defer_sse_drain:
                            self._pending_sse_drain = _DeferredSSEDrain(
                                self,
                                resp,
                                sink,
                                resp.headers.get("Content-Encoding"),
                                peek_deadline,
                                raw_ctx=raw_resp,
                            )
                            keep_open = True
                            self.last_body = ""
                            return resp.status, ""
                        try:
                            self._read_stream_until_ack(resp, sink, deadline=peek_deadline, until_done=True)
                        except Exception:
                            pass
                        if sink:
                            try:
                                data = self._decompress(b"".join(sink), resp.headers.get("Content-Encoding"))
                                text = data.decode("utf-8", "replace")
                                self.last_body = text
                                return resp.status, text
                            except Exception:
                                pass
                    self.last_body = ""
                    return resp.status, ""
                if getattr(self, "fast_submit", False) and method == "POST" and "/backend-api/conversation" in url and 200 <= resp.status < 300:
                    self.last_fast_submit_acked = self._read_stream_until_ack(resp, sink, deadline=total_deadline)
                else:
                    self._read_stream(resp, sink, deadline=total_deadline)   # 读到 EOF，勿提前 close
                data = self._decompress(b"".join(sink), resp.headers.get("Content-Encoding"))
                text = data.decode("utf-8", "replace")
                self.last_body = text
                return resp.status, text
            finally:
                if not keep_open:
                    if hasattr(raw_resp, "__exit__"):
                        raw_resp.__exit__(None, None, None)
                    elif hasattr(resp, "close"):
                        resp.close()
        except urllib.error.HTTPError as e:
            # HTTPError owns the response stream. Snapshot headers, read only
            # the bounded diagnostic body when allowed, and always close it;
            # never retain the exception object across retry attempts.
            error_headers = dict(e.headers or {})
            try:
                if total_deadline is not None:
                    if e.code == 429:
                        rraw = self._read_bounded_http_error_body(
                            e, max_bytes=2048, deadline=total_deadline
                        )
                    else:
                        rraw = b""
                else:
                    rraw = e.read(4096)
            finally:
                e.close()
            rraw = self._decompress(rraw, error_headers.get("Content-Encoding"))
            self.last_headers = {k.lower(): v for k, v in error_headers.items()}
            self.quota = self._quota_from_headers(self.last_headers)
            full_text = rraw.decode("utf-8", "replace")
            text = full_text[:300]
            self.last_body = text
            self.last_status = e.code
            if e.code == 429:
                header_retry_after = _as_float(
                    self.last_headers.get("retry-after"), None
                )
                body_retry_after = None
                if full_text:
                    try:
                        parsed_body = json.loads(full_text)
                    except Exception:
                        parsed_body = None
                    rate_fn = getattr(self, "_rate_seconds_from", None)
                    if callable(rate_fn) and parsed_body is not None:
                        body_retry_after = _as_float(rate_fn(parsed_body), None)
                self.last_failure_retry_after = (
                    body_retry_after
                    if body_retry_after is not None
                    else header_retry_after
                )
            return e.code, text
        except http.client.IncompleteRead as e:
            # 流被截断（实测：思考模式单条 SSE 可达 23MB，隧道中途断流）。
            # 关键：已收到的字节里通常已包含 conversation_id 与大部分回复，
            # 整包当失败会导致「换身份重投 → 同一 prompt 建出两个会话」。
            # 现在与超时同路：明确标记 + 落盘，字节不丢。
            # 注意：partial 已由 _read_stream() 在抛空前追加进 sink（它保证直接调用
            # 也不丢字节），此处不能再追加一次，否则 13 字节变 26 字节、正文重复。
            return self._partial_result(
                b"".join(sink), t0, "IncompleteRead: %s" % (e,), marker="PARTIAL")
        except (socket.timeout, TimeoutError) as e:
            return self._timeout_result(sink, t0, timeout_budget, str(e) or type(e).__name__)
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", None)
            if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason):
                return self._timeout_result(sink, t0, timeout_budget, "urlopen: %s" % (reason,))
            self.last_headers = {}
            self.quota = {}
            self.last_body = ""
            self.last_status = 0
            return 0, "EXC " + str(e)
        except Exception as e:
            self.last_headers = {}
            self.quota = {}
            self.last_body = ""
            self.last_status = 0
            return 0, "EXC " + str(e)
    @staticmethod
    def _read_bounded_http_error_body(e, *, max_bytes=2048, deadline=None):
        """Read at most max_bytes from an HTTPError without blocking past a short timeout."""
        if max_bytes <= 0:
            return b""
        if deadline is not None and time.monotonic() >= deadline:
            return b""
        chunks = []
        total_read = 0
        try:
            fp = getattr(e, "fp", None)
            sock = (
                getattr(getattr(fp, "raw", None), "_sock", None)
                or getattr(fp, "_sock", None)
                or getattr(
                    getattr(getattr(fp, "fp", None), "raw", None), "_sock", None
                )
            )
            if deadline is not None and (sock is None or not hasattr(sock, "settimeout")):
                return b""
            reader = getattr(e, "read1", None) or getattr(fp, "read1", None) or e.read
            chunk_cap = 512
            while total_read < max_bytes:
                if deadline is not None:
                    now = time.monotonic()
                    remaining = deadline - now
                    if now >= deadline or remaining <= 0:
                        break
                    sock.settimeout(min(2.0, remaining))
                elif sock is not None and hasattr(sock, "settimeout"):
                    sock.settimeout(2.0)
                chunk = reader(min(chunk_cap, max_bytes - total_read))
                if not chunk or not isinstance(chunk, (bytes, bytearray)):
                    break
                chunk_bytes = bytes(chunk)
                chunks.append(chunk_bytes)
                total_read += len(chunk_bytes)
                if deadline is not None and time.monotonic() >= deadline:
                    break
            return b"".join(chunks)[:max_bytes]
        except Exception:
            return b"".join(chunks)[:max_bytes]

    @staticmethod
    def _read_stream_until_ack(resp, sink, deadline=None, until_done=False):
        """Read SSE chunks until a valid conversation_id frame (or [DONE] when until_done=True) is confirmed."""
        buf = b""
        enc = (getattr(resp, "headers", None) or {}).get("Content-Encoding", "")
        enc = enc.lower() if isinstance(enc, str) else ""
        decompressor = None
        if enc == "gzip":
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif enc == "deflate":
            decompressor = zlib.decompressobj()
        while True:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout("total response deadline exceeded")
                fp = getattr(resp, "fp", None)
                raw = getattr(fp, "raw", None)
                sock = getattr(raw, "_sock", None)
                if sock is not None:
                    sock.settimeout(remaining)
            reader = getattr(resp, "read1", None)
            chunk = (reader or resp.read)(8192)
            if not chunk:
                return False
            sink.append(chunk)
            if decompressor is not None:
                try:
                    buf += decompressor.decompress(chunk)
                except zlib.error:
                    if enc == "deflate":
                        try:
                            decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                            buf += decompressor.decompress(b"".join(sink))
                        except zlib.error:
                            decompressor = None
                            buf += chunk
                    else:
                        decompressor = None
                        buf += chunk
            else:
                buf += chunk
            if until_done:
                if re.search(rb"(?:^|\r?\n)data:\s*\[DONE\][ \t]*(?:\r?\n|$)", buf):
                    return True
            elif b'"conversation_id"' in buf:
                if re.search(rb'"conversation_id"\s*:\s*"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"', buf, re.IGNORECASE):
                    return True
    @staticmethod
    def _read_stream(resp, sink, deadline=None):
        """分块读到 EOF，边读边把字节追加进 sink。

        为什么不用 `resp.read()`：一次性读到底，中途 socket 超时抛出时异常对象里没有
        已读到的字节——已收内容全部白丢（xhttp 层也无法回捞）。分块读保证已经返回的
        chunk 都留在 sink 里，可以落盘保全。

        `IncompleteRead` 的处理：异常携带的 `e.partial`（本次没读完整的那一块）由本函数
        追加进 sink 后原样 re-raise，所以调用方（req()）直接拿 sink 落盘即可，**不得再
        追加一次**，否则同一段字节会出现两遍。

        注意：这里只覆盖 `read()` 阶段抛出的截断；若 `open()` / `__enter__` 阶段就抛
        `IncompleteRead`，此时 sink 还是空的，本函数无从保全。stdlib 的 chunked 解码错误
        都在 `read()` 内抛出，因此该分支现实不可达，无需额外处理。
        """
        while True:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout("total response deadline exceeded")
                fp = getattr(resp, "fp", None)
                raw = getattr(fp, "raw", None)
                sock = getattr(raw, "_sock", None)
                if sock is not None:
                    sock.settimeout(remaining)
            try:
                reader = getattr(resp, "read1", None) if deadline is not None else None
                chunk = (reader or resp.read)(16384)
            except http.client.IncompleteRead as e:
                part = getattr(e, "partial", b"") or b""
                if part:
                    sink.append(part)
                raise
            if not chunk:
                remaining_length = getattr(resp, "length", None)
                if deadline is not None and remaining_length:
                    raise http.client.IncompleteRead(b"", remaining_length)
                return
            sink.append(chunk)
    def _save_partial(self, data):
        """把已收到的原始字节落盘（不经过文本层，保持可再次解析）。"""
        d = os.path.join(self.base_dir, "timeouts")
        base = "partial-%s-%s-%d" % (self.account, datetime.now().strftime("%Y%m%d-%H%M%S"),
                                     os.getpid())
        for seq in range(0, 100):
            name = base + ("" if seq == 0 else "-%d" % seq) + ".txt"
            path = os.path.join(d, name)
            if os.path.exists(path):
                continue
            try:
                _atomic_write_bytes(path, data)
                return path
            except OSError as e:
                print("WARN: 部分内容落盘失败（%s）" % e, flush=True)
                return None
        return None
    def _timeout_result(self, sink, t0, budget, why):
        """超时统一收敛点：可机读标记 + 部分内容保全，绝不静默丢字节。

        标记格式固定（事后统计只认这两行）：
          TIMEOUT_PARTIAL after Ns, M bytes buffered, saved to <path>
          TIMEOUT_EMPTY after Ns
        有部分内容时按 200 返回，让既有链路照常解析/对账——最终仍会落到
        「FAIL: 回复完整性未证明」，标记只加在前面，判定口径不放宽。
        """
        elapsed = time.time() - t0
        self.last_truncated = True
        self.last_headers = {}
        self.quota = {}
        self.last_body = ""
        if not sink:
            self.last_status = 0
            print("TIMEOUT_EMPTY after %.0fs" % elapsed, flush=True)
            print("WARN: 超时边界 %ss（%s）——零字节返回，按连接层失败处理"
                  % (budget, why), flush=True)
            return 0, "TIMEOUT_EMPTY after %.0fs" % elapsed
        return self._partial_result(b"".join(sink), t0, why,
                                    marker="TIMEOUT_PARTIAL", budget=budget)
    def _partial_result(self, data, t0, why, marker="PARTIAL", budget=None):
        """部分内容的统一出口：落盘 + 打标记 + 按 200 交回既有解析链路。"""
        elapsed = time.time() - t0
        self.last_truncated = True
        self.last_headers = {}
        self.quota = {}
        path = self._save_partial(data) if data else None
        self.last_partial_path = path
        self.last_partial_bytes = len(data) if data else 0
        if path:
            print("%s after %.0fs, %d bytes buffered, saved to %s"
                  % (marker, elapsed, len(data), path), flush=True)
        else:
            print("%s after %.0fs, %d bytes buffered, saved to <FAILED>"
                  % (marker, elapsed, len(data)), flush=True)
        if budget is not None:
            print("WARN: 超时边界 %ss（%s）——按已收内容解析，完整性仍由后续对账判定"
                  % (budget, why), flush=True)
        else:
            print("WARN: 响应流被截断（%s）——按已收内容解析，稍后用 GET 补全文" % why,
                  flush=True)
        self.last_status = 200
        text = data.decode("utf-8", "replace")
        self.last_body = text
        return 200, text
    @staticmethod
    def tail_from_mapping(raw_body):
        """取最新消息的 node id（作 parent_message_id）。

        降级姿态（第二十六轮审查口径）：这是**尾部确认**，不是内容提取。
        mapping 有任何畸形（node/message 形状不对、时间戳不可用）就整体返回
        None——不能把「不完整 mapping 里最新的那条」当成**已确认的真实尾部**
        去续接对话，否则续接的父节点可能是错的。
        """
        try:
            data = json.loads(raw_body)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        mapping = data.get("mapping")
        if not isinstance(mapping, dict):
            return None
        best_id, best_t = None, 0.0
        for nid, node in mapping.items():
            if not isinstance(node, dict):
                return None
            m = node.get("message")
            if m is None:
                continue                     # 非消息节点——正常
            if not isinstance(m, dict):
                return None
            ok, t = _as_ctime(m.get("create_time"))
            if not ok:
                return None                 # 时间不可用 → 尾部不可信
            if t > best_t:
                best_t, best_id = t, nid
        return best_id
    def cached_tail(self, conv_id):
        p = os.path.join(self.base_dir, "conv-api", id8(conv_id) + ".json")
        if not os.path.exists(p):
            return None
        try:
            with open(p, encoding="utf-8") as f:
                return self.tail_from_mapping(f.read())
        except Exception:
            return None
    def live_tail_once(self, conv_id, timeout=90):
        """Fetch one conversation snapshot without retry or backoff."""
        status, body = self.req(
            "GET",
            API_BASE + "/backend-api/conversation/" + conv_id,
            timeout=_cap_timeout(timeout),
            total_timeout=_cap_timeout(timeout),
        )
        if status == 200:
            # The MCP adapter scans the raw mapping once; do not parse it twice.
            return None, body, status, None
        return None, None, status, body
    def live_tail(self, conv_id, tries=2):
        for attempt in range(tries):
            st, body = self.req("GET", API_BASE + "/backend-api/conversation/" + conv_id,
                                timeout=_cap_timeout(90))
            if st == 200:
                return self.tail_from_mapping(body), body
            kind = self.classify_failure(st, body)
            print("GET %s -> %s (try %d, 定性=%s)" % (id8(conv_id), st, attempt + 1, kind), flush=True)
            if attempt + 1 < tries:
                if kind == "proxy":
                    self.repair_proxy()   # 修代理，不盲等
                    time.sleep(3)
                elif kind == "ratelimit":
                    time.sleep(self._retry_after(90, body))  # 按返回体真实时限
                else:
                    time.sleep(self._retry_after(20, body))
        return None, None
    def list_conversations(self, page_size=28, max_pages=100, *, timeout=90, total_timeout=None, connect_timeout=None, read_timeout=None, deadline_monotonic=None, min_updated_epoch=None, lease_guard=None):
        """Fetch visible conversation metadata for this authenticated identity."""
        assert 1 <= page_size <= 100 and 1 <= max_pages <= 1000
        from urllib.parse import urlencode
        min_ep = parse_utc_epoch(min_updated_epoch) if min_updated_epoch is not None else None

        conversations, seen = [], set()
        for page in range(max_pages):
            remaining = None
            if deadline_monotonic is not None:
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 0:
                    return conversations, 0, "conversation list probe deadline exceeded"
            req_timeout = (
                min(timeout, remaining)
                if remaining is not None and timeout is not None
                else (remaining if remaining is not None else timeout)
            )
            req_total_timeout = (
                min(total_timeout, remaining)
                if remaining is not None and total_timeout is not None
                else (remaining if remaining is not None else total_timeout)
            )
            req_connect_timeout = (
                min(connect_timeout, remaining)
                if remaining is not None and connect_timeout is not None
                else connect_timeout
            )
            req_read_timeout = (
                min(read_timeout, remaining)
                if remaining is not None and read_timeout is not None
                else read_timeout
            )
            query = urlencode({"offset": page * page_size, "limit": page_size, "sort": "updated"})
            if lease_guard is not None and not lease_guard():
                return conversations, 0, "stale reconciliation fencing token"
            status, body = self.req(
                "GET", API_BASE + "/backend-api/conversations?" + query,
                timeout=req_timeout, total_timeout=req_total_timeout,
                connect_timeout=req_connect_timeout, read_timeout=req_read_timeout,
            )
            if lease_guard is not None and not lease_guard():
                return conversations, 0, "stale reconciliation fencing token"
            if status != 200:
                return conversations, status, body
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                return conversations, status, "invalid JSON in conversation list"
            if isinstance(payload, list):
                items = payload
            elif isinstance(payload, dict):
                items = payload.get("items", payload.get("conversations", []))
            else:
                return conversations, status, "unrecognized conversation list response"
            if not isinstance(items, list):
                return conversations, status, "unrecognized conversation list response"
            fresh = 0
            page_max_epoch = None
            for item in items:
                if not isinstance(item, dict):
                    continue
                cid = item.get("id") or item.get("conversation_id")
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                upd_raw = item.get("update_time") or item.get("updated_at") or item.get("create_time")
                if min_ep is not None:
                    # Only trust update_time/updated_at for early-stop (never create_time),
                    # and stop only when the page's MAX timestamp is older than min_ep
                    # so pinned/out-of-order old items never truncate page 1.
                    sort_raw = item.get("update_time") or item.get("updated_at")
                    upd_ep = parse_utc_epoch(sort_raw)
                    if upd_ep is not None and (page_max_epoch is None or upd_ep > page_max_epoch):
                        page_max_epoch = upd_ep
                conversations.append({
                    "account": self.account,
                    "id": cid,
                    "title": item.get("title") or "",
                    "updated": upd_raw,
                })
                fresh += 1
            if not items or fresh == 0 or len(items) < page_size:
                return conversations, status, ""
            if min_ep is not None and page_max_epoch is not None and page_max_epoch < min_ep:
                return conversations, status, ""
        return conversations, 200, "page limit reached; result may be incomplete"
