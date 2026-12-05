# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

class WorkItemSubmitEvidenceError(RuntimeError):
    """A WorkItem send failed before evidence could be safely handed to SO."""

    def __init__(self, code, detail, outcome_unknown, status=None):
        super().__init__(detail)
        self.code = code
        self.outcome_unknown = bool(outcome_unknown)
        self.status = status
def _read_work_item_reply_archive(api, archive_path, conv_id, prompt_file, reply):
    """Read back the exact full reply archive without following path symlinks."""
    base_dir = os.path.abspath(os.fspath(api.base_dir))
    replies_dir = os.path.join(base_dir, "replies")
    archive_path = os.path.abspath(os.fspath(archive_path))
    if os.path.dirname(archive_path) != replies_dir:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "reply archive is outside the trusted replies directory", True
        )
    if not re.fullmatch(
        r"reply-[0-9a-f]{8}-(?:[0-9]{6}(?:-[0-9]+)?|create-[0-9a-f]{32})\.md",
        os.path.basename(archive_path),
    ):
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "reply archive filename is not canonical", True
        )
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "platform cannot securely open the reply archive", True
        )

    directory_fd = None
    archive_fd = None
    try:
        directory_fd = os.open(
            replies_dir,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        )
        directory_stat = os.fstat(directory_fd)
        expected_uid = os.geteuid() if hasattr(os, "geteuid") else directory_stat.st_uid
        if (
            not stat.S_ISDIR(directory_stat.st_mode)
            or directory_stat.st_uid != expected_uid
            or stat.S_IMODE(directory_stat.st_mode) != 0o700
        ):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "reply archive directory ownership or mode is unsafe", True
            )
        archive_fd = os.open(
            os.path.basename(archive_path),
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
            dir_fd=directory_fd,
        )
        file_stat = os.fstat(archive_fd)
        if (
            not stat.S_ISREG(file_stat.st_mode)
            or file_stat.st_uid != expected_uid
            or file_stat.st_nlink != 1
            or stat.S_IMODE(file_stat.st_mode) != 0o600
            or file_stat.st_size <= 0
            or file_stat.st_size > 32 * 1024 * 1024
        ):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "reply archive file metadata is unsafe", True
            )
        chunks = []
        total = 0
        while True:
            chunk = os.read(archive_fd, min(1024 * 1024, 32 * 1024 * 1024 + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > 32 * 1024 * 1024:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN", "reply archive exceeds the evidence size limit", True
                )
        raw = b"".join(chunks)
        expected = (
            "# reply for %s (prompt %s)\n\n%s\n"
            % (id8(conv_id), os.path.basename(prompt_file), reply)
        ).encode("utf-8")
        if total != file_stat.st_size or raw != expected:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "reply archive is truncated or does not exactly match the verified reply",
                True,
            )
        return {
            "archive_path": archive_path,
            "archive_sha256": hashlib.sha256(raw).hexdigest(),
            "archive_size": len(raw),
        }
    except WorkItemSubmitEvidenceError:
        raise
    except (OSError, TypeError, ValueError) as exc:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "reply archive could not be verified: %s" % exc, True
        ) from exc
    finally:
        if archive_fd is not None:
            os.close(archive_fd)
        if directory_fd is not None:
            os.close(directory_fd)
