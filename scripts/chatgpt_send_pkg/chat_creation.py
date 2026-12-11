# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

def _attempt_create(st, name, prompt_file, attempts, thinking=None, work_item_context=None):
    """用指定身份建会话并记录结果；返回 (status, conv_id)。

    HTTP 413 是本次发送的终止信号，不是账号级故障，
    不增加失败计数，不设置账号冷却。
    """
    global LAST_CREATE_FAILURE
    try:
        api = ChatGPTAPI(account=name)
    except (ValueError, OSError, json.JSONDecodeError) as e:
        def init_fail(s):
            mark_unavailable(s, name, "credentials unavailable: %s" % e)
            s["failures"][name] = s.get("failures", {}).get(name, 0) + 1

        st.update(mutate_rotation(init_fail))
        attempts.append({
            "account": name,
            "status": "INIT_FAIL",
            "detail": str(e),
        })
        print("rotate: %s 凭据不可用，跳过（%s）" % (name, e), flush=True)
        return "INIT_FAIL", None

    try:
        before_post = on_submitted = None
        before_post_called = [False]
        if work_item_context is not None:
            # Allocate the immutable message identity before the POST boundary;
            # callbacks are scoped to the account selected by this rotation step.
            api.last_user_message_id = str(uuid.uuid4())
            api._defer_sse_drain = bool(work_item_context.get("defer_sse_drain"))
            before_callback = work_item_context.get("before_post")
            submitted_callback = work_item_context.get("on_submitted")
            if callable(before_callback):
                before_post = lambda mid: (before_callback(name, mid), before_post_called.__setitem__(0, True))[0]
            if callable(submitted_callback):
                on_submitted = lambda message_id, status, headers: submitted_callback(
                    name, message_id, status, headers
                )
        status, _path, conv = send_prompt(
            api,
            None,
            prompt_file,
            new_chat=True,
            thinking=thinking,
            before_post=before_post,
            on_submitted=on_submitted,
            return_after_submitted=bool(work_item_context and work_item_context.get("return_after_submitted")),
        )

    except ThinkingModelUnavailable as e:
        # 思考模型不可用是账号级失败，不是整个进程的退出信号。
        # 记录账号状态，让 create_chat_rotating 尝试下一个身份。
        status, conv = "THINKING_UNAVAILABLE", None

        reason = "THINKING_UNAVAILABLE[%s]: %s" % (
            e.reason_code,
            e.detail,
        )

        def thinking_failed(s):
            s["failures"][name] = (
                s.get("failures", {}).get(name, 0) + 1
            )
            mark_unavailable(s, name, reason)

        st.update(mutate_rotation(thinking_failed))

        attempts.append({
            "account": name,
            "status": status,
            "reason_code": e.reason_code,
            "detail": e.detail,
        })

        print(
            "rotate: %s 思考模型不可用（%s），切下一身份"
            % (name, e.reason_code),
            flush=True,
        )

        return status, None

    except Exception as e:
        if getattr(api, "last_send_certainty", None) == "NOT_SUBMITTED":
            stage = getattr(api, "last_send_stage", None) or "preflight"
            attempts.append({
                "account": name,
                "status": 0,
                "stage": stage,
                "detail": "failed before conversation POST; request was not submitted",
            })
            print(
                "rotate: %s 阶段 %s 失败，conversation POST 未提交；安全轮转（%s）"
                % (name, stage, type(e).__name__),
                flush=True,
            )
            return 0, None
        # An exception after entering send_prompt does not prove that the
        # remote POST was never accepted. Stop account rotation: another
        # account could create a duplicate remote session for this intent.
        if (
            getattr(e, "status", None) == 429
            or getattr(api, "last_failure_status", None) == 429
        ):
            ttl = getattr(api, "last_failure_retry_after", None)
            if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or not math.isfinite(float(ttl)) or ttl <= 0:
                retry_after = getattr(api, "_retry_after", None)
                try:
                    ttl = float(retry_after(COOLDOWN_429)) if callable(retry_after) else float(COOLDOWN_429)
                except (TypeError, ValueError, OverflowError):
                    ttl = float(COOLDOWN_429)
            if not math.isfinite(float(ttl)) or float(ttl) <= 0:
                ttl = float(COOLDOWN_429)
            cooldown_seconds = int(max(5.0, min(float(ttl), 3600.0)))
            rate_limit_cb = (
                work_item_context.get("on_rate_limited")
                if isinstance(work_item_context, dict) else None
            )
            cb_ok = False
            if callable(rate_limit_cb):
                try:
                    cb_ok = bool(rate_limit_cb(name, float(cooldown_seconds)))
                except Exception:
                    cb_ok = False
            def _post_429_cooldown(s):
                s["failures"][name] = s.get("failures", {}).get(name, 0) + 1
                if not cb_ok:
                    mark_unavailable(s, name, "HTTP 429 限速冷却", cooldown_seconds)
                primary = _rotation_primary()
                if name in primary and s.get("cursor", 0) % len(primary) == primary.index(name):
                    s["cursor"] = (primary.index(name) + 1) % len(primary)
            cooldown_persisted = cb_ok
            try:
                st.update(mutate_rotation(_post_429_cooldown))
                cooldown_persisted = True
            except OSError as persist_exc:
                LAST_CREATE_FAILURE = {
                    "account": name,
                    "stage": getattr(api, "last_failure_stage", None) or "conversation_post",
                    "submitted": None,
                    "status": 429,
                    "cooldown_persisted": cooldown_persisted,
                    "cooldown_seconds": cooldown_seconds,
                    "detail": "%s: %s" % (type(persist_exc).__name__, persist_exc),
                }
                if not cb_ok:
                    attempts.append({
                        "account": name,
                        "status": "COOLDOWN_PERSISTENCE_FAILED",
                        "http_status": 429,
                        "stage": LAST_CREATE_FAILURE["stage"],
                        "cooldown_persisted": False,
                        "detail": LAST_CREATE_FAILURE["detail"],
                    })
                    print(
                        "CRITICAL: %s %s 429 cooldown could not be persisted; stop account rotation"
                        % (name, LAST_CREATE_FAILURE["stage"]),
                        flush=True,
                    )
                    return "COOLDOWN_PERSISTENCE_FAILED", None
            attempts.append({
                "account": name,
                "status": "OUTCOME_UNKNOWN",
                "http_status": 429,
                "stage": getattr(api, "last_failure_stage", None) or "conversation_post",
                "cooldown_persisted": cooldown_persisted,
                "detail": "%s: %s" % (type(e).__name__, e),
            })
            print(
                "rotate: %s conversation POST 返回 HTTP 429（远端副作用未知）；已记录冷却并推进游标，停止本次轮转"
                % name,
                flush=True,
            )
            return "OUTCOME_UNKNOWN", None
        attempts.append({
            "account": name,
            "status": "OUTCOME_UNKNOWN",
            "detail": "%s: %s" % (type(e).__name__, e),
        })
        print(
            "rotate: %s 通道异常，远端副作用未知；停止轮转（%s）" % (name, e),
            flush=True,
        )
        return "OUTCOME_UNKNOWN", None

    failure_stage = getattr(api, "last_failure_stage", None)
    failure_submitted = getattr(api, "last_failure_submitted", None)
    attempt_record = {
        "account": name,
        "status": status,
        "conv_id": conv,
    }
    if failure_stage:
        attempt_record["stage"] = failure_stage
        attempt_record["submitted"] = failure_submitted
    attempts.append(attempt_record)

    rate_limit_callback = (
        work_item_context.get("on_rate_limited")
        if isinstance(work_item_context, dict) else None
    )
    if status == 429 and callable(rate_limit_callback):
        retry_after = getattr(api, "last_failure_retry_after", None)
        try:
            retry_after = float(retry_after)
        except (TypeError, ValueError, OverflowError):
            retry_after = 0.0
        if not math.isfinite(retry_after) or retry_after <= 0:
            retry_after_fn = getattr(api, "_retry_after", None)
            try:
                retry_after = float(
                    retry_after_fn(60) if callable(retry_after_fn) else COOLDOWN_429
                )
            except (TypeError, ValueError, OverflowError):
                retry_after = float(COOLDOWN_429)
        if not math.isfinite(retry_after) or retry_after <= 0:
            retry_after = float(COOLDOWN_429)
        cooldown_seconds = max(5.0, min(retry_after, 3600.0))
        try:
            cooldown_persisted = bool(rate_limit_callback(name, cooldown_seconds))
        except Exception:
            cooldown_persisted = False
        attempts[-1]["cooldown_persisted"] = cooldown_persisted
        if not cooldown_persisted:
            fallback_quarantined = False
            try:
                def _fallback_failed(s):
                    s["failures"][name] = s.get("failures", {}).get(name, 0) + 1
                    mark_unavailable(
                        s, name, "HTTP 429 submit cooldown persistence failed",
                        cooldown_seconds,
                    )
                updated = mutate_rotation(_fallback_failed)
                if isinstance(updated, dict):
                    st.update(updated)
                fallback_quarantined = (
                    isinstance(updated, dict)
                    and bool((updated.get("unavailable") or {}).get(name))
                )
            except OSError:
                fallback_quarantined = False
            LAST_CREATE_FAILURE = {
                "account": name, "stage": failure_stage,
                "submitted": failure_submitted, "status": 429,
                "cooldown_persisted": False,
                "fallback_quarantined": fallback_quarantined,
                "cooldown_seconds": cooldown_seconds,
                "detail": "HTTP 429 submit cooldown persistence failed",
            }
            attempts[-1]["status"] = "COOLDOWN_PERSISTENCE_FAILED"
            attempts[-1]["fallback_quarantined"] = fallback_quarantined
            return "COOLDOWN_PERSISTENCE_FAILED", None

    if failure_stage == "requirements" and status not in (401, 403, 429):
        # This failure happened before /conversation was submitted. It is a
        # shared dependency/proxy failure, not an account-level failure and
        # not an unknown remote side effect. Stop rather than rotate identities.
        print("rotate: %s requirements 阶段依赖失败（status=%s；未提交 POST）" % (name, status), flush=True)
        return "PRE_SUBMIT_DEPENDENCY_UNAVAILABLE", None

    if failure_stage == "requirements" and status == 403:
        # Requirements preflight 403 is an egress-level signal: the current
        # proxy may be geo-blocked even when its TCP/TLS probe succeeds.
        # Cool down this URL so the next account/create attempt can use the
        # next configured candidate. Invalid-PoW failures never reach here.
        failed_proxy = getattr(api, "proxy", "") or ""
        if not failed_proxy:
            try:
                failed_proxy = resolve_proxy_info(account=name).get("url") or ""
            except (SystemExit, ValueError):
                failed_proxy = ""
        if failed_proxy:
            _proxy_mark_cooldown(
                failed_proxy, "REQUIREMENTS_PREFLIGHT_403"
            )
        _invalidate_proxy_cache()
        # L1 decision B: a requirements preflight 403 is an attempted
        # account for this create only. Record the pre-POST failure and let
        # the already-materialized rotation plan advance to its next distinct
        # candidate. Do not inherit conversation-POST 403 cooldown/disable.
        attempts[-1]["failure_kind"] = "REQUIREMENTS_PREFLIGHT_403"
        print(
            "rotate: %s requirements HTTP 403；本次尝试已记录，不设置 POST-403 冷却，切换下一候选身份"
            % name,
            flush=True,
        )
        return 403, None

    if isinstance(conv, ConvRef) and conv.mismatch:
        # HTTP 200 with no unique verified conversation ID is already a
        # possible remote create. Preserve the candidate but stop rotation.
        attempts[-1]["status"] = "OUTCOME_UNKNOWN"
        return "OUTCOME_UNKNOWN", None

    if status == 200:
        return status, conv

    # HTTP 413 terminates this send.
    # It must not modify account failures or cooldown state.
    if status == 413:
        print(
            "rotate: %s 收到 HTTP 413，本次发送终止；不轮换账号、不设置冷却"
            % name,
            flush=True,
        )
        return 413, None

    reason, ttl = None, None

    if status == 401:
        reason = "HTTP 401（认证失效，需重新提取凭据）"
    elif status == 403:
        reason, ttl = "HTTP 403（PoW/风控，冷却后重试）", COOLDOWN_403
    elif status == 429:
        reason = "HTTP 429 限速冷却"
        if failure_stage in ("requirements", "conversation_post", None):
            # Prefer the value captured from the original requirements
            # response. Only legacy adapters without that field are parsed
            # here; the canonical parser owns its existing bounds/defaults.
            ttl = getattr(api, "last_failure_retry_after", None)
            if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or not math.isfinite(float(ttl)) or ttl <= 0:
                retry_after = getattr(api, "_retry_after", None)
                try:
                    ttl = int(retry_after(60 if failure_stage == "requirements" else COOLDOWN_429)) if callable(retry_after) else COOLDOWN_429
                except (TypeError, ValueError, OverflowError):
                    ttl = COOLDOWN_429
            ttl = int(ttl)
        else:
            ttl = COOLDOWN_429
    elif status == 0 and name == "nologin":
        reason, ttl = "匿名浏览器通道不可用（CDP/Turnstile）", 1800
    elif status == 0:
        last_status = getattr(api, "last_status", 0)
        if last_status == 200:
            reason = "requirements response missing token (HTTP 200); conversation POST not submitted"
        else:
            reason = "requirements transport failure before conversation POST (HTTP status unavailable)"
        operator_disabled = set(_as_seq(st.get("operator_disabled")))
        healthy_pool_size = sum(
            1
            for acct in _rotation_primary()
            if acct not in operator_disabled and not is_unavailable(st, acct)
        )
        ttl = compute_account_cooldown(
            status,
            stage=failure_stage,
            healthy_pool_size=healthy_pool_size,
        )
    elif type(status) is int and status >= 500:
        operator_disabled = set(_as_seq(st.get("operator_disabled")))
        healthy_pool_size = sum(
            1
            for acct in _rotation_primary()
            if acct not in operator_disabled and not is_unavailable(st, acct)
        )
        reason, ttl = (
            "HTTP %s requirements unavailable before conversation POST" % status,
            compute_account_cooldown(
                status,
                stage=failure_stage,
                healthy_pool_size=healthy_pool_size,
            ),
        )

    def failed(s):
        s["failures"][name] = s.get("failures", {}).get(name, 0) + 1
        if reason and not (status == 429 and callable(rate_limit_callback)):
            mark_unavailable(s, name, reason, ttl)
        if status == 429:
            primary = _rotation_primary()
            if name in primary and s.get("cursor", 0) % len(primary) == primary.index(name):
                s["cursor"] = (primary.index(name) + 1) % len(primary)

    try:
        st.update(mutate_rotation(failed))
    except OSError as exc:
        if status == 429:
            LAST_CREATE_FAILURE = {
                "account": name,
                "stage": failure_stage or "conversation_post",
                "submitted": None if before_post_called[0] else False,
                "status": 429,
                "cooldown_persisted": False,
                "cooldown_seconds": ttl if isinstance(ttl, (int, float)) else COOLDOWN_429,
                "detail": "%s: %s" % (type(exc).__name__, exc),
            }
            attempts[-1].update({
                "status": "COOLDOWN_PERSISTENCE_FAILED",
                "cooldown_persisted": False,
                "detail": LAST_CREATE_FAILURE["detail"],
            })
            print(
                "CRITICAL: %s %s 429 cooldown could not be persisted; stop account rotation" % (name, LAST_CREATE_FAILURE["stage"]),
                flush=True,
            )
            return "COOLDOWN_PERSISTENCE_FAILED", None
        raise

    if status == 429 and before_post_called[0]:
        attempts[-1]["status"] = "OUTCOME_UNKNOWN"
        return "OUTCOME_UNKNOWN", None

    print(
        "rotate: %s 建会话失败(st=%s)，切下一身份" % (name, status),
        flush=True,
    )
    return status, None
