"""Regression tests for multi-block assistant reply archive preservation."""
import json
import os
from pathlib import Path

def test_reconcile_session_create_preserves_multiblock_reply_and_backfills_snapshot(tmp_path):
    from scripts import chatgpt_send as cs
    conv_id, user_mid, asst_p1_id, asst_p2_id = (
        "33333333-3333-4333-8333-333333333333", "44444444-4444-4444-8444-444444444444",
        "55555555-5555-4555-8555-555555555555", "66666666-6666-4666-8666-666666666666",
    )
    mapping = {
        "root": {"id": "root", "message": None, "parent": None, "children": ["u1"]},
        "u1": {"id": "u1", "parent": "root", "children": ["a1"], "message": {"id": user_mid, "author": {"role": "user"}, "create_time": 100.0, "content": {"content_type": "text", "parts": ["audit prompt"]}}},
        "a1": {"id": "a1", "parent": "u1", "children": ["th1"], "message": {"id": asst_p1_id, "author": {"role": "assistant"}, "create_time": 101.0, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"content_type": "text", "parts": ["## Part 1\nFirst half"]}}},
        "th1": {"id": "th1", "parent": "a1", "children": ["a2"], "message": {"id": "77777777-7777-4777-8777-777777777777", "author": {"role": "assistant"}, "create_time": 102.0, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"content_type": "thoughts", "parts": []}}},
        "a2": {"id": "a2", "parent": "th1", "children": [], "message": {"id": asst_p2_id, "author": {"role": "assistant"}, "create_time": 103.0, "status": "finished_successfully", "end_turn": True, "recipient": "all", "content": {"content_type": "text", "parts": ["## Part 2\nSecond half"]}}},
    }
    raw_body = json.dumps({"conversation_id": conv_id, "mapping": mapping})
    class _FakeApi:
        account, is_anon, base_dir, _last_reply_text = "acct1", False, str(tmp_path / "acct1"), None
        def req(self, method, url, **kwargs): return (200, raw_body) if url.endswith("/backend-api/conversation/" + conv_id) else (404, "{}")
        def harvest_mapping_checked(self, body): return "## Part 2\nSecond half", True
        def save_reply(self, cid, pfile, text, *, archive_key=None):
            replies_dir = Path(self.base_dir) / "replies"
            replies_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(replies_dir, 0o700)
            p = replies_dir / f"reply-{cid[:8]}-create-{'0'*32}.md"
            p.write_text(f"# reply for {cid[:8]} (prompt {os.path.basename(pfile)})\n\n{text}\n", encoding="utf-8")
            os.chmod(p, 0o600)
            return str(p)
    res = cs.reconcile_session_create(_FakeApi(), prompt_file=str(tmp_path / "prompt.md"), prompt_text="audit prompt", user_message_id=user_mid, submitted_at="2026-12-10T00:00:00Z", conversation_id=conv_id)
    assert res["reply"] == "## Part 1\nFirst half\n\n## Part 2\nSecond half"
    assert res["assistant_message_id"] == asst_p2_id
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
    from scripts import chatgpt_send as cs
    conv_id = "33333333-3333-4333-8333-333333333333"
    user_mid = "44444444-4444-4444-8444-444444444444"
    a1_id = "55555555-5555-4555-8555-555555555555"
    a2_id = "66666666-6666-4666-8666-666666666666"
    mapping = {
        "root": {"id": "root", "message": None, "parent": None, "children": ["u1"]},
        "u1": {"id": "u1", "parent": "root", "children": ["a1"], "message": {
            "id": user_mid, "author": {"role": "user"}, "create_time": 100.0,
            "content": {"content_type": "text", "parts": ["review prompt"]},
        }},
        "a1": {"id": "a1", "parent": "u1", "children": ["tool1"], "message": {
            "id": a1_id, "author": {"role": "assistant"}, "create_time": 101.0,
            "status": "finished_successfully", "end_turn": False, "recipient": "all",
            "content": {"content_type": "text", "parts": ["Part A"]},
        }},
        "tool1": {"id": "tool1", "parent": "a1", "children": ["a2"], "message": {
            "id": "77777777-7777-4777-8777-777777777777", "author": {"role": "assistant"},
            "create_time": 102.0, "status": "finished_successfully", "end_turn": True,
            "recipient": "python", "content": {"content_type": "code", "text": "print(1)"},
        }},
        "a2": {"id": "a2", "parent": "tool1", "children": [], "message": {
            "id": a2_id, "author": {"role": "assistant"}, "create_time": 103.0,
            "status": "finished_successfully", "end_turn": True, "recipient": "all",
            "content": {"content_type": "text", "parts": ["Part B"]},
        }},
    }
    raw_body = json.dumps({"conversation_id": conv_id, "mapping": mapping})

    class _Api:
        account, is_anon, base_dir, _last_reply_text = "acct1", False, str(tmp_path / "acct1"), None
        harvest_mapping_checked = staticmethod(cs.ChatGPTAPI.harvest_mapping_checked)
        def req(self, method, url, **kwargs):
            return (200, raw_body) if url.endswith("/backend-api/conversation/" + conv_id) else (404, "{}")
        def save_reply(self, cid, pfile, text, *, archive_key=None):
            return cs.ChatGPTAPI.save_reply(self, cid, pfile, text, archive_key=archive_key)

    res = cs.reconcile_work_item_submit(
        _Api(),
        attempt_id="att_11111111-1111-4111-8111-111111111111",
        work_item_id="wi_00000000-0000-4000-8000-000000000001",
        conv_id=conv_id,
        session_link_id="sl_22222222-2222-4222-8222-222222222222",
        prompt_file=str(tmp_path / "prompt.md"),
        prompt_text="review prompt",
        user_message_id=user_mid,
        http_status=200,
    )
    assert res["assistant_message_id"] == a2_id
    assert res["reply_chars"] == len("Part A\n\nPart B")
    archived = Path(res["archive_path"]).read_text(encoding="utf-8")
    assert "Part A\n\nPart B" in archived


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


