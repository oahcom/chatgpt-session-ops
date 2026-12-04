"""Tests for the Memory Adapter client (T154-19 assertions 13-26).

The fake adapter is a Python script invoked as argv. It validates client
parsing and error mapping; it is not a Memory Adapter implementation.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.session_ops.memory_adapter_client import (  # noqa: E402
    KNOWN_ERROR_CODES,
    MemoryAdapterClient,
    MemoryAdapterError,
    MemoryProvenance,
)
from src.session_ops import memory_adapter_client as memory_adapter_client_module  # noqa: E402


def _process_state(pid: int) -> str | None:
    """Read process state portably on POSIX (procfs when present, otherwise ps)."""
    if os.path.isdir("/proc"):
        try:
            raw = Path("/proc/%d/stat" % pid).read_text(encoding="ascii")
        except OSError:
            return None
        fields = raw[raw.rfind(")") + 2:].split()
        return fields[0] if fields else "UNKNOWN"
    try:
        result = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True, text=True, timeout=1.0, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "UNKNOWN"
    state = result.stdout.strip()
    return state[0] if result.returncode == 0 and state else None

FAKE_ADAPTER = r'''
import json, os, subprocess, sys, time

scenario = os.environ.get("FAKE_SCENARIO", "store_ok")
record = os.environ.get("FAKE_RECORD")

if scenario == "no_stdin_read":
    time.sleep(5)
    sys.exit(0)

raw = sys.stdin.readline()
if record:
    with open(record, "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": sys.argv, "raw": raw}) + "\n")

try:
    request = json.loads(raw)
except Exception:
    request = {}

request_id = request.get("request_id", "")
payload = request.get("payload") or {}

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def ok(result):
    return {
        "contract_version": "0.1",
        "request_id": request_id,
        "ok": True,
        "result": result,
    }

def fail(code, message="failure"):
    return {
        "contract_version": "0.1",
        "request_id": request_id,
        "ok": False,
        "error": {"code": code, "message": message, "retryable": False},
    }

if scenario == "store_ok":
    emit(ok({"memory_id": "mem-" + request_id[:8]}))
elif scenario == "store_no_memory_id":
    emit(ok({}))
elif scenario == "retrieve_empty":
    emit(ok({"entries": [], "entries_included": 0, "entries_omitted": 0}))
elif scenario == "retrieve_oversized_content":
    emit(ok({"entries": [{
        "memory_id": "mem-large",
        "work_item_id": payload.get("work_item_id"),
        "session_id": "session-001",
        "content": "x" * 8193,
        "provenance": {},
        "created_at": "2026-11-21T10:00:00Z",
        "score": 0.9,
    }]}))
elif scenario == "retrieve_over_requested_limit":
    entries = []
    for index in range(2):
        entries.append({
            "memory_id": "mem-" + str(index),
            "work_item_id": payload.get("work_item_id"),
            "session_id": "session-001",
            "content": "small content",
            "provenance": {},
            "created_at": "2026-11-21T10:00:00Z",
            "score": 0.9,
        })
    emit(ok({"entries": entries}))
elif scenario == "stdout_flood":
    sys.stdout.write("x" * 70000)
    sys.stdout.flush()
    time.sleep(1)
elif scenario == "stdout_exact":
    result = {"memory_id": "mem-exact", "padding": ""}
    response = ok(result)
    while True:
        raw = json.dumps(response) + "\n"
        remaining = 65536 - len(raw.encode("utf-8"))
        if remaining == 0:
            break
        result["padding"] += "x" * remaining
        if remaining < 0:
            raise RuntimeError("could not construct exact stdout frame")
    sys.stdout.write(raw)
    sys.stdout.flush()
elif scenario == "stdout_over":
    result = {"memory_id": "mem-over", "padding": ""}
    response = ok(result)
    while True:
        raw = json.dumps(response) + "\n"
        remaining = 65537 - len(raw.encode("utf-8"))
        if remaining == 0:
            break
        result["padding"] += "x" * remaining
        if remaining < 0:
            raise RuntimeError("could not construct one-byte-over stdout frame")
    sys.stdout.write(raw)
    sys.stdout.flush()
elif scenario == "stderr_exact":
    sys.stderr.write("e" * 4096)
    sys.stderr.flush()
    emit(ok({"memory_id": "mem-stderr-exact"}))
elif scenario == "stderr_over":
    sys.stderr.write("e" * 4097)
    sys.stderr.flush()
    emit(ok({"memory_id": "mem-stderr-over"}))
elif scenario == "stderr_flood":
    sys.stderr.write("e" * 70000)
    sys.stderr.flush()
    time.sleep(1)
elif scenario == "child_stdout_flood":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    with open(os.environ["FAKE_CHILD_PID_FILE"], "w", encoding="utf-8") as f:
        f.write(str(child.pid))
    sys.stdout.write("x" * 70000)
    sys.stdout.flush()
    time.sleep(30)
elif scenario == "retrieve_oversized_memory_id":
    emit(ok({"entries": [{
        "memory_id": "m" * 129,
        "work_item_id": payload.get("work_item_id"),
        "session_id": "session-001",
        "content": "valid content",
        "provenance": {},
        "created_at": "2026-11-21T10:00:00Z",
        "score": 0.9,
    }]}))
elif scenario == "retrieve_one":
    emit(ok({"entries": [{
        "memory_id": "mem-1",
        "work_item_id": payload.get("work_item_id"),
        "session_id": "session-001",
        "content": payload.get("query") or "stored content",
        "provenance": {
            "source_type": "execution_result",
            "source_id": "session-001",
            "captured_at": "2026-11-21T10:00:00Z",
        },
        "created_at": "2026-11-21T10:00:00Z",
        "score": 0.85,
    }], "entries_included": 1, "entries_omitted": 0}))
elif scenario == "retrieve_session_id_missing":
    emit(ok({"entries": [{
        "memory_id": "mem-no-session",
        "work_item_id": payload.get("work_item_id"),
        "content": "missing session id",
        "provenance": {},
        "created_at": "2026-11-21T10:00:00Z",
        "score": 0.9,
    }]}))
elif scenario == "retrieve_session_id_null":
    emit(ok({"entries": [{
        "memory_id": "mem-null-session",
        "work_item_id": payload.get("work_item_id"),
        "session_id": None,
        "content": "null session id",
        "provenance": {},
        "created_at": "2026-11-21T10:00:00Z",
        "score": 0.9,
    }]}))
elif scenario == "retrieve_session_id_malformed":
    emit(ok({"entries": [{
        "memory_id": "mem-malformed-session",
        "work_item_id": payload.get("work_item_id"),
        "session_id": 42,
        "content": "malformed session id",
        "provenance": {},
        "created_at": "2026-11-21T10:00:00Z",
        "score": 0.9,
    }]}))
elif scenario == "retrieve_session_id_whitespace":
    emit(ok({"entries": [{
        "memory_id": "mem-whitespace-session",
        "work_item_id": payload.get("work_item_id"),
        "session_id": " session-001 ",
        "content": "whitespace-padded session id",
        "provenance": {},
        "created_at": "2026-11-21T10:00:00Z",
        "score": 0.9,
    }]}))
elif scenario == "retrieve_session_scope_violation":
    emit(ok({"entries": [{
        "memory_id": "mem-other-session",
        "work_item_id": payload.get("work_item_id"),
        "session_id": "session-elsewhere",
        "content": "outside requested session",
        "provenance": {},
        "created_at": "2026-11-21T10:00:00Z",
        "score": 0.9,
    }]}))
elif scenario == "retrieve_scope_violation":
    emit(ok({"entries": [
        {
            "memory_id": "mem-1",
            "work_item_id": payload.get("work_item_id"),
            "session_id": "session-001",
            "content": "in scope",
            "provenance": {},
            "created_at": "2026-11-21T10:00:00Z",
            "score": 0.9,
        },
        {
            "memory_id": "mem-2",
            "work_item_id": "wi_00000000-0000-4000-8000-000000000000",
            "session_id": "session-002",
            "content": "out of scope",
            "provenance": {},
            "created_at": "2026-11-21T10:00:00Z",
            "score": 0.8,
        },
    ]}))
elif scenario == "retrieve_wrong_session":
    emit(ok({"entries": [{
        "memory_id": "mem-1",
        "work_item_id": payload.get("work_item_id"),
        "session_id": "session-002",
        "content": "wrong session",
        "provenance": {},
        "created_at": "2026-11-21T10:00:00Z",
        "score": 0.85,
    }]}))
elif scenario == "retrieve_bad_score":
    emit(ok({"entries": [{
        "memory_id": "mem-1",
        "work_item_id": payload.get("work_item_id"),
        "session_id": "session-001",
        "content": "bad score",
        "provenance": {},
        "created_at": "2026-11-21T10:00:00Z",
        "score": float("nan"),
    }]}))
elif scenario == "response_no_lf":
    sys.stdout.write(json.dumps(ok({"memory_id": "mem-no-lf"})))
elif scenario == "deep_response":
    nested = {"leaf": "value"}
    for _ in range(70):
        nested = {"next": nested}
    emit(ok({"memory_id": "mem-deep", "nested": nested}))
elif scenario == "malformed_json":
    sys.stdout.write("this is not json\n")
elif scenario == "two_lines":
    sys.stdout.write(json.dumps(ok({"memory_id": "mem-1"})) + "\n")
    sys.stdout.write(json.dumps(ok({"memory_id": "mem-2"})) + "\n")
elif scenario == "json_array":
    sys.stdout.write(json.dumps([1, 2, 3]) + "\n")
elif scenario == "empty_stdout":
    sys.stderr.write("diagnostic only\n")
elif scenario == "stderr_json":
    sys.stderr.write(json.dumps(ok({"memory_id": "mem-1"})) + "\n")
elif scenario == "request_id_mismatch":
    response = ok({"memory_id": "mem-1"})
    response["request_id"] = "00000000-0000-4000-8000-000000000000"
    emit(response)
elif scenario == "bad_version":
    response = ok({"memory_id": "mem-1"})
    response["contract_version"] = "9.9"
    emit(response)
elif scenario == "crash":
    sys.stderr.write("boom\n")
    sys.exit(3)
elif scenario == "descendant_holds_pipes":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    with open(os.environ["FAKE_CHILD_PID_FILE"], "w", encoding="utf-8") as f:
        f.write(str(child.pid))
    # The direct child exits, but the descendant inherits both output pipes.
elif scenario == "timeout":
    time.sleep(5)
    emit(ok({"memory_id": "mem-1"}))
elif scenario == "child_holds_pipes_after_parent_exit":
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        with open(child_pid_file, "w", encoding="utf-8") as f:
            f.write(str(child.pid))
    emit(ok({"memory_id": "mem-parent-exit"}))
elif scenario == "child_holds_pipes_then_overflow":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        with open(child_pid_file, "w", encoding="utf-8") as f:
            f.write(str(child.pid))
    sys.stdout.write("x" * 70000)
    sys.stdout.flush()
elif scenario == "child_holds_stdout_after_parent_exit":
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"], stderr=subprocess.DEVNULL)
    emit(ok({"memory_id": "mem-parent-exit"}))
elif scenario == "child_holds_stderr_after_parent_exit":
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"], stdout=subprocess.DEVNULL)
    emit(ok({"memory_id": "mem-parent-exit"}))
elif scenario == "child_holds_stdin_after_parent_exit":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        with open(child_pid_file, "w", encoding="utf-8") as f:
            f.write(str(child.pid))
    emit(ok({"memory_id": "mem-parent-exit"}))
elif scenario.startswith("error_"):
    emit(fail(scenario[len("error_"):]))
elif scenario == "unknown_error_code":
    emit(fail("SOMETHING_ELSE"))
elif scenario == "echo":
    emit(ok({
        "memory_id": "mem-echo",
        "entries": [],
        "echo_payload": payload,
    }))
else:
    emit(fail("INTERNAL_ERROR", "unhandled scenario " + scenario))
'''


class MemoryAdapterClientTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="so-ma-client-")
        self.adapter = Path(self.tmpdir) / "fake_adapter.py"
        self.adapter.write_text(FAKE_ADAPTER, encoding="utf-8")
        self.record = Path(self.tmpdir) / "invocations.jsonl"
        self.work_item_id = "wi_" + str(uuid.uuid4())
        self._saved = {
            "FAKE_SCENARIO": os.environ.get("FAKE_SCENARIO"),
            "FAKE_RECORD": os.environ.get("FAKE_RECORD"),
            "FAKE_CHILD_PID_FILE": os.environ.get("FAKE_CHILD_PID_FILE"),
        }
        os.environ["FAKE_RECORD"] = str(self.record)
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def client(self, scenario: str, **kwargs) -> MemoryAdapterClient:
        os.environ["FAKE_SCENARIO"] = scenario
        return MemoryAdapterClient(
            [sys.executable, str(self.adapter)],
            **kwargs,
        )

    def provenance(self) -> MemoryProvenance:
        return MemoryProvenance(
            source_type="conversation",
            source_id="session-001",
            captured_at="2026-11-21T10:00:00Z",
        )

    def invocations(self) -> list[dict]:
        if not self.record.exists():
            return []
        return [
            json.loads(line)
            for line in self.record.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


@unittest.skipUnless(os.name == "posix", "requires supported POSIX adapter subprocess execution")
class InvocationTestCase(MemoryAdapterClientTestCase):
    def test_command_is_invoked_as_argv_without_shell(self) -> None:
        # Assertion 13
        os.environ["FAKE_SCENARIO"] = "store_ok"
        metachar = "weird;arg && echo PWNED $HOME | tee"
        command = [sys.executable, str(self.adapter), metachar]
        client = MemoryAdapterClient(command)
        client.store(
            work_item_id=self.work_item_id,
            session_id="session-001",
            content="content; rm -rf / && echo $PATH",
            provenance=self.provenance(),
        )
        calls = self.invocations()
        self.assertEqual(len(calls), 1)
        # sys.argv[0] of a script run as "python script" is the script path,
        # so the recorded argv is the command minus the interpreter. Every
        # element must arrive intact: no word splitting, no expansion.
        self.assertEqual(calls[0]["argv"], command[1:])
        self.assertIn(metachar, calls[0]["argv"])
        self.assertFalse(self.record.with_suffix(".pwned").exists())

    def test_request_is_single_json_line_terminated_by_eof(self) -> None:
        # Assertion 14
        client = self.client("store_ok")
        client.store(
            work_item_id=self.work_item_id,
            session_id="session-001",
            content="line one\nline two",
            provenance=self.provenance(),
            metadata={"k": "v"},
        )
        calls = self.invocations()
        self.assertEqual(len(calls), 1)
        raw = calls[0]["raw"]
        self.assertTrue(raw.endswith("\n"))
        self.assertEqual(raw.count("\n"), 1)
        request = json.loads(raw)
        self.assertEqual(request["contract_version"], "0.1")
        self.assertEqual(request["operation"], "store")
        self.assertEqual(request["payload"]["work_item_id"], self.work_item_id)
        self.assertEqual(
            request["payload"]["session_id"], "session-001"
        )
        self.assertEqual(
            request["payload"]["content"], "line one\nline two"
        )
        self.assertEqual(
            request["payload"]["provenance"],
            {
                "source_type": "conversation",
                "source_id": "session-001",
                "captured_at": "2026-11-21T10:00:00Z",
            },
        )
        self.assertEqual(request["payload"]["metadata"], {"k": "v"})
        self.assertTrue(request["request_id"])

    def test_retrieve_request_shape_and_defaults(self) -> None:
        client = self.client("retrieve_empty")
        client.retrieve(work_item_id=self.work_item_id, query="migration")
        request = json.loads(self.invocations()[0]["raw"])
        self.assertEqual(request["operation"], "retrieve")
        self.assertEqual(
            request["payload"],
            {
                "work_item_id": self.work_item_id,
                "query": "migration",
                "limit": 10,
                "threshold": 0.34,
            },
        )

    def test_metadata_defaults_to_empty_object(self) -> None:
        client = self.client("store_ok")
        client.store(
            work_item_id=self.work_item_id,
            session_id="session-001",
            content="c",
            provenance=self.provenance(),
        )
        request = json.loads(self.invocations()[0]["raw"])
        self.assertEqual(request["payload"]["metadata"], {})


@unittest.skipUnless(os.name == "posix", "requires supported POSIX adapter subprocess execution")
class ResponseParsingTestCase(MemoryAdapterClientTestCase):
    def test_stdout_is_protocol_only(self) -> None:
        # Assertion 15
        client = self.client("store_ok")
        stored = client.store(
            work_item_id=self.work_item_id,
            session_id="session-001",
            content="c",
            provenance=self.provenance(),
        )
        self.assertTrue(stored.memory_id.startswith("mem-"))
        self.assertEqual(stored.work_item_id, self.work_item_id)
        self.assertEqual(stored.session_id, "session-001")

    def test_stderr_is_not_parsed_as_protocol(self) -> None:
        # Assertion 16
        client = self.client("empty_stdout")
        with self.assertRaises(MemoryAdapterError) as ctx:
            client.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="c",
                provenance=self.provenance(),
            )
        self.assertEqual(ctx.exception.code, "SERIALIZATION_ERROR")

        stderr_only = self.client("stderr_json")
        with self.assertRaises(MemoryAdapterError) as ctx2:
            stderr_only.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="c",
                provenance=self.provenance(),
            )
        self.assertEqual(ctx2.exception.code, "SERIALIZATION_ERROR")

    def test_request_id_is_correlated(self) -> None:
        # Assertion 17
        client = self.client("store_ok")
        client.store(
            work_item_id=self.work_item_id,
            session_id="session-001",
            content="first",
            provenance=self.provenance(),
        )
        client.store(
            work_item_id=self.work_item_id,
            session_id="session-001",
            content="second",
            provenance=self.provenance(),
        )
        ids = [
            json.loads(call["raw"])["request_id"]
            for call in self.invocations()
        ]
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])
        for request_id in ids:
            self.assertEqual(len(request_id), 36)
            self.assertEqual(str(uuid.UUID(request_id)), request_id)

        mismatch = self.client("request_id_mismatch")
        with self.assertRaises(MemoryAdapterError) as ctx:
            mismatch.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="c",
                provenance=self.provenance(),
            )
        self.assertEqual(ctx.exception.code, "SERIALIZATION_ERROR")
        self.assertIsNotNone(ctx.exception.request_id)

    def test_invalid_responses_are_rejected(self) -> None:
        # Assertion 18
        cases = {
            "malformed_json": "SERIALIZATION_ERROR",
            "two_lines": "SERIALIZATION_ERROR",
            "json_array": "SERIALIZATION_ERROR",
            "empty_stdout": "SERIALIZATION_ERROR",
            "stderr_json": "SERIALIZATION_ERROR",
            "request_id_mismatch": "SERIALIZATION_ERROR",
            "store_no_memory_id": "SERIALIZATION_ERROR",
            "bad_version": "UNSUPPORTED_VERSION",
        }
        for scenario, expected in cases.items():
            with self.subTest(scenario=scenario):
                client = self.client(scenario)
                with self.assertRaises(MemoryAdapterError) as ctx:
                    client.store(
                        work_item_id=self.work_item_id,
                        session_id="session-001",
                        content="c",
                        provenance=self.provenance(),
                    )
                self.assertEqual(ctx.exception.code, expected)

    def test_every_retrieved_work_item_and_session_id_is_checked(self) -> None:
        # Assertion 19
        clean = self.client("retrieve_one")
        result = clean.retrieve(
            work_item_id=self.work_item_id, session_id="session-001",
            query="migration"
        )
        self.assertEqual(len(result.entries), 1)
        entry = result.entries[0]
        self.assertEqual(entry.work_item_id, self.work_item_id)
        self.assertEqual(entry.score, 0.85)
        self.assertEqual(
            entry.provenance["source_type"], "execution_result"
        )
        self.assertEqual(entry.created_at, "2026-11-21T10:00:00Z")

        violating = self.client("retrieve_scope_violation")
        with self.assertRaises(MemoryAdapterError) as ctx:
            violating.retrieve(
                work_item_id=self.work_item_id, session_id="session-001",
                query="migration"
            )
        self.assertEqual(ctx.exception.code, "SCOPE_VIOLATION")

        session_violating = self.client("retrieve_session_scope_violation")
        with self.assertRaises(MemoryAdapterError) as session_ctx:
            session_violating.retrieve(
                work_item_id=self.work_item_id,
                session_id="session-requested",
                query="migration",
            )
        self.assertEqual(session_ctx.exception.code, "SCOPE_VIOLATION")
        self.assertIn("session scope", session_ctx.exception.message)

        # Omitting the Session filter retains WorkItem-scoped retrieval.
        unscoped = self.client("retrieve_session_scope_violation").retrieve(
            work_item_id=self.work_item_id,
            query="migration",
        )
        self.assertEqual(unscoped.entries[0].session_id, "session-elsewhere")

        for scenario in (
            "retrieve_session_id_missing",
            "retrieve_session_id_null",
            "retrieve_session_id_malformed",
            "retrieve_session_id_whitespace",
        ):
            with self.subTest(scenario=scenario):
                with self.assertRaises(MemoryAdapterError) as malformed_ctx:
                    self.client(scenario).retrieve(
                        work_item_id=self.work_item_id,
                        session_id="session-requested",
                        query="migration",
                    )
                self.assertEqual(malformed_ctx.exception.code, "SERIALIZATION_ERROR")

        with self.assertRaises(MemoryAdapterError) as unfiltered_malformed:
            self.client("retrieve_session_id_whitespace").retrieve(
                work_item_id=self.work_item_id,
                query="migration",
            )
        self.assertEqual(unfiltered_malformed.exception.code, "SERIALIZATION_ERROR")

    def test_zero_match_retrieval_is_successful_empty_result(self) -> None:
        # Assertion 24
        client = self.client("retrieve_empty")
        result = client.retrieve(
            work_item_id=self.work_item_id, query="nothing matches"
        )
        self.assertEqual(result.entries, ())
        self.assertIsInstance(result.entries, tuple)


@unittest.skipUnless(os.name == "posix", "requires supported POSIX adapter subprocess execution")
class TransportErrorTestCase(MemoryAdapterClientTestCase):
    def test_missing_executable_maps_to_adapter_unavailable(self) -> None:
        # Assertion 20
        missing = str(Path(self.tmpdir) / "does-not-exist")
        client = MemoryAdapterClient([missing])
        with self.assertRaises(MemoryAdapterError) as ctx:
            client.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="c",
                provenance=self.provenance(),
            )
        self.assertEqual(ctx.exception.code, "ADAPTER_UNAVAILABLE")

    def test_timeout_maps_to_adapter_timeout(self) -> None:
        # Assertion 21
        client = self.client("timeout", timeout_seconds=0.3)
        with self.assertRaises(MemoryAdapterError) as ctx:
            client.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="c",
                provenance=self.provenance(),
            )
        self.assertEqual(ctx.exception.code, "ADAPTER_TIMEOUT")

    @unittest.skipUnless(os.name == "posix", "requires POSIX process-group containment")
    def test_timeout_kills_pipe_holding_descendant_and_joins_all_threads(self) -> None:
        pid_file = Path(self.tmpdir) / "descendant.pid"
        os.environ["FAKE_CHILD_PID_FILE"] = str(pid_file)
        client = self.client("descendant_holds_pipes", timeout_seconds=0.3)
        started = time.monotonic()
        with self.assertRaises(MemoryAdapterError) as ctx:
            client.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="c",
                provenance=self.provenance(),
            )
        elapsed = time.monotonic() - started
        self.assertEqual(ctx.exception.code, "ADAPTER_TIMEOUT")
        self.assertLessEqual(
            elapsed, 1.3,
            "call exceeded the 0.3s deadline plus finite cleanup allowance",
        )

        descendant_pid = int(pid_file.read_text(encoding="ascii"))
        deadline = time.monotonic() + 1.0
        state = None
        while time.monotonic() < deadline:
            state = _process_state(descendant_pid)
            if state in ("Z", "X") or state is None:
                break
            time.sleep(0.01)
        self.assertIn(
            state, (None, "Z", "X"),
            "pipe-holding descendant is still active (state=%r)" % state,
        )
        leaked = [
            thread.name for thread in threading.enumerate()
            if thread.is_alive() and thread.name in {
                "memory-adapter-request-writer",
                "memory-adapter-stdout-drain",
                "memory-adapter-stderr-drain",
            }
        ]
        self.assertEqual(leaked, [], "adapter worker threads leaked")

    def test_non_zero_exit_maps_to_adapter_crashed(self) -> None:
        # Assertion 22
        client = self.client("crash")
        with self.assertRaises(MemoryAdapterError) as ctx:
            client.retrieve(
                work_item_id=self.work_item_id, query="migration"
            )
        self.assertEqual(ctx.exception.code, "ADAPTER_CRASHED")

    def test_no_retry_after_uncertain_store_timeout(self) -> None:
        # Assertion 23
        # The timeout is raised by the transport instead of being slept
        # through: under load a child can take longer than any fixed budget
        # just to reach the point where it records the invocation, so a real
        # 0.3s wait was a race whose loser lost the record, not the invariant.
        client = self.client("timeout", timeout_seconds=0.3)
        record = self.record

        with self.assertRaises(MemoryAdapterError) as ctx:
            client.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="c",
                provenance=self.provenance(),
            )
        self.assertEqual(ctx.exception.code, "ADAPTER_TIMEOUT")
        self.assertEqual(len(self.invocations()), 1)


@unittest.skipUnless(os.name == "posix", "requires supported POSIX adapter subprocess execution")
class ErrorMappingTestCase(MemoryAdapterClientTestCase):
    def test_recognized_ma_error_codes_are_preserved(self) -> None:
        expected = {
            "INVALID_REQUEST",
            "INVALID_OPERATION",
            "INVALID_ID",
            "INVALID_SCOPE",
            "SCOPE_VIOLATION",
            "INVALID_CONTENT",
            "INVALID_PROVENANCE",
            "STORAGE_ERROR",
            "SERIALIZATION_ERROR",
            "INTERNAL_ERROR",
            "ADAPTER_UNAVAILABLE",
            "ADAPTER_TIMEOUT",
            "ADAPTER_CRASHED",
            "UNSUPPORTED_VERSION",
        }
        self.assertTrue(expected.issubset(KNOWN_ERROR_CODES))
        for code in sorted(expected - {"UNSUPPORTED_VERSION"}):
            with self.subTest(code=code):
                client = self.client("error_" + code)
                with self.assertRaises(MemoryAdapterError) as ctx:
                    client.store(
                        work_item_id=self.work_item_id,
                        session_id="session-001",
                        content="c",
                        provenance=self.provenance(),
                    )
                self.assertEqual(ctx.exception.code, code)
                self.assertIsNotNone(ctx.exception.request_id)

    def test_unknown_error_code_is_not_trusted(self) -> None:
        client = self.client("unknown_error_code")
        with self.assertRaises(MemoryAdapterError) as ctx:
            client.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="c",
                provenance=self.provenance(),
            )

        self.assertEqual(
            ctx.exception.code,
            "UNKNOWN_ERROR_CODE",
            "SO must not silently downgrade an unrecognized MA code "
            "to INTERNAL_ERROR",
        )
        self.assertEqual(
            ctx.exception.raw_code,
            "SOMETHING_ELSE",
            "SO must preserve the exact untrusted MA code for diagnosis",
        )
        self.assertNotEqual(
            ctx.exception.code,
            ctx.exception.raw_code,
            "an unrecognized MA code must not become a trusted SO code",
        )

    def test_store_failure_is_never_reported_as_success(self) -> None:
        # Assertion 26
        for scenario in ("error_STORAGE_ERROR", "error_INVALID_PROVENANCE"):
            with self.subTest(scenario=scenario):
                client = self.client(scenario)
                with self.assertRaises(MemoryAdapterError):
                    client.store(
                        work_item_id=self.work_item_id,
                        session_id="session-001",
                        content="c",
                        provenance=self.provenance(),
                    )
        # And a retrieve failure never becomes an empty success result.
        failing = self.client("error_STORAGE_ERROR")
        with self.assertRaises(MemoryAdapterError):
            failing.retrieve(
                work_item_id=self.work_item_id, query="migration"
            )


@unittest.skipUnless(os.name == "posix", "requires supported POSIX adapter subprocess execution")
class DegradationTestCase(MemoryAdapterClientTestCase):
    def test_ma_failure_does_not_break_existing_so_functionality(self) -> None:
        # Assertion 25
        from src.session_ops.work_items import WorkItemStore

        db_dir = Path(self.tmpdir) / "so-db"
        db_dir.mkdir(mode=0o700)
        store = WorkItemStore(db_dir / "work-items.sqlite3")
        store.initialize()
        item = store.create_work_item()
        store.link_session("6f1c2a3e-0d4b-4c8a-9f11-2b3c4d5e6f70", item.work_item_id)

        client = MemoryAdapterClient([str(Path(self.tmpdir) / "absent")])
        with self.assertRaises(MemoryAdapterError):
            client.retrieve(work_item_id=item.work_item_id, query="q")
        with self.assertRaises(MemoryAdapterError):
            client.store(
                work_item_id=item.work_item_id,
                session_id="session-001",
                content="c",
                provenance=self.provenance(),
            )

        # WorkItem operations continue unaffected.
        paused = store.set_status(item.work_item_id, "paused")
        self.assertEqual(paused.status, "paused")
        active_link = store.get_active_link("6f1c2a3e-0d4b-4c8a-9f11-2b3c4d5e6f70")
        self.assertIsNotNone(active_link)
        assert active_link is not None
        self.assertEqual(active_link.work_item_id, item.work_item_id)
        self.assertEqual(
            [link.session_id for link in store.list_sessions(item.work_item_id)],
            ["6f1c2a3e-0d4b-4c8a-9f11-2b3c4d5e6f70"],
        )


@unittest.skipUnless(os.name == "posix", "requires supported POSIX adapter subprocess execution")
class ResourceBoundsTestCase(MemoryAdapterClientTestCase):
    def test_work_item_id_requires_lowercase_canonical_uuidv4(self) -> None:
        uppercase_id = "wi_" + str(uuid.uuid4()).upper()
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("retrieve_empty").retrieve(work_item_id=uppercase_id, query="q")
        self.assertEqual(caught.exception.code, "INVALID_ID")
        self.assertEqual(self.invocations(), [])

    def test_provenance_timestamp_requires_utc_rfc3339(self) -> None:
        valid = (
            "0001-01-01T00:00:00Z",
            "2026-11-21T10:00:00Z",
            "2026-11-21T10:00:00+00:00",
            "2026-11-21T10:00:00.123456Z",
            "2026-11-21T10:00:00.123456789Z",
        )
        invalid = (
            "0000-01-01T00:00:00Z",
            "2026-11-21T10:00:60Z",
            "2026-11-21 10:00:00Z",
            "2026-11-21t10:00:00Z",
            "2026-11-21T10:00:00z",
            "２０２６-11-21T10:00:00Z",
            "2026-11-21X10:00:00T+00:00",
            "2026-11-21T10:00:00+00:00:00",
            "2026-11-21T10:00:00,123Z",
            "2026-11-21T10:00:00+01:00",
            "2026-11-21T10:00:00-00:00",
            "2026-11-21T10:00:00.1234567890Z",
        )
        for value in valid:
            self.assertTrue(memory_adapter_client_module._valid_utc_timestamp(value), value)
        for value in invalid:
            self.assertFalse(memory_adapter_client_module._valid_utc_timestamp(value), value)
            with self.assertRaises(MemoryAdapterError) as caught:
                self.client("store_ok").store(
                    work_item_id=self.work_item_id,
                    session_id="session-001",
                    content="small",
                    provenance=MemoryProvenance("conversation", "source", value),
                )
            self.assertEqual(caught.exception.code, "INVALID_PROVENANCE")
        self.assertEqual(self.invocations(), [])

    def test_provenance_source_type_must_be_from_contract_enum(self) -> None:
        for source_type in ("arbitrary_source", []):
            with self.assertRaises(MemoryAdapterError) as caught:
                self.client("store_ok").store(
                    work_item_id=self.work_item_id,
                    session_id="session-001",
                    content="small",
                    provenance=MemoryProvenance(
                        source_type, "source", "2026-11-21T10:00:00Z"
                    ),
                )
            self.assertEqual(caught.exception.code, "INVALID_PROVENANCE")
        self.assertEqual(self.invocations(), [])

    def test_reserved_contract_metadata_key_is_rejected_before_spawn(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("store_ok").store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="small",
                provenance=self.provenance(),
                metadata={"_so_contract": {"provenance": {}}},
            )
        self.assertEqual(caught.exception.code, "INVALID_PROVENANCE")
        self.assertEqual(self.invocations(), [])

    def test_blank_text_semantics_match_rust_unicode_trim(self) -> None:
        for character in ("\x1c", "\x1d", "\x1e", "\x1f"):
            self.assertTrue(memory_adapter_client_module._valid_nonempty_text(
                character, memory_adapter_client_module.MAX_REQUEST_BYTES
            ))
            stored = self.client("store_ok").store(
                work_item_id=self.work_item_id,
                session_id=character,
                content=character,
                provenance=MemoryProvenance(
                    "conversation", character, "2026-11-21T10:00:00Z"
                ),
            )
            self.assertTrue(stored.memory_id)
            retrieved = self.client("retrieve_empty").retrieve(
                work_item_id=self.work_item_id,
                query=character,
                session_id=character,
            )
            self.assertEqual(retrieved.entries, ())

        self.assertFalse(memory_adapter_client_module._valid_nonempty_text(
            "\u2003", memory_adapter_client_module.MAX_REQUEST_BYTES
        ))
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("store_ok").store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="\u2003",
                provenance=self.provenance(),
            )
        self.assertEqual(caught.exception.code, "INVALID_CONTENT")
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("retrieve_empty").retrieve(
                work_item_id=self.work_item_id, query="\u2003"
            )
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")

    def test_cyclic_metadata_is_rejected_before_spawn(self) -> None:
        metadata: dict[str, object] = {}
        metadata["self"] = metadata
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("store_ok").store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="small",
                provenance=self.provenance(),
                metadata=metadata,
            )
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")
        self.assertEqual(self.invocations(), [])

    def test_request_json_depth_64_is_accepted_and_65_is_rejected(self) -> None:
        def nested(depth: int) -> dict:
            value: object = "leaf"
            for index in range(depth):
                value = [value] if index % 2 == 0 else {"next": value}
            return {"deep": value}

        accepted = self.client("store_ok").store(
            work_item_id=self.work_item_id,
            session_id="session-001",
            content="small",
            provenance=self.provenance(),
            metadata=nested(60),
        )
        self.assertTrue(accepted.memory_id)
        calls_before = len(self.invocations())
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("store_ok").store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="small",
                provenance=self.provenance(),
                metadata=nested(61),
            )
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")
        self.assertEqual(len(self.invocations()), calls_before)

    def test_response_json_depth_is_bounded_after_parsing(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("deep_response")._invoke("store", {}, "request-deep-response")
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    def test_request_frame_exact_limit_is_accepted_and_one_byte_over_is_rejected(self) -> None:
        client = self.client("store_ok")
        payload = {"padding": ""}
        request = {
            "contract_version": "0.1",
            "request_id": "request-exact",
            "operation": "store",
            "payload": payload,
        }
        empty_size = len(json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")) + 1
        payload["padding"] = "x" * (65_536 - empty_size)
        self.assertEqual(len(json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")) + 1, 65_536)
        client._invoke("store", payload, "request-exact")
        calls_before = len(self.invocations())
        payload["padding"] += "x"
        with self.assertRaises(MemoryAdapterError) as caught:
            client._invoke("store", payload, "request-exact")
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")
        self.assertEqual(len(self.invocations()), calls_before)

    def test_request_id_exact_limit_is_accepted_and_one_byte_over_is_rejected(self) -> None:
        client = self.client("store_ok")
        client._invoke("store", {}, "x" * 128)
        calls_before = len(self.invocations())
        with self.assertRaises(MemoryAdapterError) as caught:
            client._invoke("store", {}, "x" * 129)
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")
        self.assertEqual(len(self.invocations()), calls_before)

    def test_query_is_bounded_by_utf8_bytes(self) -> None:
        client = self.client("retrieve_empty")
        self.assertEqual(len(client.retrieve(work_item_id=self.work_item_id, query="q" * 8192).entries), 0)
        with self.assertRaises(MemoryAdapterError) as caught:
            client.retrieve(work_item_id=self.work_item_id, query="q" * 8193)
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")

    def test_store_content_is_bounded_by_utf8_bytes(self) -> None:
        client = self.client("store_ok")
        client.store(
            work_item_id=self.work_item_id,
            session_id="session-001",
            content="中" * 2730 + "a" * 2,
            provenance=self.provenance(),
        )
        with self.assertRaises(MemoryAdapterError) as caught:
            client.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="中" * 2731,
                provenance=self.provenance(),
            )
        self.assertEqual(caught.exception.code, "INVALID_CONTENT")

    def test_metadata_property_count_is_bounded(self) -> None:
        client = self.client("store_ok")
        accepted = client.store(
            work_item_id=self.work_item_id,
            session_id="session-001",
            content="ok",
            provenance=self.provenance(),
            metadata={f"k{i}": i for i in range(128)},
        )
        self.assertTrue(accepted.memory_id)
        with self.assertRaises(MemoryAdapterError) as caught:
            client.store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="ok",
                provenance=self.provenance(),
                metadata={f"k{i}": i for i in range(129)},
            )
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")

    def test_metadata_property_names_must_be_strings(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("store_ok").store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="ok",
                provenance=self.provenance(),
                metadata={1: "not a JSON object key"},
            )
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")

    def test_metadata_over_8192_bytes_is_accepted_within_request_frame(self) -> None:
        metadata = {
            "large": "x" * 9_000,
            "nested": {
                "float": 1.25, "negative_zero": -0.0, "scientific": 1e-7,
                "unicode": "雪とé", "escaped": 'quote: " slash: \\ newline: \\n',
            },
        }
        encoded = json.dumps(metadata, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self.assertGreater(len(encoded), 8_192)
        self.assertLess(len(encoded), 65_536)
        stored = self.client("store_ok").store(
            work_item_id=self.work_item_id, session_id="session-001",
            content="ok", provenance=self.provenance(), metadata=metadata,
        )
        self.assertTrue(stored.memory_id)

    def test_retrieved_memory_id_is_bounded_by_utf8_bytes(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("retrieve_oversized_memory_id").retrieve(
                work_item_id=self.work_item_id, query="q"
            )
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    def test_retrieved_content_is_bounded_by_utf8_bytes(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("retrieve_oversized_content").retrieve(
                work_item_id=self.work_item_id, query="q"
            )
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    def test_retrieve_rejects_raw_count_above_requested_limit_before_materializing(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("retrieve_over_requested_limit").retrieve(
                work_item_id=self.work_item_id, query="q", limit=1
            )
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    def test_subprocess_stdout_is_hard_bounded(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("stdout_flood", timeout_seconds=3).store(
                work_item_id=self.work_item_id,
                session_id="session-001",
                content="ok",
                provenance=self.provenance(),
            )
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    def test_stdout_exact_limit_is_accepted(self) -> None:
        result = self.client("stdout_exact")._invoke("store", {}, "request-exact")
        self.assertEqual(result["memory_id"], "mem-exact")

    def test_stdout_one_byte_over_limit_is_rejected(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("stdout_over", timeout_seconds=3)._invoke("store", {}, "request-stdout-over")
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    def test_stderr_exact_limit_is_accepted(self) -> None:
        result = self.client("stderr_exact")._invoke("store", {}, "request-stderr")
        self.assertEqual(result["memory_id"], "mem-stderr-exact")

    def test_subprocess_stderr_overflow_is_hard_bounded(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("stderr_flood", timeout_seconds=3)._invoke("store", {}, "request-stderr-over")
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    def test_stderr_one_byte_over_limit_is_rejected(self) -> None:
        with self.assertRaises(MemoryAdapterError) as caught:
            self.client("stderr_over", timeout_seconds=3)._invoke("store", {}, "request-stderr-over")
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")

    @unittest.skipUnless(os.name == "posix", "requires POSIX process-group containment")
    def test_output_overflow_kills_child_process_group(self) -> None:
        pid_file = Path(self.tmpdir) / "child.pid"
        os.environ["FAKE_CHILD_PID_FILE"] = str(pid_file)
        with self.assertRaises(MemoryAdapterError):
            self.client("child_stdout_flood", timeout_seconds=3)._invoke("store", {}, "request-child")
        child_pid = int(pid_file.read_text(encoding="utf-8"))
        # The descendant is not our direct child, so after SIGKILL it can
        # briefly remain a zombie until init reaps it. It must never remain
        # runnable/sleeping after the client returns.
        deadline = time.monotonic() + 1.0
        state = None
        while time.monotonic() < deadline:
            state = _process_state(child_pid)
            if state in ("Z", "X") or state is None:
                break
            time.sleep(0.01)
        self.assertIn(state, (None, "Z", "X"),
                      "process-group descendant is still active (state=%r)" % state)

    def test_deadline_includes_inherited_output_pipes_after_parent_exit(self) -> None:
        for scenario in (
            "child_holds_stdout_after_parent_exit",
            "child_holds_stderr_after_parent_exit",
            "child_holds_pipes_after_parent_exit",
        ):
            started = time.monotonic()
            with self.assertRaises(MemoryAdapterError) as caught:
                self.client(scenario, timeout_seconds=0.2)._invoke(
                    "store", {}, "request-pipe-holder"
                )
            elapsed = time.monotonic() - started
            self.assertEqual(caught.exception.code, "ADAPTER_TIMEOUT", scenario)
            self.assertLess(elapsed, 1.0, "pipe EOF must be covered by the one wall-clock deadline")

    @unittest.skipUnless(os.name == "posix", "requires POSIX process-group identity")
    def test_process_group_is_never_signaled_after_leader_reap(self) -> None:
        real_wait = subprocess.Popen.wait
        real_killpg = os.killpg
        reaped: set[int] = set()

        def tracked_wait(process, *args, **kwargs):
            result = real_wait(process, *args, **kwargs)
            reaped.add(process.pid)
            return result

        def tracked_killpg(pgid, sig):
            self.assertNotIn(pgid, reaped, "killpg used a numeric PGID after leader reaping")
            return real_killpg(pgid, sig)

        for scenario, expected in (
            ("child_holds_pipes_after_parent_exit", "ADAPTER_TIMEOUT"),
            ("stdout_flood", "SERIALIZATION_ERROR"),
            ("store_ok", "ADAPTER_CRASHED"),
        ):
            reaped.clear()
            with mock.patch.object(subprocess.Popen, "wait", tracked_wait), \
                    mock.patch("src.session_ops.memory_adapter_client.os.killpg", side_effect=tracked_killpg):
                if scenario == "store_ok":
                    with mock.patch("src.session_ops.memory_adapter_client.os.write",
                                    side_effect=BrokenPipeError("injected request pipe failure")):
                        with self.assertRaises(MemoryAdapterError) as caught:
                            self.client(scenario)._invoke("store", {}, "request-reap-order")
                else:
                    with self.assertRaises(MemoryAdapterError) as caught:
                        self.client(scenario, timeout_seconds=0.2 if "holds" in scenario else 3)._invoke(
                            "store", {}, "request-reap-order"
                        )
                self.assertEqual(caught.exception.code, expected)

    @unittest.skipUnless(os.name == "posix", "requires POSIX waitid semantics")
    def test_external_child_reap_never_signals_unstable_process_group_id(self) -> None:
        def externally_reap(_idtype, pid, _options):
            os.waitpid(pid, 0)
            raise ChildProcessError

        with mock.patch("src.session_ops.memory_adapter_client.os.waitid",
                        side_effect=externally_reap), \
                mock.patch("src.session_ops.memory_adapter_client.os.killpg") as killpg:
            with self.assertRaises(MemoryAdapterError) as caught:
                self.client("store_ok")._invoke("store", {}, "request-external-reap")
        self.assertEqual(caught.exception.code, "ADAPTER_CRASHED")
        killpg.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "requires POSIX waitid semantics")
    def test_waitid_oserror_kills_and_reaps_direct_child_without_group_signal(self) -> None:
        real_popen = subprocess.Popen
        child_pids: list[int] = []

        def capture_child(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            child_pids.append(process.pid)
            return process

        with mock.patch("src.session_ops.memory_adapter_client.subprocess.Popen",
                        side_effect=capture_child), \
                mock.patch("src.session_ops.memory_adapter_client.os.waitid",
                           side_effect=OSError(22, "injected waitid failure")), \
                mock.patch("src.session_ops.memory_adapter_client.os.killpg") as killpg:
            with self.assertRaises(MemoryAdapterError) as caught:
                self.client("no_stdin_read", timeout_seconds=0.2)._invoke(
                    "store", {}, "request-waitid-oserror"
                )
        self.assertEqual(caught.exception.code, "ADAPTER_TIMEOUT")
        killpg.assert_not_called()
        self.assertEqual(len(child_pids), 1)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pids[0], 0)

    @unittest.skipUnless(os.name == "posix", "requires POSIX waitid semantics")
    def test_repeated_waitid_eintr_is_bounded_and_kills_descendant_group(self) -> None:
        pid_file = Path(self.tmpdir) / "eintr-descendant.pid"
        real_killpg = os.killpg
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"FAKE_CHILD_PID_FILE": str(pid_file)}), \
                mock.patch("src.session_ops.memory_adapter_client.os.waitid",
                           side_effect=InterruptedError), \
                mock.patch("src.session_ops.memory_adapter_client.os.killpg",
                           wraps=real_killpg) as killpg:
            with self.assertRaises(MemoryAdapterError) as caught:
                self.client("child_holds_pipes_then_overflow", timeout_seconds=3)._invoke(
                    "store", {}, "request-waitid-eintr"
                )
        elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.code, "SERIALIZATION_ERROR")
        self.assertLess(elapsed, 1.5, "EINTR retry must not make cleanup unbounded")
        killpg.assert_called()
        descendant_pid = int(pid_file.read_text(encoding="ascii"))
        state = None
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            state = _process_state(descendant_pid)
            if state in (None, "Z", "X"):
                break
            time.sleep(0.01)
        self.assertIn(state, (None, "Z", "X"), "descendant survived EINTR cleanup")

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux F_SETPIPE_SZ")
    def test_deadline_includes_blocked_request_write(self) -> None:
        import fcntl

        real_popen = subprocess.Popen

        def small_pipe_popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            fcntl.fcntl(process.stdin.fileno(), fcntl.F_SETPIPE_SZ, 4096)
            return process

        started = time.monotonic()
        with mock.patch("src.session_ops.memory_adapter_client.subprocess.Popen",
                        side_effect=small_pipe_popen):
            with self.assertRaises(MemoryAdapterError) as caught:
                self.client("no_stdin_read", timeout_seconds=0.2)._invoke(
                    "store", {"blob": "x" * 65000}, "request-write-timeout"
                )
        self.assertEqual(caught.exception.code, "ADAPTER_TIMEOUT")
        self.assertLess(time.monotonic() - started, 1.0)

    @unittest.skipUnless(os.name == "posix", "requires POSIX process-group containment")
    def test_success_terminates_descendant_that_closed_all_output_pipes(self) -> None:
        pid_file = Path(self.tmpdir) / "stdin-holder.pid"
        os.environ["FAKE_CHILD_PID_FILE"] = str(pid_file)
        self.client("child_holds_stdin_after_parent_exit")._invoke(
            "store", {}, "request-child-stdin"
        )
        descendant_pid = int(pid_file.read_text(encoding="ascii"))
        deadline = time.monotonic() + 1.0
        state = None
        while time.monotonic() < deadline:
            state = _process_state(descendant_pid)
            if state in ("Z", "X") or state is None:
                break
            time.sleep(0.01)
        self.assertIn(state, (None, "Z", "X"), "descendant survived completed adapter invocation")

    def test_compile_context_is_not_allowed_by_client(self):
        from src.session_ops.memory_adapter_client import (
            CLIENT_OPERATIONS_BY_VERSION,
        )

        self.assertNotIn(
            "compile_context",
            CLIENT_OPERATIONS_BY_VERSION["0.2"],
        )
        self.assertNotIn(
            "compile_context",
            CLIENT_OPERATIONS_BY_VERSION["0.1"],
        )

        client_v01 = MemoryAdapterClient(
            [sys.executable, str(self.adapter)],
            contract_version="0.1",
        )
        with self.assertRaises(MemoryAdapterError) as caught:
            client_v01._invoke(
                "compile_context",
                {},
                "compile-context-v01",
            )
        self.assertEqual(caught.exception.code, "UNSUPPORTED_VERSION")

    def test_build_memory_adapter_client_explicit_false_ignores_env_key(self):
        from unittest import mock
        from src.session_ops.memory_adapter_client import (
            build_memory_adapter_client,
        )

        with mock.patch.dict(
            os.environ,
            {
                "SO_MCP_MEMORY_CAPABILITY_ENABLED": "true",
                "SO_MCP_MEMORY_CAPABILITY_KEY": "invalid-hex",
                "SO_MCP_MEMORY_CAPABILITY_KEY_FILE": "/nonexistent/key",
            },
            clear=False,
        ):
            client = build_memory_adapter_client(
                [sys.executable, str(self.adapter)],
                capability_enabled=False,
            )

        self.assertFalse(client.capability_enabled)
        self.assertIsNone(client.capability_key)
        self.assertIsNone(client.capability_signer)

    def test_build_memory_adapter_client_propagates_signer_and_contract_version(self):
        from unittest import mock
        from src.session_ops.memory_adapter_client import (
            build_memory_adapter_client,
        )

        signer = mock.Mock(return_value={})

        with mock.patch.dict(
            os.environ,
            {
                "SO_MCP_MEMORY_CONTRACT_VERSION": "0.2",
                "SO_MCP_MEMORY_CAPABILITY_ENABLED": "true",
            },
            clear=False,
        ):
            client = build_memory_adapter_client(
                [sys.executable, str(self.adapter)],
                timeout_seconds=7,
                capability_signer=signer,
            )

        self.assertEqual(client.contract_version, "0.2")
        self.assertEqual(client.timeout_seconds, 7)
        self.assertIs(client.capability_signer, signer)
        self.assertTrue(client.capability_enabled)

    def test_build_memory_adapter_client_propagates_key_and_contract_version(self):
        from unittest import mock
        from src.session_ops.memory_adapter_client import (
            build_memory_adapter_client,
        )

        key = b"k" * 32

        with mock.patch.dict(
            os.environ,
            {
                "SO_MCP_MEMORY_CONTRACT_VERSION": "0.2",
                "SO_MCP_MEMORY_CAPABILITY_ENABLED": "true",
            },
            clear=False,
        ):
            client = build_memory_adapter_client(
                [sys.executable, str(self.adapter)],
                timeout_seconds=7,
                capability_key=key,
            )

        self.assertEqual(client.contract_version, "0.2")
        self.assertEqual(client.timeout_seconds, 7)
        self.assertEqual(client.capability_key, key)
        self.assertTrue(client.capability_enabled)





class WindowsPlatformPolicyTestCase(MemoryAdapterClientTestCase):
    def test_windows_adapter_execution_fails_closed_before_spawn(self) -> None:
        with mock.patch("src.session_ops.memory_adapter_client.os.name", "nt"), \
                mock.patch("src.session_ops.memory_adapter_client.subprocess.Popen") as popen:
            with self.assertRaises(MemoryAdapterError) as caught:
                self.client("store_ok")._invoke(
                    "store", {}, "request-windows-unsupported"
                )
        self.assertEqual(caught.exception.code, "ADAPTER_UNAVAILABLE")
        popen.assert_not_called()



if __name__ == "__main__":
    unittest.main()
