# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

class WorkItemSubmitEvidenceError(RuntimeError):
    """A WorkItem send failed before evidence could be safely handed to SO."""

    def __init__(self, code, detail, outcome_unknown, status=None, *, in_progress=False):
        super().__init__(detail)
        self.code = code
        self.outcome_unknown = bool(outcome_unknown)
        self.status = status
        self.in_progress = bool(in_progress)
def _wir_validate_reply_archive_path(api, archive_path):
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
    return replies_dir, archive_path
def _read_work_item_reply_archive(api, archive_path, conv_id, prompt_file, reply):
    """Read back the exact full reply archive without following path symlinks."""
    replies_dir, archive_path = _wir_validate_reply_archive_path(api, archive_path)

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
        raw, total = _wir_read_archive_bytes(archive_fd)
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
def _wir_read_archive_bytes(archive_fd):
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
    return b"".join(chunks), total
def _wir_extract_message_texts(message):
    content = message.get("content")
    if content is None:
        parts = []
    else:
        if not isinstance(content, dict):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "conversation message content is malformed", True
            )
        parts = content.get("parts")
        if parts is None:
            content_type = content.get("content_type")
            content_text = content.get("text")
            parts = [content_text] if content_type in ("code", "text") and isinstance(content_text, str) else []
        if not isinstance(parts, list):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "conversation message parts are malformed", True
            )
    texts, structured, malformed = _split_parts(parts)
    if structured or malformed:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "conversation contains non-text or malformed evidence", True
        )
    return texts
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
    user_node_key, assistant_node_key, assistant_parent_id = _wir_scan_mapping_targets(
        mapping, user_message_id, prompt_text, assistant_message_id, reply
    )
    _wir_verify_mapping_lineage(
        mapping, user_message_id, user_node_key, assistant_node_key, assistant_parent_id
    )
    return assistant_message_id
def _wir_scan_mapping_targets(
    mapping, user_message_id, prompt_text, assistant_message_id, reply
):
    user_matches = []
    assistant_matches = []
    user_node_key = None
    assistant_node_key = None
    assistant_parent_id = None
    for order, (node_key, node) in enumerate(mapping.items()):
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
        texts = _wir_extract_message_texts(message)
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
            user_node_key = node_key
        else:
            if _assistant_text(texts) != reply:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN", "assistant message does not match the archived reply", True
                )
            assistant_matches.append((created, order))
            assistant_node_key = node_key
            assistant_parent_id = node.get("parent")

    if len(user_matches) != 1 or len(assistant_matches) != 1:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "conversation mapping does not uniquely bind both message ids", True
        )
    if assistant_matches[0] <= user_matches[0]:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "assistant reply does not follow the submitted user message", True
        )
    return user_node_key, assistant_node_key, assistant_parent_id
def _wir_verify_mapping_lineage(
    mapping, user_message_id, user_node_key, assistant_node_key, assistant_parent_id
):
    visited = {assistant_node_key}
    current_parent_id = assistant_parent_id
    lineage_valid = False
    for _ in range(len(mapping)):
        # Preserve the direct-child form used by existing mappings and tests:
        # the parent may be the message id even when its mapping key differs.
        if current_parent_id in (user_message_id, user_node_key):
            lineage_valid = True
            break
        if not isinstance(current_parent_id, str) or not current_parent_id:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "assistant reply lineage has a missing or malformed parent", True
            )
        if current_parent_id in visited:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "assistant reply lineage contains a cycle", True
            )
        visited.add(current_parent_id)
        parent_node = mapping.get(current_parent_id)
        if not isinstance(parent_node, dict):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "assistant reply lineage contains a dangling parent", True
            )
        parent_message = parent_node.get("message")
        if not isinstance(parent_message, dict):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "assistant reply lineage contains a missing or malformed message", True
            )
        author = parent_message.get("author")
        if not isinstance(author, dict):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "assistant reply lineage contains a missing or malformed author", True
            )
        role = author.get("role")
        if role == "user":
            if (
                current_parent_id == user_node_key
                and parent_message.get("id") == user_message_id
            ):
                lineage_valid = True
                break
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "assistant reply lineage crosses another user message", True
            )
        if role not in ("assistant", "tool", "system", "developer"):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "assistant reply lineage contains a disallowed role", True
            )
        current_parent_id = parent_node.get("parent")

    if not lineage_valid:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "assistant reply lineage does not reach the exact submitted user message", True
        )