def test_harvest_memory_joins_multiblock_turn(tmp_path):
    from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
    (tmp_path / "accounts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runtime").mkdir(parents=True, exist_ok=True)
    client = ChatGPTDirectClient(str(tmp_path / "state.sqlite3"), repository_root=str(tmp_path), accounts_dir=str(tmp_path / "accounts"), runtime_dir=str(tmp_path / "runtime"))
    conv_id = "88888888-8888-4888-8888-888888888888"
    mapping = {
        "root": {"id": "root", "message": None, "parent": None, "children": ["u0"]},
        "u0": {"id": "u0", "parent": "root", "children": ["a0"], "message": {
            "id": "u0", "author": {"role": "user"}, "create_time": 100.0,
            "content": {"content_type": "text", "parts": ["old"]},
        }},
        "a0": {"id": "a0", "parent": "u0", "children": ["u1"], "message": {
            "id": "a0", "author": {"role": "assistant"}, "create_time": 105.0,
            "status": "finished_successfully", "end_turn": True, "recipient": "all",
            "content": {"content_type": "text", "parts": ["Old reply"]},
        }},
        "u1": {"id": "u1", "parent": "a0", "children": ["a1"], "message": {
            "id": "u1", "author": {"role": "user"}, "create_time": 200.0,
            "content": {"content_type": "text", "parts": ["new"]},
        }},
        "a1": {"id": "a1", "parent": "u1", "children": ["a2"], "message": {
            "id": "a1", "author": {"role": "assistant"}, "create_time": 205.0,
            "status": "finished_successfully", "end_turn": True, "recipient": "all",
            "content": {"content_type": "text", "parts": ["Block 1"]},
        }},
        "a2": {"id": "a2", "parent": "a1", "children": [], "message": {
            "id": "a2", "author": {"role": "assistant"}, "create_time": 210.0,
            "status": "finished_successfully", "end_turn": True, "recipient": "all",
            "content": {"content_type": "text", "parts": ["Block 2"]},
        }},
    }
    raw = json.dumps({"conversation_id": conv_id, "mapping": mapping})
    timed_msgs, complete = client._extract_completed_assistant_replies_with_times(raw, require_complete=True)
    assert complete is True
    assert len(timed_msgs) == 3
    turn_msgs = timed_msgs[1:]  # base_asst_count=1
    assert "\n\n".join(m[1] for m in turn_msgs if m[1]) == "Block 1\n\nBlock 2"


