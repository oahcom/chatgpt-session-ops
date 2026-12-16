"""Turn-scoped assistant reply extraction and HTTP 200 harvest diagnostics."""

from __future__ import annotations

import json
from typing import Any


def resolve_active_mapping_nodes(
    data: dict[str, Any], mapping: dict[str, Any]
) -> tuple[list[Any], bool]:
    """Return (nodes_in_order, is_chain) for the active conversation path.

    When top-level ``current_node`` resolves in ``mapping``, walk parent
    pointers back to the root (cycle-safe) and return root->tip order with
    ``is_chain=True``. Otherwise return ``list(mapping.values())`` with
    ``is_chain=False``.
    """
    current_node = data.get("current_node")
    if isinstance(current_node, str) and current_node in mapping:
        chain: list[Any] = []
        visited: set[str] = set()
        node_id: Any = current_node
        while (
            isinstance(node_id, str)
            and node_id in mapping
            and node_id not in visited
        ):
            visited.add(node_id)
            node = mapping[node_id]
            chain.append(node)
            node_id = node.get("parent") if isinstance(node, dict) else None
        chain.reverse()
        return chain, True
    return list(mapping.values()), False


def _find_target_turn_boundary(
    cli: Any, active_nodes: list[Any], is_chain: bool
) -> tuple[int | None, float | None]:
    last_user_idx: int | None = None
    latest_user_ctime: float | None = None
    for idx, node in enumerate(active_nodes):
        if not isinstance(node, dict):
            continue
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        author = msg.get("author")
        if not isinstance(author, dict) or author.get("role") != "user":
            continue
        if is_chain:
            last_user_idx = idx
        else:
            raw_ct = msg.get("create_time")
            ok_ct, ct = cli._as_ctime(raw_ct)
            if raw_ct is not None and ok_ct:
                if latest_user_ctime is None or ct >= latest_user_ctime:
                    latest_user_ctime = ct
                    last_user_idx = idx
            elif last_user_idx is None:
                last_user_idx = idx
    return last_user_idx, latest_user_ctime


def _node_in_target_turn(
    *,
    idx: int,
    is_chain: bool,
    last_user_idx: int | None,
    latest_user_ctime: float | None,
    raw_ct: Any,
    ok_ct: bool,
    ctime: float,
) -> bool:
    if is_chain:
        return last_user_idx is None or idx > last_user_idx
    if latest_user_ctime is not None and raw_ct is not None and ok_ct:
        return ctime >= latest_user_ctime
    return last_user_idx is None or idx > last_user_idx


def _is_target_complete(
    completed_entries: list[tuple[float, int, str]],
    target_issues: list[tuple[float | None, int]],
    is_chain: bool,
) -> bool:
    if not completed_entries:
        return not target_issues
    latest_ctime, latest_idx, _ = completed_entries[-1]
    for issue_ctime, issue_idx in target_issues:
        if is_chain:
            if issue_idx >= latest_idx:
                return False
        elif issue_ctime is not None:
            if (issue_ctime, issue_idx) >= (latest_ctime, latest_idx):
                return False
        elif issue_idx >= latest_idx:
            return False
    return True


