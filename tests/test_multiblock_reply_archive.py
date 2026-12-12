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


def test_harvest_memory_joins_multiblock_turn(tmp_path):
    from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
    (tmp_path / "accounts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runtime").mkdir(parents=True, exist_ok=True)
    client = ChatGPTDirectClient(
        str(tmp_path / "state.sqlite3"), repository_root=str(tmp_path),
        accounts_dir=str(tmp_path / "accounts"), runtime_dir=str(tmp_path / "runtime"),
    )
    try:
        mapping = {
            "root": _node("root", None, ["u0"]),
            "u0": _node("u0", "root", ["a0"], _msg("u0", "user", 100.0, ["old"])),
            "a0": _node("a0", "u0", ["u1"], _msg("a0", "assistant", 105.0, ["Old reply"])),
            "u1": _node("u1", "a0", ["a1"], _msg("u1", "user", 200.0, ["new"])),
            "a1": _node("a1", "u1", ["a2"], _msg("a1", "assistant", 205.0, ["Block 1"])),
            "a2": _node("a2", "a1", [], _msg("a2", "assistant", 210.0, ["Block 2"])),
        }
        raw = json.dumps({"conversation_id": _u("8"), "mapping": mapping})
        timed_msgs, complete = client._extract_completed_assistant_replies_with_times(raw, require_complete=True)
        assert complete is True and len(timed_msgs) == 3
        turn_msgs = client._select_turn_messages(
            timed_msgs, is_session_create=False, count_matched=True, base_asst_count=1, submitted_raw=200.0, raw=raw,
        )
        assert "\n\n".join(m[1] for m in turn_msgs if m[1]) == "Block 1\n\nBlock 2"
    finally:
        client.stop()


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


def test_harvest_select_turn_messages_overcount_undercount_skew_and_fallbacks():
    from scripts import chatgpt_send as cs
    from src.session_ops.direct_client_pkg.harvest_memory import HarvestMemoryMixin

    def _raw_turns(turns):
        mapping = {"root": _node("root", None, [])}
        prev = "root"
        for ti, blocks in enumerate(turns):
            uid = f"u{ti}"
            mapping[uid] = _node(uid, prev, [], _msg(uid, "user", 0.0, [f"p{ti}"]))
            mapping[prev]["children"].append(uid)
            prev = uid
            for bi, (ts, txt) in enumerate(blocks):
                aid = f"a{ti}_{bi}"
                ep = cs.parse_utc_epoch(ts)
                mapping[aid] = _node(aid, prev, [], _msg(aid, "assistant", ep if ep is not None else 0.0, [txt]))
                mapping[prev]["children"].append(aid)
                prev = aid
        return json.dumps({"conversation_id": _u("8"), "current_node": prev, "mapping": mapping})

    m = HarvestMemoryMixin.__new__(HarvestMemoryMixin)
    m._cli = cs
    timed = [(100.0, "pong"), (205.0, "B1"), (210.0, "B2")]
    raw_timed = _raw_turns([[(100.0, "pong")], [(205.0, "B1"), (210.0, "B2")]])
    raw_create = _raw_turns([[(100.0, "pong"), (205.0, "B1"), (210.0, "B2")]])

    # (a) base_asst_count overcount with count_matched=True must NOT drop B1
    got_a = m._select_turn_messages(timed, is_session_create=False, count_matched=True, base_asst_count=2, submitted_raw=200.0, raw=raw_timed)
    assert [x[1] for x in got_a] == ["B1", "B2"]

    # (b) base_asst_count overcount with count_matched=False (time_matched=True) must keep B1 & B2
    got_b = m._select_turn_messages(timed, is_session_create=False, count_matched=False, base_asst_count=3, submitted_raw=200.0, raw=raw_timed)
    assert [x[1] for x in got_b] == ["B1", "B2"]

    # (c) base_asst_count undercount filters pre-submission message
    got_c = m._select_turn_messages(timed, is_session_create=False, count_matched=True, base_asst_count=0, submitted_raw=200.0, raw=raw_timed)
    assert [x[1] for x in got_c] == ["B1", "B2"]

    # (d) genuine clock drift (post empty, replies within -5.0s margin) preserves B1 & B2
    skewed = [(100.0, "pong"), (203.0, "B1"), (205.0, "B2")]
    raw_skewed = _raw_turns([[(100.0, "pong")], [(203.0, "B1"), (205.0, "B2")]])
    got_d = m._select_turn_messages(skewed, is_session_create=False, count_matched=True, base_asst_count=1, submitted_raw=206.0, raw=raw_skewed)
    assert [x[1] for x in got_d] == ["B1", "B2"]

    # (e) missing submitted_raw safely falls back to base_asst_count slice
    got_e = m._select_turn_messages(timed, is_session_create=False, count_matched=True, base_asst_count=1, submitted_raw=None, raw=raw_timed)
    assert [x[1] for x in got_e] == ["B1", "B2"]

    # (f) is_session_create=True preserves full timed_msgs
    got_f = m._select_turn_messages(timed, is_session_create=True, count_matched=True, base_asst_count=2, submitted_raw=200.0, raw=raw_create)
    assert [x[1] for x in got_f] == ["pong", "B1", "B2"]

    # (g) rapid back-to-back turn (prev within 5s before submit) must not bleed into current turn
    rapid = [(198.0, "prev_turn"), (205.0, "curr_turn")]
    raw_rapid = _raw_turns([[(198.0, "prev_turn")], [(205.0, "curr_turn")]])
    got_g = m._select_turn_messages(rapid, is_session_create=False, count_matched=True, base_asst_count=1, submitted_raw=200.0, raw=raw_rapid)
    assert [x[1] for x in got_g] == ["curr_turn"]

    # ISO timestamp strings work identically
    iso_timed = [("2026-12-10T10:00:00Z", "old"), ("2026-12-10T10:05:01Z", "a"), ("2026-12-10T10:05:03Z", "b")]
    raw_iso = _raw_turns([[("2026-12-10T10:00:00Z", "old")], [("2026-12-10T10:05:01Z", "a"), ("2026-12-10T10:05:03Z", "b")]])
    got_iso = m._select_turn_messages(iso_timed, is_session_create=False, count_matched=True, base_asst_count=2, submitted_raw="2026-12-10T10:05:00Z", raw=raw_iso)
    assert [x[1] for x in got_iso] == ["a", "b"]

    # Missing, empty, non-JSON, or empty-mapping raw must fail closed ([]).
    for bad_raw in (None, "", "not-json", "{}", '{"mapping": {}}'):
        assert m._select_turn_messages(timed, is_session_create=False, count_matched=True, base_asst_count=1, submitted_raw=200.0, raw=bad_raw) == []


