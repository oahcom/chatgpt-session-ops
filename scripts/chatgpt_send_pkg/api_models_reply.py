_THINKING_MODEL_CACHE_THREAD_LOCK = threading.Lock()
_DEFAULT_MODEL_CACHE_TTL_SEC = 86400.0
_MAX_MODEL_CACHE_TTL_SEC = 604800.0


def _thinking_model_disk_cache_path():
    try:
        base_dir = os.path.dirname(os.path.abspath(os.fspath(ROTATION_FILE)))
    except Exception:
        return None
    return os.path.join(base_dir, "thinking-model-cache.json")


def _thinking_model_cache_ttl():
    raw = os.environ.get("CHATGPT_MODEL_CACHE_TTL_SEC", "86400")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_MODEL_CACHE_TTL_SEC
    if not math.isfinite(val):
        return _DEFAULT_MODEL_CACHE_TTL_SEC
    if val <= 0:
        return 0.0
    return min(val, _MAX_MODEL_CACHE_TTL_SEC)


def _is_valid_cache_entry(entry, now, ttl):
    if not isinstance(entry, dict):
        return False
    slug = entry.get("slug")
    ts = entry.get("ts")
    return (
        isinstance(slug, str)
        and "-t-" in slug
        and isinstance(ts, (int, float))
        and not isinstance(ts, bool)
        and math.isfinite(ts)
        and ts <= now + 300.0
        and (now - ts) < ttl
    )