def _verify_work_item_mapping(
    raw_body, user_message_id, prompt_text, assistant_digest, reply, expected_conversation_id
):
    """Prove that this prompt and this complete reply belong to the same mapping."""
    try:
        data = json.loads(raw_body)
    except Exception as exc:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "conversation mapping is not valid JSON", True
        ) from exc
    if not isinstance(data, dict) or data.get("conversation_id") != expected_conversation_id:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN",
            "conversation mapping identity does not match the SSE-resolved conversation",
            True,
        )
    mapping = data.get("mapping") if isinstance(data, dict) else None
    if not isinstance(mapping, dict):
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "conversation mapping is missing", True
        )
    assistant_message_id = assistant_digest.get("message_id")
    if not isinstance(assistant_message_id, str) or not assistant_message_id:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "complete assistant message id is missing or malformed", True
        )

    user_matches = []
    assistant_matches = []
    assistant_parent_id = None
    for order, node in enumerate(mapping.values()):
        if not isinstance(node, dict):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "conversation mapping contains a malformed node", True
            )
        message = node.get("message")
        if message is None:
            continue
        if not isinstance(message, dict):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "conversation mapping contains a malformed message", True
            )
        message_id = message.get("id")
        if message_id not in (user_message_id, assistant_message_id):
            continue
        if not isinstance(message.get("author"), dict):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "target conversation message has no valid author", True
            )
        role = message["author"].get("role")
        expected_role = "user" if message_id == user_message_id else "assistant"
        if role != expected_role:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "target conversation message has the wrong role", True
            )
        content = message.get("content")
        if content is None:
            parts = []
        elif isinstance(content, dict):
            parts = content.get("parts")
            if parts is None:
                content_type = content.get("content_type")
                content_text = content.get("text")
                parts = [content_text] if content_type in ("code", "text") and isinstance(content_text, str) else []
            elif not isinstance(parts, list):
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN", "conversation message parts are malformed", True
                )
        else:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "conversation message content is malformed", True
            )
        texts, structured, malformed = _split_parts(parts)
        if structured or malformed:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "conversation contains non-text or malformed evidence", True
            )
        text = "".join(texts)
        ok, created = _as_ctime(message.get("create_time"))
        if not ok:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "conversation message timestamp is unavailable", True
            )
        if message_id == user_message_id:
            if text != prompt_text:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN", "submitted user message does not match the Attempt prompt", True
                )
            user_matches.append((created, order))
        else:
            if _assistant_text(texts) != reply:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN", "assistant message does not match the archived reply", True
                )
            assistant_matches.append((created, order))
            assistant_parent_id = node.get("parent")

    if len(user_matches) != 1 or len(assistant_matches) != 1:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "conversation mapping does not uniquely bind both message ids", True
        )
    if assistant_matches[0] <= user_matches[0]:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "assistant reply does not follow the submitted user message", True
        )
    if assistant_parent_id != user_message_id:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "assistant reply is not a direct child of the submitted user message", True
        )
    return assistant_message_id
SCAN_STATE_TTL_SECONDS = 600.0