def test_harvest_select_turn_messages_post_excludes_prior_turn_within_5s_window():
    from scripts import chatgpt_send as cs
    from src.session_ops.direct_client_pkg.harvest_memory import HarvestMemoryMixin

    m = HarvestMemoryMixin.__new__(HarvestMemoryMixin)
    m._cli = cs
    timed_msgs = [(198.0, "prior_turn"), (205.0, "curr_part_1"), (210.0, "curr_part_2")]
    mapping = {
        "root": _node("root", None, ["u0"]),
        "u0": _node("u0", "root", ["a0"], _msg("u0", "user", 190.0, ["p0"])),
        "a0": _node("a0", "u0", ["u1"], _msg("a0", "assistant", 198.0, ["prior_turn"])),
        "u1": _node("u1", "a0", ["a1"], _msg("u1", "user", 200.0, ["p1"])),
        "a1": _node("a1", "u1", ["a2"], _msg("a1", "assistant", 205.0, ["curr_part_1"])),
        "a2": _node("a2", "a1", [], _msg("a2", "assistant", 210.0, ["curr_part_2"])),
    }
    raw = json.dumps({"conversation_id": _u("8"), "current_node": "a2", "mapping": mapping})
    got = m._select_turn_messages(
        timed_msgs,
        is_session_create=False,
        count_matched=True,
        base_asst_count=0,
        submitted_raw=200.0,
        raw=raw,
    )
    assert [x[0] for x in got] == [205.0, 210.0]
    assert [x[1] for x in got] == ["curr_part_1", "curr_part_2"]


