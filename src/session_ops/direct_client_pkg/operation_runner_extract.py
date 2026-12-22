"""Completed assistant reply extraction helpers for OperationRunnerMixin."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class OperationRunnerExtractMixin:
    def _extract_completed_assistant_replies(
        self, raw: str, *, require_complete: bool = True
    ) -> tuple[list[str], bool]:
        timed, complete = self._extract_completed_assistant_replies_with_times(
            raw, require_complete=require_complete
        )
        return [txt for _ctime, txt in timed], complete

    def _extract_completed_assistant_replies_with_times(
        self, raw: str, *, require_complete: bool = True
    ) -> tuple[list[tuple[float, str]], bool]:
        """Return completed, user-facing assistant replies from a conversation snapshot.

        Streaming snapshots from ChatGPT expose an assistant node with
        status='in_progress' and end_turn=False/None as soon as the first few
        tokens arrive, and intermediate tool calls use end_turn=False with
        non-'all' recipients (e.g. 'python', 'api_tool.call_tool'). Only
        finished, end-of-turn, user-visible assistant messages should count
        toward harvest completion and base_asst_count.
        """
        rows, complete = self._cli._scan_mapping(raw)
        if require_complete and not complete:
            return [], False
        try:
            data = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            data = None
        mapping = data.get("mapping") if isinstance(data, dict) else None
        if not isinstance(mapping, dict) or not mapping:
            # Preserve mock/unit-test compatibility when _scan_mapping is patched
            # with synthetic non-mapping or empty-mapping raw payloads.
            fallback = [
                (0.0, txt) for _mid, role, txt in rows
                if role == "assistant" and isinstance(txt, str)
            ]
            return fallback, bool(complete)

        completed: list[tuple[float, str]] = []
        for node in mapping.values():
            if not isinstance(node, dict):
                continue
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            author = msg.get("author")
            if not isinstance(author, dict) or author.get("role") != "assistant":
                continue
            if "status" in msg and msg.get("status") != "finished_successfully":
                continue
            if "end_turn" in msg and msg.get("end_turn") is not True:
                continue
            recipient = msg.get("recipient")
            if recipient is not None and recipient != "all":
                continue
            content = msg.get("content")
            if not isinstance(content, dict):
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
                continue
            texts, structured, malformed = self._cli._split_parts(parts)
            if malformed or structured:
                continue
            text = self._cli._assistant_text(texts)
            if not text:
                continue
            _ok, ctime = self._cli._as_ctime(msg.get("create_time"))
            completed.append((ctime, text))
        completed.sort(key=lambda item: item[0])
        return completed, bool(complete)