def _wir_is_confirm_action_pause(
    mapping_data, mapping, candidate_id, user_nodes, user_message_id, prompt_text,
    *, require_prompt_match=True,
):
    if (
        not isinstance(mapping_data, dict)
        or not isinstance(mapping, dict)
        or mapping_data.get("conversation_id") != candidate_id
        or len(user_nodes) != 1
        or not isinstance(user_message_id, str)
        or not user_message_id
    ):
        return False
    user_node_key, user_node = user_nodes[0]
    user_msg = user_node.get("message") if isinstance(user_node, dict) else None
    user_author = user_msg.get("author") if isinstance(user_msg, dict) else None
    if (
        not isinstance(user_author, dict)
        or user_author.get("role") != "user"
        or user_msg.get("id") != user_message_id
    ):
        return False
    if require_prompt_match or prompt_text is not None:
        if not isinstance(prompt_text, str):
            return False
        try:
            if "".join(_wir_extract_message_texts(user_msg)) != prompt_text:
                return False
        except WorkItemSubmitEvidenceError:
            return False
    current_key = mapping_data.get("current_node")
    if not isinstance(current_key, str) or not current_key:
        return False
    current_node = mapping.get(current_key)
    msg = current_node.get("message") if isinstance(current_node, dict) else None
    author = msg.get("author") if isinstance(msg, dict) else None
    if (
        not isinstance(author, dict)
        or author.get("role") != "tool"
        or msg.get("status") != "finished_successfully"
        or msg.get("end_turn") is not True
    ):
        return False
    metadata = msg.get("metadata")
    jit = metadata.get("jit_plugin_data") if isinstance(metadata, dict) else None
    from_server = jit.get("from_server") if isinstance(jit, dict) else None
    if not isinstance(from_server, dict) or from_server.get("type") != "confirm_action":
        return False
    try:
        _wir_verify_mapping_lineage(
            mapping, user_message_id, user_node_key, current_key, current_node.get("parent")
        )
    except WorkItemSubmitEvidenceError:
        return False
    return True
def _wir_check_terminal_assistant(mapping, assistant_message_id, detail, *, status=None, detect_in_progress=False):
    terminal = [
        node.get("message") for node in mapping.values()
        if isinstance(node, dict) and isinstance(node.get("message"), dict)
        and node["message"].get("id") == assistant_message_id
    ] if isinstance(mapping, dict) else []
    if (
        len(terminal) != 1
        or terminal[0].get("status") != "finished_successfully"
        or terminal[0].get("end_turn") is not True
        or terminal[0].get("recipient") not in (None, "all")
    ):
        m = terminal[0] if len(terminal) == 1 else None
        is_in_progress = bool(
            detect_in_progress and m and m.get("recipient") in (None, "all")
            and (m.get("status") in (None, "in_progress") or (m.get("status") == "finished_successfully" and m.get("end_turn") is not True))
        )
        raise WorkItemSubmitEvidenceError("OUTCOME_UNKNOWN", detail, True, status=status, in_progress=is_in_progress)
def _wir_sc_validate_inputs(api, prompt_text, user_message_id, submitted_at):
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
    return account