def test_harvest_select_turn_messages_truncates_at_subsequent_user_turn(tmp_path):
    """Cross-turn guard: keep current multi-block turn, exclude old and later turns."""
    from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

    (tmp_path / "accounts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runtime").mkdir(parents=True, exist_ok=True)
    client = ChatGPTDirectClient(
        str(tmp_path / "state.sqlite3"),
        repository_root=str(tmp_path),
        accounts_dir=str(tmp_path / "accounts"),
        runtime_dir=str(tmp_path / "runtime"),
    )
    try:
        mapping = {
            "root": _node("root", None, ["u0"]),
            "u0": _node("u0", "root", ["a0"], _msg("u0", "user", 100.0, ["old prompt"])),
            "a0": _node("a0", "u0", ["u1"], _msg("a0", "assistant", 105.0, ["Old reply"])),
            "u1": _node("u1", "a0", ["a1"], _msg("u1", "user", 200.0, ["current prompt"])),
            "a1": _node("a1", "u1", ["th1"], _msg("a1", "assistant", 205.0, ["Current block 1"])),
            "th1": _node("th1", "a1", ["a2"], _msg("th1", "assistant", 207.0, [], ctype="thoughts")),
            "a2": _node("a2", "th1", ["u2"], _msg("a2", "assistant", 210.0, ["Current block 2"])),
            "u2": _node("u2", "a2", ["a3"], _msg("u2", "user", 250.0, ["later unrelated prompt"])),
            "a3": _node("a3", "u2", ["a4"], _msg("a3", "assistant", 255.0, ["Later turn block 1"])),
            "a4": _node("a4", "a3", [], _msg("a4", "assistant", 260.0, ["Later turn block 2"])),
        }
        raw = json.dumps({"conversation_id": _u("8"), "mapping": mapping})
        timed_msgs, complete = client._extract_completed_assistant_replies_with_times(
            raw, require_complete=True
        )
        assert complete is True and len(timed_msgs) == 5
        turn_msgs = client._select_turn_messages(
            timed_msgs,
            is_session_create=False,
            count_matched=True,
            base_asst_count=1,
            submitted_raw=200.0,
            raw=raw,
        )
        assert [m[1] for m in turn_msgs] == ["Current block 1", "Current block 2"]
        assert "\n\n".join(m[1] for m in turn_msgs if m[1]) == "Current block 1\n\nCurrent block 2"
        # Verify 5s clock-skew fallback preserves all blocks of the anchored user turn.
        skew_msgs = client._select_turn_messages(
            timed_msgs[:3],
            is_session_create=False,
            count_matched=True,
            base_asst_count=1,
            submitted_raw=212.0,
            raw=raw,
        )
        assert [m[1] for m in skew_msgs] == ["Current block 1", "Current block 2"]
    finally:
        client.stop()


def test_harvest_select_turn_messages_preserves_multiblock_straddling_submitted_at(tmp_path):
    """Clock skew straddling submitted_at (sub_ep - 3s and sub_ep + 3s) keeps both blocks."""
    from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

    (tmp_path / "accounts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runtime").mkdir(parents=True, exist_ok=True)
    client = ChatGPTDirectClient(
        str(tmp_path / "state.sqlite3"),
        repository_root=str(tmp_path),
        accounts_dir=str(tmp_path / "accounts"),
        runtime_dir=str(tmp_path / "runtime"),
    )
    try:
        sub_ep = 200.0
        mapping = {
            "root": _node("root", None, ["u0"]),
            "u0": _node("u0", "root", ["a0"], _msg("u0", "user", 100.0, ["old prompt"])),
            "a0": _node("a0", "u0", ["u1"], _msg("a0", "assistant", 105.0, ["Old reply"])),
            "u1": _node("u1", "a0", ["a1"], _msg("u1", "user", sub_ep - 4.0, ["current prompt"])),
            "a1": _node("a1", "u1", ["th1"], _msg("a1", "assistant", sub_ep - 3.0, ["Pre-submit block"])),
            "th1": _node("th1", "a1", ["a2"], _msg("th1", "assistant", sub_ep - 1.0, [], ctype="thoughts")),
            "a2": _node("a2", "th1", ["u2"], _msg("a2", "assistant", sub_ep + 3.0, ["Post-submit block"])),
            "u2": _node("u2", "a2", ["a3"], _msg("u2", "user", 250.0, ["later prompt"])),
            "a3": _node("a3", "u2", [], _msg("a3", "assistant", 255.0, ["Later turn block"])),
        }
        raw = json.dumps({"conversation_id": _u("8"), "mapping": mapping})
        timed_msgs, complete = client._extract_completed_assistant_replies_with_times(
            raw, require_complete=True
        )
        assert complete is True and len(timed_msgs) == 4
        turn_msgs = client._select_turn_messages(
            timed_msgs,
            is_session_create=False,
            count_matched=True,
            base_asst_count=1,
            submitted_raw=sub_ep,
            raw=raw,
        )
        assert [m[1] for m in turn_msgs] == ["Pre-submit block", "Post-submit block"]
        assert [m[0] for m in turn_msgs] == [sub_ep - 3.0, sub_ep + 3.0]
    finally:
        client.stop()


