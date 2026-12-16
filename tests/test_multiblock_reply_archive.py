"""Regression tests for multi-block assistant reply archive preservation."""
import json
import os
from pathlib import Path
from types import SimpleNamespace


def _u(d: str) -> str:
    return f"{d * 8}-{d * 4}-4{d * 3}-8{d * 3}-{d * 12}"


CONV_ID, USER_MID, A1_ID, A2_ID, T1_ID, SIB_ID = (_u("3"), _u("4"), _u("5"), _u("6"), _u("7"), _u("9"))


def _msg(mid, role, ts, parts, *, ctype="text", end_turn=True, recipient="all", extra_content=None):
    content = {"content_type": ctype, "parts": parts} if parts is not None else {"content_type": ctype}
    if extra_content:
        content.update(extra_content)
    m = {"id": mid, "author": {"role": role}, "create_time": ts, "content": content}
    if role == "assistant":
        m.update({"status": "finished_successfully", "end_turn": end_turn, "recipient": recipient})
    return m


def _node(nid, parent, children, msg=None):
    return {"id": nid, "parent": parent, "children": children, "message": msg}


def _make_api(tmp_path, conv_id, raw_body_fn, *, harvest_override=None):
    from scripts import chatgpt_send as cs

    class _Api:
        account, is_anon, base_dir, _last_reply_text = "acct1", False, str(tmp_path / "acct1"), None

        def req(self, method, url, **kwargs):
            return (200, raw_body_fn()) if url.endswith("/backend-api/conversation/" + conv_id) else (404, "{}")

        def harvest_mapping_checked(self, body):
            return harvest_override(body) if harvest_override else cs.ChatGPTAPI.harvest_mapping_checked(body)

        def save_reply(self, cid, pfile, text, *, archive_key=None):
            if harvest_override is not None:
                replies_dir = Path(self.base_dir) / "replies"
                replies_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
                os.chmod(replies_dir, 0o700)
                p = replies_dir / f"reply-{cid[:8]}-create-{'0' * 32}.md"
                p.write_text(f"# reply for {cid[:8]} (prompt {os.path.basename(pfile)})\n\n{text}\n", encoding="utf-8")
                os.chmod(p, 0o600)
                return str(p)
            return cs.ChatGPTAPI.save_reply(self, cid, pfile, text, archive_key=archive_key)

    return _Api()


def _reconcile_submit(api, tmp_path, att_id="att_" + _u("1")):
    from scripts import chatgpt_send as cs
    return cs.reconcile_work_item_submit(
        api,
        attempt_id=att_id,
        work_item_id="wi_00000000-0000-4000-8000-000000000001",
        conv_id=CONV_ID,
        session_link_id="sl_" + _u("2"),
        prompt_file=str(tmp_path / "prompt.md"),
        prompt_text="review prompt",
        user_message_id=USER_MID,
        http_status=200,
    )


def test_reconcile_session_create_preserves_multiblock_reply_and_backfills_snapshot(tmp_path):
    from scripts import chatgpt_send as cs
    mapping = {
        "root": _node("root", None, ["u1"]),
        "u1": _node("u1", "root", ["a1"], _msg(USER_MID, "user", 100.0, ["audit prompt"])),
        "a1": _node("a1", "u1", ["th1"], _msg(A1_ID, "assistant", 101.0, ["## Part 1\nFirst half"])),
        "th1": _node("th1", "a1", ["a2"], _msg(T1_ID, "assistant", 102.0, [], ctype="thoughts")),
        "a2": _node("a2", "th1", [], _msg(A2_ID, "assistant", 103.0, ["## Part 2\nSecond half"])),
    }
    raw_body = json.dumps({"conversation_id": CONV_ID, "mapping": mapping})
    api = _make_api(tmp_path, CONV_ID, lambda: raw_body, harvest_override=lambda _b: ("## Part 2\nSecond half", True))
    res = cs.reconcile_session_create(
        api, prompt_file=str(tmp_path / "prompt.md"), prompt_text="audit prompt",
        user_message_id=USER_MID, submitted_at="2026-12-10T00:00:00Z", conversation_id=CONV_ID,
    )
    assert res["reply"] == "## Part 1\nFirst half\n\n## Part 2\nSecond half"
    assert res["assistant_message_id"] == A2_ID
    archived = Path(res["archive_path"]).read_text(encoding="utf-8")
    assert "## Part 1" in archived and "## Part 2" in archived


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