class _WirSessionCreate:
    def __init__(self, api, deadline, lease_guard, retry_429):
        self.api = api
        self.deadline = deadline
        self.lease_guard = lease_guard
        self.retry_429 = retry_429

    def _check_deadline(self):
        deadline = self.deadline
        if deadline is not None and time.monotonic() >= deadline:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "session.create reconciliation probe deadline exceeded",
                True,
                status=0,
            )

    def _check_lease(self):
        lease_guard = self.lease_guard
        if lease_guard is not None and not lease_guard():
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "stale reconciliation fencing token",
                True,
                status=0,
            )

    def _extract_retry_after(self):
        api = self.api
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

    def _get_retry_delay(self, retry_index):
        delay = (1.0, 2.0, 4.0)[retry_index]
        retry_after = self._extract_retry_after()
        if retry_after is not None:
            delay = max(delay, min(10.0, max(0.0, retry_after)))
        return delay

    def _is_retryable_get_status(self, status):
        retry_429 = self.retry_429
        return type(status) is int and (
            status == 0 or 500 <= status < 600
            or (retry_429 and status == 429)
        )

    def _retry_sleep(self, delay):
        deadline = self.deadline
        self._check_lease()
        if deadline is None:
            time.sleep(delay)
            self._check_lease()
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
        self._check_lease()
        self._check_deadline()

    def _supports_lease_guard(self):
        import inspect
        try:
            parameters = inspect.signature(
                self.api.list_conversations
            ).parameters.values()
            return any(
                parameter.name == "lease_guard"
                or parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters
            )
        except (TypeError, ValueError):
            return False

    def _list_candidates(self, submitted_at):
        api = self.api
        deadline = self.deadline
        lease_guard = self.lease_guard
        submitted_epoch = parse_utc_epoch(submitted_at)
        if submitted_epoch is None:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "session.create acceptance timestamp is invalid", True
            )
        for retry_index in range(4):
            self._check_lease()
            self._check_deadline()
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
            if lease_guard is not None and self._supports_lease_guard():
                list_kwargs["lease_guard"] = lease_guard
            conversations, list_status, detail = api.list_conversations(**list_kwargs)
            self._check_lease()
            if (
                (list_status == 200 and not detail)
                or (list_status != 200 and not self._is_retryable_get_status(list_status))
                or retry_index == 3
            ):
                break
            if list_status == 200 and detail:
                import logging
                logging.getLogger(__name__).warning(
                    "session_create_reconcile_list_incomplete_retry account=%s retry_index=%d detail=%s",
                    getattr(api, "account", None),
                    retry_index,
                    detail,
                )
            self._retry_sleep(self._get_retry_delay(retry_index))
        if list_status != 200 or detail:
            err = WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "conversation list is incomplete during session.create reconciliation",
                True,
                status=list_status,
            )
            if list_status == 429:
                err.retry_after = self._extract_retry_after()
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
        return candidates

    def _request_timeouts(self):
        deadline = self.deadline
        if deadline is None:
            return {
                "timeout": 15,
                "total_timeout": 25,
                "connect_timeout": 5,
                "read_timeout": 15,
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "session.create reconciliation probe deadline exceeded",
                True,
                status=0,
            )
        return {
            "timeout": min(15, remaining),
            "total_timeout": min(25, remaining),
            "connect_timeout": min(5, remaining),
            "read_timeout": min(15, remaining),
        }

    def _fetch_candidate(self, candidate_id, *, allow_skip_404=False):
        api = self.api
        for retry_index in range(4):
            self._check_lease()
            request_timeouts = self._request_timeouts()
            try:
                api.last_failure_retry_after = None
            except Exception:
                pass
            status, raw_body = api.req(
                "GET", API_BASE + "/backend-api/conversation/" + candidate_id,
                **request_timeouts,
            )
            self._check_lease()
            if (
                status == 200
                or not self._is_retryable_get_status(status)
                or retry_index == 3
            ):
                break
            self._retry_sleep(self._get_retry_delay(retry_index))
        if status == 404 and allow_skip_404:
            import logging
            logging.getLogger(__name__).warning(
                "session_create_reconcile_skip_deleted_candidate account=%s candidate_id=%s status=404",
                getattr(api, "account", None),
                candidate_id,
            )
            return None
        if status != 200:
            err = WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "candidate conversation GET failed during session.create reconciliation",
                True,
                status=status,
            )
            if status == 429:
                err.retry_after = self._extract_retry_after()
            raise err
        return raw_body

    def _verify_candidate(self, raw_body, candidate_id, account, user_message_id, prompt_text):
        api = self.api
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
                (node_key, node) for node_key, node in mapping.items()
                if isinstance(node, dict)
                and isinstance(node.get("message"), dict)
                and node["message"].get("id") == user_message_id
            ]
        except Exception as exc:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "candidate conversation mapping is malformed", True, status=200
            ) from exc
        if not user_nodes:
            return None
        if _wir_is_confirm_action_pause(
            mapping_data, mapping, candidate_id, user_nodes, user_message_id, prompt_text
        ):
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "session.create paused awaiting tool confirmation (confirm_action)",
                True,
                status=200,
                in_progress=False,
            )
        reply, complete = api.harvest_mapping_checked(raw_body)
        digest = reply_digest(raw_body)
        if (
            not complete or not isinstance(reply, str) or not reply or not digest
            or digest.get("chars") != len(reply)
            or digest.get("sha256") != hashlib.sha256(reply.encode("utf-8")).hexdigest()
        ):
            is_in_progress = (
                not complete or not isinstance(reply, str) or not reply
            )
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN",
                "session.create mapping does not contain a complete assistant reply",
                True,
                status=200,
                in_progress=is_in_progress,
            )
        assistant_message_id = _verify_work_item_mapping(
            raw_body, user_message_id, prompt_text, digest, reply, candidate_id
        )
        _wir_check_terminal_assistant(
            mapping, assistant_message_id, "session.create assistant response is not terminal", status=200, detect_in_progress=True
        )
        return reply
