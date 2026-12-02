import json
import sqlite3

import pytest

from src.session_ops.mcp_events import MCPEventsStore


def setup_store(tmp_path):
    path = str(tmp_path / "events.sqlite3")
    store = MCPEventsStore(path, encryption_key=b"a" * 32)
    return store, path


def insert(path, event_id, created_at):
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,"
            "name,data_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (
                event_id, f"k:{event_id}", "tenant-a", "owner-a",
                "chatgpt.job.completed",
                json.dumps({
                    "job_id": event_id,
                    "status": "succeeded",
                    "terminal_version": 1,
                }),
                created_at,
            ),
        )


def listing(store, authorize, cursor=None):
    return store.list_events(
        tenant_id="tenant-a",
        principal_id="owner-a",
        page_size=1,
        cursor=cursor,
        authorize=authorize,
    )


def allow(**kwargs):
    return True


def test_head_poisoning_page_size_one(tmp_path):
    store, path = setup_store(tmp_path)
    insert(path, "bad", 1)
    insert(path, "good", 2)

    result = listing(store, lambda **kw: kw["event_data"]["job_id"] == "good")
    assert [x["event_id"] for x in result["items"]] == ["good"]


def test_page_size_plus_one_not_skipped(tmp_path):
    store, path = setup_store(tmp_path)
    for i in range(3):
        insert(path, f"good-{i}", i + 1)

    first = listing(store, allow)
    second = listing(store, allow, first["next_cursor"])
    assert [x["event_id"] for x in first["items"]] == ["good-0"]
    assert [x["event_id"] for x in second["items"]] == ["good-1"]


def test_bounded_scan_advances_to_later_valid_event(tmp_path):
    store, path = setup_store(tmp_path)
    for i in range(10):
        insert(path, f"bad-{i}", i + 1)
    insert(path, "good", 11)

    first = listing(store, lambda **kw: False)
    assert first["items"] == []
    assert first["has_more"] and first["next_cursor"]

    second = listing(store, allow, first["next_cursor"])
    assert [x["event_id"] for x in second["items"]] == ["good"]


def test_good_ten_bad_good_boundary(tmp_path):
    store, path = setup_store(tmp_path)
    insert(path, "good-1", 1)
    for i in range(10):
        insert(path, f"bad-{i}", i + 2)
    insert(path, "good-2", 12)

    authorize = lambda **kw: kw["event_data"]["job_id"].startswith("good")
    first = listing(store, authorize)
    assert [x["event_id"] for x in first["items"]] == ["good-1"]
    second = listing(store, authorize, first["next_cursor"])
    assert [x["event_id"] for x in second["items"]] == ["good-2"]


def test_authorize_operational_error_propagates(tmp_path):
    store, path = setup_store(tmp_path)
    insert(path, "present", 1)

    def broken(**kwargs):
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        listing(store, broken)


def test_non_strict_true_authorization_is_skipped(tmp_path):
    store, path = setup_store(tmp_path)
    insert(path, "not-authorized", 1)
    insert(path, "authorized", 2)

    result = listing(
        store,
        lambda **kw: (
            None if kw["event_data"]["job_id"] == "not-authorized" else True
        ),
    )
    assert [x["event_id"] for x in result["items"]] == ["authorized"]
    assert "not-authorized" not in {
        item["event_id"] for item in result["items"]
    }