def _mark_success(st, name, conv, prompt_file, attempts):
    def mutate(s):
        s["created"][name] = s.get("created", {}).get(name, 0) + 1
        primary = _rotation_primary()
        if name in primary:
            s["cursor"] = (primary.index(name) + 1) % len(primary)
        else:
            # 兜底不推进游标：登录态恢复后仍按原均分顺序轮转，否则会白跳过一个账号的轮次
            s["fallback_uses"] = s.get("fallback_uses", 0) + 1
        s["unavailable"].pop(name, None)  # 成功即解封（可能之前是 403/429 冷却）
        s["last"] = {"account": name, "conv_id": conv, "prompt": prompt_file, "ts": _now()}

    st.update(mutate_rotation(mutate))  # 锁内重读再改，避免并发丢计数
    record_conv(conv, name, prompt_file)
    print("NEW_CONV %s account=%s" % (conv, name), flush=True)
    print(json.dumps({"result": "ok", "conv_id": conv, "account": name,
                      "attempts": attempts}, ensure_ascii=False), flush=True)
LAST_CREATE_FAILURE = None
def create_chat_rotating(
    prompt_file,
    thinking=None,
    result_out=None,
    *,
    work_item_context=None,
    account=None,
    primary_pool=None,
    record_prompt_file=None,
):
    """登录态优先建会话：动态发现的 acctN 均分轮转；
    仅当全部都 429 才用匿名兜底。

    匿名会话不进任何账号历史（会话列表恒为空），只按 conv_id 短期可读，
    因此只作为限速时的应急产能，不承担需要留存/续接的任务。

    HTTP 413 是单次发送的终止结果，不允许轮换或匿名兜底。
    """
    global LAST_CREATE_FAILURE
    LAST_CREATE_FAILURE = None
    if account == "default":
        account = "acct1"
    if thinking is None:
        thinking_requested = os.environ.get(
            "CHATGPT_THINKING", ""
        ) not in ("", "0", "false", "False")
    else:
        thinking_requested = bool(thinking)

    st = load_rotation()
    if purge_expired(st):
        st = mutate_rotation(purge_expired)

    outcomes, attempts, skipped = {}, [], {}
    result = {
        "outcomes": outcomes,
        "attempts": attempts,
        "skipped": skipped,
        "terminal_cause": None,
        "conversation_id": None,
        "account": None,
        "send_truncated": False,
    }

    def finish(exit_code, terminal_cause=None, conv=None, account=None):
        result["terminal_cause"] = terminal_cause
        result["conversation_id"] = str(getattr(conv, "id", None) or conv or "") or None
        result["account"] = account
        result["send_truncated"] = bool(getattr(conv, "send_truncated", False))
        if result_out is not None:
            result_out.clear()
            result_out.update(result)
        return exit_code

    primary = _rotation_primary(primary_pool=primary_pool)
    operator_disabled = set(_as_seq(st.get("operator_disabled")))

    for name in primary:
        if name in operator_disabled or is_unavailable(st, name):
            reason = (
                "operator_disabled" if name in operator_disabled else
                _as_dict(_as_dict(st.get("unavailable")).get(name)).get("reason", "unavailable")
            )
            skipped[name] = reason
            outcomes[name] = "SKIP:" + reason

    if account not in (None, "auto"):
        if not _is_account_identity(account) or account not in primary:
            raise ValueError("explicit account is not configured with valid credentials")
        plan = [account] if account not in operator_disabled and not is_unavailable(st, account) else []
    else:
        plan = [a for a in rotation_plan(st, primary_pool=primary) if a not in skipped]

    print(
        "rotation plan: %s (cursor=%s)%s" % (
            " -> ".join(plan) or "(无可用登录态)",
            st["cursor"],
            "；跳过 " + json.dumps(skipped, ensure_ascii=False)
            if skipped else "",
        ),
        flush=True,
    )

    for idx, name in enumerate(plan):
        try:
            if work_item_context is None:
                status, conv = _attempt_create(
                    st, name, prompt_file, attempts, thinking_requested
                )
            else:
                status, conv = _attempt_create(
                    st, name, prompt_file, attempts, thinking_requested, work_item_context=work_item_context
                )
        except LockTimeout as exc:
            if idx + 1 < len(plan):
                print(
                    "rotate: %s 提交锁忙，跳过并尝试下一账号（%s）" % (name, exc),
                    flush=True,
                )
                outcomes[name] = "LOCK_BUSY"
                attempts.append({
                    "account": name,
                    "status": "LOCK_BUSY",
                    "detail": str(exc),
                })
                continue
            raise
        outcomes[name] = status

        if status == "COOLDOWN_PERSISTENCE_FAILED":
            print(
                json.dumps(
                    {
                        "result": "failed",
                        "terminal": True,
                        "terminal_cause": "COOLDOWN_PERSISTENCE_FAILED",
                        "remote_post_submitted": bool(
                            (LAST_CREATE_FAILURE or {}).get("submitted", False)
                        ),
                        "attempts": attempts,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return finish(5, "COOLDOWN_PERSISTENCE_FAILED", account=name)

        if status == "PRE_SUBMIT_DEPENDENCY_UNAVAILABLE":
            print(
                json.dumps(
                    {
                        "result": "failed",
                        "terminal": True,
                        "terminal_cause": "REQUIREMENTS_UNAVAILABLE",
                        "remote_post_submitted": False,
                        "attempts": attempts,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return finish(4, "REQUIREMENTS_UNAVAILABLE", account=name)

        if status == "OUTCOME_UNKNOWN":
            print(
                json.dumps(
                    {
                        "result": "outcome_unknown",
                        "terminal": True,
                        "account": name,
                        "outcomes": outcomes,
                        "attempts": attempts,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return finish(2, "OUTCOME_UNKNOWN", account=name)

        # Terminal failure: stop immediately.
        # Never attempt another account or anonymous fallback.
        if status == 413:
            print(
                json.dumps(
                    {
                        "result": "failed",
                        "terminal": True,
                        "terminal_cause": "HTTP_413",
                        "account": name,
                        "outcomes": outcomes,
                        "attempts": attempts,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return finish(1, "HTTP_413", account=name)

        if status == 200 and work_item_context and work_item_context.get("return_after_submitted"):
            def mark_submitted(s):
                primary = _rotation_primary()
                if name in primary:
                    s["cursor"] = (primary.index(name) + 1) % len(primary)
                s["unavailable"].pop(name, None)

            try:
                st.update(mutate_rotation(mark_submitted))
            except Exception:
                drain = getattr(conv, "sse_drain", None)
                if drain is not None:
                    drain.close()
                raise
            if getattr(conv, "sse_deferred", False) and getattr(conv, "sse_drain", None) is not None:
                result["sse_drain"] = conv.sse_drain
                return finish(0, "SSE_DEFERRED", None, name)
            if getattr(conv, "sse_done", False) and getattr(conv, "id", None) and getattr(conv, "reply_text", ""):
                result["sse_reply_text"] = conv.reply_text
                result["sse_assistant_message_id"] = getattr(conv, "assistant_message_id", None)
                return finish(0, "SSE_DONE", conv, name)
            return finish(0, "RECONCILE_PENDING", conv, name)

        if conv:
            _mark_success(st, name, conv, record_prompt_file or prompt_file, attempts)
            return finish(_send_exit_code(status, conv), "SUCCESS", conv, name)

        if status == 200:
            print(
                "WARN: %s 建会话返回 200 但未解析出 conv_id（消息可能已送达），"
                "为免重复建会话停止轮转" % name,
                flush=True,
            )
            print(
                json.dumps(
                    {
                        "result": "ok_no_conv_id",
                        "account": name,
                        "attempts": attempts,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return finish(0, "OUTCOME_UNKNOWN", account=name)

    # 强制思考模式：四个登录态都不能提供 -t- 模型时，
    # 必须明确失败，不允许匿名兜底，也不允许 auto 降级。
    def is_thinking_unavailable(value):
        if value == "THINKING_UNAVAILABLE":
            return True

        if isinstance(value, str):
            return value.startswith(
                "SKIP:THINKING_UNAVAILABLE["
            )

        return False

    all_thinking_unavailable = bool(primary) and all(
        is_thinking_unavailable(outcomes.get(name))
        for name in primary
    )

    if thinking_requested and all_thinking_unavailable:
        print(
            json.dumps(
                {
                    "result": "failed",
                    "terminal": True,
                    "terminal_cause": "THINKING_MODEL_UNAVAILABLE",
                    "outcomes": outcomes,
                    "attempts": attempts,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return finish(1, "THINKING_MODEL_UNAVAILABLE")

    block = (
        "explicit account pin forbids fallback"
        if account not in (None, "auto")
        else "trusted WorkItem sends cannot use anonymous sessions"
        if work_item_context is not None
        else anon_fallback_block_reason(st, outcomes)
    )

    if block is None:
        print(
            "全部登录态均 429 —— 启用匿名兜底"
            "（不入历史，仅短期可读，勿用于长任务）",
            flush=True,
        )

        if work_item_context is None:
            status, conv = _attempt_create(st, "nologin", prompt_file, attempts, thinking)
        else:
            status, conv = _attempt_create(
                st, "nologin", prompt_file, attempts, thinking,
                work_item_context=work_item_context,
            )

        if conv:
            _mark_success(st, "nologin", conv, record_prompt_file or prompt_file, attempts)
            print(
                "WARN: 该会话为匿名会话，不出现在任何账号的会话列表，"
                "勿用于需留存的长任务",
                flush=True,
            )
            return finish(_send_exit_code(status, conv), "SUCCESS", conv, "nologin")

        if status == 200:
            print(
                "WARN: 匿名会话已建立但未解析出 conv_id，"
                "停止重试以免重复建会话",
                flush=True,
            )
            print(
                json.dumps(
                    {
                        "result": "ok_no_conv_id",
                        "account": "nologin",
                        "attempts": attempts,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return finish(0, "OUTCOME_UNKNOWN", account="nologin")

        if status == 413:
            print(
                json.dumps(
                    {
                        "result": "failed",
                        "terminal": True,
                        "terminal_cause": "HTTP_413",
                        "account": "nologin",
                        "outcomes": outcomes,
                        "attempts": attempts,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return finish(1, "HTTP_413", account="nologin")

        outcomes["nologin"] = status

    else:
        print("匿名兜底未放行：%s" % block, flush=True)

    print(
        json.dumps(
            {
                "result": "failed",
                "outcomes": outcomes,
                "attempts": attempts,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return finish(1, "ANON_FALLBACK_BLOCKED" if block is not None else "ALL_ACCOUNTS_FAILED")
def rotation_summary():
    st = load_rotation()
    created = st.get("created", {})
    primary = _rotation_primary()
    prim = {a: _as_float(created.get(a), 0.0) for a in primary}   # F-30
    prim_total = sum(prim.values()) or 1
    cursor = st["cursor"] % len(primary) if primary else 0
    return {
        "policy": "自动发现凭证有效的 acctN 并均分轮转；nologin 仅在全部 429 时兜底",
        "primary": primary,
        "fallback": list(ROTATION_FALLBACK),
        "cursor": cursor,
        "next": primary[cursor] if primary else None,
        "created": created,
        # share 只在登录态之间算，兜底的匿名次数单列，避免把 1/3 当成「没均分好」
        "share": {k: round(v / float(prim_total), 2) for k, v in prim.items()},
        "fallback_uses": st.get("fallback_uses", 0),
        "failures": st.get("failures", {}),
        "unavailable": st.get("unavailable", {}),
        "operator_disabled": st.get("operator_disabled", []),
        "unavailable_ttl_sec": UNAVAILABLE_TTL,
        "last": st.get("last"),
        "updated": st.get("updated"),
    }
