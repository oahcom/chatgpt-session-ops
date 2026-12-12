# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.


def _work_item_submit_is_canonical_uuidv4(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return parsed.version == 4 and str(parsed) == value


def _validate_work_item_submit_identity(
    attempt_id,
    work_item_id,
    conv_id,
    session_link_id,
    operation,
    before_post,
    validate_work_item_id,
    validate_conversation_id,
):
    try:
        validate_work_item_id(work_item_id)
    except Exception as exc:
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "WorkItem id is invalid", False
        ) from exc
    if operation not in ("session.create", "session.send"):
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "unsupported WorkItem operation", False
        )
    if operation == "session.create":
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED",
            "session.create requires the durable ping-bootstrap and task-send evidence path",
            False,
        )
    if not callable(before_post):
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED",
            "a durable POST_STARTED checkpoint callback is required before remote send",
            False,
        )
    if not isinstance(session_link_id, str) or not re.fullmatch(
        r"sl_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        session_link_id,
    ):
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "preallocated SessionLink identity is invalid", False
        )
    try:
        validate_conversation_id(conv_id)
    except Exception as exc:
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "target conversation id is invalid", False
        ) from exc
    if (
        not isinstance(attempt_id, str)
        or len(attempt_id) != 40
        or not attempt_id.startswith("att_")
    ):
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "preallocated Attempt id is invalid", False
        )
    try:
        parsed_attempt = uuid.UUID(attempt_id[4:])
    except (ValueError, TypeError, AttributeError) as exc:
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "preallocated Attempt id is invalid", False
        ) from exc
    if parsed_attempt.version != 4 or str(parsed_attempt) != attempt_id[4:]:
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "preallocated Attempt id is invalid", False
        )


def _validate_work_item_submit_runtime(api, prompt_file, prompt_text):
    if getattr(api, "is_anon", False):
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "anonymous sends cannot establish trusted evidence", False
        )
    if not isinstance(prompt_text, str) or not prompt_text:
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "verified Attempt prompt is empty or invalid", False
        )
    prompt_label = os.path.basename(os.fspath(prompt_file))
    if not prompt_label or prompt_label in (".", ".."):
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "verified prompt label is invalid", False
        )
    account = getattr(api, "account", None)
    if not isinstance(account, str) or not re.fullmatch(r"acct[1-9][0-9]*", account):
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "WorkItem submit requires one pinned login account", False
        )
    if not (
        hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NONBLOCK")
        and hasattr(os, "fchmod")
        and os.open in getattr(os, "supports_dir_fd", set())
    ):
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED",
            "this platform cannot safely create a trusted WorkItem reply archive",
            False,
        )
    return prompt_label, account


def _ensure_work_item_submit_user_message_id(api):
    user_message_id = getattr(api, "last_user_message_id", None)
    if not _work_item_submit_is_canonical_uuidv4(user_message_id):
        user_message_id = str(uuid.uuid4())
    api.last_user_message_id = user_message_id
    return user_message_id


def _invoke_work_item_submit_send(
    api,
    conv_id,
    prompt_label,
    prompt_text,
    thinking,
    work_item_id,
    attempt_id,
    before_post,
    on_submitted,
    return_after_submitted,
    user_message_id,
    turn_id,
    begin_path,
):
    try:
        return _send_prompt_impl(
            api,
            conv_id,
            prompt_label,
            False,
            thinking,
            text=prompt_text,
            _landing_work_item_id=work_item_id,
            _landing_attempt_id=attempt_id,
            _before_post_callback=before_post,
            _allow_403_retry=False,
            _user_message_id=user_message_id,
            _on_submitted_callback=on_submitted,
            _return_after_submitted=return_after_submitted,
        )
    except Exception as exc:
        try:
            log_end(
                api, turn_id, begin_path, conv_id, None, None, None, "unavailable",
                error="%s: %s" % (type(exc).__name__, exc),
            )
        except Exception:
            pass
        if isinstance(exc, RemoteSendOutcomeUnknown):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", str(exc), True, status=exc.status
            ) from exc
        certainty = getattr(api, "last_send_certainty", "NOT_SUBMITTED")
        unknown = certainty in ("UNKNOWN", "SUBMITTED")
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN" if unknown else "NOT_SUBMITTED", str(exc), unknown
        ) from exc