def test_reconcile_work_item_submit_preserves_multiblock_reply(tmp_path):
    mapping = {
        "root": _node("root", None, ["u1"]),
        "u1": _node("u1", "root", ["a1"], _msg(USER_MID, "user", 100.0, ["review prompt"])),
        "a1": _node("a1", "u1", ["tool1"], _msg(A1_ID, "assistant", 101.0, ["Part A"], end_turn=False)),
        "tool1": _node("tool1", "a1", ["a2"], _msg(T1_ID, "assistant", 102.0, None, ctype="code", recipient="python", extra_content={"text": "print(1)"})),
        "a2": _node("a2", "tool1", [], _msg(A2_ID, "assistant", 103.0, ["Part B"])),
    }
    raw_body = json.dumps({"conversation_id": CONV_ID, "mapping": mapping})
    res = _reconcile_submit(_make_api(tmp_path, CONV_ID, lambda: raw_body), tmp_path)
    assert res["assistant_message_id"] == A2_ID
    assert res["reply_chars"] == len("Part A\n\nPart B")
    assert "Part A\n\nPart B" in Path(res["archive_path"]).read_text(encoding="utf-8")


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


def test_reconcile_lineage_excludes_sibling_branch_and_fails_closed_on_structured(tmp_path):
    import pytest
    from scripts import chatgpt_send as cs
    mapping = {
        "root": _node("root", None, ["u1"]),
        "u1": _node("u1", "root", ["a1", "sib1"], _msg(USER_MID, "user", 100.0, ["review prompt"])),
        "a1": _node("a1", "u1", ["a2"], _msg(A1_ID, "assistant", 101.0, ["Part A"])),
        "sib1": _node("sib1", "u1", [], _msg(SIB_ID, "assistant", 102.0, ["WRONG SIBLING BRANCH"])),
        "a2": _node("a2", "a1", [], _msg(A2_ID, "assistant", 103.0, ["Part B"])),
    }
    api = _make_api(tmp_path, CONV_ID, lambda: json.dumps({"conversation_id": CONV_ID, "mapping": mapping}))
    archived = Path(_reconcile_submit(api, tmp_path)["archive_path"]).read_text(encoding="utf-8")
    assert "Part A\n\nPart B" in archived and "WRONG SIBLING BRANCH" not in archived

    # Intermediate structured non-text block on active lineage must fail closed (OUTCOME_UNKNOWN).
    mapping["a1"]["message"]["content"]["parts"] = [{"content_type": "image_asset_pointer", "asset_pointer": "file://x"}]
    with pytest.raises(cs.WorkItemSubmitEvidenceError) as exc_info:
        _reconcile_submit(api, tmp_path, att_id="att_11111111-1111-4111-8111-111111111112")
    assert exc_info.value.code == "OUTCOME_UNKNOWN"
    with pytest.raises(cs.WorkItemSubmitEvidenceError) as exc_direct:
        cs._collect_turn_assistant_reply(mapping, USER_MID, "Part B", assistant_message_id=A2_ID)
    assert exc_direct.value.code == "OUTCOME_UNKNOWN"

    # Missing lineage endpoints or disconnected single-node parent=None must fail closed.
    with pytest.raises(cs.WorkItemSubmitEvidenceError) as exc_missing:
        cs._collect_turn_assistant_reply(mapping, "missing-user-id", "Part B", assistant_message_id=A2_ID)
    assert exc_missing.value.code == "OUTCOME_UNKNOWN"
    disconnected = {
        "u1": _node("u1", None, [], _msg(USER_MID, "user", 100.0, ["prompt"])),
        "a2": _node("a2", None, [], _msg(A2_ID, "assistant", 103.0, ["Part B"])),
    }
    with pytest.raises(cs.WorkItemSubmitEvidenceError) as exc_disc:
        cs._collect_turn_assistant_reply(disconnected, USER_MID, "Part B", assistant_message_id=A2_ID)
    assert exc_disc.value.code == "OUTCOME_UNKNOWN"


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