def reconcile_session_create(
    api, prompt_file, prompt_text, user_message_id, submitted_at,
    conversation_id=None, archive_key=None, *, retry_429=True,
    max_probe_seconds=None, candidate_pacing_seconds=0.0,
    lease_guard=None,
):
    """GET-only reconciliation for an accepted session.create POST.

    A candidate is accepted only when its mapping contains the exact durable
    user_message_id and exact prompt, plus one terminal assistant whose parent
    lineage reaches that exact user message
    response. This function never issues a conversation POST.
    """
    deadline = (
        time.monotonic() + max(0.0, float(max_probe_seconds))
        if max_probe_seconds is not None else None
    )
    pacing = max(0.0, float(candidate_pacing_seconds or 0.0))
    account = _wir_sc_validate_inputs(api, prompt_text, user_message_id, submitted_at)
    from src.session_ops.authority import validate_conversation_id

    runner = _WirSessionCreate(api, deadline, lease_guard, retry_429)
    candidates = [{"id": conversation_id}] if conversation_id else runner._list_candidates(submitted_at)

    api._require_secure_reply_archive = True
    api.last_user_message_id = user_message_id
    matches = []
    for candidate_index, item in enumerate(candidates):
        if candidate_index > 0:
            runner._check_lease()
            if deadline is not None and time.monotonic() + pacing >= deadline:
                raise WorkItemSubmitEvidenceError(
                    "OUTCOME_UNKNOWN",
                    "session.create reconciliation probe deadline exceeded",
                    True,
                    status=0,
                )
            if pacing > 0:
                time.sleep(pacing)
                runner._check_lease()
        runner._check_deadline()
        runner._check_lease()
        candidate_id = item.get("id")
        try:
            validate_conversation_id(candidate_id)
        except Exception:
            continue
        raw_body = runner._fetch_candidate(candidate_id, allow_skip_404=not conversation_id)
        if raw_body is None:
            continue
        reply = runner._verify_candidate(
            raw_body, candidate_id, account, user_message_id, prompt_text
        )
        if reply is None:
            continue
        matches.append((candidate_id, reply))
        if len(matches) > 1:
            raise WorkItemSubmitEvidenceError(
                "OUTCOME_UNKNOWN", "session.create message identity appears in multiple conversations", True, status=200
            )
    if len(matches) != 1:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN",
            "session.create exact message identity has not been uniquely reconciled",
            True,
            status=200,
            in_progress=not conversation_id,
        )
    matched_conversation_id, matched_reply = matches[0]
    api._last_reply_text = matched_reply
    prompt_label = os.path.basename(os.fspath(prompt_file))
    archive_path = api.save_reply(matched_conversation_id, prompt_label, matched_reply, archive_key=archive_key) if archive_key is not None else api.save_reply(matched_conversation_id, prompt_label, matched_reply)
    if not archive_path:
        raise WorkItemSubmitEvidenceError(
            "OUTCOME_UNKNOWN", "verified session.create reply could not be archived", True, status=200
        )
    archive = _read_work_item_reply_archive(
        api, archive_path, matched_conversation_id, prompt_label, matched_reply
    )
    return {
        "conversation_id": matched_conversation_id, "account": account,
        "reply_state": "captured", "receipt_durable": True,
        **archive,
    }
def _wir_validate_submit_inputs(
    api, attempt_id, work_item_id, conv_id, session_link_id, prompt_text, user_message_id, http_status
):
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
    return account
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
    account = _wir_validate_submit_inputs(
        api, attempt_id, work_item_id, conv_id, session_link_id, prompt_text, user_message_id, http_status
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
        _wir_check_terminal_assistant(
            mapping_nodes,
            assistant_message_id,
            "GET mapping does not prove a terminal finished assistant turn",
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