def _validate_work_item_submit_outcome(
    api, status, archive_path, conv, operation, conv_id, reply, certainty, validate_conversation_id
):
    if status != 200:
        unknown = certainty in ("UNKNOWN", "SUBMITTED")
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN" if unknown else "NOT_SUBMITTED",
            "ChatGPT send did not return a verified 200 response (status=%s)" % status,
            unknown,
            status=status,
        )
    if (
        certainty != "SUBMITTED"
        or not isinstance(conv, ConvRef)
        or conv.mismatch
        or (operation == "session.send" and str(conv) != conv_id)
        or conv.reply_complete is not True
        or conv.send_truncated
        or not isinstance(reply, str)
        or not reply
        or not archive_path
    ):
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "send, landing, reply completeness, or archive evidence is ambiguous", True
        )
    user_message_id = getattr(api, "last_user_message_id", None)
    try:
        parsed_user_id = uuid.UUID(user_message_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "submitted user message id is missing or invalid", True
        ) from exc
    if parsed_user_id.version != 4 or str(parsed_user_id) != user_message_id:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "submitted user message id is not a canonical UUIDv4", True
        )
    actual_conv_id = str(conv)
    try:
        validate_conversation_id(actual_conv_id)
    except Exception as exc:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "actual conversation id is not canonical", True
        ) from exc
    return user_message_id, actual_conv_id


def _verify_work_item_submit_post_send(
    api,
    actual_conv_id,
    user_message_id,
    prompt_file,
    prompt_text,
    reply,
    archive_path,
    expected_account,
):
    try:
        get_status, mapping_body = api.req(
            "GET", API_BASE + "/backend-api/conversation/" + actual_conv_id,
            timeout=_cap_timeout(120),
        )
        if get_status != 200:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "conversation mapping could not be verified after send", True
            )
        full_reply, mapping_complete = api.harvest_mapping_checked(mapping_body)
        digest = reply_digest(mapping_body)
        reply_sha256 = hashlib.sha256(reply.encode("utf-8")).hexdigest()
        if (
            not mapping_complete
            or not digest
            or full_reply != reply
            or digest.get("chars") != len(reply)
            or digest.get("sha256") != reply_sha256
        ):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "conversation mapping does not prove the complete reply", True
            )
        assistant_message_id = _verify_work_item_mapping(
            mapping_body, user_message_id, prompt_text, digest, reply, actual_conv_id
        )
        archive = _read_work_item_reply_archive(
            api, archive_path, actual_conv_id, prompt_file, reply
        )
        if getattr(api, "account", None) != expected_account:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "ChatGPT account changed during WorkItem submission", True
            )
    except WorkItemSubmitEvidenceError:
        raise
    except Exception as exc:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "post-send evidence verification failed: %s" % exc, True
        ) from exc
    return assistant_message_id, reply_sha256, mapping_body, archive