def reconcile_session_create(
    api, prompt_file, prompt_text, user_message_id, submitted_at,
    conversation_id=None, archive_key=None, *, retry_429=True,
    max_probe_seconds=None, candidate_pacing_seconds=0.0,
    max_probe_candidates=None, lease_guard=None, scan_state=None,
):
    """GET-only reconciliation for an accepted session.create POST.

    A candidate is accepted only when its mapping contains the exact durable
    user_message_id and exact prompt, plus one terminal direct-child assistant
    response. This function never issues a conversation POST.
    """
    deadline = (
        time.monotonic() + max(0.0, float(max_probe_seconds))
        if max_probe_seconds is not None else None
    )

    def _check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "session.create reconciliation probe deadline exceeded",
                True,
                status=0,
            )

    def _check_lease():
        if lease_guard is not None and not lease_guard():
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "stale reconciliation fencing token",
                True,
                status=0,
            )

    pacing = max(0.0, float(candidate_pacing_seconds or 0.0))

    try:
        parsed_user_id = uuid.UUID(user_message_id)
    except (TypeError, ValueError, AttributeError) as exc:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "session.create message identity is invalid", True
        ) from exc
    if parsed_user_id.version != 4 or str(parsed_user_id) != user_message_id:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "session.create message identity is not canonical UUIDv4", True
        )
    if not isinstance(prompt_text, str) or not prompt_text:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "session.create prompt is unavailable for reconciliation", True
        )
    if not isinstance(submitted_at, str) or not submitted_at:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "session.create HTTP acceptance timestamp is missing", True
        )
    account = getattr(api, "account", None)
    if not isinstance(account, str) or not re.fullmatch(r"acct[1-9][0-9]*", account):
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "session.create reconciliation requires the original account", True
        )
    if getattr(api, "is_anon", False):
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "anonymous accounts cannot reconcile session.create", True
        )
    from src.session_ops.authority import validate_conversation_id

    def _extract_retry_after():
        try:
            retry_after = float(getattr(api, "last_failure_retry_after", None))
            if math.isfinite(retry_after) and retry_after >= 0.0:
                return retry_after
        except (TypeError, ValueError, OverflowError):
            pass
        headers = getattr(api, "last_headers", None)
        if isinstance(headers, dict):
            parsed = _as_float(headers.get("retry-after"), None)
            if parsed is not None and math.isfinite(parsed) and parsed >= 0.0:
                return parsed
        return None

    def _get_retry_delay(retry_index):
        delay = (1.0, 2.0, 4.0)[retry_index]
        retry_after = _extract_retry_after()
        if retry_after is not None:
            delay = max(delay, min(10.0, max(0.0, retry_after)))
        return delay

    def _is_retryable_get_status(status):
        return type(status) is int and (
            status == 0 or 500 <= status < 600
            or (retry_429 and status == 429)
        )

    def _retry_sleep(delay):
        _check_lease()
        if deadline is None:
            time.sleep(delay)
            _check_lease()
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "session.create reconciliation probe deadline exceeded",
                True,
                status=0,
            )
        time.sleep(min(delay, remaining))
        _check_lease()
        _check_deadline()

    if conversation_id:
        candidates = [{"id": conversation_id}]
        next_cursor = 0
        matches = []
        scan_captured_at = time.time()
        checked_ids = []
    else:
        import inspect

        expired_scan_state = (
            isinstance(scan_state, dict)
            and isinstance(scan_state.get("captured_at"), (int, float))
            and math.isfinite(scan_state["captured_at"])
            and time.time() - scan_state["captured_at"] > SCAN_STATE_TTL_SECONDS
        )
        valid_scan_state = (
            isinstance(scan_state, dict)
            and isinstance(scan_state.get("candidates"), list)
            and type(scan_state.get("cursor")) is int
            and isinstance(scan_state.get("matches"), list)
            and 0 <= scan_state["cursor"] < len(scan_state["candidates"])
            and isinstance(scan_state.get("captured_at"), (int, float))
            and math.isfinite(scan_state["captured_at"])
            and 0.0 <= time.time() - scan_state["captured_at"]
            <= SCAN_STATE_TTL_SECONDS
            and all(
                isinstance(candidate_id, str)
                for candidate_id in scan_state["candidates"]
            )
            and all(
                isinstance(match, dict)
                and isinstance(match.get("id"), str)
                and isinstance(match.get("reply"), str)
                for match in scan_state["matches"]
            )
        )
        if valid_scan_state:
            candidates = [
                {"id": candidate_id}
                for candidate_id in scan_state["candidates"]
            ]
            next_cursor = scan_state["cursor"]
            scan_captured_at = float(scan_state["captured_at"])
            checked_ids = list(dict.fromkeys(
                [
                    item for item in scan_state.get("checked_ids", [])
                    if isinstance(item, str)
                ]
                + [item["id"] for item in candidates[:next_cursor]]
            ))
            matches = [
                (match["id"], match["reply"])
                for match in scan_state["matches"]
            ]
            if len(matches) > 1:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN",
                    "session.create message identity appears in multiple conversations",
                    True,
                    status=200,
                )
        else:
            checked_ids = []
            matches = []
            if expired_scan_state:
                old_checked = scan_state.get("checked_ids", [])
                if isinstance(old_checked, list):
                    checked_ids.extend(
                        item for item in old_checked if isinstance(item, str)
                    )
                old_candidates = scan_state.get("candidates", [])
                old_cursor = scan_state.get("cursor", 0)
                if (
                    isinstance(old_candidates, list)
                    and type(old_cursor) is int
                    and old_cursor >= 0
                ):
                    checked_ids.extend(
                        item for item in old_candidates[:old_cursor]
                        if isinstance(item, str)
                    )
                checked_ids = list(dict.fromkeys(checked_ids))
                old_matches = scan_state.get("matches", [])
                if isinstance(old_matches, list):
                    matches = [
                        (item["id"], item["reply"])
                        for item in old_matches
                        if isinstance(item, dict)
                        and isinstance(item.get("id"), str)
                        and isinstance(item.get("reply"), str)
                    ]
            submitted_epoch = parse_utc_epoch(submitted_at)
            if submitted_epoch is None:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN", "session.create acceptance timestamp is invalid", True
                )
            for retry_index in range(4):
                _check_lease()
                _check_deadline()
                try:
                    api.last_failure_retry_after = None
                except Exception:
                    pass
                list_kwargs = {
                    "page_size": 100, "max_pages": 5, "timeout": 15,
                    "total_timeout": 25, "connect_timeout": 5, "read_timeout": 15,
                    "min_updated_epoch": submitted_epoch - 600,
                }
                if deadline is not None:
                    list_kwargs["deadline_monotonic"] = deadline
                if lease_guard is not None:
                    try:
                        parameters = inspect.signature(
                            api.list_conversations
                        ).parameters.values()
                        supports_guard = any(
                            parameter.name == "lease_guard"
                            or parameter.kind == inspect.Parameter.VAR_KEYWORD
                            for parameter in parameters
                        )
                    except (TypeError, ValueError):
                        supports_guard = False
                    if supports_guard:
                        list_kwargs["lease_guard"] = lease_guard
                conversations, list_status, detail = api.list_conversations(**list_kwargs)
                _check_lease()
                if (
                    list_status == 200
                    or not _is_retryable_get_status(list_status)
                    or retry_index == 3
                ):
                    break
                _retry_sleep(_get_retry_delay(retry_index))
            if list_status != 200 or detail:
                err = WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN",
                    "conversation list is incomplete during session.create reconciliation",
                    True,
                    status=list_status,
                )
                if list_status == 429:
                    err.retry_after = _extract_retry_after()
                raise err
            candidates = []
            for item in conversations:
                updated_epoch = parse_utc_epoch(item.get("updated"))
                # Unknown timestamps are retained as candidates, never silently
                # discarded; a failed GET therefore leaves the receipt unresolved.
                if updated_epoch is None or updated_epoch >= submitted_epoch - 600:
                    candidates.append(item)
            if len(candidates) > 200:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN", "too many recent conversations to safely reconcile session.create", True
                )
            checked_set = set(checked_ids)
            candidates = [
                item for item in candidates
                if item.get("id") not in checked_set
            ]
            if len(checked_set) + len({
                item["id"] for item in candidates
                if isinstance(item.get("id"), str)
            }) > 200:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN",
                    "too many recent conversations to safely reconcile session.create",
                    True,
                )
            next_cursor = 0
            scan_captured_at = time.time()

    api._require_secure_reply_archive = True
    api.last_user_message_id = user_message_id
    probe_limit = (
        max(1, int(max_probe_candidates))
        if not conversation_id and max_probe_candidates is not None
        else None
    )
    probe_count = 0
    while next_cursor < len(candidates):
        if probe_limit is not None and probe_count >= probe_limit:
            return {
                "_scan_pending": True,
                "account": account,
                "scan_state": {
                    "candidates": [candidate["id"] for candidate in candidates],
                    "cursor": next_cursor,
                    "captured_at": scan_captured_at,
                    "checked_ids": list(dict.fromkeys(
                        checked_ids
                        + [candidate["id"] for candidate in candidates[:next_cursor]]
                    )),
                    "matches": [
                        {"id": match[0], "reply": match[1]}
                        for match in matches
                    ],
                },
            }
        item = candidates[next_cursor]
        next_cursor += 1
        probe_count += 1
        if probe_count > 1:
            _check_lease()
            if deadline is not None and time.monotonic() + pacing >= deadline:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN",
                    "session.create reconciliation probe deadline exceeded",
                    True,
                    status=0,
                )
            if pacing > 0:
                time.sleep(pacing)
                _check_lease()
        _check_deadline()
        _check_lease()
        candidate_id = item.get("id")
        try:
            validate_conversation_id(candidate_id)
        except Exception:
            continue
        for retry_index in range(4):
            _check_lease()
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WorkItemSubmitEvidenceError(
                        "OUTCOME_UNKNOWN",
                        "session.create reconciliation probe deadline exceeded",
                        True,
                        status=0,
                    )
                request_timeouts = {
                    "timeout": min(15, remaining),
                    "total_timeout": min(25, remaining),
                    "connect_timeout": min(5, remaining),
                    "read_timeout": min(15, remaining),
                }
            else:
                request_timeouts = {
                    "timeout": 15,
                    "total_timeout": 25,
                    "connect_timeout": 5,
                    "read_timeout": 15,
                }
            try:
                api.last_failure_retry_after = None
            except Exception:
                pass
            status, raw_body = api.req(
                "GET", API_BASE + "/backend-api/conversation/" + candidate_id,
                **request_timeouts,
            )
            _check_lease()
            if (
                status == 200
                or not _is_retryable_get_status(status)
                or retry_index == 3
            ):
                break
            _retry_sleep(_get_retry_delay(retry_index))
        if status != 200:
            err = WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "candidate conversation GET failed during session.create reconciliation",
                True,
                status=status,
            )
            if status == 429:
                err.retry_after = _extract_retry_after()
            raise err
        if getattr(api, "account", None) != account:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "ChatGPT account changed during session.create reconciliation", True
            )
        try:
            mapping_data = json.loads(_as_text(raw_body))
            mapping = mapping_data.get("mapping") if isinstance(mapping_data, dict) else None
            if not isinstance(mapping, dict):
                raise ValueError("mapping missing")
            user_nodes = [
                node for node in mapping.values()
                if isinstance(node, dict)
                and isinstance(node.get("message"), dict)
                and node["message"].get("id") == user_message_id
            ]
        except Exception as exc:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "candidate conversation mapping is malformed", True
            ) from exc
        if not user_nodes:
            continue
        reply, complete = api.harvest_mapping_checked(raw_body)
        digest = reply_digest(raw_body)
        if (
            not complete or not isinstance(reply, str) or not reply or not digest
            or digest.get("chars") != len(reply)
            or digest.get("sha256") != hashlib.sha256(reply.encode("utf-8")).hexdigest()
        ):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "session.create mapping does not contain a complete assistant reply",
                True,
                status=200,
            )
        assistant_message_id = _verify_work_item_mapping(
            raw_body, user_message_id, prompt_text, digest, reply, candidate_id
        )
        terminal = [
            node.get("message") for node in mapping.values()
            if isinstance(node, dict) and isinstance(node.get("message"), dict)
            and node["message"].get("id") == assistant_message_id
        ]
        if (
            len(terminal) != 1
            or terminal[0].get("status") != "finished_successfully"
            or terminal[0].get("end_turn") is not True
            or terminal[0].get("recipient") not in (None, "all")
        ):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "session.create assistant response is not terminal", True,
                status=200,
            )
        matches.append((candidate_id, reply))
        if len(matches) > 1:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "session.create message identity appears in multiple conversations", True,
                status=200,
            )
    if len(matches) > 1:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN",
            "session.create message identity appears in multiple conversations",
            True,
            status=200,
        )
    if len(matches) != 1:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "session.create exact message identity has not been uniquely reconciled", True,
            status=200,
        )
    matched_conversation_id, matched_reply = matches[0]
    api._last_reply_text = matched_reply
    prompt_label = os.path.basename(os.fspath(prompt_file))
    archive_path = api.save_reply(matched_conversation_id, prompt_label, matched_reply, archive_key=archive_key) if archive_key is not None else api.save_reply(matched_conversation_id, prompt_label, matched_reply)
    if not archive_path:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "verified session.create reply could not be archived", True,
            status=200,
        )
    archive = _read_work_item_reply_archive(
        api, archive_path, matched_conversation_id, prompt_label, matched_reply
    )
    return {
        "conversation_id": matched_conversation_id, "account": account,
        "reply_state": "captured", "receipt_durable": True,
        **archive,
    }