def test_harvest_select_turn_messages_broken_lineage_and_timeless_next_user_fails_closed(tmp_path):
    """Broken lineage on first block + subsequent user missing create_time must fail closed."""
    from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

    (tmp_path / "accounts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runtime").mkdir(parents=True, exist_ok=True)
    client = ChatGPTDirectClient(
        str(tmp_path / "state.sqlite3"),
        repository_root=str(tmp_path),
        accounts_dir=str(tmp_path / "accounts"),
        runtime_dir=str(tmp_path / "runtime"),
    )
    try:
        mapping = {
            "a1": _node("a1", "missing_parent", ["u2"], _msg("a1", "assistant", 205.0, ["Broken lineage block"])),
            "u2": _node("u2", "a1", ["a2"], _msg("u2", "user", None, ["next user prompt without create_time"])),
            "a2": _node("a2", "u2", [], _msg("a2", "assistant", 210.0, ["Next turn assistant reply"])),
        }
        raw = json.dumps({"conversation_id": _u("8"), "mapping": mapping})
        timed_msgs, complete = client._extract_completed_assistant_replies_with_times(
            raw, require_complete=True
        )
        assert complete is True and [m[1] for m in timed_msgs] == ["Next turn assistant reply"]
        turn_msgs = client._select_turn_messages(
            [(205.0, "Broken lineage block"), (210.0, "Next turn assistant reply")],
            is_session_create=False,
            count_matched=True,
            base_asst_count=0,
            submitted_raw=200.0,
            raw=raw,
        )
        assert turn_msgs == []
        # Unmatched candidate ('not found' in extracted) must also fail closed.
        unmatched = client._select_turn_messages(
            [(205.0, "Not in mapping"), (210.0, "Next turn assistant reply")],
            is_session_create=False,
            count_matched=True,
            base_asst_count=0,
            submitted_raw=200.0,
            raw=raw,
        )
        assert unmatched == []
    finally:
        client.stop()


def test_harvest_preserves_intermediate_end_turn_false_block_straddling_submitted_at(tmp_path):
    """Intermediate end_turn=False block at sub_ep-3s + terminal end_turn=True at sub_ep+3s must both survive harvest."""
    from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

    (tmp_path / "accounts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runtime").mkdir(parents=True, exist_ok=True)
    client = ChatGPTDirectClient(
        str(tmp_path / "state.sqlite3"),
        repository_root=str(tmp_path),
        accounts_dir=str(tmp_path / "accounts"),
        runtime_dir=str(tmp_path / "runtime"),
    )
    try:
        sub_ep = 200.0
        incomplete_mapping = {
            "root": _node("root", None, ["u0"]),
            "u0": _node("u0", "root", ["a0"], _msg("u0", "user", 100.0, ["old prompt"])),
            "a0": _node("a0", "u0", ["u1"], _msg("a0", "assistant", 105.0, ["Old reply"], end_turn=True)),
            "u1": _node("u1", "a0", ["a1"], _msg("u1", "user", sub_ep - 4.0, ["current prompt"])),
            "a1": _node("a1", "u1", [], _msg("a1", "assistant", sub_ep - 3.0, ["Intermediate block"], end_turn=False)),
        }
        inc_raw = json.dumps({"conversation_id": _u("8"), "mapping": incomplete_mapping})
        inc_msgs, inc_complete = client._extract_completed_assistant_replies_with_times(
            inc_raw, require_complete=True
        )
        assert inc_complete is True
        assert [m[1] for m in inc_msgs] == ["Old reply"]

        complete_mapping = {
            **incomplete_mapping,
            "a1": _node("a1", "u1", ["tool1"], _msg("a1", "assistant", sub_ep - 3.0, ["Intermediate block"], end_turn=False)),
            "tool1": _node("tool1", "a1", ["a2"], _msg("tool1", "assistant", sub_ep - 1.0, None, ctype="code", end_turn=False, recipient="python", extra_content={"text": "print(1)"})),
            "a2": _node("a2", "tool1", ["u2"], _msg("a2", "assistant", sub_ep + 3.0, ["Terminal block"], end_turn=True)),
            "u2": _node("u2", "a2", ["a3"], _msg("u2", "user", 250.0, ["later prompt"])),
            "a3": _node("a3", "u2", [], _msg("a3", "assistant", 255.0, ["Later turn block"], end_turn=True)),
        }
        raw = json.dumps({"conversation_id": _u("8"), "mapping": complete_mapping})
        timed_msgs, complete = client._extract_completed_assistant_replies_with_times(
            raw, require_complete=True
        )
        assert complete is True and len(timed_msgs) == 4
        turn_msgs = client._select_turn_messages(
            timed_msgs,
            is_session_create=False,
            count_matched=True,
            base_asst_count=1,
            submitted_raw=sub_ep,
            raw=raw,
        )
        assert [m[1] for m in turn_msgs] == ["Intermediate block", "Terminal block"]
        assert [m[0] for m in turn_msgs] == [sub_ep - 3.0, sub_ep + 3.0]
    finally:
        client.stop()


