from __future__ import annotations

import base64
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.session_ops.mcp_events import MCPEventsStore


def _challenge_or_post(on_event=None):
    def _post(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
        payload = json.loads(body.decode("utf-8"))
        if payload.get("type") == "url_verification" or "challenge" in payload:
            return 200, json.dumps({"challenge": payload["challenge"]}).encode("utf-8")
        if on_event is not None:
            return on_event(url, body, headers)
        return 200, b"ok"

    return _post


def _make_store(tmp_path: Path, on_event=None) -> MCPEventsStore:
    return MCPEventsStore(
        str(tmp_path / "events.sqlite3"),
        post_json=_challenge_or_post(on_event),
        encryption_key=b"\x11" * 32,
    )


def _subscribe_and_emit(store: MCPEventsStore, count: int = 1) -> list[str]:
    auth = SimpleNamespace(
        principal=SimpleNamespace(tenant_id="tenant-a", principal_id="issuer:user-a")
    )
    delivery = {
        "mode": "webhook",
        "url": "https://events.example.test/callback/abc",
        "secret": "whsec_" + base64.b64encode(b"s" * 32).decode(),
    }
    with patch("src.session_ops.events_store.subscriptions_outbox._resolve_validated_address", return_value="93.184.216.34", create=True), \
         patch("src.session_ops.mcp_events._resolve_validated_address", return_value="93.184.216.34"):
        sub = store.subscribe(auth, {
            "name": "chatgpt.job.completed",
            "arguments": {},
            "delivery": delivery,
        })
    sub_id = sub["id"]
    event_ids: list[str] = []
    with store._db() as db:
        db.execute("BEGIN IMMEDIATE")
        for i in range(count):
            eid = "evt_busy_" + uuid.uuid4().hex
            data = json.dumps(
                {"job_id": f"job-{i}", "status": "succeeded", "summary": "ok"},
                separators=(",", ":"),
                sort_keys=True,
            )
            db.execute(
                "INSERT INTO event_outbox(event_id,event_key,tenant_id,principal_id,name,data_json,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (eid, "test:" + eid, "tenant-a", "issuer:user-a", "chatgpt.job.completed", data, float(store.clock())),
            )
            db.execute(
                "INSERT INTO event_deliveries(event_id,subscription_id,generation,status,attempts,next_attempt_at) "
                "VALUES(?,?,1,'pending',0,0)",
                (eid, sub_id),
            )
            event_ids.append(eid)
    return event_ids


def test_deliver_pending_retries_transient_sqlite_busy_on_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivered_calls: list[bytes] = []
    store = _make_store(
        tmp_path,
        on_event=lambda url, body, headers: (delivered_calls.append(body) or (200, b"ok")),
    )
    _subscribe_and_emit(store, count=1)

    orig_db = store._db
    attempts = {"n": 0}

    @contextmanager
    def flaky_db():
        attempts["n"] += 1
        if attempts["n"] <= 2:
            store._increment_metric("sqlite_busy_errors")
            raise sqlite3.OperationalError("database is locked")
        with orig_db() as db:
            yield db

    monkeypatch.setattr(store, "_db", flaky_db)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    count = store.deliver_pending(limit=1)
    assert count == 1
    assert len(delivered_calls) == 1
    assert attempts["n"] >= 3
    assert store.health_snapshot()["callbacks"]["sqlite_busy_errors"] == 2
    assert store.deliver_pending(limit=1) == 0


def test_deliver_pending_fails_closed_after_exhausting_busy_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    _subscribe_and_emit(store, count=1)

    attempts = {"n": 0}

    @contextmanager
    def always_locked_db():
        attempts["n"] += 1
        store._increment_metric("sqlite_busy_errors")
        raise sqlite3.OperationalError("database is locked")
        yield  # pragma: no cover

    monkeypatch.setattr(store, "_db", always_locked_db)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        store.deliver_pending(limit=1)
    assert attempts["n"] == 3
    assert store.health_snapshot()["callbacks"]["sqlite_busy_errors"] == 3


def test_deliver_pending_does_not_retry_non_busy_operational_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    attempts = {"n": 0}

    @contextmanager
    def broken_schema_db():
        attempts["n"] += 1
        raise sqlite3.OperationalError("no such table: event_deliveries")
        yield  # pragma: no cover

    monkeypatch.setattr(store, "_db", broken_schema_db)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        store.deliver_pending(limit=1)
    assert attempts["n"] == 1


def test_concurrent_deliver_pending_serializes_claims_without_blocking_callbacks(
    tmp_path: Path,
) -> None:
    active_callbacks = {"cur": 0, "max": 0}
    cb_lock = threading.Lock()
    two_in_flight = threading.Event()

    def slow_post(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
        with cb_lock:
            active_callbacks["cur"] += 1
            active_callbacks["max"] = max(active_callbacks["max"], active_callbacks["cur"])
            if active_callbacks["cur"] >= 2:
                two_in_flight.set()
        two_in_flight.wait(timeout=2.0)
        with cb_lock:
            active_callbacks["cur"] -= 1
        return 200, b"ok"

    store = _make_store(tmp_path, on_event=slow_post)
    _subscribe_and_emit(store, count=2)

    errors: list[BaseException] = []
    results: list[int] = []
    res_lock = threading.Lock()
    start_barrier = threading.Barrier(8)

    def worker() -> None:
        try:
            start_barrier.wait(timeout=5.0)
            n = store.deliver_pending(limit=1)
            with res_lock:
                results.append(n)
        except BaseException as exc:
            with res_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors, f"unexpected errors: {errors}"
    assert sum(results) == 2
    assert active_callbacks["max"] >= 2
    assert store.health_snapshot()["callbacks"]["sqlite_busy_errors"] == 0
