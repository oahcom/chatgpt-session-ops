"""Completed assistant reply extraction helpers for OperationRunnerMixin."""

from __future__ import annotations

from typing import Any

from .common import *  # noqa: F401,F403


def resolve_active_mapping_nodes(data: dict[str, Any], mapping: dict[str, Any]) -> tuple[list[Any], bool]:
    """Walk current_node -> root (cycle-safe) if present; else return mapping values."""
    cur = data.get("current_node")
    if isinstance(cur, str) and cur in mapping:
        chain, seen = [], set()
        while isinstance(cur, str) and cur in mapping and cur not in seen:
            seen.add(cur)
            node = mapping[cur]
            chain.append(node)
            cur = node.get("parent") if isinstance(node, dict) else None
        chain.reverse()
        return chain, True
    return list(mapping.values()), False


def _find_target_turn_boundary(cli: Any, active_nodes: list[Any], is_chain: bool) -> tuple[int | None, float | None]:
    last_user_idx, latest_user_ctime = None, None
    for idx, node in enumerate(active_nodes):
        msg = node.get("message") if isinstance(node, dict) else None
        author = msg.get("author") if isinstance(msg, dict) else None
        if not isinstance(author, dict) or author.get("role") != "user":
            continue
        if is_chain:
            last_user_idx = idx
            continue
        raw_ct = msg.get("create_time")
        ok_ct, ct = cli._as_ctime(raw_ct)
        if raw_ct is not None and ok_ct:
            if latest_user_ctime is None or ct >= latest_user_ctime:
                latest_user_ctime, last_user_idx = ct, idx
        elif raw_ct is None:
            last_user_idx = idx
    return last_user_idx, latest_user_ctime


def _is_target_complete(
    entries: list[tuple[float, int, str]], issues: list[tuple[float | None, int]], is_chain: bool
) -> bool:
    if not entries:
        return not issues
    lct, lidx, _ = entries[-1]
    return not any(
        (iidx >= lidx) if (is_chain or ict is None) else ((ict, iidx) >= (lct, lidx))
        for ict, iidx in issues
    )


def _classify_assistant_node(
    cli: Any, msg: dict[str, Any], in_target: bool, ok_ct: bool, ctime: float
) -> tuple[tuple[float, str] | None, bool]:
    recipient = msg.get("recipient")
    if recipient is not None and recipient != "all":
        return None, False
    status, content = msg.get("status"), msg.get("content")
    if "status" in msg and status != "finished_successfully":
        ctype = content.get("content_type") if isinstance(content, dict) else None
        return (None, True) if status == "in_progress" and in_target and ctype not in ("thoughts", "reasoning_recap") else (None, False)
    if "end_turn" in msg and msg.get("end_turn") not in ((True, None) if status == "finished_successfully" else (True,)):
        return None, False
    if not isinstance(content, dict):
        return None, in_target
    ctype = content.get("content_type")
    if ctype in ("thoughts", "reasoning_recap"):
        return None, False
    parts = content.get("parts")
    if parts is None:
        parts = [content["text"]] if ctype in ("code", "text") and isinstance(content.get("text"), str) else []
    elif not isinstance(parts, list):
        return None, in_target
    texts, structured, malformed = cli._split_parts(parts)
    if malformed or structured or not ok_ct:
        return None, in_target
    text = cli._assistant_text(texts)
    return ((ctime, text), False) if text else (None, False)


def _eval_turn_node(
    cli: Any, idx: int, node: Any, in_target: bool,
) -> tuple[tuple[float, int, str] | None, tuple[float | None, int] | None, bool]:
    if not isinstance(node, dict):
        return None, ((None, idx) if in_target else None), False
    msg = node.get("message")
    if msg is None:
        return None, None, False
    if not isinstance(msg, dict):
        return None, ((None, idx) if in_target else None), False
    raw_ct = msg.get("create_time")
    ok_ct, ctime = cli._as_ctime(raw_ct)
    issue_ct = ctime if (raw_ct is not None and ok_ct) else None
    author = msg.get("author")
    if not isinstance(author, dict):
        return None, ((issue_ct, idx) if in_target else None), False
    if author.get("role") != "assistant":
        return None, None, False
    entry, is_issue = _classify_assistant_node(cli, msg, in_target, ok_ct, ctime)
    if is_issue:
        return None, (issue_ct, idx), False
    return ((entry[0], idx, entry[1]) if entry is not None else None), None, True