def execute_work_item_submit(
    api,
    attempt_id,
    work_item_id,
    conv_id,
    session_link_id,
    prompt_file,
    prompt_text,
    thinking=None,
    operation="session.send",
    before_post=None,
    on_submitted=None,
    return_after_submitted=False,
):
    """Execute one preallocated create/send Attempt and return evidence only."""
    from src.session_ops.authority import (
        validate_conversation_id,
        validate_work_item_id,
    )

    _validate_work_item_submit_identity(
        attempt_id,
        work_item_id,
        conv_id,
        session_link_id,
        operation,
        before_post,
        validate_work_item_id,
        validate_conversation_id,
    )
    prompt_label, account = _validate_work_item_submit_runtime(
        api, prompt_file, prompt_text
    )
    expected_account = account
    api._require_secure_reply_archive = True

    try:
        turn_id, begin_path = log_begin(api, conv_id, prompt_label, prompt_text)
    except Exception as exc:
        raise WorkItemSubmitEvidenceError(
            "NOT_SUBMITTED", "prompt turn could not be durably recorded: %s" % exc, False
        ) from exc
    api._last_reply_text = None
    user_message_id = _ensure_work_item_submit_user_message_id(api)
    api.last_send_certainty = "NOT_SUBMITTED"
    result = _invoke_work_item_submit_send(
        api,
        conv_id,
        prompt_label,
        prompt_text,
        thinking,
        work_item_id,
        attempt_id,
        before_post,
        on_submitted,
        return_after_submitted,
        user_message_id,
        turn_id,
        begin_path,
    )

    status, archive_path, conv = (tuple(result) + (None, None, None))[:3]
    if return_after_submitted and status == 200 and getattr(api, "last_send_certainty", None) == "SUBMITTED":
        return {"_reconcile_pending": True, "user_message_id": getattr(api, "last_user_message_id", None), "http_status": 200}
    reply = getattr(api, "_last_reply_text", None)
    certainty = getattr(api, "last_send_certainty", None)
    reply_state = _reply_state_of(status, reply, conv)
    try:
        log_end(
            api, turn_id, begin_path, conv if conv_id is None else conv_id,
            conv, status, archive_path, reply_state,
        )
    except Exception:
        pass

    user_message_id, actual_conv_id = _validate_work_item_submit_outcome(
        api,
        status,
        archive_path,
        conv,
        operation,
        conv_id,
        reply,
        certainty,
        validate_conversation_id,
    )
    assistant_message_id, reply_sha256, mapping_body, archive = (
        _verify_work_item_submit_post_send(
            api,
            actual_conv_id,
            user_message_id,
            prompt_file,
            prompt_text,
            reply,
            archive_path,
            expected_account,
        )
    )
    return {
        "evidence_version": 1,
        "attempt_operation": "work_item.submit.v1",
        "remote_operation": operation,
        "attempt_id": attempt_id,
        "work_item_id": work_item_id,
        "target_conversation_id": conv_id,
        "conversation_id": actual_conv_id,
        "session_link_id": session_link_id,
        "account": account,
        "http_status": status,
        "send_certainty": certainty,
        "user_message_id": user_message_id,
        "assistant_message_id": assistant_message_id,
        "reply_complete": True,
        "reply_state": reply_state,
        "prompt_chars": len(prompt_text),
        "prompt_sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
        "reply_chars": len(reply),
        "reply_sha256": reply_sha256,
        "mapping_sha256": hashlib.sha256(_as_text(mapping_body).encode("utf-8")).hexdigest(),
        **archive,
    }
def send_prompt_for_work_item(
    api,
    store,
    principal,
    work_item_id,
    conv_id,
    prompt_file,
    new_chat=False,
    thinking=None,
):
    """Send one WorkItem attempt, record its landing, then link it.

    A fresh attempt_id is allocated once per invocation, before sending.
    Retries inside _send_prompt_impl reuse that same attempt_id.
    A later independent invocation receives a different attempt_id.
    """
    import uuid

    from src.session_ops.authority import (
        Principal,
        SecureWorkItemStore,
        validate_work_item_id,
    )

    if not isinstance(store, SecureWorkItemStore):
        raise TypeError("store must be SecureWorkItemStore")
    if not isinstance(principal, Principal):
        raise TypeError("principal must be a verified Principal")

    validate_work_item_id(work_item_id)
    if getattr(api, "is_anon", False):
        raise ValueError(
            "anonymous sends cannot establish trusted landing evidence"
        )

    attempt_id = "att_" + str(uuid.uuid4())

    # Match main's R373-07 flow: read and validate once, before logging or sending.
    text = load_prompt_text(prompt_file)
    turn_id, begin_path = log_begin(api, conv_id, prompt_file, text)

    api._last_reply_text = None
    try:
        result = _send_prompt_impl(
            api,
            conv_id,
            prompt_file,
            new_chat,
            thinking,
            text=text,
            _landing_store=store,
            _landing_work_item_id=work_item_id,
            _landing_attempt_id=attempt_id,
        )
    except BaseException as exc:
        try:
            log_end(
                api,
                turn_id,
                begin_path,
                conv_id,
                None,
                None,
                None,
                "unavailable",
                error="%s: %s" % (type(exc).__name__, exc),
            )
        except Exception as log_exc:
            print(
                "FAIL: 异常轮次补写失败（%s）——该轮只有 begin，"
                "读取时会显示未完成" % log_exc,
                flush=True,
            )
        raise

    status, path, conv = (tuple(result) + (None, None, None))[:3]
    reply = getattr(api, "_last_reply_text", None)
    reply_state = _reply_state_of(status, reply, conv)

    try:
        log_end(
            api,
            turn_id,
            begin_path,
            conv_id,
            conv,
            status,
            path,
            reply_state,
        )
    except Exception as log_exc:
        print(
            "FAIL: 回复留存失败（%s）——本轮只有 begin（提示词已存），"
            "状态将显示 unrecorded；回复正文在 %s"
            % (log_exc, path or "未落盘"),
            flush=True,
        )

    if (
        status != 200
        or not isinstance(conv, ConvRef)
        or conv.mismatch
        or conv.reply_complete is not True
    ):
        return result, None, None

    try:
        link = store.link_session(
            principal,
            str(conv),
            work_item_id,
            attempt_id,
        )
        return result, link, None
    except Exception as exc:
        # link_session owns consume + link atomicity. A deterministic
        # active-link conflict is marked REJECTED only after its link
        # transaction has rolled back. Other DB failures remain retryable.
        return result, None, exc