def _update_thinking_model_disk_cache(mutator, *, prune_ttl=None):
    """Thread-safe and process-safe Read-Modify-Write atomic update for thinking-model disk cache."""
    path = _thinking_model_disk_cache_path()
    if not path:
        return
    parent = os.path.dirname(path)
    lock_path = path + ".lock"
    with _THINKING_MODEL_CACHE_THREAD_LOCK:
        lock_fd = None
        try:
            os.makedirs(parent, exist_ok=True)
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            if os.name == "posix":
                import fcntl as _fcntl
                _fcntl.flock(lock_fd, _fcntl.LOCK_EX)
            data = {}
            corrupt = False
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data = loaded
                    else:
                        corrupt = True
                except Exception as exc:
                    corrupt = True
                    print("WARN: thinking-model cache unreadable, resetting (%s)" % type(exc).__name__, flush=True)
            if prune_ttl is not None and prune_ttl > 0 and data:
                now = time.time()
                data = {k: v for k, v in data.items() if _is_valid_cache_entry(v, now, prune_ttl)}
            changed = mutator(data)
            if not changed and not corrupt:
                return
            tmp = "%s.tmp.%d.%s" % (path, os.getpid(), uuid.uuid4().hex)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            os.replace(tmp, path)
        except Exception as exc:
            print("WARN: thinking-model cache update skipped (%s)" % type(exc).__name__, flush=True)
        finally:
            if lock_fd is not None:
                try:
                    if os.name == "posix":
                        import fcntl as _fcntl
                        _fcntl.flock(lock_fd, _fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass


def _load_thinking_model_disk_cache(account, preferred):
    if not isinstance(account, str) or not account.strip():
        return None
    ttl = _thinking_model_cache_ttl()
    if ttl <= 0:
        return None
    path = _thinking_model_disk_cache_path()
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        entry = data.get("%s|%s" % (account, preferred))
        if _is_valid_cache_entry(entry, time.time(), ttl):
            return entry["slug"]
    except Exception as exc:
        print("WARN: thinking-model cache read failed (%s)" % type(exc).__name__, flush=True)
        return None
    return None


def _save_thinking_model_disk_cache(account, preferred, slug):
    if not isinstance(account, str) or not account.strip():
        return
    ttl = _thinking_model_cache_ttl()
    if ttl <= 0 or not isinstance(slug, str) or "-t-" not in slug:
        return
    cache_key = "%s|%s" % (account, preferred)

    def _mutate(data):
        data[cache_key] = {"slug": slug, "ts": time.time()}
        return True

    _update_thinking_model_disk_cache(_mutate, prune_ttl=ttl)


def invalidate_thinking_model_cache(account):
    """Evict memory and disk cached thinking-model entries for an account."""
    if not isinstance(account, str) or not account.strip():
        return
    with _THINKING_MODEL_CACHE_THREAD_LOCK:
        for k in [k for k in list(_THINKING_MODEL_CACHE.keys()) if isinstance(k, tuple) and k and k[0] == account]:
            _THINKING_MODEL_CACHE.pop(k, None)
    prefix = "%s|" % account

    def _mutate(data):
        removed = [k for k in list(data.keys()) if isinstance(k, str) and k.startswith(prefix)]
        for k in removed:
            data.pop(k, None)
        return bool(removed)

    _update_thinking_model_disk_cache(_mutate)


# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

class ChatGPTAPIModelsReplyMixin:
    def requirements(self):
        """Fetch the sentinel token without erasing the preflight failure.

        The public two-tuple stays compatible with install_mcp.py and existing
        callers. ``last_requirements_failure`` carries a bounded classification
        for the send/rotation layer; synthetic 502 denotes an invalid 200 body,
        not an upstream HTTP status.
        """
        self.last_requirements_failure = None
        st, body = self.req("POST", API_BASE + "/backend-api/sentinel/chat-requirements",
                            {"p": None, "generator": "chat_requirements_cache_key", "proofofwork": None})
        if st != 200:
            self.last_requirements_failure = {
                "status": st if isinstance(st, int) and not isinstance(st, bool) else 0,
                "kind": "http_status",
            }
            return None, None
        try:
            d = json.loads(body)
        except json.JSONDecodeError:
            print("WARN: chat-requirements 返回非 JSON：%r" % (body[:200],), flush=True)
            self.last_requirements_failure = {"status": 502, "kind": "invalid_json"}
            return None, None
        if not isinstance(d, dict):
            # F-12：形状不对（null/数组）→ 按上游协议失败处理，不能伪装成 HTTP 200。
            print("WARN: chat-requirements 返回的不是对象：%r" % (body[:200],), flush=True)
            self.last_requirements_failure = {"status": 502, "kind": "invalid_shape"}
            return None, None
        token = d.get("token")
        if not isinstance(token, str) or not token.strip():
            self.last_requirements_failure = {"status": 502, "kind": "missing_token"}
            return None, None
        challenge = d.get("proofofwork")
        if not isinstance(challenge, dict):
            self.last_requirements_failure = {"status": 502, "kind": "invalid_pow_challenge"}
            return None, None
        seed = challenge.get("seed")
        difficulty = challenge.get("difficulty")
        # Never synthesize a proof from absent challenge fields. In particular,
        # pow_solver.solve(seed, "") accepts the first candidate because the
        # empty hash prefix compares equal to the empty difficulty string.
        if (
            not isinstance(seed, str) or not seed.strip()
            or not isinstance(difficulty, str)
            or not difficulty.strip()
            or len(difficulty) > 8
            or any(ch not in "0123456789abcdefABCDEF" for ch in difficulty)
        ):
            self.last_requirements_failure = {"status": 502, "kind": "invalid_pow_challenge"}
            return None, None
        # The solver compares hexadecimal prefixes lexicographically; normalize
        # accepted uppercase hex so equivalent challenges have identical semantics.
        difficulty = difficulty.lower()
        proof = solve(seed, difficulty)
        if not isinstance(proof, str) or not proof.strip():
            self.last_requirements_failure = {"status": 502, "kind": "pow_solver_failed"}
            return None, None
        return token, proof
    def send(
        self, conv_id, text, parent_message_id, req_token, proof,
        timeout=420, model=None, user_message_id=None, on_submitted=None,
        return_after_submitted=False,
    ):
        user_message_id = user_message_id or str(uuid.uuid4())
        try:
            parsed_user_message_id = uuid.UUID(user_message_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("user_message_id must be a canonical UUIDv4") from exc
        if parsed_user_message_id.version != 4 or str(parsed_user_message_id) != user_message_id:
            raise ValueError("user_message_id must be a canonical UUIDv4")
        self.last_user_message_id = user_message_id
        body = {
            "action": "next",
            "messages": [{"id": user_message_id, "author": {"role": "user"},
                          "content": {"content_type": "text", "parts": [text]},
                          "metadata": {}}],
            "model": model or "auto",
            "timezone_offset_min": 480,
            "suggestions": [],
            "history_and_training_disabled": False,
            "conversation_mode_kind": "primary_assistant",
            "force_paragen": False,
            "force_rate_limit": False,
            "reset_rate_limits": False,
            "websocket_request_id": str(uuid.uuid4()),
        }
        if conv_id:  # 空 = 开新会话（Owner 模式）；非空必须带上，否则静默落新会话
            body["conversation_id"] = conv_id
        if parent_message_id:  # 可选：GET 限速时省略，落点仍由 SSE 首事件唯一 id 校验
            body["parent_message_id"] = parent_message_id
        # Default to UNKNOWN before touching the network. A socket exception
        # after the request write cannot prove that ChatGPT did not accept it.
        self.last_send_certainty = "UNKNOWN"
        def accepted_at_headers(status, headers):
            if 200 <= status < 300:
                self.last_send_certainty = "SUBMITTED"
                if callable(on_submitted):
                    on_submitted(user_message_id, status, headers)

        request_kwargs = {"timeout": timeout}
        if callable(on_submitted):
            request_kwargs["on_response_headers"] = accepted_at_headers
            request_kwargs["return_after_headers"] = bool(return_after_submitted)
            if return_after_submitted and getattr(self, "_defer_sse_drain", False):
                request_kwargs["defer_sse_drain"] = True
        status, response = self.req(
            "POST", API_BASE + "/backend-api/conversation", body, {
                "OpenAI-Sentinel-Chat-Requirements-Token": req_token,
                "OpenAI-Sentinel-Proof-Token": proof,
            }, **request_kwargs
        )
        if 200 <= status < 300:
            self.last_send_certainty = "SUBMITTED"
        elif status == 429:
            # Conversation POST HTTP 429 lacks a server-side idempotency key;
            # preserve UNKNOWN certainty so callers never replay across accounts
            # without deterministic zero-side-effect proof, while still exposing
            # bounded Retry-After for cooldown persistence and cursor advance.
            self.last_send_certainty = "UNKNOWN"
            self.last_failure_stage, self.last_failure_submitted, self.last_failure_status = "conversation_post", None, 429
            try:
                fn = getattr(self, "_retry_after", None)
                val = float(fn(COOLDOWN_429, response)) if callable(fn) else None
            except (AttributeError, TypeError, ValueError, OverflowError):
                val = _as_float((getattr(self, "last_headers", None) or {}).get("retry-after"), None)
            self.last_failure_retry_after = float(max(5, min(val, 3600))) if val and math.isfinite(val) and val > 0 else None
        elif status in (400, 401, 403, 404, 413, 422):
            self.last_send_certainty = "NOT_SUBMITTED"
            if status in (400, 403, 404, 422):
                resp_text = response if isinstance(response, str) else (
                    json.dumps(response, ensure_ascii=False) if isinstance(response, dict) else ""
                )
                low = resp_text.lower()
                if any(tok in low for tok in ("model", "slug", "entitlement")):
                    invalidate_thinking_model_cache(getattr(self, "account", None))
        return status, response
    @staticmethod
    def resolve_thinking_model(api, cache=None):
        """解析强制思考模式所需的 model slug。

        成功：返回包含 -t- 的模型 slug。
        失败：抛 ThinkingModelUnavailable，携带明确原因分类。

        重要：
        - 401 不得折叠成 auto。
        - 非 200 不得折叠成 auto。
        - 畸形模型清单不得折叠成 auto。
        - 正常清单没有 -t- 变体不得折叠成 auto。
        - 只有成功解析的模型才进入 cache。
        """

        use_disk_cache = cache is None
        if cache is None:
            cache = _THINKING_MODEL_CACHE

        account = getattr(api, "account", "unknown")
        explicit = os.environ.get("CHATGPT_MODEL") or ""

        # 优先 slug 先解析：非法配置必须在任何请求之前就炸，不能等拿到清单才发现。
        preferred, preferred_source = _preferred_thinking_slug()

        # 显式模型配置与优先 slug 都参与 cache key，避免切换 CHATGPT_MODEL 或
        # 改 CHATGPT_PREFERRED_THINKING 后错误复用之前选定的模型。
        key = (account, explicit, preferred)

        if key in cache:
            return cache[key]
        if use_disk_cache and not explicit:
            disk_slug = _load_thinking_model_disk_cache(account, preferred)
            if disk_slug:
                cache[key] = disk_slug
                return disk_slug

        def unavailable(reason_code, detail):
            raise ThinkingModelUnavailable(
                reason_code=reason_code,
                account=account,
                detail=detail,
            )

        # 用户显式指定模型时不请求模型清单，但仍然强制检查 -t-。
        if explicit:
            if "-t-" not in explicit:
                unavailable(
                    "THINKING_MODEL_UNAVAILABLE",
                    "CHATGPT_MODEL=%r 不是思考模型 slug" % explicit,
                )

            cache[key] = explicit
            print("thinking model: %s（显式指定）" % explicit, flush=True)
            return explicit

        # 请求模型清单。
        try:
            status, body = api.req(
                "GET",
                API_BASE + "/backend-api/models",
            )
        except Exception as e:
            unavailable(
                "MODEL_ENDPOINT_UNAVAILABLE",
                "请求 /backend-api/models 异常：%s: %s"
                % (type(e).__name__, e),
            )

        # 必须保留 HTTP 状态码，不能在这里退化成 auto。
        if status == 401:
            unavailable(
                "AUTH_INVALID",
                "/backend-api/models 返回 HTTP 401，认证失效",
            )

        if status != 200:
            unavailable(
                "MODEL_ENDPOINT_UNAVAILABLE",
                "/backend-api/models 返回 HTTP %s" % status,
            )

        # HTTP 200 但无法解析 JSON：端点响应不可用。
        try:
            data = json.loads(body)
        except Exception as e:
            unavailable(
                "MODEL_ENDPOINT_UNAVAILABLE",
                "模型清单 JSON 解析失败：%s" % e,
            )

        if not isinstance(data, dict):
            unavailable(
                "MODEL_ENDPOINT_UNAVAILABLE",
                "模型清单顶层不是 JSON object",
            )

        raw_models = data.get("models")

        if not isinstance(raw_models, list):
            unavailable(
                "MODEL_ENDPOINT_UNAVAILABLE",
                "模型清单 models 字段缺失或不是数组",
            )

        models = [_as_dict(item) for item in raw_models]

        default = data.get("default_model_slug")
        if not isinstance(default, str):
            default = "auto"

        by_slug = {
            model.get("slug"): model
            for model in models
            if isinstance(model.get("slug"), str)
        }

        chosen = ""

        # 优先级 0：清单里存在优先 slug 时默认选它。
        # 优先 slug 来自 CHATGPT_PREFERRED_THINKING，未设置时是默认值。
        if preferred in by_slug:
            chosen = preferred
            print(
                "thinking model: 优先命中 %s（source=%s）"
                % (preferred, preferred_source),
                flush=True,
            )
        else:
            # 不能静默：优先候选缺失必须留下可 grep 的诊断，否则日志看起来
            # 和“优先模型生效”一模一样。
            print(
                "thinking model: 优先候选 %s 不在清单里（source=%s），按后备顺序解析"
                % (preferred, preferred_source),
                flush=True,
            )

        # 优先级 1：默认模型本身就是思考模型。
        if not chosen and "-t-" in default:
            chosen = default

        elif not chosen:
            # 优先级 2：同标题的 -t- 变体。
            want_title = _as_dict(by_slug.get(default)).get("title")

            for model in models:
                slug = model.get("slug") or ""

                if (
                    "-t-" in slug
                    and want_title
                    and model.get("title") == want_title
                ):
                    chosen = slug
                    break

            # 优先级 3：任意大窗口思考模型。
            if not chosen:
                for model in models:
                    slug = model.get("slug") or ""
                    max_tokens = model.get("max_tokens")

                    if (
                        not isinstance(max_tokens, (int, float))
                        or isinstance(max_tokens, bool)
                    ):
                        continue

                    if "-t-" in slug and max_tokens > 100000:
                        chosen = slug
                        break

        # HTTP 200 + 合法清单，但没有任何可用思考模型。
        if not chosen:
            unavailable(
                "THINKING_MODEL_UNAVAILABLE",
                "模型清单正常，但没有可用的 -t- 思考模型",
            )

        # 只有成功结果可以缓存。
        cache[key] = chosen
        if use_disk_cache and not explicit:
            _save_thinking_model_disk_cache(account, preferred, chosen)

        print(
            "thinking model: %s（默认 %s）" % (chosen, default),
            flush=True,
        )

        return chosen
    @staticmethod
    def extract_reply_sse(raw_text):
        return _scan_sse(raw_text)[0]
    @staticmethod
    def extract_reply_sse_checked(raw_text):
        """返回 (text, complete, detail)。

        complete=False 表示「这是部分流」：出现过畸形事件，或流没有以 [DONE]
        收尾。坏事件只跳过、不影响后续事件，但**必须被记下来**——否则部分流
        会被当成完整回复落盘（第二十六轮审查口径）。
        """
        return _scan_sse(raw_text)
    @staticmethod
    def harvest_mapping(raw_body):
        return _scan_mapping(raw_body)[0]
    @staticmethod
    def harvest_mapping_checked(raw_body):
        """返回 (text, complete)。complete=False = mapping 有畸形，采到的是尽力而为。"""
        rows, complete = _scan_mapping(raw_body)
        for _, role, text in reversed(rows):
            if role == "assistant":
                return text, complete
        return "", complete
    @staticmethod
    def harvest_transcript(raw_body):
        """按时间顺序返回整段对话 [(role, text), ...]，用于匿名会话留存。"""
        rows, _complete = _scan_mapping(raw_body)
        return [(role, text) for _, role, text in rows]
    @staticmethod
    def harvest_transcript_checked(raw_body):
        """返回 (rows, complete)。complete=False = 留存不完整，必须能识别。"""
        rows, complete = _scan_mapping(raw_body)
        return [(role, text) for _, role, text in rows], complete
    def save_reply(self, conv_id, pfile, text, *, archive_key=None):
        """落盘回复全文。默认不截断（旧版静默只留末尾 2 万字，等于丢结论）。

        需要控制体积时设 CHATGPT_REPLY_MAX_CHARS（>0 才生效，保留开头并在头部注明）。
        """
        self._last_reply_text = text or ""   # ""=明确空回复；None=从未捕获（R373-05）
        if not text:
            return None
        replies_dir = os.path.join(self.base_dir, "replies")
        secure_directory_open = (
            hasattr(os, "O_NOFOLLOW")
            and hasattr(os, "O_DIRECTORY")
            and hasattr(os, "O_NONBLOCK")
            and hasattr(os, "fchmod")
            and os.open in getattr(os, "supports_dir_fd", set())
        )
        if getattr(self, "_require_secure_reply_archive", False) and not secure_directory_open:
            raise OSError("WorkItem evidence requires dir_fd/O_NOFOLLOW reply archive support")
        # Do not create even the archive directory until secure WorkItem
        # capability has been established. Ordinary sends keep the fallback.
        os.makedirs(replies_dir, mode=0o700, exist_ok=True)
        directory_fd = None
        if secure_directory_open:
            directory_fd = os.open(
                replies_dir,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            )
            try:
                directory_stat = os.fstat(directory_fd)
                expected_uid = os.geteuid() if hasattr(os, "geteuid") else directory_stat.st_uid
                if not stat.S_ISDIR(directory_stat.st_mode) or directory_stat.st_uid != expected_uid:
                    raise OSError("reply archive directory has unexpected type or owner")
                os.fchmod(directory_fd, 0o700)
                os.fsync(directory_fd)
            except BaseException:
                os.close(directory_fd)
                raise
        short = id8(conv_id)
        body, note = text, ""
        # Evidence archives must preserve the complete verified reply. A
        # deterministic archive_key is used by crash-recoverable session.create;
        # ordinary interactive archives retain the configurable truncation.
        try:
            limit = 0 if archive_key is not None else int(os.environ.get("CHATGPT_REPLY_MAX_CHARS") or 0)
        except ValueError:
            limit = 0  # 变量写错不该让整次收割白跑
        if limit > 0 and len(text) > limit:
            body = text[:limit]
            note = "\n> 已按 CHATGPT_REPLY_MAX_CHARS=%d 截断，原文 %d 字符\n" % (limit, len(text))
        archive_text = "# reply for %s (prompt %s)\n%s\n%s\n" % (short, pfile, note, body)
        if archive_key is not None and len(archive_text.encode("utf-8")) > 32 * 1024 * 1024:
            raise OSError("deterministic evidence archive exceeds the 32 MiB evidence limit")
        try:
            if archive_key is not None:
                if (
                    not isinstance(archive_key, str)
                    or not re.fullmatch(r"[0-9a-f]{32}", archive_key)
                    or directory_fd is None
                ):
                    raise OSError("deterministic evidence archive requires a canonical key and secure dir_fd support")
                filename = "reply-%s-create-%s.md" % (short, archive_key)
                rel = "replies/" + filename
                path = os.path.join(replies_dir, filename)
                created_fd = None
                try:
                    try:
                        created_identity, created_fd = _atomic_create_exclusive_at(
                            directory_fd, filename, archive_text
                        )
                    except FileExistsError:
                        # A prior process may have created this exact per-Job
                        # archive and crashed before committing its receipt. Reuse
                        # it only if its bytes and filesystem identity are exact.
                        current_directory_stat = os.stat(replies_dir, follow_symlinks=False)
                        opened_directory_stat = os.fstat(directory_fd)
                        if (
                            not stat.S_ISDIR(current_directory_stat.st_mode)
                            or (current_directory_stat.st_dev, current_directory_stat.st_ino)
                            != (opened_directory_stat.st_dev, opened_directory_stat.st_ino)
                        ):
                            raise OSError("reply archive directory changed before deterministic reuse")
                        archive_fd = os.open(
                            filename,
                            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                            dir_fd=directory_fd,
                        )
                        try:
                            archive_stat = os.fstat(archive_fd)
                            expected_uid = os.geteuid() if hasattr(os, "geteuid") else archive_stat.st_uid
                            if (
                                not stat.S_ISREG(archive_stat.st_mode)
                                or archive_stat.st_uid != expected_uid
                                or archive_stat.st_nlink != 1
                                or stat.S_IMODE(archive_stat.st_mode) != 0o600
                                or archive_stat.st_size != len(archive_text.encode("utf-8"))
                            ):
                                raise OSError("existing deterministic reply archive has unsafe metadata")
                            existing = bytearray()
                            while len(existing) <= 32 * 1024 * 1024:
                                chunk = os.read(archive_fd, min(1024 * 1024, 32 * 1024 * 1024 + 1 - len(existing)))
                                if not chunk:
                                    break
                                existing.extend(chunk)
                            if bytes(existing) != archive_text.encode("utf-8"):
                                raise OSError("existing deterministic reply archive does not match verified evidence")
                        finally:
                            os.close(archive_fd)
                        print("reused verified reply -> %s (%d chars)" % (rel, len(text)), flush=True)
                        return path
                    archive_fd = None
                    try:
                        current_directory_stat = os.stat(replies_dir, follow_symlinks=False)
                        opened_directory_stat = os.fstat(directory_fd)
                        if (
                            not stat.S_ISDIR(current_directory_stat.st_mode)
                            or (current_directory_stat.st_dev, current_directory_stat.st_ino)
                            != (opened_directory_stat.st_dev, opened_directory_stat.st_ino)
                        ):
                            raise OSError("reply archive directory changed during creation")
                        archive_fd = os.open(
                            filename,
                            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                            dir_fd=directory_fd,
                        )
                        archive_stat = os.fstat(archive_fd)
                        expected_uid = os.geteuid() if hasattr(os, "geteuid") else archive_stat.st_uid
                        if (
                            not stat.S_ISREG(archive_stat.st_mode)
                            or archive_stat.st_uid != expected_uid
                            or archive_stat.st_nlink != 1
                            or (archive_stat.st_dev, archive_stat.st_ino) != created_identity
                        ):
                            raise OSError("reply archive has unexpected type, owner, link count, or identity")
                        os.fchmod(archive_fd, 0o600)
                        os.fsync(archive_fd)
                        os.fsync(directory_fd)
                    finally:
                        if archive_fd is not None:
                            os.close(archive_fd)
                finally:
                    if created_fd is not None:
                        os.close(created_fd)
            else:
                timestamp = datetime.now().strftime("%H%M%S")
                seq = 0
                created_fd = None
                try:
                    while True:
                        suffix = "" if seq == 0 else "-%d" % seq
                        filename = "reply-%s-%s%s.md" % (short, timestamp, suffix)
                        rel = "replies/" + filename
                        path = os.path.join(replies_dir, filename)
                        try:
                            if directory_fd is not None:
                                created_identity, created_fd = _atomic_create_exclusive_at(
                                    directory_fd, filename, archive_text
                                )
                            else:
                                _atomic_create_exclusive(path, archive_text)
                                created_identity = None
                            break
                        except FileExistsError:
                            seq += 1
                    if directory_fd is not None:
                        archive_fd = None
                        try:
                            current_directory_stat = os.stat(replies_dir, follow_symlinks=False)
                            opened_directory_stat = os.fstat(directory_fd)
                            if (
                                not stat.S_ISDIR(current_directory_stat.st_mode)
                                or (current_directory_stat.st_dev, current_directory_stat.st_ino)
                                != (opened_directory_stat.st_dev, opened_directory_stat.st_ino)
                            ):
                                raise OSError("reply archive directory changed during creation")
                            archive_fd = os.open(
                                filename,
                                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                                dir_fd=directory_fd,
                            )
                            archive_stat = os.fstat(archive_fd)
                            expected_uid = os.geteuid() if hasattr(os, "geteuid") else archive_stat.st_uid
                            if (
                                not stat.S_ISREG(archive_stat.st_mode)
                                or archive_stat.st_uid != expected_uid
                                or archive_stat.st_nlink != 1
                                or (archive_stat.st_dev, archive_stat.st_ino) != created_identity
                            ):
                                raise OSError(
                                    "reply archive has unexpected type, owner, link count, or identity"
                                )
                            os.fchmod(archive_fd, 0o600)
                            os.fsync(archive_fd)
                            os.fsync(directory_fd)
                        finally:
                            if archive_fd is not None:
                                os.close(archive_fd)
                finally:
                    if created_fd is not None:
                        os.close(created_fd)
    
        finally:
            if directory_fd is not None:
                os.close(directory_fd)
        print("saved reply -> %s (%d chars)" % (rel, len(text)), flush=True)
        return path

class ChatGPTAPI(ChatGPTAPICoreMixin, ChatGPTAPITransportMixin, ChatGPTAPIModelsReplyMixin):
    pass
