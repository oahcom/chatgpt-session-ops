# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

def _send_prompt_impl(
    api,
    conv_id,
    prompt_file,
    new_chat=False,
    thinking=None,
    text=None,
    _landing_store=None,
    _landing_work_item_id=None,
    _landing_attempt_id=None,
    _before_post_callback=None,
    _allow_403_retry=True,
    _user_message_id=None,
    _on_submitted_callback=None,
    _return_after_submitted=False,
):
    """完整投递流程：tail → requirements+PoW → POST → 收割 → 落盘。

    返回 (status, reply_path, real_conv_id)；real_conv_id 用于登记会话归属。
    thinking=True 时用思考模型（`-t-` 变体）；None = 读 CHATGPT_THINKING 环境变量。
    超时取模块级 SEND_TIMEOUT（--timeout / CHATGPT_SEND_TIMEOUT），只改 socket 超时，
    不改模型选择。
    text 已给定时**不再读文件**——保证发送内容与日志留存内容是同一份。
    """
    # Until ChatGPTAPI.send begins the conversation POST, no remote
    # conversation side effect can have occurred. send() upgrades this to
    # UNKNOWN immediately before writing the request, then to SUBMITTED or
    # NOT_SUBMITTED once an authoritative response is available.
    api.last_send_certainty = "NOT_SUBMITTED"
    api.last_send_stage = "preflight"
    if conv_id:
        conv_id = safe_id(conv_id, "conv_id")
    if text is None:
        text = load_prompt_text(prompt_file)
    # ponytail: 只做空正文判定，不再删行。旧版 `[l for l in ... if not
    # l.strip().startswith("#")]` 把 Rust 属性 `#[derive]`/`#[test]`/`#[cfg]`
    # 和 markdown 标题一起当注释删掉，投递的代码正文被静默截断（2026-11-21
    # r1d/r1e 实证：提示词 11 个 derive、26 个 test 到达会话时全部消失）。
    # 若将来确实要支持注释头，改成显式标记（如 `//prompt-comment:`）再删。
    pfile = os.path.basename(prompt_file)
    api.last_failure_stage = None
    api.last_failure_submitted = None
    api.last_failure_status = None
    api.last_send_certainty = "NOT_SUBMITTED"

    if api.is_anon:
        # 匿名态 POST 恒 403（Turnstile），必须走浏览器通道
        return send_anon(api, conv_id, prompt_file, text)

    if new_chat:
        tail = None  # 新会话无 parent
    else:
        raw = None
        prefetched_conv_id = getattr(api, "_prefetched_tail_conv_id", None)
        prefetched_raw = getattr(api, "_prefetched_tail_raw", None)
        skip_pre_post_tail = bool(getattr(api, "_skip_pre_post_tail", False))

        if prefetched_conv_id == conv_id and prefetched_raw:
            raw = prefetched_raw
            tail = getattr(api, "_prefetched_tail", None)
            if not tail:
                tail_parser = getattr(api, "tail_from_mapping", None)
                if not callable(tail_parser):
                    tail_parser = getattr(ChatGPTAPI, "tail_from_mapping", None)
                if callable(tail_parser):
                    tail = tail_parser(raw)
        elif skip_pre_post_tail:
            raw = ""
            tail = getattr(api, "_prefetched_tail", None)
        else:
            if callable(getattr(api, "live_tail_once", None)):
                tail, raw, _tail_status, _tail_body = api.live_tail_once(conv_id)
                if not tail and raw:
                    tail_parser = getattr(api, "tail_from_mapping", None)
                    if not callable(tail_parser):
                        tail_parser = getattr(ChatGPTAPI, "tail_from_mapping", None)
                    if callable(tail_parser):
                        tail = tail_parser(raw)
            else:
                tail, raw = api.live_tail(conv_id, tries=2)
                if not tail and raw:
                    tail_parser = getattr(api, "tail_from_mapping", None)
                    if not callable(tail_parser):
                        tail_parser = getattr(ChatGPTAPI, "tail_from_mapping", None)
                    if callable(tail_parser):
                        tail = tail_parser(raw)

        if not tail:
            tail = api.cached_tail(conv_id)
            print("using cached tail:", tail, flush=True)
        if not tail:
            # 2026-11-20：GET /backend-api/conversation/{id} 有独立配额桶
            # （x-oai-history-detail-rate-limited，retry-after 58s）。
            # 实测省略 parent_message_id 仍落原会话（test_no_parent.py LANDED），
            # 落点由 SSE 首事件唯一 conversation_id 证明，故降级而非失败。
            print("no parent_message_id —— 省略 parent 投递（落点由 SSE 校验）", flush=True)

    if thinking is None:
        thinking = os.environ.get(
            "CHATGPT_THINKING", ""
        ) not in ("", "0", "false", "False")

    model = None

    if thinking:
        # 解析失败时直接传播专用异常。
        # 不在 send_prompt 内降级 auto，也不调用 SystemExit。
        model = api.resolve_thinking_model(api)

        # A27 最终防线：
        # 即使解析函数被替换、mock 或错误实现，也不能让 auto 通过。
        if not model or "-t-" not in str(model):
            raise ThinkingModelUnavailable(
                reason_code="THINKING_MODEL_UNAVAILABLE",
                account=getattr(api, "account", "unknown"),
                detail="resolver 返回了无效思考模型：%r" % (model,),
                model_slug=model,
            )

    st, resp = 0, ""
    api.last_send_stage = "requirements"
    for attempt in (1, 2):
        req_token, proof = api.requirements()
        if (
            not isinstance(req_token, str) or not req_token.strip()
            or not isinstance(proof, str) or not proof.strip()
        ):
            if api.account == "nologin":
                # Anonymous sessions cannot obtain requirements; let account
                # rotation move to an authenticated identity. No POST occurred.
                api.last_send_certainty = "NOT_SUBMITTED"
                api.last_failure_stage = "requirements"
                api.last_failure_submitted = False
                api.last_failure_status = 401
                print("FAIL: nologin 无法获取 requirements（服务端要求登录）", flush=True)
                return 401, None, None

            # Requirements is a pre-POST gate. Never block the durable worker
            # on upstream Retry-After; 401/403/429 and dependency failures must
            # return immediately to the caller with their authoritative status.
            kind = api.classify_failure(
                getattr(api, "last_status", 0),
                getattr(api, "last_body", ""),
            )
            print("requirements 失败，定性=%s" % kind, flush=True)
            def return_preflight_failure(status_override=None):
                failure = getattr(api, "last_requirements_failure", None) or {}
                failure_status = (
                    status_override
                    if status_override is not None
                    else failure.get("status", getattr(api, "last_status", 0))
                )
                if not isinstance(failure_status, int) or isinstance(failure_status, bool):
                    failure_status = 0
                has_requirements_token = (
                    isinstance(req_token, str) and bool(req_token.strip())
                )
                has_pow_proof = isinstance(proof, str) and bool(proof.strip())
                if has_requirements_token and not has_pow_proof:
                    # A token without its PoW proof is an incomplete preflight,
                    # not the missing-token sentinel case.
                    failure_status = 502
                elif failure_status == 200 or (
                    failure.get("kind") == "missing_token"
                    and not has_requirements_token
                ):
                    # Preserve the main-branch sentinel for an HTTP 200
                    # preflight that did not contain the required token.
                    # requirements() keeps the structured missing_token
                    # diagnostic (synthetic 502) separately; the send return
                    # value remains 0 and cannot authorize a conversation POST.
                    failure_status = 0
                api.last_send_certainty = "NOT_SUBMITTED"
                api.last_failure_stage = "requirements"
                api.last_failure_submitted = False
                api.last_failure_status = failure_status
                print(
                    "FAIL: no requirements token/proof (status=%s; POST not submitted; durable preflight failure)"
                    % failure_status,
                    flush=True,
                )
                return failure_status, None, None

            if kind == "auth":
                # A 401 is definitive for this account; do not retry the same
                # invalid identity before account rotation.
                return return_preflight_failure(401)
            if kind == "proxy":
                # Proxy repair is a local recovery action, not upstream
                # Retry-After. Retry requirements once after repair.
                api.repair_proxy()
                time.sleep(3)
                req_token, proof = api.requirements()
                if (
                    not isinstance(req_token, str) or not req_token.strip()
                    or not isinstance(proof, str) or not proof.strip()
                ):
                    return return_preflight_failure()
            elif kind == "ratelimit":
                # Capture the bounded upstream delay while the original
                # requirements response headers/body are still attached to
                # this API object. Both create rotation and pinned-session
                # cooldown persistence consume this same value downstream.
                try:
                    retry_after = float(
                        api._retry_after(60, getattr(api, "last_body", ""))
                    )
                except (AttributeError, TypeError, ValueError, OverflowError):
                    retry_after = None
                api.last_failure_retry_after = (
                    retry_after
                    if retry_after and math.isfinite(retry_after) and retry_after > 0
                    else None
                )
                if not conv_id:
                    # New-session create has no existing conversation
                    # binding; rotate immediately instead of waiting.
                    print("requirements 429：新会话尚未 POST，立即交给账号轮转", flush=True)
                # Existing conversations stay pinned. The durable worker
                # persists this exact parsed value and never rotates or
                # issues an immediate second preflight.
                return return_preflight_failure(429)
            elif (
                kind == "other"
                and getattr(api, "last_status", 0) == 500
                and attempt == 1
            ):
                # HTTP 500 retains the established one-shot requirements
                # retry. Keep this narrow: other dependency failures remain
                # durable terminal preflight outcomes, and the second result
                # (including a terminal 401) is authoritative.
                time.sleep(
                    api._retry_after(5, getattr(api, "last_body", ""))
                )
                continue
            else:
                # Requirements failures are durable, known pre-POST outcomes.
                # The worker owns retry scheduling; do not block it on an
                # upstream delay or repeat a failed requirements request.
                return return_preflight_failure()

        t0 = time.time()
        # A16：思考模式单条实测可达 19 分钟，7 分钟会误杀；分档超时按是否思考给
        send_timeout = 1800 if (thinking and model) else 420
        # --timeout / CHATGPT_SEND_TIMEOUT：在分档**之后**覆盖。
        # 分档逻辑本身一字不动（--thinking 的语义不变），只是给这条 socket 超时一个可配值。
        # 未显式配置时不打印 `timeout:` 行（分档值由 SEND 行的 `in Ns` 体现）——那行只是
        # 人工排障用的旁证，不得反过来成为「必须打印」的默认值来源。
        override = SEND_TIMEOUT
        if override is not None:
            send_timeout = override
            print("timeout: %ss (source=%s)"
                  % (send_timeout, SEND_TIMEOUT_SOURCE or "env"), flush=True)
        api.last_send_stage = "conversation_post"
        if _before_post_callback is not None:
            if _user_message_id is None:
                _before_post_callback()
            else:
                _before_post_callback(_user_message_id)
            # The callback durably commits POST_STARTED. Only after it succeeds
            # do we cross the API certainty boundary immediately before send().
            # A callback exception therefore cannot initiate a network POST.
            api.last_send_certainty = "UNKNOWN"
        send_kwargs = {"model": model, "timeout": send_timeout}
        if _user_message_id is not None:
            send_kwargs["user_message_id"] = _user_message_id
        if _on_submitted_callback is not None:
            send_kwargs["on_submitted"] = _on_submitted_callback
        if _return_after_submitted:
            send_kwargs["return_after_submitted"] = True
        st, resp = api.send(conv_id, text, tail, req_token, proof, **send_kwargs)
        send_certainty = getattr(api, "last_send_certainty", None)
        if send_certainty is None:
            send_certainty = (
                "NOT_SUBMITTED"
                if st in (400, 401, 403, 404, 413, 422)
                else "UNKNOWN"
            )
            api.last_send_certainty = send_certainty
        if st == 429:
            api.last_failure_stage = getattr(api, "last_failure_stage", None) or "conversation_post"
            api.last_failure_status = 429
            if send_certainty != "NOT_SUBMITTED":
                api.last_failure_submitted = None
            ra = getattr(api, "last_failure_retry_after", None)
            if not (isinstance(ra, (int, float)) and not isinstance(ra, bool) and math.isfinite(ra) and ra > 0):
                try:
                    fn = getattr(api, "_retry_after", None)
                    ra = float(fn(COOLDOWN_429, resp)) if callable(fn) else None
                except (AttributeError, TypeError, ValueError, OverflowError):
                    ra = None
                api.last_failure_retry_after = ra if ra and math.isfinite(ra) and ra > 0 else None
        if st != 200 and send_certainty in ("UNKNOWN", "SUBMITTED"):
            raise RemoteSendOutcomeUnknown(
                "ChatGPT conversation POST did not return an authoritative response "
                "(status=%s); do not retry or rotate accounts" % st,
                status=st,
            )
        if _return_after_submitted and st == 200 and send_certainty == "SUBMITTED":
            pending_drain = getattr(api, "_pending_sse_drain", None)
            if pending_drain is not None:
                api._pending_sse_drain = None
                import types
                return st, None, types.SimpleNamespace(
                    id=None,
                    sse_deferred=True,
                    sse_drain=pending_drain,
                    send_truncated=False,
                )
            peek_conv = _extract_conversation_id_from_sse(resp)
            sse_reply, sse_complete, _sse_detail = ChatGPTAPI.extract_reply_sse_checked(resp)
            if peek_conv and sse_complete and isinstance(sse_reply, str) and sse_reply.strip():
                import types
                return st, None, types.SimpleNamespace(
                    id=peek_conv,
                    sse_done=True,
                    reply_text=sse_reply,
                    assistant_message_id=_extract_assistant_message_id_from_sse(resp),
                    send_truncated=False,
                )
            return st, None, peek_conv
        # 截断/超时被 _partial_result 折成 200 交回既有解析链路（不丢字节），但
        # `SEND ... -> 200` 是唯一送达凭证——截断响应绝不能打它，否则一次超时
        # 在日志、退出码、会话登记三个门禁上同时是绿的（DEF-ops-01）。
        send_truncated = bool(getattr(api, "last_truncated", False))
        if send_truncated:
            print("SEND_TRUNCATED pfile=%s st=%s bytes=%s"
                  % (pfile, st, getattr(api, "last_partial_bytes", 0)), flush=True)
        else:
            print("SEND %s -> %s respLen=%d in %.0fs"
                  % (pfile, st, len(resp), time.time() - t0), flush=True)
        if send_truncated or "TIMEOUT_" in (resp or "") or getattr(api, "last_partial_path", None):
            print("SEND_TIMEOUT_MARK pfile=%s budget=%ss st=%s partial_path=%s"
                  % (pfile, send_timeout, st,
                     getattr(api, "last_partial_path", None) or "-"), flush=True)
        if (
            _allow_403_retry
            and st == 403
            and "Unusual activity" in (resp or "")
            and attempt == 1
        ):
            # WorkItem submit disables this retry: another POST requires a
            # durable NOT_SUBMITTED receipt transition, not process-local certainty.
            print("403 Unusual activity —— 补 Cloudflare cookie 并重跑 requirements + PoW 重试一次", flush=True)
            api.warm_cookies()
            time.sleep(3)
            continue
        break

    if st == 413:
        print(
            "HTTP 413 Payload Too Large —— 本次发送终止；不轮换账号，不自动重试。"
            "请检查实际请求体及服务端错误响应。",
            flush=True,
        )
        return 413, None, None
    if st != 200:
        print("resp: %s" % resp[:200], flush=True)
        return st, None, None

    # 校验 conversation_id：防静默落新会话事故
    # F-13：只认**首个** data 事件里的 id，且必须**唯一**。
    # 旧版是「一路往后找，找到就用」，还会在整包 JSON、正文正则里继续捞——
    # 等于「响应里出现过什么 id 就用哪个」；一旦后面出现另一个 id，
    # 落点判定就建立在了一个无法确认归属的 id 上。
    first_cid, all_cids = _sse_conv_ids(resp)
    parsed = first_cid
    if not parsed:
        # F-13/F-16（第二十九轮审查）：**不再做整包 JSON / 正文正则兜底**。
        # 旧版在 SSE 解不出 id 时扫整包 JSON、再用正则在响应任意位置捞 id——
        # 这会捞到 `[DONE]` 之后的事件（审查方给出的反例：先 [DONE]，后写 B），
        # 把「响应里出现过什么 id」当成「服务器实际落在哪个会话」的证据。
        # 落点证明必须只信受信任的结构化来源；解不出就失败关闭。
        print("FAIL: 200 但 SSE 首个事件解析不出 conversation_id（无法证明落点会话）；"
              "按 A11 判失败，不重投、不做正文正则兜底", flush=True)
        return (1, None,
                ConvRef(conv_id, mismatch=True,
                        reason="conversation_id_unresolved: SSE 结构化事件里没有可用的 id"))
    # 唯一性：同一响应里出现两个不同 id → 无法证明落点，失败关闭
    if len(all_cids) > 1:
        print("FAIL: 同一响应里出现多个 conversation_id（%s）——无法确认落点，"
              "按 A11 判失败，不落盘" % ", ".join(all_cids), flush=True)
        # F-17：失败结果要带 target 与候选 id，不能把诊断信息丢掉
        return (1, None,
                ConvRef(conv_id, mismatch=True,
                        reason="ambiguous_conversation_id: 同一响应里出现多个 id",
                        candidate_ids=all_cids))
    # A11 硬要求：解析不出唯一且合规的 id 就判失败，禁止「WARN 一下接着走」或换身份重投。
    # 旧版在 id 不合规时回落到传入的 conv_id 继续落盘，等于把「没认回会话」粉饰成成功。
    if not parsed:
        print("FAIL: 200 但解析不出 conversation_id（无法证明落点会话）；按 A11 判失败，不重投",
              flush=True)
        return (1, None, ConvRef(conv_id, mismatch=True,
                                 reason="conversation_id_unresolved: 响应里没有可用的 id"))
    if not _ID_RE.match(parsed):
        print("FAIL: 解析出的 conversation_id 不合规（%r）；按 A11 判失败，不重投、不落盘"
              % (parsed,), flush=True)
        return (1, None, ConvRef(conv_id, mismatch=True,
                                 reason="conversation_id_invalid: %r" % (parsed,)))
    real_conv = parsed
    mismatch = bool(conv_id) and real_conv != conv_id

    reply, sse_complete, sse_detail = api.extract_reply_sse_checked(resp)
    map_complete = True
    if not reply:
        reply, map_complete = api.harvest_mapping_checked(resp)
        if reply and not map_complete:
            print("WARN: mapping 收割不完整——本次回复按「尽力而为」处理", flush=True)
    elif not sse_complete:
        # 部分流不得冒充完整回复：明确记下来，内容照收（第二十六轮审查口径）
        print("WARN: SSE 流不完整（%s）——本次回复按「部分流」处理" % sse_detail, flush=True)
    # F-23（第二十九轮审查）：完整性证明必须**真正参与放行**。
    # 旧版只在 `last_truncated`（IncompleteRead）时 GET 补全；SSE 没有 [DONE]
    # 但也没触发 IncompleteRead 时，部分流被直接正常归档 → fail-open。
    # 现在：只要 SSE/mapping 任一不完整就强制 GET 补全与完整性核验；
    # 仍无法证明完整时**不许冒充完整回复**——在归档文件头写明不完整声明。
    # 注意：不阻断归档（第二十六轮口径「解析失败不能阻断已获得内容的归档」），
    # 但归档件必须自带可机器识别的不完整标记。
    reply_complete = bool(sse_complete and map_complete and reply)
    completeness_note = ""
    if (
        not (
            getattr(api, "fast_submit", False)
            and getattr(api, "last_fast_submit_acked", False)
            and not mismatch
        )
        and (not reply_complete or getattr(api, "last_truncated", False))
        and real_conv
    ):
        # GET 的目标必须是**服务器实际写入的那个会话**（real_conv），
        # 不能用 conv_id —— 落点不一致时按目标会话拉回来的，是别的会话的内容。
        full = ""
        digest_ok = False
        gst, gbody = api.req("GET", API_BASE + "/backend-api/conversation/" + real_conv,
                             timeout=_cap_timeout(120))
        if gst == 200:
            full, gcomplete = api.harvest_mapping_checked(gbody)
            if not gcomplete:
                print("WARN: GET 回来的 mapping 不完整——按尽力而为处理", flush=True)
            # A12：按 part 统计对账，不只看「长度变长了」。
            # 对账器是**辅助核验**，绝不能成为归档的前置硬依赖——它崩了/核不了，
            # 也必须继续 save_reply（否则唯一副本反而丢了）。
            digest = None
            try:
                digest = reply_digest(gbody)
            except Exception as e:
                print("WARN: 全文对账器异常（%s: %s）——跳过对账，继续归档"
                      % (type(e).__name__, e), flush=True)
            digest_ok = False
            if digest:
                print("GET 全文核对：message=%s parts=%s chars=%d sha256=%s"
                      % ((digest["message_id"] or "?")[:12], digest["parts"],
                         digest["chars"], digest["sha256"][:12]), flush=True)
                # F-24：digest 必须真正参与完整性判定——旧版只 print 一句
                # 「parts 合计 ≠ 拼接」，判定结果没接进任何放行条件。
                # 这里要求三个条件同时成立才算对账通过：
                #   ① GET mapping 自身完整（gcomplete）
                #   ② parts 合计 == 拼接长度（无缺 part）
                #   ③ 摘要的 sha256 与「按 parts 拼接出来的 full」逐字节一致
                #      （不是拿 digest 自己的 chars 和自己比，那是同源自证）
                digest_ok = bool(gcomplete and digest["chars"] == len(full) and
                                 digest["sha256"] == hashlib.sha256(
                                     full.encode("utf-8")).hexdigest())
                if not digest_ok:
                    print("WARN: GET 全文对账未通过（gcomplete=%s parts_chars=%d "
                          "joined_chars=%d）——本次回复按不完整处理"
                          % (gcomplete, digest["chars"], len(full)), flush=True)
            else:
                print("WARN: GET 全文无法对账（mapping 畸形）——按尽力而为处理，继续归档",
                      flush=True)
        if len(full) > len(reply or ""):
            print("补全文：SSE %d 字符 → GET %d 字符" % (len(reply or ""), len(full)), flush=True)
            reply = full
        else:
            print("WARN: GET 未取到更完整内容（GET st=%s，现有 %d 字符）"
                  % (gst, len(reply or "")), flush=True)
        # F-24：完整性判定真正接进放行：只有 GET 对账通过才能把内容标成「完整」。
        # 对账失败不阻断归档（保住唯一副本），但必须在归档件上留下机器可读的标记。
        if digest_ok and len(full) >= len(reply or ""):
            reply_complete = True
        else:
            reply_complete = False
    if not reply_complete and reply:
        completeness_note = (
            "⚠️ 回复完整性未证明：SSE 未正常以 [DONE] 收尾或 GET 全文对账未通过；"
            "以下内容为尽力而为收割，可能不完整，不得当作定稿。\n"
        )
        print("FAIL: 回复完整性未证明——归档件将明确标注，不冒充完整回复", flush=True)

    if mismatch:
        # A10/F-13：落点不一致 = 会话身份与回复归属分裂。
        # 旧版只 WARN 一句，随后把落在 B 的回复归档在 A 名下、还返回 A + 200
        # —— 下游据此认为「A 已经回完了」，拿着错误的 conversation id 继续操作。
        # 现在 fail-closed，四件事一起做：
        #   ① 业务结果判失败（不返回成功、不把回复归档成 A 的正常回复）
        #   ② 保全已收到的回复（写入独立隔离档案，带两个 id 与原始响应证据）
        #   ③ 不静默改归属（既不改成 B 蒙混过关，也不丢弃）
        #   ④ 失败返回携带两个 id（target 与 actual）
        print("FAIL: 落点不一致——投递 target=%s，服务器实际落在 actual=%s。"
              "按 A10/F-13 判失败，不静默改归属" % (conv_id, real_conv), flush=True)
        qpath, evidence_complete = _quarantine_reply(
            api, conv_id, real_conv, reply, resp, st, pfile)
        if qpath and evidence_complete:
            print("FAIL: 回复已完整隔离保全 -> %s（不得当成 %s 的正常会话回复）"
                  % (qpath, conv_id), flush=True)
        elif qpath:
            print("FAIL: 隔离档案已落盘但**证据不完整** -> %s；"
                  "原始响应/待认领登记可能缺失，需人工重取 actual=%s"
                  % (qpath, real_conv), flush=True)
        else:
            evidence_complete = False
            print("FAIL: 隔离归档未能落盘——回复可能已丢失，需人工重取 actual=%s"
                  % real_conv, flush=True)
        return (LANDING_MISMATCH_STATUS, qpath,
                ConvRef(conv_id, actual_conv_id=real_conv, mismatch=True,
                        reason="landing_mismatch: 投递目标与服务器实际落点不一致",
                        evidence_complete=evidence_complete,
                        send_truncated=send_truncated))

    # F-23：不完整的回复照归档（保住唯一副本），但归档文本自带醒目声明——
    # 下游看到这个标记就知道「这不是定稿」，不会把它当完整回复继续操作。
    archived = (completeness_note + reply) if completeness_note else reply
    path = api.save_reply(real_conv, pfile, archived)


    # D7: only the real successful send path may create consumable evidence.
    # The attempt identity is created before sending and passed unchanged
    # through transport retries. The event is bound to all three identities.
    if _landing_store is not None:
        try:
            from src.session_ops.authority import (
                validate_conversation_id,
                validate_work_item_id,
            )

            validate_work_item_id(_landing_work_item_id)
            validate_conversation_id(real_conv)

            if (
                not isinstance(_landing_attempt_id, str)
                or not _landing_attempt_id.startswith("att_")
            ):
                raise RuntimeError("trusted landing attempt_id is missing")

            landing_confirmed = (
                st == 200
                and not send_truncated
                and first_cid == real_conv
                and len(all_cids) == 1
                and all_cids[0] == real_conv
                and (not conv_id or conv_id == real_conv)
                and not mismatch
                and reply_complete is True
                and bool(path)
                and os.path.isfile(path)
            )

            if landing_confirmed:
                _landing_store._record_trusted_landing(
                    real_conv,
                    "confirmed",
                    True,
                    _landing_work_item_id,
                    _landing_attempt_id,
                )
        except Exception as exc:
            print(
                "WARN: trusted landing event was not recorded "
                "(%s); the sent message remains archived and unchanged"
                % exc,
                flush=True,
            )
    return st, path, ConvRef(real_conv, reply_complete=reply_complete,
                             send_truncated=send_truncated)
def _reply_state_of(status, reply, conv):
    """把"这轮到底有没有拿到回复"显式化（R373-05）。

    空字符串本身不能区分"没拿到"和"拿到了空回复"——那是两种完全不同的事实。
    """
    if status is None:
        return "unavailable"          # 未走到发送/异常中断
    if status == 200:
        if reply:
            complete = getattr(conv, "reply_complete", None)
            if complete is False:
                return "partial"      # 收割不完整，不得冒充完整
            return "captured"
        return "empty"                # 200 但正文为空：明确记"空"，不记"没有"
    if reply:
        # 非 200 但确实收到了正文（落点不一致被隔离）：内容是拿到了，只是不算正常回复
        return "quarantined"
    return "unavailable"              # 413/非 200 且无正文：本来就没有回复