def extract_completed_assistant_replies_with_times(
    cli: Any, raw: str, *, require_complete: bool = True
) -> tuple[list[tuple[float, str]], bool]:
    """Return completed, user-facing assistant replies from a conversation snapshot.

    Completeness for harvest is scoped to the target reply/active turn so
    historical turns containing structured parts (e.g. badges/boxes/images)
    or unusable timestamps do not permanently poison Turn 2+ harvesting,
    while still strictly rejecting malformed or incomplete target replies.
    """
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except Exception:
        data = None
    mapping = data.get("mapping") if isinstance(data, dict) else None
    if not isinstance(mapping, dict) or not mapping:
        # Preserve mock/unit-test compatibility when _scan_mapping is patched
        # with synthetic non-mapping or empty-mapping raw payloads.
        rows, complete = cli._scan_mapping(raw)
        if require_complete and not complete:
            return [], False
        fallback = [
            (0.0, txt) for _mid, role, txt in rows
            if role == "assistant" and isinstance(txt, str)
        ]
        return fallback, bool(complete)

    active_nodes, is_chain = resolve_active_mapping_nodes(data, mapping)
    last_user_idx, latest_user_ctime = _find_target_turn_boundary(
        cli, active_nodes, is_chain
    )

    completed_entries: list[tuple[float, int, str]] = []
    target_issues: list[tuple[float | None, int]] = []
    for idx, node in enumerate(active_nodes):
        if not isinstance(node, dict):
            if last_user_idx is None or idx > last_user_idx:
                target_issues.append((None, idx))
            continue
        msg = node.get("message")
        if msg is None:
            continue
        if not isinstance(msg, dict):
            if last_user_idx is None or idx > last_user_idx:
                target_issues.append((None, idx))
            continue
        raw_ct = msg.get("create_time")
        ok_ct, ctime = cli._as_ctime(raw_ct)
        in_target_turn = _node_in_target_turn(
            idx=idx,
            is_chain=is_chain,
            last_user_idx=last_user_idx,
            latest_user_ctime=latest_user_ctime,
            raw_ct=raw_ct,
            ok_ct=ok_ct,
            ctime=ctime,
        )
        issue_ct = ctime if (raw_ct is not None and ok_ct) else None

        author = msg.get("author")
        if not isinstance(author, dict):
            if in_target_turn:
                target_issues.append((issue_ct, idx))
            continue
        if author.get("role") != "assistant":
            continue
        status = msg.get("status")
        if "status" in msg and status != "finished_successfully":
            continue
        recipient = msg.get("recipient")
        if recipient is not None and recipient != "all":
            continue
        if "end_turn" in msg:
            end_turn = msg.get("end_turn")
            if status == "finished_successfully":
                if end_turn not in (True, None):
                    continue
            elif end_turn is not True:
                continue
        content = msg.get("content")
        if not isinstance(content, dict):
            if in_target_turn:
                target_issues.append((issue_ct, idx))
            continue
        ctype = content.get("content_type")
        if ctype in ("thoughts", "reasoning_recap"):
            continue
        parts = content.get("parts")
        if parts is None:
            if ctype in ("code", "text") and isinstance(content.get("text"), str):
                parts = [content["text"]]
            else:
                parts = []
        elif not isinstance(parts, list):
            if in_target_turn:
                target_issues.append((issue_ct, idx))
            continue
        texts, structured, malformed = cli._split_parts(parts)
        if malformed or structured or not ok_ct:
            if in_target_turn:
                target_issues.append((issue_ct, idx))
            continue
        text = cli._assistant_text(texts)
        if not text:
            continue
        completed_entries.append((ctime, idx, text))

    if not is_chain:
        completed_entries.sort(key=lambda item: (item[0], item[1]))

    target_complete = _is_target_complete(completed_entries, target_issues, is_chain)
    if require_complete and not target_complete:
        return [], False
    return [(ct, txt) for ct, _idx, txt in completed_entries], target_complete


def summarize_harvest_200_diag(
    cli: Any, raw: str | None
) -> tuple[str, str, str, int]:
    """Extract non-sensitive metadata from an HTTP 200 harvest snapshot."""
    raw_bytes = len(raw.encode("utf-8")) if isinstance(raw, str) else 0
    if not isinstance(raw, str) or not raw:
        return "missing", "missing", "missing", raw_bytes
    try:
        data = json.loads(raw)
    except Exception:
        return "invalid_json", "missing", "missing", raw_bytes
    if not isinstance(data, dict):
        return "invalid_shape", "missing", "missing", raw_bytes
    mapping = data.get("mapping")
    if not isinstance(mapping, dict) or not mapping:
        return "no_mapping", "missing", "missing", raw_bytes

    active_nodes, is_chain = resolve_active_mapping_nodes(data, mapping)
    latest_msg: dict[str, Any] | None = None
    latest_key: tuple[float, int] | None = None
    for idx, node in enumerate(active_nodes):
        if not isinstance(node, dict):
            continue
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        author = msg.get("author")
        if not isinstance(author, dict) or author.get("role") != "assistant":
            continue
        if is_chain:
            latest_msg = msg
        else:
            ok_ct, ctime = cli._as_ctime(msg.get("create_time"))
            key = (ctime if ok_ct else -1.0, idx)
            if latest_key is None or key >= latest_key:
                latest_key = key
                latest_msg = msg
    if latest_msg is None:
        return "no_assistant", "missing", "missing", raw_bytes
    latest_status = str(latest_msg.get("status")) if "status" in latest_msg else "missing"
    latest_end_turn = str(latest_msg.get("end_turn")) if "end_turn" in latest_msg else "missing"
    content = latest_msg.get("content")
    latest_ctype = (
        str(content.get("content_type"))
        if isinstance(content, dict) and "content_type" in content
        else "missing"
    )
    return latest_status, latest_end_turn, latest_ctype, raw_bytes
