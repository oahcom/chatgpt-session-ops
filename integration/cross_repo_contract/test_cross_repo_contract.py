"""Cross-repository contract tests for SO and pinned MA.

Known-gap decision: request_id receipt/idempotency is intentionally NOT tested.
MA v0.1 has no durable request receipt implementation; this is outside the
five adjudicated paths and must not be presented as an idempotency guarantee.

The capability issuer below is an independent Python implementation. It uses
only the Python standard library and does not import MA production code.

The capability verifier is the real pinned MA memory-stdio executable.

Scheduler tests import the real pinned scripts/workitem_scheduler.py and use
real scheduler/state.json and scheduler/work-items.json files.

No ChatGPT service or network session is contacted.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SO_ROOT = Path(__file__).resolve().parents[2]
if str(SO_ROOT) not in sys.path:
    sys.path.insert(0, str(SO_ROOT))

from src.session_ops.memory_adapter_client import (  # noqa: E402
    MemoryAdapterClient,
    MemoryAdapterError,
    UNKNOWN_ERROR_CODE,
)


MA_PIN = "9a98aba9a654f410fe5ac505f71b680204c20561"
KEY = b"0123456789abcdef0123456789abcdef"
WI_A = "wi_aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
WI_B = "wi_bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
WI_C = "wi_cccccccc-cccc-4ccc-8ccc-cccccccccccc"
FIXED_SIGNATURE = (
    "a8fb496b9595793017ff37d3cec609d18951ce3fc638be67bc8fbc5bbdaad72c"
)
SIGNING_DOMAIN = b"MA-CAPABILITY-V1\0"


def _put_bytes(value: bytes) -> bytes:
    return struct.pack(">Q", len(value)) + value


def _put_string(value: str) -> bytes:
    return _put_bytes(value.encode("utf-8"))


def _put_string_list(values: list[str]) -> bytes:
    return struct.pack(">Q", len(values)) + b"".join(
        _put_string(value) for value in values
    )


def canonical_signing_bytes(capability: dict) -> bytes:
    """Independent implementation of MA-CAPABILITY-V1."""
    return (
        SIGNING_DOMAIN
        + _put_string(capability["capability_id"])
        + _put_string(capability["issuer"])
        + _put_string(capability["audience"])
        + _put_string(capability["subject"])
        + _put_string(capability["role"])
        + _put_string_list(capability["work_item_ids"])
        + _put_string_list(capability["session_ids"])
        + _put_string_list(capability["operations"])
        + struct.pack(">Q", capability["expires_at"])
        + struct.pack(">B", capability["max_spawn_depth"])
        + struct.pack(">B", capability["current_spawn_depth"])
    )


def sign_capability(capability: dict) -> dict:
    result = dict(capability)
    result["signature"] = hmac.new(
        KEY, canonical_signing_bytes(result), hashlib.sha256
    ).hexdigest()
    return result


def worker_capability(**overrides) -> dict:
    capability = {
        "capability_id": "cap-test-001",
        "issuer": "SO",
        "audience": "ma.memory-adapter",
        "subject": "worker-001",
        "role": "Worker",
        "work_item_ids": [WI_A],
        "session_ids": ["s001"],
        "operations": ["memory.store", "memory.retrieve"],
        "expires_at": 4102444800,
        "max_spawn_depth": 0,
        "current_spawn_depth": 0,
    }
    capability.update(overrides)
    return sign_capability(capability)


def reviewer_capability() -> dict:
    return sign_capability({
        "capability_id": "cap-test-001",
        "issuer": "SO",
        "audience": "ma.memory-adapter",
        "subject": "reviewer-001",
        "role": "Reviewer",
        "work_item_ids": [WI_A],
        "session_ids": ["s001"],
        "operations": ["memory.retrieve"],
        "expires_at": 4102444800,
        "max_spawn_depth": 0,
        "current_spawn_depth": 0,
    })


def store_payload(
    work_item_id: str = WI_A,
    session_id: str = "s001",
    content: str = "cross repository capability integration probe",
) -> dict:
    return {
        "work_item_id": work_item_id,
        "session_id": session_id,
        "content": content,
        "provenance": {
            "source_type": "user_instruction",
            "source_id": "cross-repo-contract-test",
            "captured_at": "2026-01-01T00:00:00Z",
        },
    }


def make_request(
    operation: str,
    payload: dict,
    capability: dict | None,
    request_id: str = "cross-repo-contract-request",
) -> dict:
    request = {
        "contract_version": "0.1",
        "request_id": request_id,
        "operation": operation,
        "payload": payload,
    }
    if capability is not None:
        request["capability"] = capability
    return request


def load_scheduler(ma_root: Path):
    source = ma_root / "scripts" / "workitem_scheduler.py"
    if not source.is_file():
        raise AssertionError("pinned MA scheduler source is missing")

    spec = importlib.util.spec_from_file_location(
        "pinned_ma_workitem_scheduler", source
    )
    if spec is None or spec.loader is None:
        raise AssertionError("cannot load pinned MA scheduler module")

    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class CrossRepoContractTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        ma_value = os.environ.get("MA_REPO")
        binary_value = os.environ.get("MA_MEMORY_STDIO")

        if not ma_value or not binary_value:
            raise RuntimeError(
                "MA_REPO and MA_MEMORY_STDIO must identify the pinned "
                "MA checkout and release binary"
            )

        cls.ma_root = Path(ma_value).resolve()
        cls.binary = Path(binary_value).resolve()

        if not cls.binary.is_file():
            raise RuntimeError(
                "required memory-stdio binary does not exist: "
                + str(cls.binary)
            )

        revision = subprocess.run(
            ["git", "-C", str(cls.ma_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        if revision != MA_PIN:
            raise RuntimeError(
                "wrong MA revision: expected %s, got %s"
                % (MA_PIN, revision)
            )

        cls.scheduler = load_scheduler(cls.ma_root)

    def invoke_ma(self, request: dict, directory: Path) -> dict:
        """Run one request against the real binary and isolated SQLite DB."""
        directory.mkdir(parents=True, exist_ok=True)

        key_path = directory / "capability.key"
        db_path = directory / "memory.sqlite3"

        key_path.write_bytes(KEY)
        if os.name != "nt":
            key_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

        try:
            mode = stat.S_IMODE(key_path.stat().st_mode)
            if os.name != "nt":
                self.assertEqual(mode, 0o600)

            completed = subprocess.run(
                [
                    str(self.binary),
                    "--db", str(db_path),
                    "--capability-key-file", str(key_path),
                    "--require-capability",
                ],
                input=json.dumps(request, separators=(",", ":")) + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )

            self.assertEqual(
                completed.returncode,
                0,
                "memory-stdio protocol error must not become process failure: "
                + completed.stderr,
            )

            lines = completed.stdout.splitlines()
            self.assertEqual(
                len(lines), 1,
                "memory-stdio must produce exactly one response line",
            )
            response = json.loads(lines[0])
            self.assertEqual(response["request_id"], request["request_id"])
            return response
        finally:
            key_path.unlink(missing_ok=True)

    def test_01_python_issuer_vector_and_real_ma_verifier(self):
        capability = worker_capability()

        encoded = canonical_signing_bytes(capability)
        self.assertEqual(len(encoded), 240)
        self.assertEqual(capability["signature"], FIXED_SIGNATURE)

        with tempfile.TemporaryDirectory(prefix="so-ma-capability-") as raw:
            root = Path(raw)

            accepted = self.invoke_ma(
                make_request("store", store_payload(), capability),
                root / "accepted",
            )
            self.assertIs(accepted["ok"], True)
            self.assertRegex(
                accepted["result"]["memory_id"],
                r"^[0-9a-f-]{36}$",
            )

            # Reuse the same isolated SQLite database: this is a positive
            # capability-authorized retrieve against the record just stored
            # by the real pinned memory-stdio binary.
            retrieved = self.invoke_ma(
                make_request(
                    "retrieve",
                    {
                        "work_item_id": WI_A,
                        "session_id": "s001",
                        "query": "cross repository capability integration probe",
                        "limit": 10,
                        "threshold": 0.34,
                    },
                    capability,
                    request_id="cross-repo-authorized-retrieve",
                ),
                root / "accepted",
            )
            self.assertIs(retrieved["ok"], True)
            entries = retrieved["result"]["entries"]
            self.assertTrue(entries, "authorized retrieve must return the stored entry")
            self.assertTrue(
                any(
                    entry["content"] == "cross repository capability integration probe"
                    and entry["work_item_id"] == WI_A
                    and entry["session_id"] == "s001"
                    for entry in entries
                ),
                "authorized retrieve must return the stored WorkItem/Session record",
            )

            missing = self.invoke_ma(
                make_request("store", store_payload(), None),
                root / "missing",
            )
            self.assertIs(missing["ok"], False)
            self.assertEqual(
                missing["error"]["code"], "CAPABILITY_MISSING"
            )

            expired_capability = worker_capability(expires_at=1)
            expired = self.invoke_ma(
                make_request(
                    "store", store_payload(), expired_capability
                ),
                root / "expired",
            )
            self.assertIs(expired["ok"], False)
            self.assertEqual(
                expired["error"]["code"], "CAPABILITY_EXPIRED"
            )

            scope_capability = worker_capability(
                work_item_ids=[WI_B]
            )
            scope = self.invoke_ma(
                make_request("store", store_payload(), scope_capability),
                root / "scope",
            )
            self.assertIs(scope["ok"], False)
            self.assertEqual(
                scope["error"]["code"], "CAPABILITY_SCOPE_DENIED"
            )

            session_capability = worker_capability(
                session_ids=["another-session"]
            )
            session = self.invoke_ma(
                make_request(
                    "store", store_payload(), session_capability
                ),
                root / "session",
            )
            self.assertIs(session["ok"], False)
            self.assertEqual(
                session["error"]["code"], "CAPABILITY_SESSION_DENIED"
            )

            reviewer = self.invoke_ma(
                make_request(
                    "store", store_payload(), reviewer_capability()
                ),
                root / "reviewer-store",
            )
            self.assertIs(reviewer["ok"], False)
            self.assertEqual(
                reviewer["error"]["code"],
                "CAPABILITY_OPERATION_DENIED",
            )

    def _scheduler_root(self, items: list[dict]) -> Path:
        root = Path(tempfile.mkdtemp(prefix="so-ma-ledger-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        scheduler_dir = root / "scheduler"
        scheduler_dir.mkdir()

        config = {
            "schema_version": 1,
            "items": items,
        }
        (scheduler_dir / "work-items.json").write_text(
            json.dumps(config, indent=2) + "\n",
            encoding="utf-8",
        )
        (scheduler_dir / "state.json").write_text(
            json.dumps(self.scheduler.empty_state(), indent=2) + "\n",
            encoding="utf-8",
        )
        return root

    @staticmethod
    def _item(item_id: str, status: str, depends_on=None) -> dict:
        return {
            "id": item_id,
            "repository": "oahcom/chatgpt-session-ops",
            "depends_on": depends_on or [],
            "paths": ["src/" + item_id.lower()],
            "status": status,
        }

    @staticmethod
    def _event(module, item_id: str, merge_sha: str, occurred_at=None):
        return {
            "schema_version": 1,
            "event_id": module.deterministic_event_id(
                item_id, "WORK_ITEM_MERGED"
            ),
            "event_type": "WORK_ITEM_MERGED",
            "occurred_at": occurred_at or "2026-01-01T00:00:00Z",
            "work_item_id": item_id,
            "payload": {"merge_sha": merge_sha},
        }

    def test_02_event_replay_is_idempotent_and_payload_conflicts_block(self):
        root = self._scheduler_root([
            self._item("AID-2026-001", "ACTIVE"),
        ])
        scheduler = self.scheduler.Scheduler(root)

        event = self._event(
            self.scheduler,
            "AID-2026-001",
            "a" * 40,
        )

        first = scheduler.apply_event(event)
        after_first = scheduler.load_state()["revision"]

        self.assertEqual(first["status"], "APPLIED")
        self.assertEqual(first["revision"], 1)
        self.assertEqual(after_first, 2)

        replay = scheduler.apply_event(event)
        after_replay = scheduler.load_state()["revision"]

        self.assertEqual(replay, first)
        self.assertEqual(after_replay, after_first)

        conflicting = dict(event)
        conflicting["payload"] = {"merge_sha": "b" * 40}

        with self.assertRaises(self.scheduler.SchedulerError) as caught:
            scheduler.apply_event(conflicting)

        self.assertEqual(caught.exception.code, 3)
        self.assertIn(
            "event replay payload mismatch", str(caught.exception)
        )
        self.assertEqual(
            scheduler.load_state()["revision"], after_first
        )

    def test_03_out_of_order_events_recompute_from_authoritative_config(self):
        root = self._scheduler_root([
            self._item("AID-2026-001", "ACTIVE"),
            self._item(
                "AID-2026-002",
                "READY",
                ["AID-2026-001"],
            ),
            self._item(
                "AID-2026-003",
                "READY",
                ["AID-2026-002"],
            ),
        ])
        scheduler = self.scheduler.Scheduler(root)

        earlier = self._event(
            self.scheduler, "AID-2026-001", "1" * 40
        )
        later = self._event(
            self.scheduler, "AID-2026-002", "2" * 40
        )

        later_result = scheduler.apply_event(later)
        self.assertEqual(later_result["status"], "APPLIED")

        config_after_later = scheduler.load_config()
        statuses = {
            item["id"]: item["status"]
            for item in config_after_later["items"]
        }
        self.assertEqual(statuses["AID-2026-002"], "MERGED")
        self.assertEqual(statuses["AID-2026-003"], "REBASE_REQUIRED")

        earlier_result = scheduler.apply_event(earlier)
        self.assertEqual(earlier_result["status"], "APPLIED")

        final_config = scheduler.load_config()
        final_statuses = {
            item["id"]: item["status"]
            for item in final_config["items"]
        }

        self.assertEqual(final_statuses["AID-2026-001"], "MERGED")
        self.assertEqual(final_statuses["AID-2026-002"], "MERGED")
        self.assertEqual(
            final_statuses["AID-2026-003"], "REBASE_REQUIRED"
        )

        state = scheduler.load_state()
        self.assertEqual(len(state["events"]["consumed"]), 2)
        self.assertEqual(len(state["events"]["dead_letters"]), 0)

    def test_04_dead_letter_correction_retries_same_event_once(self):
        root = self._scheduler_root([
            self._item("AID-2026-001", "ACTIVE"),
            self._item(
                "AID-2026-002",
                "READY",
                ["AID-2026-001"],
            ),
        ])
        scheduler = self.scheduler.Scheduler(root)

        event_id = self.scheduler.deterministic_event_id(
            "AID-2026-001", "WORK_ITEM_MERGED"
        )

        invalid = self._event(
            self.scheduler,
            "AID-2026-001",
            "a" * 40,
            occurred_at="2026-01-01T00:00:00",
        )
        self.assertEqual(invalid["event_id"], event_id)

        with self.assertRaises(self.scheduler.SchedulerError):
            scheduler.apply_event(invalid)

        state_after_rejection = scheduler.load_state()
        self.assertEqual(len(state_after_rejection["events"]["dead_letters"]), 1)
        self.assertEqual(
            state_after_rejection["events"]["dead_letters"][0]["event_id"],
            event_id,
        )

        revision_before_retry = state_after_rejection["revision"]

        corrected = self._event(
            self.scheduler,
            "AID-2026-001",
            "a" * 40,
            occurred_at="2026-01-01T00:00:00Z",
        )
        self.assertEqual(corrected["event_id"], event_id)

        result = scheduler.apply_event(corrected)

        self.assertEqual(result["status"], "APPLIED")
        self.assertEqual(result["event_id"], event_id)

        # apply_event's result describes its first state write (+1).
        self.assertEqual(
            result["revision"], revision_before_retry + 1
        )

        # The actual implementation performs pending write + cleanup write.
        final_state = scheduler.load_state()
        self.assertEqual(
            final_state["revision"], revision_before_retry + 2
        )

        config = scheduler.load_config()
        statuses = {
            item["id"]: item["status"]
            for item in config["items"]
        }
        self.assertEqual(statuses["AID-2026-001"], "MERGED")
        self.assertEqual(
            statuses["AID-2026-002"], "REBASE_REQUIRED"
        )

        consumed = final_state["events"]["consumed"]
        self.assertEqual(list(consumed), [event_id])
        self.assertEqual(consumed[event_id]["result"], result)
        self.assertEqual(len(final_state["events"]["dead_letters"]), 1)

        replay = scheduler.apply_event(corrected)
        self.assertEqual(replay, result)
        self.assertEqual(
            scheduler.load_state()["revision"],
            revision_before_retry + 2,
        )

    def test_05_cas_stale_snapshot_fails_on_first_attempt(self):
        root = self._scheduler_root([
            self._item("AID-2026-001", "ACTIVE"),
        ])
        scheduler = self.scheduler.Scheduler(root)

        stale = scheduler.load_state()
        self.assertEqual(stale["revision"], 0)

        winner = scheduler.load_state()
        winner["reports"]["winner"] = {"status": "preserved"}
        scheduler.save_state(winner, expected_revision=0)

        disk_after_winner = scheduler.load_state()
        self.assertEqual(disk_after_winner["revision"], 1)
        self.assertEqual(
            disk_after_winner["reports"]["winner"]["status"],
            "preserved",
        )

        stale["reports"]["stale-writer"] = {"status": "must-not-write"}

        attempts = 0
        original_disk_revision = scheduler._disk_revision

        def counted_disk_revision():
            nonlocal attempts
            attempts += 1
            return original_disk_revision()

        scheduler._disk_revision = counted_disk_revision

        with self.assertRaises(self.scheduler.SchedulerError) as caught:
            scheduler.save_state(stale, expected_revision=0)

        self.assertEqual(caught.exception.code, 7)
        self.assertIn("expected=0 actual=1", str(caught.exception))
        self.assertEqual(
            attempts,
            1,
            "Implementation locks first-mismatch failure. This differs "
            "from scheduler/EVENTS.md §9, which describes up to three "
            "retries; documentation correction is a separate task.",
        )

        preserved = scheduler.load_state()
        self.assertEqual(preserved["revision"], 1)
        self.assertEqual(
            preserved["reports"],
            {"winner": {"status": "preserved"}},
        )
        self.assertNotIn("stale-writer", preserved["reports"])


    def test_06_real_ma_capability_error_is_not_downgraded_by_so(self):
        """Real MA denial must remain distinguishable at the SO boundary."""
        with tempfile.TemporaryDirectory(
            prefix="so-ma-unknown-error-"
        ) as raw:
            root = Path(raw)
            key_path = root / "capability.key"
            db_path = root / "memory.sqlite3"

            key_path.write_bytes(KEY)

            if os.name != "nt":
                key_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
                self.assertEqual(
                    stat.S_IMODE(key_path.stat().st_mode),
                    0o600,
                    "test capability key must have owner-only permissions",
                )

            request_id = "real-ma-capability-missing-test"

            # This is intentionally a real MA request. Capability is omitted
            # while the actual binary is configured to require capability.
            request = {
                "contract_version": "0.1",
                "request_id": request_id,
                "operation": "retrieve",
                "payload": {
                    "work_item_id": WI_A,
                    "session_id": "s001",
                    "query": "cross repository error mapping probe",
                    "limit": 1,
                    "threshold": 0.34,
                },
            }

            completed = subprocess.run(
                [
                    str(self.binary),
                    "--db",
                    str(db_path),
                    "--capability-key-file",
                    str(key_path),
                    "--require-capability",
                ],
                input=json.dumps(
                    request,
                    separators=(",", ":"),
                ) + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )

            self.assertEqual(
                completed.returncode,
                0,
                "MA process-level exit must be 0 for its application-level "
                "CAPABILITY_MISSING response; stderr=%r"
                % completed.stderr,
            )

            lines = completed.stdout.splitlines()
            self.assertEqual(
                len(lines),
                1,
                "MA must return exactly one JSON response line",
            )

            ma_response = json.loads(lines[0])

            self.assertEqual(
                ma_response.get("request_id"),
                request_id,
                "MA response request_id does not match the test request",
            )
            self.assertIs(
                ma_response.get("ok"),
                False,
                "MA must reject a request missing capability",
            )

            ma_error = ma_response.get("error")
            self.assertIsInstance(
                ma_error,
                dict,
                "MA must return an application-level error object",
            )
            self.assertEqual(
                ma_error.get("code"),
                "CAPABILITY_MISSING",
                "MA must explicitly return CAPABILITY_MISSING; "
                "actual MA error=%r" % (ma_error,),
            )

            # Exercise the actual SO response parser with the actual MA
            # response. Unknown raw codes are diagnostic data, not trusted
            # SO control-flow codes.
            with self.assertRaises(MemoryAdapterError) as caught:
                MemoryAdapterClient._raise_protocol_error(
                    ma_response,
                    request_id,
                )

            so_error = caught.exception

            self.assertEqual(
                so_error.code,
                UNKNOWN_ERROR_CODE,
                "SO mapped MA CAPABILITY_MISSING to %r instead of "
                "UNKNOWN_ERROR_CODE"
                % so_error.code,
            )
            self.assertEqual(
                so_error.raw_code,
                "CAPABILITY_MISSING",
                "SO did not preserve the actual MA error code; "
                "SO code=%r raw_code=%r"
                % (so_error.code, so_error.raw_code),
            )
            self.assertNotEqual(
                so_error.code,
                "INTERNAL_ERROR",
                "FAIL: MA CAPABILITY_MISSING was silently downgraded "
                "to SO INTERNAL_ERROR",
            )

            self.assertEqual(so_error.request_id, request_id)

            # The test key is ephemeral and must not survive this scope.
            self.assertTrue(key_path.exists())
            key_path.unlink()
            self.assertFalse(key_path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
