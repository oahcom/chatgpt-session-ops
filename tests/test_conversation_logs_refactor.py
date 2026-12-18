"""Boundary unit tests for conversation_logs complexity refactor."""

import json
import os
import types

from scripts import chatgpt_send as sender


def _with_temp_base(monkeypatch, tmp_path):
    monkeypatch.setattr(sender, "BASE", str(tmp_path))
    return types.SimpleNamespace(base_dir=str(tmp_path), account="acct1")


def test_quarantine_reply_slot_collision_and_resp_preserve_failure(monkeypatch, tmp_path):
    api = _with_temp_base(monkeypatch, tmp_path)
    calls = {"count": 0}
    real_create = sender._atomic_create_exclusive

    def fake_create(path, text):
        calls["count"] += 1
        if calls["count"] == 1:
            raise FileExistsError("slot taken")
        if path.endswith(".resp.txt"):
            raise OSError("disk full")
        return real_create(path, text)

    monkeypatch.setattr(sender, "_atomic_create_exclusive", fake_create)
    qpath, complete = sender._quarantine_reply(
        api,
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
        "reply-body",
        "raw-response",
        200,
        "prompt.txt",
    )
    assert qpath is not None and qpath.endswith("-1.md")
    assert complete is False
    content = open(qpath, encoding="utf-8").read()
    assert "完整原始响应保全失败" in content
    assert api._last_reply_text == "reply-body"


def test_log_write_isolates_truncated_tail(monkeypatch, tmp_path):
    _with_temp_base(monkeypatch, tmp_path)
    path = os.path.join(str(tmp_path), "logs", "conversations", "sample.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b'{"turn_id":"broken"')  # truncated tail without newline

    sender._log_write(path, {"turn_id": "t-ok", "phase": "begin", "prompt": "hi"})
    rows = sender._read_jsonl(path)
    assert rows == [{"turn_id": "t-ok", "phase": "begin", "prompt": "hi"}]


def test_aggregate_turns_merges_cross_file_and_legacy_rows(monkeypatch, tmp_path):
    _with_temp_base(monkeypatch, tmp_path)
    f1 = os.path.join(str(tmp_path), "a.jsonl")
    f2 = os.path.join(str(tmp_path), "b.jsonl")
    with open(f1, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"turn_id": "t1", "phase": "begin", "prompt": "hello"}) + "\n")
        fh.write(json.dumps({"status": 200, "reply": "legacy-ok"}) + "\n")
    with open(f2, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"turn_id": "t1", "phase": "end", "reply": "world", "status": 200}) + "\n")

    merged, order = sender._aggregate_turns([f1, f2])
    assert len(order) == 2
    assert merged["t1"]["prompt"] == "hello"
    assert merged["t1"]["reply"] == "world"
    assert merged["t1"]["_files"] == [f1, f2]
    legacy_key = [k for k in order if k.startswith("__legacy__")][0]
    assert merged[legacy_key]["reply"] == "legacy-ok"


def test_migrate_pending_prefers_matching_cid_and_cleans_pending(monkeypatch, tmp_path):
    _with_temp_base(monkeypatch, tmp_path)
    cid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    pending_path = sender.pending_log_path("t-mig")
    target_path = sender.conversation_log_path(cid)
    begin_rec = {"turn_id": "t-mig", "phase": "begin", "conv_id": "", "prompt": "p"}
    end_rec = {"turn_id": "t-mig", "phase": "end", "conv_id": "", "reply": "r"}
    sender._log_write(pending_path, begin_rec)
    sender._log_write(pending_path, end_rec)
    # Seed a legacy empty-conv_id duplicate in target plus matching-cid row
    sender._log_write(target_path, dict(begin_rec, conv_id=""))
    sender._log_write(target_path, dict(begin_rec, conv_id=cid))

    out = sender._migrate_pending("t-mig", pending_path, cid)
    assert out == target_path
    assert not os.path.exists(pending_path)