def reconcile_work_item_submit(
    api,
    attempt_id,
    work_item_id,
    conv_id,
    session_link_id,
    prompt_file,
    prompt_text,
    user_message_id,
    http_status=200,
):
    """Collect and verify an already accepted WorkItem POST without sending again."""
    from src.session_ops.authority import validate_conversation_id, validate_work_item_id

    try:
        validate_work_item_id(work_item_id)
        validate_conversation_id(conv_id)
    except Exception as exc:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "accepted WorkItem identity is invalid", True
        ) from exc
    if http_status != 200:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "reconciliation requires a durable HTTP 200 acceptance checkpoint", True
        )
    if not isinstance(attempt_id, str) or not re.fullmatch(
        r"att_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        attempt_id,
    ):
        raise WorkItemSubmitEvidenceError("OUTCOME_UNKNOWN", "durable Attempt id is invalid", True)
    if not isinstance(session_link_id, str) or not re.fullmatch(
        r"sl_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        session_link_id,
    ):
        raise WorkItemSubmitEvidenceError("OUTCOME_UNKNOWN", "durable SessionLink id is invalid", True)
    if not isinstance(prompt_text, str) or not prompt_text:
        raise WorkItemSubmitEvidenceError("OUTCOME_UNKNOWN", "durable Attempt prompt is missing", True)
    try:
        parsed_user_id = uuid.UUID(user_message_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "durable user message id is missing or invalid", True
        ) from exc
    if parsed_user_id.version != 4 or str(parsed_user_id) != user_message_id:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "durable user message id is not a canonical UUIDv4", True
        )
    account = getattr(api, "account", None)
    if not isinstance(account, str) or not re.fullmatch(r"acct[1-9][0-9]*", account):
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "reconciliation requires the original pinned account", True
        )
    if getattr(api, "is_anon", False):
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "anonymous accounts cannot reconcile trusted WorkItem evidence", True
        )

    api._require_secure_reply_archive = True
    api.last_user_message_id = user_message_id
    try:
        get_status, mapping_body = api.req(
            "GET", API_BASE + "/backend-api/conversation/" + conv_id,
            timeout=15, total_timeout=25, connect_timeout=5, read_timeout=15,
        )
        if get_status != 200:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "accepted conversation is not yet verifiable by GET (status=%s)" % get_status,
                True,
                status=get_status,
            )
        reply, mapping_complete = api.harvest_mapping_checked(mapping_body)
        digest = reply_digest(mapping_body)
        reply_sha256 = hashlib.sha256(reply.encode("utf-8")).hexdigest() if isinstance(reply, str) else None
        if (
            not mapping_complete or not isinstance(reply, str) or not reply
            or not digest or digest.get("chars") != len(reply)
            or digest.get("sha256") != reply_sha256
        ):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "GET mapping does not prove a complete assistant reply", True
            )
        assistant_message_id = _verify_work_item_mapping(
            mapping_body, user_message_id, prompt_text, digest, reply, conv_id
        )
        mapping_data = json.loads(_as_text(mapping_body))
        mapping_nodes = mapping_data.get("mapping") if isinstance(mapping_data, dict) else None
        terminal_messages = [
            node.get("message")
            for node in mapping_nodes.values()
            if isinstance(node, dict)
            and isinstance(node.get("message"), dict)
            and node["message"].get("id") == assistant_message_id
        ] if isinstance(mapping_nodes, dict) else []
        if (
            len(terminal_messages) != 1
            or terminal_messages[0].get("status") != "finished_successfully"
            or terminal_messages[0].get("end_turn") is not True
            or terminal_messages[0].get("recipient") not in (None, "all")
        ):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "GET mapping does not prove a terminal finished assistant turn",
                True,
            )
        if getattr(api, "account", None) != account:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "ChatGPT account changed during WorkItem reconciliation", True
            )
        prompt_label = os.path.basename(os.fspath(prompt_file))
        archive_path = api.save_reply(conv_id, prompt_label, reply)
        if not archive_path:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "verified reply could not be archived during reconciliation", True
            )
        archive = _read_work_item_reply_archive(
            api, archive_path, conv_id, prompt_label, reply
        )
    except WorkItemSubmitEvidenceError:
        raise
    except Exception as exc:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "accepted WorkItem reconciliation failed: %s" % exc, True
        ) from exc

    api._last_reply_text = reply
    return {
        "evidence_version": 1,
        "attempt_operation": "work_item.submit.v1",
        "remote_operation": "session.send",
        "attempt_id": attempt_id,
        "work_item_id": work_item_id,
        "target_conversation_id": conv_id,
        "conversation_id": conv_id,
        "session_link_id": session_link_id,
        "account": account,
        "http_status": 200,
        "send_certainty": "SUBMITTED",
        "user_message_id": user_message_id,
        "assistant_message_id": assistant_message_id,
        "reply_complete": True,
        "reply_state": "captured",
        "prompt_chars": len(prompt_text),
        "prompt_sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
        "reply_chars": len(reply),
        "reply_sha256": reply_sha256,
        "mapping_sha256": hashlib.sha256(_as_text(mapping_body).encode("utf-8")).hexdigest(),
        **archive,
    }
