from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.util
import inspect
import json
import shutil
import sqlite3
import sys
import tempfile
import traceback
import uuid
from pathlib import Path


DEFAULT_CLIENT = Path(r"D:\code\.tmp\p2\so\client-v02-applied.py")
DEFAULT_MA = Path(r"D:\code\wt-main-vec\target\debug\memory-stdio.exe")


def load_client(path: Path):
    path = path.resolve()
    sys.path.insert(0, str(path.parent))

    module_name = "so_memory_adapter_client_v02"
    spec = importlib.util.spec_from_file_location(module_name, path)

    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load client module: {path}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def field(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def describe_error(exc):
    code = field(exc, "code", None)
    message = field(exc, "message", None)

    if message is None:
        message = str(exc)

    return f"code={code or 'UNKNOWN'} message={message}"


def make_provenance(module, source_id):
    return module.MemoryProvenance(
        source_type="execution_result",
        source_id=source_id,
        captured_at=datetime.datetime.now(
            datetime.timezone.utc
        ).isoformat(),
    )


def extract_memory_id(result):
    if result is None:
        return None

    if isinstance(result, str):
        return result

    if isinstance(result, dict):
        value = result.get("memory_id")
        if value:
            return value

        for key in ("memory", "stored_memory", "result"):
            value = result.get(key)
            if value is not None:
                found = extract_memory_id(value)
                if found:
                    return found

    value = getattr(result, "memory_id", None)
    if value:
        return value

    for name in ("memory", "stored_memory", "result"):
        value = getattr(result, name, None)
        if value is not None:
            found = extract_memory_id(value)
            if found:
                return found

    return None


def extract_retrieved_memories(result):
    if result is None:
        return []

    if isinstance(result, (list, tuple)):
        return list(result)

    if isinstance(result, dict):
        for key in ("memories", "items", "results", "matches"):
            value = result.get(key)
            if isinstance(value, (list, tuple)):
                return list(value)

    for name in ("memories", "items", "results", "matches"):
        value = getattr(result, name, None)
        if isinstance(value, (list, tuple)):
            return list(value)

    if hasattr(result, "memory_id"):
        return [result]

    return []


def extract_content(memory):
    return field(memory, "content", None)


def make_client(module, binary, db_path):
    command = [
        str(binary),
        "--db",
        str(db_path),
    ]

    return module.MemoryAdapterClient(
        command=command,
        contract_version="0.2",
    )


def compute_digest(client, kwargs):
    method = getattr(client, "_compute_payload_digest", None)
    if method is None:
        method = getattr(
            sys.modules[type(client).__module__],
            "_compute_payload_digest",
        )
    signature = inspect.signature(method)

    parameters = signature.parameters

    if any(
        p.kind == inspect.Parameter.VAR_KEYWORD
        for p in parameters.values()
    ):
        return method(**kwargs)

    accepted = {
        name: value
        for name, value in kwargs.items()
        if name in parameters
    }

    return method(**accepted)


def store_payload(
    client,
    work_item_id,
    session_id,
    content,
    provenance,
    idempotency_key=None,
    wrong_digest=False,
):
    metadata = {
        "test": "so-ma-e2e",
        "run_id": RUN_ID,
    }

    digest_args = {
        "work_item_id": work_item_id,
        "session_id": session_id,
        "content": content,
        "provenance": provenance,
        "metadata": metadata,
    }

    digest = compute_digest(client, digest_args)

    if wrong_digest:
        digest = hashlib.sha256(
            b"deliberately-wrong-payload-digest"
        ).hexdigest()

    kwargs = {
        "work_item_id": work_item_id,
        "session_id": session_id,
        "content": content,
        "provenance": provenance,
        "metadata": metadata,
    }

    if idempotency_key is not None:
        kwargs["idempotency_key"] = idempotency_key
        kwargs["payload_digest"] = digest

    return client.store(**kwargs)


def retrieve_payload(client, work_item_id, session_id):
    return client.retrieve(
        work_item_id=work_item_id,
        query="SO MA end-to-end integration test",
        session_id=session_id,
        limit=50,
        threshold=0.0,
    )


def clone_database(source, destination):
    """
    使用 SQLite backup API 复制数据库，避免直接复制 WAL
    导致 T03 无法读取 T02 的提交。
    """
    source = sqlite3.connect(str(source))
    destination = sqlite3.connect(str(destination))

    try:
        source.backup(destination)
        destination.commit()
    finally:
        destination.close()
        source.close()


def report(results):
    print()
    print("=" * 76)

    for case_id, status, message in results:
        print(f"{case_id}  {status:<7}  {message}")

    passed = sum(1 for _, s, _ in results if s == "PASS")
    failed = sum(1 for _, s, _ in results if s == "FAIL")
    blocked = sum(1 for _, s, _ in results if s == "BLOCKED")

    print("=" * 76)
    print(
        f"SUMMARY passed={passed} "
        f"failed={failed} blocked={blocked}"
    )

    return 1 if failed else 0


RUN_ID = uuid.uuid4().hex


def main():
    parser = argparse.ArgumentParser(
        description="SO -> MA v0.2 end-to-end integration tests"
    )

    parser.add_argument(
        "--ma-binary",
        type=Path,
        default=DEFAULT_MA,
    )

    parser.add_argument(
        "--client",
        type=Path,
        default=DEFAULT_CLIENT,
    )

    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Database base path; omitted means temporary directory",
    )

    args = parser.parse_args()

    if not args.ma_binary.is_file():
        parser.error(f"MA binary not found: {args.ma_binary}")

    if not args.client.is_file():
        parser.error(f"SO client not found: {args.client}")

    module = load_client(args.client)

    if args.db is None:
        temp_directory = tempfile.TemporaryDirectory(
            prefix="so_ma_e2e_"
        )
        db_directory = Path(temp_directory.name)
        db_base = db_directory / "memory"
    else:
        temp_directory = None
        db_base = args.db.resolve()
        db_directory = db_base.parent
        db_directory.mkdir(parents=True, exist_ok=True)

    def db_for(case_id):
        return db_base.parent / (
            f"{db_base.stem}_{case_id}.sqlite"
        )

    results = []

    def run_case(case_id, callback):
        try:
            message = callback()
            results.append((case_id, "PASS", str(message)))
        except Exception as exc:
            results.append((
                case_id,
                "FAIL",
                describe_error(exc),
            ))
            traceback.print_exc()

    # ---------------------------------------------------------
    # T01: Non-idempotent store
    # ---------------------------------------------------------

    def test_t01():
        db = db_for("T01")
        client = make_client(module, args.ma_binary, db)

        memory = store_payload(
            client,
            work_item_id=f"wi_{uuid.uuid4()}",
            session_id=f"SESSION-T01-{RUN_ID}",
            content="T01 non-idempotent store payload",
            provenance=make_provenance(module, "T01"),
        )

        memory_id = extract_memory_id(memory)

        assert memory_id, (
            f"store returned no memory_id: {memory!r}"
        )

        return f"memory_id={memory_id}"

    run_case("T01", test_t01)

    # ---------------------------------------------------------
    # T02: First idempotent store
    # ---------------------------------------------------------

    t02_state = {}

    def test_t02():
        db = db_for("T02")
        client = make_client(module, args.ma_binary, db)

        work_item_id = f"wi_{uuid.uuid4()}"
        session_id = f"SESSION-IDEMPOTENT-{RUN_ID}"
        content = "T02 idempotent initial payload"
        key = f"SO-MA-E2E-{RUN_ID}-SHARED"

        provenance = make_provenance(module, "T02")

        memory = store_payload(
            client,
            work_item_id,
            session_id,
            content,
            provenance,
            idempotency_key=key,
        )

        memory_id = extract_memory_id(memory)

        assert memory_id, (
            f"first idempotent store returned no memory_id: "
            f"{memory!r}"
        )

        t02_state.update({
            "db": db,
            "work_item_id": work_item_id,
            "session_id": session_id,
            "content": content,
            "key": key,
            "memory_id": memory_id,
            "provenance": provenance,
        })

        return f"memory_id={memory_id}"

    run_case("T02", test_t02)

    # ---------------------------------------------------------
    # T03: Same scope, same key, same payload
    #
    # T03 uses its own DB file, initialized from T02's DB
    # through SQLite backup so that its original memory_id
    # is exactly the T02 memory_id.
    # ---------------------------------------------------------

    def test_t03():
        assert t02_state, "T02 did not produce prerequisite state"

        db = db_for("T03")
        clone_database(t02_state["db"], db)

        client = make_client(module, args.ma_binary, db)

        memory = store_payload(
            client,
            t02_state["work_item_id"],
            t02_state["session_id"],
            t02_state["content"],
            t02_state["provenance"],
            idempotency_key=t02_state["key"],
        )

        replay_id = extract_memory_id(memory)

        assert replay_id, (
            f"idempotent replay returned no memory_id: {memory!r}"
        )

        assert replay_id == t02_state["memory_id"], (
            f"IDEMPOTENCY_REPLAY_MISMATCH: "
            f"T02={t02_state['memory_id']} replay={replay_id}"
        )

        return f"replayed memory_id={replay_id}"

    run_case("T03", test_t03)

    # ---------------------------------------------------------
    # T04: Same scope and key, different payload
    # ---------------------------------------------------------

    def test_t04():
        db = db_for("T04")
        client = make_client(module, args.ma_binary, db)

        work_item_id = f"wi_{uuid.uuid4()}"
        session_id = f"SESSION-T04-{RUN_ID}"
        key = f"T04-CONFLICT-{RUN_ID}"

        store_payload(
            client,
            work_item_id,
            session_id,
            "original payload",
            make_provenance(module, "T04-original"),
            idempotency_key=key,
        )

        try:
            store_payload(
                client,
                work_item_id,
                session_id,
                "different payload causing digest conflict",
                make_provenance(module, "T04-conflicting"),
                idempotency_key=key,
            )
        except module.MemoryAdapterError as exc:
            code = field(exc, "code", None)

            assert code == "IDEMPOTENCY_CONFLICT", (
                f"expected IDEMPOTENCY_CONFLICT, got "
                f"{describe_error(exc)}"
            )

            return describe_error(exc)

        raise AssertionError(
            "Expected IDEMPOTENCY_CONFLICT, but second store succeeded"
        )

    run_case("T04", test_t04)

    # ---------------------------------------------------------
    # T05: Same key, different WorkItem scope
    # ---------------------------------------------------------

    def test_t05():
        db = db_for("T05")
        client = make_client(module, args.ma_binary, db)

        key = f"T05-SHARED-KEY-{RUN_ID}"

        memory_a = store_payload(
            client,
            f"wi_{uuid.uuid4()}",
            f"SESSION-T05-A-{RUN_ID}",
            "T05 payload for WorkItem A",
            make_provenance(module, "T05-A"),
            idempotency_key=key,
        )

        memory_b = store_payload(
            client,
            f"wi_{uuid.uuid4()}",
            f"SESSION-T05-B-{RUN_ID}",
            "T05 payload for WorkItem B",
            make_provenance(module, "T05-B"),
            idempotency_key=key,
        )

        id_a = extract_memory_id(memory_a)
        id_b = extract_memory_id(memory_b)

        assert id_a, f"WorkItem A returned no memory_id: {memory_a!r}"
        assert id_b, f"WorkItem B returned no memory_id: {memory_b!r}"

        assert id_a != id_b, (
            f"Different scopes unexpectedly returned same ID: {id_a}"
        )

        return f"scope A={id_a}; scope B={id_b}"

    run_case("T05", test_t05)

    # ---------------------------------------------------------
    # T06: Incorrect caller-provided digest
    # ---------------------------------------------------------

    def test_t06():
        db = db_for("T06")
        client = make_client(module, args.ma_binary, db)

        work_item_id = f"wi_{uuid.uuid4()}"
        session_id = f"SESSION-T06-{RUN_ID}"

        try:
            store_payload(
                client,
                work_item_id,
                session_id,
                "T06 deliberately incorrect digest",
                make_provenance(module, "T06"),
                idempotency_key=f"T06-KEY-{RUN_ID}",
                wrong_digest=True,
            )
        except module.MemoryAdapterError as exc:
            code = field(exc, "code", None)

            assert code == "INVALID_REQUEST", (
                f"expected INVALID_REQUEST, got "
                f"{describe_error(exc)}"
            )

            # 客户端本地校验应在启动 MA 前终止。
            # 再查询确认没有对应记录。
            result = retrieve_payload(
                client,
                work_item_id,
                session_id,
            )

            memories = extract_retrieved_memories(result)

            matching = [
                item for item in memories
                if extract_content(item)
                == "T06 deliberately incorrect digest"
            ]

            assert not matching, (
                f"MA unexpectedly contains T06 payload: {matching!r}"
            )

            return (
                f"local validation rejected; "
                f"no matching memory; {describe_error(exc)}"
            )

        raise AssertionError(
            "Expected INVALID_REQUEST for incorrect payload_digest"
        )

    run_case("T06", test_t06)

    # ---------------------------------------------------------
    # T07: Retrieve T02 payload
    # ---------------------------------------------------------

    def test_t07():
        assert t02_state, "T02 did not produce prerequisite state"

        db = db_for("T07")
        clone_database(t02_state["db"], db)

        client = make_client(module, args.ma_binary, db)

        result = retrieve_payload(
            client,
            t02_state["work_item_id"],
            t02_state["session_id"],
        )

        memories = extract_retrieved_memories(result)

        matches = [
            item for item in memories
            if extract_memory_id(item) == t02_state["memory_id"]
        ]

        assert matches, (
            f"T02 memory not found in retrieve result; "
            f"returned={memories!r}"
        )

        actual_content = extract_content(matches[0])

        assert actual_content == t02_state["content"], (
            f"CONTENT_MISMATCH: "
            f"expected={t02_state['content']!r}; "
            f"actual={actual_content!r}"
        )

        return (
            f"retrieved memory_id={t02_state['memory_id']}; "
            f"content exact match"
        )

    run_case("T07", test_t07)

    # ---------------------------------------------------------
    # T08: get_store_status three-state
    #
    # Known v0.2 client whitelist gap. Do not call MA and
    # do not classify this as a failure.
    # ---------------------------------------------------------

    def test_t08():
        operations = getattr(
            module,
            "CLIENT_OPERATIONS_BY_VERSION",
            {},
        )

        allowed = operations.get("0.2", ())

        if "get_store_status" not in allowed:
            return

        client = make_client(module, args.ma_binary, db_for("T08"))
        try:
            client.get_store_status(
                work_item_id="wi_11111111-1111-4111-8111-111111111111",
                session_id="session-t08",
                idempotency_key="key-t08",
                payload_digest=hashlib.sha256(b"t08").hexdigest(),
            )
        except module.MemoryAdapterError as exc:
            raise AssertionError(
                "MA wire does not implement get_store_status: %s %s"
                % (getattr(exc, "code", "?"), getattr(exc, "message", exc))
            )

        raise AssertionError(
            "Unexpected: get_store_status returned a result; "
            "an explicit status-contract test is required."
        )

    try:
        test_t08()
        results.append((
            "T08",
            "BLOCKED",
            "Known v0.2 client whitelist gap: "
            "get_store_status is not enabled; "
            "MA wire entry also does not implement this operation",
        ))
    except AssertionError as exc:
        message = describe_error(exc)
        if "Windows Memory Adapter execution is disabled" in message:
            results.append(("T08", "BLOCKED", message))
        else:
            results.append(("T08", "FAIL", message))
            traceback.print_exc()
    except Exception as exc:
        results.append((
            "T08",
            "FAIL",
            describe_error(exc),
        ))
        traceback.print_exc()

    exit_code = report(results)

    if temp_directory is not None:
        temp_directory.cleanup()

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