def send_prompt(api, conv_id, prompt_file, new_chat=False, thinking=None, *, before_post=None, on_submitted=None, return_after_submitted=False):
    """完整投递流程（外层）：先固化提示词，再发送，最后补写回复。

    R373-02 的核心：**提示词必须在发送前落盘**。留不住就不发送——
    否则用户要求留存的内容已被使用却没有任何记录，且事后无法补救。

    回复落盘失败无法撤销已发生的交互，因此不阻断返回；但该轮只有 begin 没有 end，
    读取端（iter_turns）会把它显示成未完成（reply_state=unrecorded），不是成功。
    """
    # log_begin and requirements/PoW are pre-POST operations. Keep their
    # failures distinguishable from a socket failure after POST may be sent.
    api.last_send_certainty = "NOT_SUBMITTED"
    api.last_send_stage = "prompt_prepare"
    # R373-07：一次读取、整轮复用，绝不在发送后重读文件补写日志
    text = load_prompt_text(prompt_file)

    turn_id, begin_path = log_begin(api, conv_id, prompt_file, text)   # 失败即抛：不许发送

    try:
        api._last_reply_text = None      # None=未捕获；""=明确空回复（R373-05）
        reply_state = "unavailable"
        result = _send_prompt_impl(
            api, conv_id, prompt_file, new_chat, thinking, text=text,
            _before_post_callback=before_post,
            _user_message_id=getattr(api, "last_user_message_id", None),
            _on_submitted_callback=on_submitted,
            _allow_403_retry=before_post is None,
            _return_after_submitted=return_after_submitted,
        )
    except BaseException as e:
        # 抛异常也要补齐本轮：begin 已落盘，这里补 end 让状态可见
        try:
            log_end(api, turn_id, begin_path, conv_id, None, None, None,
                    "unavailable", error="%s: %s" % (type(e).__name__, e))
        except Exception as le:
            print("FAIL: 异常轮次补写失败（%s）——该轮只有 begin，读取时会显示未完成"
                  % le, flush=True)
        raise

    status, path, conv = (tuple(result) + (None, None, None))[:3]
    if return_after_submitted and status == 200 and getattr(api, "last_send_certainty", None) == "SUBMITTED":
        return result
    reply = getattr(api, "_last_reply_text", None)
    reply_state = _reply_state_of(status, reply, conv)
    try:
        log_end(api, turn_id, begin_path, conv_id, conv, status, path,
                reply_state)
    except Exception as le:
        # 回复已拿到但日志补写失败：明确报错，不静默。begin 行仍在，轮次可追溯。
        print("FAIL: 回复留存失败（%s）——本轮只有 begin（提示词已存），"
              "状态将显示 unrecorded；回复正文在 %s" % (le, path or "未落盘"),
              flush=True)
    return result