def _load_mapping(raw: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except Exception:
        data = None
    mapping = data.get("mapping") if isinstance(data, dict) else None
    return (data, mapping) if isinstance(mapping, dict) and mapping else (None, None)


def _walk_active_chain(data: dict[str, Any], mapping: dict[str, Any]) -> set[str]:
    chain, cur = set(), data.get("current_node")
    while isinstance(cur, str) and cur and cur not in chain and isinstance(mapping.get(cur), dict):
        chain.add(cur)
        cur = mapping[cur].get("parent")
    return chain


def extract_completed_assistant_reply_for_user_message(
    cli: Any, raw: str, user_message_id: str, *, require_complete: bool = True, log_missing: Any = None
) -> tuple[tuple[float, str] | None, bool]:
    """Return completed assistant reply descending from user_message_id, scoped to that turn."""
    data, mapping = _load_mapping(raw)
    if mapping is None:
        return None, bool(cli._scan_mapping(raw)[1])
    user_key = next(
        (k for k, n in mapping.items() if isinstance(n, dict) and isinstance((m := n.get("message")), dict)
         and (m.get("id") == user_message_id or k == user_message_id)
         and isinstance(m.get("author"), dict) and m["author"].get("role") == "user"),
        None,
    )
    if user_key is None:
        comp = bool(cli._scan_mapping(raw)[1])
        if log_missing is not None:
            log_missing(len(mapping), comp)
        return None, comp

    def _descends(start_key: str, start_node: dict[str, Any]) -> bool:
        pid, seen = start_node.get("parent"), {start_key}
        while isinstance(pid, str) and pid and pid not in seen:
            if pid in (user_key, user_message_id):
                return True
            seen.add(pid)
            pnode = mapping.get(pid)
            if not isinstance(pnode, dict):
                return False
            pmsg = pnode.get("message")
            if isinstance(pmsg, dict):
                if pmsg.get("id") == user_message_id:
                    return True
                if isinstance(pmsg.get("author"), dict) and pmsg["author"].get("role") == "user":
                    return False
            pid = pnode.get("parent")
        return False

    active_chain = _walk_active_chain(data, mapping)
    matched, active_matched, issues = [], [], []
    for idx, (nk, node) in enumerate(mapping.items()):
        if not isinstance(node, dict) or not _descends(nk, node):
            continue
        entry, issue, _ = _eval_turn_node(cli, idx, node, True)
        if issue is not None:
            issues.append(issue)
        elif entry is not None:
            matched.append(entry)
            if nk in active_chain:
                active_matched.append(entry)
    candidates = sorted(active_matched or matched, key=lambda item: (item[0], item[1]))
    complete = _is_target_complete(candidates, issues, False)
    if require_complete and not complete:
        return None, False
    return ((candidates[-1][0], candidates[-1][2]), complete) if candidates else (None, complete)


class OperationRunnerExtractMixin:
    def _extract_completed_assistant_replies(
        self, raw: str, *, require_complete: bool = True
    ) -> tuple[list[str], bool]:
        timed, complete = self._extract_completed_assistant_replies_with_times(raw, require_complete=require_complete)
        return [txt for _ctime, txt in timed], complete

    def _extract_completed_assistant_replies_with_times(
        self, raw: str, *, require_complete: bool = True
    ) -> tuple[list[tuple[float, str]], bool]:
        """Return completed, user-facing assistant replies scoped to the active turn."""
        data, mapping = _load_mapping(raw)
        if mapping is None:
            rows, complete = self._cli._scan_mapping(raw)
            if require_complete and not complete:
                return [], False
            return [(0.0, txt) for _mid, role, txt in rows if role == "assistant" and isinstance(txt, str)], bool(complete)

        nodes, is_chain = resolve_active_mapping_nodes(data, mapping)
        last_uidx, latest_uct = _find_target_turn_boundary(self._cli, nodes, is_chain)
        entries, issues = [], []
        for idx, node in enumerate(nodes):
            msg = node.get("message") if isinstance(node, dict) else None
            raw_ct = msg.get("create_time") if isinstance(msg, dict) else None
            ok_ct, ct = self._cli._as_ctime(raw_ct)
            in_target = (
                (last_uidx is None or idx > last_uidx) if (is_chain or latest_uct is None or raw_ct is None or not ok_ct)
                else (ct >= latest_uct)
            )
            entry, issue, _ = _eval_turn_node(self._cli, idx, node, in_target)
            if issue is not None:
                issues.append(issue)
            elif entry is not None:
                entries.append(entry)
        if not is_chain:
            entries.sort(key=lambda item: (item[0], item[1]))
        complete = _is_target_complete(entries, issues, is_chain)
        return ([], False) if (require_complete and not complete) else ([(ct, txt) for ct, _i, txt in entries], complete)
