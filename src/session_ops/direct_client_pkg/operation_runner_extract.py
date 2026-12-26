"""Completed assistant reply extraction helpers for OperationRunnerMixin."""

from __future__ import annotations

from typing import Any

from .common import *  # noqa: F401,F403


def resolve_active_mapping_nodes(data: dict[str, Any], mapping: dict[str, Any]) -> tuple[list[Any], bool]:
    """Walk current_node -> root (cycle-safe) if present; else return mapping values."""
    current_node = data.get("current_node")
    if isinstance(current_node, str) and current_node in mapping:
        chain, visited, node_id = [], set(), current_node
        while isinstance(node_id, str) and node_id in mapping and node_id not in visited:
            visited.add(node_id)
            node = mapping[node_id]
            chain.append(node)
            node_id = node.get("parent") if isinstance(node, dict) else None
        chain.reverse()
        return chain, True
    return list(mapping.values()), False


def _find_target_turn_boundary(cli: Any, active_nodes: list[Any], is_chain: bool) -> tuple[int | None, float | None]:
    last_user_idx: int | None = None
    latest_user_ctime: float | None = None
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
        elif latest_user_ctime is None:
            last_user_idx = idx
    return last_user_idx, latest_user_ctime


def _node_in_target_turn(
    idx: int, is_chain: bool, last_user_idx: int | None,
    latest_user_ctime: float | None, raw_ct: Any, ok_ct: bool, ctime: float,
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
        if is_chain or issue_ctime is None:
            if issue_idx >= latest_idx:
                return False
        elif (issue_ctime, issue_idx) >= (latest_ctime, latest_idx):
            return False
    return True


def _extract_node_parts(content: dict[str, Any]) -> tuple[list[Any] | None, bool]:
    ctype = content.get("content_type")
    if ctype in ("thoughts", "reasoning_recap"):
        return None, False
    parts = content.get("parts")
    if parts is None:
        return ([content["text"]], False) if ctype in ("code", "text") and isinstance(content.get("text"), str) else ([], False)
    return (parts, False) if isinstance(parts, list) else (None, True)


def _classify_assistant_node(
    cli: Any, msg: dict[str, Any], in_target_turn: bool, ok_ct: bool, ctime: float
) -> tuple[tuple[float, str] | None, bool]:
    recipient = msg.get("recipient")
    if recipient is not None and recipient != "all":
        return None, False
    status, content = msg.get("status"), msg.get("content")
    if "status" in msg and status != "finished_successfully":
        ctype = content.get("content_type") if isinstance(content, dict) else None
        return (None, True) if status == "in_progress" and in_target_turn and ctype not in ("thoughts", "reasoning_recap") else (None, False)
    if "end_turn" in msg:
        allowed = (True, None) if status == "finished_successfully" else (True,)
        if msg.get("end_turn") not in allowed:
            return None, False
    if not isinstance(content, dict):
        return None, in_target_turn
    parts, bad_parts = _extract_node_parts(content)
    if bad_parts or parts is None:
        return None, bool(bad_parts and in_target_turn)
    texts, structured, malformed = cli._split_parts(parts)
    if malformed or structured or not ok_ct:
        return None, in_target_turn
    text = cli._assistant_text(texts)
    return ((ctime, text), False) if text else (None, False)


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
        try:
            data = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            data = None
        mapping = data.get("mapping") if isinstance(data, dict) else None
        if not isinstance(mapping, dict) or not mapping:
            rows, complete = self._cli._scan_mapping(raw)
            if require_complete and not complete:
                return [], False
            return [(0.0, txt) for _mid, role, txt in rows if role == "assistant" and isinstance(txt, str)], bool(complete)

        active_nodes, is_chain = resolve_active_mapping_nodes(data, mapping)
        last_user_idx, latest_user_ctime = _find_target_turn_boundary(self._cli, active_nodes, is_chain)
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
            ok_ct, ctime = self._cli._as_ctime(raw_ct)
            in_target = _node_in_target_turn(idx, is_chain, last_user_idx, latest_user_ctime, raw_ct, ok_ct, ctime)
            issue_ct = ctime if (raw_ct is not None and ok_ct) else None
            author = msg.get("author")
            if not isinstance(author, dict):
                if in_target:
                    target_issues.append((issue_ct, idx))
                continue
            if author.get("role") != "assistant":
                continue
            entry, is_issue = _classify_assistant_node(self._cli, msg, in_target, ok_ct, ctime)
            if is_issue:
                target_issues.append((issue_ct, idx))
            elif entry is not None:
                completed_entries.append((entry[0], idx, entry[1]))
        if not is_chain:
            completed_entries.sort(key=lambda item: (item[0], item[1]))
        complete = _is_target_complete(completed_entries, target_issues, is_chain)
        if require_complete and not complete:
            return [], False
        return [(ct, txt) for ct, _idx, txt in completed_entries], complete