def test_reconcile_lineage_excludes_sibling_branch_and_fails_closed_on_structured(tmp_path):
    import pytest
    from scripts import chatgpt_send as cs

    conv_id = "33333333-3333-4333-8333-333333333333"
    user_mid = "44444444-4444-4444-8444-444444444444"
    a1_id = "55555555-5555-4555-8555-555555555555"
    a2_id = "66666666-6666-4666-8666-666666666666"
    sib_id = "99999999-9999-4999-8999-999999999999"
    mapping = {
        "root": {"id": "root", "message": None, "parent": None, "children": ["u1"]},
        "u1": {"id": "u1", "parent": "root", "children": ["a1", "sib1"], "message": {
            "id": user_mid, "author": {"role": "user"}, "create_time": 100.0,
            "content": {"content_type": "text", "parts": ["review prompt"]},
        }},
        "a1": {"id": "a1", "parent": "u1", "children": ["a2"], "message": {
            "id": a1_id, "author": {"role": "assistant"}, "create_time": 101.0,
            "status": "finished_successfully", "end_turn": True, "recipient": "all",
            "content": {"content_type": "text", "parts": ["Part A"]},
        }},
        "sib1": {"id": "sib1", "parent": "u1", "children": [], "message": {
            "id": sib_id, "author": {"role": "assistant"}, "create_time": 102.0,
            "status": "finished_successfully", "end_turn": True, "recipient": "all",
            "content": {"content_type": "text", "parts": ["WRONG SIBLING BRANCH"]},
        }},
        "a2": {"id": "a2", "parent": "a1", "children": [], "message": {
            "id": a2_id, "author": {"role": "assistant"}, "create_time": 103.0,
            "status": "finished_successfully", "end_turn": True, "recipient": "all",
            "content": {"content_type": "text", "parts": ["Part B"]},
        }},
    }
    raw_body = json.dumps({"conversation_id": conv_id, "mapping": mapping})

    class _Api:
        account, is_anon, base_dir, _last_reply_text = "acct1", False, str(tmp_path / "acct1"), None
        harvest_mapping_checked = staticmethod(cs.ChatGPTAPI.harvest_mapping_checked)
        def req(self, method, url, **kwargs):
            return (200, raw_body) if url.endswith("/backend-api/conversation/" + conv_id) else (404, "{}")
        def save_reply(self, cid, pfile, text, *, archive_key=None):
            return cs.ChatGPTAPI.save_reply(self, cid, pfile, text, archive_key=archive_key)

    res = cs.reconcile_work_item_submit(
        _Api(),
        attempt_id="att_11111111-1111-4111-8111-111111111111",
        work_item_id="wi_00000000-0000-4000-8000-000000000001",
        conv_id=conv_id,
        session_link_id="sl_22222222-2222-4222-8222-222222222222",
        prompt_file=str(tmp_path / "prompt.md"),
        prompt_text="review prompt",
        user_message_id=user_mid,
        http_status=200,
    )
    archived = Path(res["archive_path"]).read_text(encoding="utf-8")
    assert "Part A\n\nPart B" in archived
    assert "WRONG SIBLING BRANCH" not in archived

    # Intermediate structured non-text block on active lineage must fail closed (OUTCOME_UNKNOWN).
    mapping["a1"]["message"]["content"]["parts"] = [{"content_type": "image_asset_pointer", "asset_pointer": "file://x"}]
    raw_body = json.dumps({"conversation_id": conv_id, "mapping": mapping})
    with pytest.raises(cs.WorkItemSubmitEvidenceError) as exc_info:
        cs.reconcile_work_item_submit(
            _Api(),
            attempt_id="att_11111111-1111-4111-8111-111111111112",
            work_item_id="wi_00000000-0000-4000-8000-000000000001",
            conv_id=conv_id,
            session_link_id="sl_22222222-2222-4222-8222-222222222222",
            prompt_file=str(tmp_path / "prompt.md"),
            prompt_text="review prompt",
            user_message_id=user_mid,
            http_status=200,
        )
    assert exc_info.value.code == "OUTCOME_UNKNOWN"
    with pytest.raises(cs.WorkItemSubmitEvidenceError) as exc_direct:
        cs._collect_turn_assistant_reply(mapping, user_mid, "Part B", assistant_message_id=a2_id)
    assert exc_direct.value.code == "OUTCOME_UNKNOWN"


def test_harvest_stale_base_asst_count_filters_prev_turn():
    from datetime import datetime
    from types import SimpleNamespace
    from src.session_ops.direct_client_pkg.harvest_memory import HarvestMemoryMixin
    m = HarvestMemoryMixin.__new__(HarvestMemoryMixin)
    m._cli = SimpleNamespace(parse_utc_epoch=lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None)
    timed = [("2026-12-10T10:00:00Z", "old"), ("2026-12-10T10:05:01Z", "a"), ("2026-12-10T10:05:03Z", "b")]
    got = m._filter_turn_after_submit(timed, is_session_create=False, submitted_raw="2026-12-10T10:05:00Z")
    assert [x[1] for x in got] == ["a", "b"]
