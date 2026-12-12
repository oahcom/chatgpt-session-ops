"""Regression tests for multi-block assistant reply archive preservation."""
import json
import os
from pathlib import Path
from types import SimpleNamespace


def test_scan_sse_preserves_multiblock_turn_and_resets_on_user():
    from scripts import chatgpt_send as cs
    sse = "\n".join([
        'data: {"message": {"id": "a1", "author": {"role": "assistant"}, "recipient": "all", "content": {"content_type": "text", "parts": ["Part 1"]}}}',
        'data: {"message": {"id": "th1", "author": {"role": "assistant"}, "recipient": "all", "content": {"content_type": "thoughts", "parts": ["thinking"]}}}',
        'data: {"message": {"id": "a2", "author": {"role": "assistant"}, "recipient": "all", "content": {"content_type": "text", "parts": ["Part 2"]}}}',
        "data: [DONE]",
    ])
    assert cs.ChatGPTAPI.extract_reply_sse_checked(sse)[:2] == ("Part 1\n\nPart 2", True)
    sse2 = "\n".join([
        'data: {"message": {"id": "a0", "author": {"role": "assistant"}, "content": {"content_type": "text", "parts": ["Old turn"]}}}',
        'data: {"message": {"id": "u1", "author": {"role": "user"}, "content": {"content_type": "text", "parts": ["Next"]}}}',
        'data: {"message": {"id": "a1", "author": {"role": "assistant"}, "content": {"content_type": "text", "parts": ["New turn"]}}}',
        "data: [DONE]",
    ])
    assert cs.ChatGPTAPI.extract_reply_sse_checked(sse2)[:2] == ("New turn", True)


def test_scan_sse_updates_same_id_and_skips_non_all_or_recap():
    from scripts import chatgpt_send as cs
    sse = "\n".join([
        'data: {"message": {"id": "a1", "author": {"role": "assistant"}, "recipient": "all", "content": {"content_type": "text", "parts": ["First"]}}}',
        'data: {"message": {"id": "a1", "author": {"role": "assistant"}, "recipient": "all", "content": {"content_type": "text", "parts": ["First updated"]}}}',
        'data: {"message": {"id": "t1", "author": {"role": "assistant"}, "recipient": "python", "content": {"content_type": "text", "parts": ["tool call"]}}}',
        'data: {"message": {"id": "r1", "author": {"role": "assistant"}, "recipient": "all", "content": {"content_type": "reasoning_recap", "parts": ["recap"]}}}',
        'data: {"message": {"id": "a2", "author": {"role": "assistant"}, "recipient": "all", "content": {"content_type": "text", "parts": ["Second"]}}}',
        "data: [DONE]",
    ])
    assert cs.ChatGPTAPI.extract_reply_sse_checked(sse)[:2] == ("First updated\n\nSecond", True)


def test_scan_sse_end_turn_completion_contract():
    """SSE [DONE] with trailing end_turn=False must report complete=False; missing or True end_turn reports True."""
    from scripts import chatgpt_send as cs

    sse_incomplete = "\n".join([
        'data: {"message": {"id": "a1", "author": {"role": "assistant"}, "recipient": "all", "end_turn": false, "content": {"content_type": "text", "parts": ["Partial"]}}}',
        "data: [DONE]",
    ])
    assert cs.ChatGPTAPI.extract_reply_sse_checked(sse_incomplete)[:2] == ("Partial", False)

    sse_complete_true = "\n".join([
        'data: {"message": {"id": "a1", "author": {"role": "assistant"}, "recipient": "all", "end_turn": false, "content": {"content_type": "text", "parts": ["Part 1"]}}}',
        'data: {"message": {"id": "a2", "author": {"role": "assistant"}, "recipient": "all", "end_turn": true, "content": {"content_type": "text", "parts": ["Part 2"]}}}',
        "data: [DONE]",
    ])
    assert cs.ChatGPTAPI.extract_reply_sse_checked(sse_complete_true)[:2] == ("Part 1\n\nPart 2", True)

    sse_missing_end_turn = "\n".join([
        'data: {"message": {"id": "a1", "author": {"role": "assistant"}, "recipient": "all", "content": {"content_type": "text", "parts": ["Legacy reply"]}}}',
        "data: [DONE]",
    ])
    assert cs.ChatGPTAPI.extract_reply_sse_checked(sse_missing_end_turn)[:2] == ("Legacy reply", True)

    # Empty [DONE] stream with no visible assistant block must report complete=False.
    assert cs.ChatGPTAPI.extract_reply_sse_checked("data: [DONE]\n")[:2] == ("", False)