def test_harvest_excludes_sibling_branch_and_fails_closed_without_parent_lineage(tmp_path):
    """Same-user sibling branch must never be concatenated; orphan blocks without parent links fail closed."""
    from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient

    (tmp_path / "accounts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runtime").mkdir(parents=True, exist_ok=True)
    client = ChatGPTDirectClient(
        str(tmp_path / "state.sqlite3"),
        repository_root=str(tmp_path),
        accounts_dir=str(tmp_path / "accounts"),
        runtime_dir=str(tmp_path / "runtime"),
    )
    try:
        mapping = {
            "root": _node("root", None, ["u1"]),
            "u1": _node("u1", "root", ["a1", "sib1"], _msg("u1", "user", 200.0, ["prompt"])),
            "a1": _node("a1", "u1", ["a2"], _msg("a1", "assistant", 205.0, ["Block A1"], end_turn=False)),
            "a2": _node("a2", "a1", [], _msg("a2", "assistant", 210.0, ["Block A2"], end_turn=True)),
            "sib1": _node("sib1", "u1", [], _msg("sib1", "assistant", 215.0, ["SIBLING BRANCH"], end_turn=True)),
        }
        raw_active = json.dumps({"conversation_id": _u("8"), "current_node": "a2", "mapping": mapping})
        timed_active, complete = client._extract_completed_assistant_replies_with_times(raw_active, require_complete=True)
        assert complete is True
        assert [m[1] for m in timed_active] == ["Block A1", "Block A2"]
        scoped_active = client._select_turn_messages(
            [(205.0, "Block A1"), (210.0, "Block A2"), (215.0, "SIBLING BRANCH")],
            is_session_create=False,
            count_matched=True,
            base_asst_count=0,
            submitted_raw=200.0,
            raw=raw_active,
        )
        assert [m[1] for m in scoped_active] == ["Block A1", "Block A2"]

        # Without current_node, terminal end_turn=True lineage must still exclude sibling branch.
        raw_no_cur = json.dumps({"conversation_id": _u("8"), "mapping": mapping})
        timed_no_cur, complete_nc = client._extract_completed_assistant_replies_with_times(raw_no_cur, require_complete=True)
        assert complete_nc is True
        assert timed_no_cur == []
        scoped_no_cur = client._select_turn_messages(
            [(205.0, "Block A1"), (210.0, "Block A2"), (215.0, "SIBLING BRANCH")],
            is_session_create=False,
            count_matched=True,
            base_asst_count=0,
            submitted_raw=200.0,
            raw=raw_no_cur,
        )
        assert scoped_no_cur == []

        # No parent links at all (even with user_count <= 1) must fail closed in both extract and scope.
        orphan_mapping = {
            "u1": _node("u1", None, [], _msg("u1", "user", 200.0, ["prompt"])),
            "a1": _node("a1", None, [], _msg("a1", "assistant", 205.0, ["Orphan block"], end_turn=True)),
        }
        orphan_raw = json.dumps({"conversation_id": _u("8"), "mapping": orphan_mapping})
        orphan_timed, orphan_complete = client._extract_completed_assistant_replies_with_times(
            orphan_raw, require_complete=True
        )
        assert orphan_complete is True
        assert orphan_timed == []
        orphan_scoped = client._select_turn_messages(
            [(205.0, "Orphan block")],
            is_session_create=False,
            count_matched=True,
            base_asst_count=0,
            submitted_raw=200.0,
            raw=orphan_raw,
        )
        assert orphan_scoped == []
    finally:
        client.stop()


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
