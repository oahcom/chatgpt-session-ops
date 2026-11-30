"""Transactional authority-layer tests."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import time
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.session_ops.authority import (  # noqa: E402
    AuthorityError,
    DenyAllPrincipalDirectory,
    InvalidIdentifier,
    InvalidPrincipal,
    NotAuthorized,
    Principal,
    PrincipalDirectoryUnavailable,
    PrincipalRecord,
    QuarantineNotCleared,
    SecureWorkItemStore,
    StaticPrincipalDirectory,
    UnconfirmedSession,
    validate_conversation_id,
    validate_link_id,
    validate_work_item_id,
)
from src.session_ops.work_items import InvalidTransition, SessionAlreadyLinked  # noqa: E402


def _publish_crash_marker_atomically(marker_path, contents):
    """Publish a complete crash-test marker with one same-filesystem rename."""
    marker_path = Path(marker_path)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="ascii",
            dir=marker_path.parent,
            prefix=f".{marker_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(contents)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, marker_path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def _wait_for_crash_marker(marker_path, expected_contents, deadline, process, message):
    """Wait until the fully published marker has its exact expected contents."""
    last_contents = None
    last_error = None
    while time.monotonic() < deadline:
        try:
            last_contents = Path(marker_path).read_text(encoding="ascii")
            last_error = None
            if last_contents == expected_contents:
                return
        except (FileNotFoundError, OSError) as exc:
            last_error = repr(exc)
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(
                f"{message}; child exited before marker was ready: "
                f"returncode={process.returncode}, stdout={stdout}, stderr={stderr}"
            )
        time.sleep(0.01)
    raise AssertionError(
        f"{message}; marker did not reach exact contents before deadline: "
        f"expected={expected_contents!r}, observed={last_contents!r}, error={last_error}"
    )


def conversation_id() -> str:
    return str(uuid.uuid4())


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "wi.sqlite3"
        self.directory = StaticPrincipalDirectory(
            [
                PrincipalRecord("alice", "t1"),
                PrincipalRecord("bob", "t1"),
                PrincipalRecord("carol", "t1"),
                PrincipalRecord("mallory", "t2"),
                PrincipalRecord("disabled", "t1", False),
            ]
        )
        self.store = SecureWorkItemStore(
            self.db, principal_directory=self.directory
        )
        self.store.initialize()
        self.alice = Principal("t1", "alice")
        self.bob = Principal("t1", "bob")
        self.mallory = Principal("t2", "mallory")

    def record_landing(
        self,
        session_id: str,
        work_item_id: str,
        match: str = "confirmed",
        complete: bool = True,
        attempt_id: str | None = None,
    ) -> str:
        # This simulates the trusted Session Ops landing/send component.
        # The same attempt identity must be supplied when consuming the event.
        if attempt_id is None:
            attempt_id = "att_" + str(uuid.uuid4())
        self.store._record_trusted_landing(
            session_id,
            match,
            complete,
            work_item_id,
            attempt_id,
        )
        return attempt_id

    def create_link(self, work_item_id: str) -> str:
        sid = conversation_id()
        attempt_id = self.record_landing(sid, work_item_id)
        link = self.store.link_session(
            self.alice, sid, work_item_id, attempt_id
        )
        return link.link_id


class PrincipalValidationTests(unittest.TestCase):
    def test_accepts_valid_principal(self) -> None:
        principal = Principal("tenant-1", "user@example.com")
        self.assertEqual(principal.principal_id, "user@example.com")

    def test_rejects_empty_and_control_characters(self) -> None:
        for tenant, principal in (("", "alice"), ("t1", ""), ("t1", "a\nb")):
            with self.subTest(tenant=tenant, principal=principal):
                with self.assertRaises(InvalidPrincipal):
                    Principal(tenant, principal)

    def test_rejects_trailing_newline(self) -> None:
        with self.assertRaises(InvalidPrincipal):
            Principal("t1", "acct3\n")

    def test_default_directory_denies_all(self) -> None:
        self.assertIsNone(DenyAllPrincipalDirectory().resolve("anyone"))


class IdentifierValidationTests(unittest.TestCase):
    def test_session_id_requires_canonical_uuid(self) -> None:
        sid = conversation_id()
        self.assertEqual(validate_conversation_id(sid), sid)

    def test_rejects_non_ids_and_trailing_newline(self) -> None:
        bad_values = (
            "",
            "acct3",
            "acct3\n",
            "A chat title",
            "6b043328-81dc-83ee-be43-d3f4ce732e8",
            "6B043328-81DC-83EE-BE43-D3F4CE732E8B",
            str(uuid.uuid4()).replace("-", ""),
        )
        for value in bad_values:
            with self.subTest(value=value):
                with self.assertRaises(UnconfirmedSession):
                    validate_conversation_id(value)

    def test_work_item_id_rejects_trailing_newline(self) -> None:
        value = "wi_" + str(uuid.uuid4())
        with self.assertRaises(InvalidIdentifier):
            validate_work_item_id(value + "\n")

    def test_link_id_rejects_trailing_newline(self) -> None:
        value = "sl_" + str(uuid.uuid4())
        with self.assertRaises(InvalidIdentifier):
            validate_link_id(value + "\n")


class OwnershipAndAtomicityTests(Base):
    def test_creator_is_owner(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.assertEqual(
            self.store.get_work_item(self.alice, item.work_item_id), item
        )

    def test_owner_record_and_work_item_created_together(self) -> None:
        item = self.store.create_work_item(self.alice)
        conn = sqlite3.connect(str(self.db))
        try:
            work_item_count = conn.execute(
                "SELECT count(*) FROM work_items WHERE work_item_id = ?",
                (item.work_item_id,),
            ).fetchone()[0]
            owner_count = conn.execute(
                "SELECT count(*) FROM work_item_owners WHERE work_item_id = ?",
                (item.work_item_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(work_item_count, 1)
        self.assertEqual(owner_count, 1)

    def test_audit_failure_rolls_back_work_item_and_owner(self) -> None:
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute(
                "CREATE TRIGGER fail_authority_audit "
                "BEFORE INSERT ON authority_audit_events "
                "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_work_item(self.alice)
        conn = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM work_items").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM work_item_owners").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM authority_audit_events"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_audit_orphans_reports_but_does_not_delete(self) -> None:
        raw = self.store._connect()
        orphan_id = "wi_" + str(uuid.uuid4())
        now = "2026-01-01T00:00:00.000000Z"
        try:
            raw.execute(
                """
                INSERT INTO work_items (
                    work_item_id, status, created_at, updated_at
                ) VALUES (?, 'active', ?, ?)
                """,
                (orphan_id, now, now),
            )
        finally:
            raw.close()
        report = self.store.audit_orphans()
        self.assertIn(orphan_id, report.work_item_ids)
        self.assertGreaterEqual(report.count, 1)
        self.assertIsNotNone(self.store._store.get_work_item(orphan_id))

    def test_owner_row_cannot_be_deleted_or_changed(self) -> None:
        item = self.store.create_work_item(self.alice)
        conn = self.store._connect()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE work_item_owners SET owner_principal_id='bob' "
                    "WHERE work_item_id=?",
                    (item.work_item_id,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "DELETE FROM work_item_owners WHERE work_item_id=?",
                    (item.work_item_id,),
                )
        finally:
            conn.close()


class AuthorizationTests(Base):
    def test_same_tenant_stranger_cannot_read(self) -> None:
        item = self.store.create_work_item(self.alice)
        with self.assertRaises(NotAuthorized):
            self.store.get_work_item(self.bob, item.work_item_id)

    def test_other_tenant_cannot_read(self) -> None:
        item = self.store.create_work_item(self.alice)
        with self.assertRaises(NotAuthorized):
            self.store.get_work_item(self.mallory, item.work_item_id)

    def test_missing_cross_tenant_and_no_grant_are_identical(self) -> None:
        item = self.store.create_work_item(self.alice)
        with self.assertRaises(NotAuthorized) as no_grant:
            self.store.get_work_item(self.bob, item.work_item_id)
        with self.assertRaises(NotAuthorized) as cross_tenant:
            self.store.get_work_item(self.mallory, item.work_item_id)
        with self.assertRaises(NotAuthorized) as missing:
            self.store.get_work_item(
                self.bob, "wi_" + str(uuid.uuid4())
            )
        exceptions = [
            no_grant.exception,
            cross_tenant.exception,
            missing.exception,
        ]
        self.assertEqual({type(exc) for exc in exceptions}, {NotAuthorized})
        self.assertEqual(
            {str(exc) for exc in exceptions},
            {"resource is not available"},
        )
        self.assertTrue(all(exc.details == {} for exc in exceptions))

    def test_read_grant_allows_read_but_not_write(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "bob", "read")
        self.assertEqual(self.store.get_work_item(self.bob, item.work_item_id), item)
        with self.assertRaises(NotAuthorized):
            self.store.set_status(self.bob, item.work_item_id, "paused")

    def test_write_grant_allows_status_update(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "bob", "write")
        changed = self.store.set_status(self.bob, item.work_item_id, "paused")
        self.assertEqual(changed.status, "paused")

    def test_expected_updated_at_is_compare_and_swap(self) -> None:
        item = self.store.create_work_item(self.alice)
        changed = self.store.set_status(
            self.alice,
            item.work_item_id,
            "paused",
            expected_updated_at=item.updated_at,
        )
        with self.assertRaises(AuthorityError):
            self.store.set_status(
                self.alice,
                item.work_item_id,
                "active",
                expected_updated_at=item.updated_at,
            )
        self.assertEqual(
            self.store.get_work_item(self.alice, item.work_item_id), changed
        )

    def test_explicit_terminal_operation_is_owner_only_and_idempotent(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, self.bob.principal_id, "write")
        with self.assertRaises(NotAuthorized):
            self.store.finish_work_item(self.bob, item.work_item_id, "completed", request_id="delegate-finish")
        finished = self.store.finish_work_item(
            self.alice, item.work_item_id, "completed", request_id="owner-finish"
        )
        replay = self.store.finish_work_item(
            self.alice, item.work_item_id, "completed", request_id="owner-finish"
        )
        self.assertEqual(finished.status, "completed")
        self.assertEqual(replay, finished)
        with self.assertRaises(InvalidTransition):
            self.store.finish_work_item(self.alice, item.work_item_id, "cancelled")

    def test_generic_status_update_cannot_complete_or_cancel(self) -> None:
        item = self.store.create_work_item(self.alice)
        for terminal_status in ("completed", "cancelled"):
            with self.subTest(status=terminal_status):
                with self.assertRaises(InvalidTransition):
                    self.store.set_status(
                        self.alice, item.work_item_id, terminal_status
                    )
        self.assertEqual(
            self.store.get_work_item(self.alice, item.work_item_id).status,
            "active",
        )


class GrantTests(Base):
    def test_unknown_target_is_rejected_by_default_directory(self) -> None:
        store = SecureWorkItemStore(self.db)
        store.initialize()
        item = store.create_work_item(self.alice)
        with self.assertRaises(InvalidPrincipal):
            store.grant(self.alice, item.work_item_id, "bob", "read")

    def test_target_must_exist_be_enabled_and_be_same_tenant(self) -> None:
        item = self.store.create_work_item(self.alice)
        for target in ("unknown", "disabled", "mallory"):
            with self.subTest(target=target):
                with self.assertRaises(InvalidPrincipal):
                    self.store.grant(
                        self.alice, item.work_item_id, target, "read"
                    )

    def test_same_tenant_unregistered_target_is_rejected(self) -> None:
        item = self.store.create_work_item(self.alice)
        # A same-tenant identifier is not an identity assertion. The directory
        # must resolve it to an enabled principal before a grant can be stored.
        with self.assertRaises(InvalidPrincipal):
            self.store.grant(
                self.alice,
                item.work_item_id,
                "unregistered-user",
                "read",
            )

    def test_cross_tenant_target_is_rejected_before_grant_is_written(self) -> None:
        item = self.store.create_work_item(self.alice)
        # Cross-tenant grants are invalid at grant time, not merely ineffective
        # at read time. Do not persist a grant row that can never authorize.
        with self.assertRaises(InvalidPrincipal):
            self.store.grant(
                self.alice, item.work_item_id, "mallory", "read"
            )
        conn = self.store._connect()
        try:
            count = conn.execute(
                "SELECT count(*) FROM work_item_grants "
                "WHERE work_item_id=? AND principal_id=?",
                (item.work_item_id, "mallory"),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_directory_error_fails_closed(self) -> None:
        class BrokenDirectory:
            def resolve(self, principal_id: str):
                raise RuntimeError("directory offline")

        store = SecureWorkItemStore(
            self.db, principal_directory=BrokenDirectory()
        )
        item = store.create_work_item(self.alice)
        with self.assertRaises(PrincipalDirectoryUnavailable):
            store.grant(self.alice, item.work_item_id, "bob", "read")

    def test_write_grantee_cannot_grant_or_revoke(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "bob", "write")
        with self.assertRaises(NotAuthorized):
            self.store.grant(self.bob, item.work_item_id, "carol", "read")
        with self.assertRaises(NotAuthorized):
            self.store.revoke(self.bob, item.work_item_id, "bob", "write")

    def test_owner_can_grant_and_revoke(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "bob", "read")
        self.assertEqual(
            self.store.get_work_item(self.bob, item.work_item_id), item
        )
        self.store.revoke(self.alice, item.work_item_id, "bob", "read")
        with self.assertRaises(NotAuthorized):
            self.store.get_work_item(self.bob, item.work_item_id)

    def test_grant_does_not_cross_tenants(self) -> None:
        item = self.store.create_work_item(self.alice)
        with self.assertRaises(InvalidPrincipal):
            self.store.grant(
                self.alice, item.work_item_id, "mallory", "read"
            )


class OperationReceiptTests(Base):
    def test_crash_marker_atomic_publication_and_failure_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "ready.marker"
            replace_started = threading.Event()
            allow_replace = threading.Event()
            publish_errors = []
            real_replace = os.replace

            def pause_before_replace(source, destination):
                replace_started.set()
                if not allow_replace.wait(timeout=5):
                    raise TimeoutError("test did not release atomic marker publication")
                real_replace(source, destination)

            def publish():
                try:
                    _publish_crash_marker_atomically(marker, "WAITING_FOR_TERMINATION")
                except BaseException as exc:
                    publish_errors.append(exc)

            with patch.object(os, "replace", side_effect=pause_before_replace):
                publisher = threading.Thread(target=publish)
                publisher.start()
                try:
                    self.assertTrue(replace_started.wait(timeout=5), "publisher did not reach atomic replace")
                    self.assertFalse(marker.exists(), "target marker became visible before atomic replace")
                    temporary_markers = list(Path(directory).glob(".ready.marker.*.tmp"))
                    self.assertEqual(len(temporary_markers), 1)
                    self.assertEqual(temporary_markers[0].read_text(encoding="ascii"), "WAITING_FOR_TERMINATION")
                finally:
                    allow_replace.set()
                    publisher.join(timeout=5)
                self.assertFalse(publisher.is_alive(), "marker publisher did not finish")
                self.assertEqual(publish_errors, [])
            self.assertEqual(marker.read_text(encoding="ascii"), "WAITING_FOR_TERMINATION")
            self.assertEqual(sorted(path.name for path in Path(directory).iterdir()), ["ready.marker"])

            failed_marker = Path(directory) / "failed.marker"
            with patch.object(os, "replace", side_effect=OSError("publish failed")):
                with self.assertRaisesRegex(OSError, "publish failed"):
                    _publish_crash_marker_atomically(failed_marker, "NOT_PUBLISHED")
            self.assertFalse(failed_marker.exists())
            self.assertEqual(sorted(path.name for path in Path(directory).iterdir()), ["ready.marker"])

    def test_grant_and_revoke_receipts_replay_and_reject_changed_arguments(self):
        item = self.store.create_work_item(self.alice)
        grant = self.store.grant(
            self.alice, item.work_item_id, "bob", "read",
            request_id="grant-rpc-1", idempotency_key="stable-grant-1",
        )
        replay = self.store.grant(
            self.alice, item.work_item_id, "bob", "read",
            request_id="grant-rpc-2", idempotency_key="stable-grant-1",
        )
        self.assertEqual(replay, grant)

        class BrokenDirectory:
            def resolve(self, _principal_id):
                raise RuntimeError("directory unavailable")

        self.store._principal_directory = BrokenDirectory()
        self.assertEqual(
            self.store.grant(
                self.alice, item.work_item_id, "bob", "read",
                request_id="grant-rpc-3", idempotency_key="stable-grant-1",
            ),
            grant,
        )
        with self.assertRaises(AuthorityError):
            self.store.grant(
                self.alice, item.work_item_id, "carol", "read",
                request_id="grant-rpc-4", idempotency_key="stable-grant-1",
            )

        revoke = self.store.revoke(
            self.alice, item.work_item_id, "bob", "read",
            request_id="revoke-rpc-1", idempotency_key="stable-revoke-1",
        )
        self.assertEqual(
            self.store.revoke(
                self.alice, item.work_item_id, "bob", "read",
                request_id="revoke-rpc-2", idempotency_key="stable-revoke-1",
            ),
            revoke,
        )
        with self.assertRaises(AuthorityError):
            self.store.revoke(
                self.alice, item.work_item_id, "bob", "write",
                request_id="revoke-rpc-3", idempotency_key="stable-revoke-1",
            )
        actions = [
            event["action"] for event in self.store.list_audit_events(item.work_item_id)
        ]
        self.assertEqual(actions.count("work_item.grant"), 1)
        self.assertEqual(actions.count("work_item.revoke"), 1)

    def test_process_restart_after_commit_before_response_replays_receipt(self):
        import signal
        operation_key = "stable-crash-recovery-1"
        marker = Path(self._tmp.name) / "mutation-committed.marker"
        child_code = r"""
import os, sys, tempfile, time
from pathlib import Path
from src.session_ops.authority import Principal, PrincipalRecord, SecureWorkItemStore, StaticPrincipalDirectory

database_path, marker_path, operation_key = sys.argv[1:]
directory = StaticPrincipalDirectory([PrincipalRecord("alice", "t1")])
store = SecureWorkItemStore(database_path, principal_directory=directory)
store.initialize()
original_create = store.create_work_item

def publish_marker(path, contents):
    fd, temporary = tempfile.mkstemp(dir=str(Path(path).parent), prefix=".marker.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

def create_then_lose_response(*args, **kwargs):
    result = original_create(*args, **kwargs)
    # The SQLite transaction and receipt are committed; the caller never gets
    # the result because the parent kills this process before it returns.
    publish_marker(marker_path, "COMMITTED_WAITING_FOR_TERMINATION")
    time.sleep(60)
    return result

store.create_work_item = create_then_lose_response
store.create_work_item(
    Principal("t1", "alice"),
    request_id="before-crash-rpc",
    idempotency_key=operation_key,
)
"""
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(ROOT) + os.pathsep + environment.get("PYTHONPATH", "")
        process = subprocess.Popen(
            [sys.executable, "-c", child_code, str(self.db), str(marker), operation_key],
            cwd=str(ROOT),
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10
            _wait_for_crash_marker(
                marker, "COMMITTED_WAITING_FOR_TERMINATION", deadline, process,
                "child did not commit the mutation",
            )
            process.terminate()
            stdout, stderr = process.communicate(timeout=10)
            expected_returncode = -signal.SIGTERM if os.name == "posix" else 1
            self.assertEqual(process.returncode, expected_returncode, f"unexpected termination: {stdout} {stderr}")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)

        restarted = SecureWorkItemStore(
            self.db, principal_directory=self.directory
        )
        restarted.initialize()
        replay = restarted.create_work_item(
            self.alice, request_id="after-restart-rpc", idempotency_key=operation_key
        )
        self.assertTrue(replay.work_item_id.startswith("wi_"))
        conn = restarted._connect()
        try:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM work_items").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM authority_operation_receipts "
                    "WHERE request_id = ? AND state = 'completed'",
                    (operation_key,),
                ).fetchone()[0],
                1,
            )
        finally:
            conn.close()

    def test_update_and_finish_receipts_use_the_stable_idempotency_key(self):
        item = self.store.create_work_item(self.alice)
        updated = self.store.set_status(
            self.alice, item.work_item_id, "paused",
            request_id="update-rpc-1", idempotency_key="stable-update-1",
        )
        update_replay = self.store.set_status(
            self.alice, item.work_item_id, "paused",
            request_id="update-rpc-2", idempotency_key="stable-update-1",
        )
        self.assertEqual(update_replay, updated)
        finished = self.store.finish_work_item(
            self.alice, item.work_item_id, "completed",
            request_id="finish-rpc-1", idempotency_key="stable-finish-1",
        )
        finish_replay = self.store.finish_work_item(
            self.alice, item.work_item_id, "completed",
            request_id="finish-rpc-2", idempotency_key="stable-finish-1",
        )
        self.assertEqual(finish_replay, finished)
        with self.assertRaises(AuthorityError):
            self.store.finish_work_item(
                self.alice, item.work_item_id, "cancelled",
                request_id="finish-rpc-3", idempotency_key="stable-finish-1",
            )

    def test_session_link_and_unlink_receipts_survive_restart(self):
        item = self.store.create_work_item(self.alice)
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        link = self.store.link_session(
            self.alice, sid, item.work_item_id, attempt_id,
            request_id="link-rpc-1", idempotency_key="stable-link-1",
        )
        self.assertEqual(
            self.store.link_session(
                self.alice, sid, item.work_item_id, attempt_id,
                request_id="link-rpc-2", idempotency_key="stable-link-1",
            ),
            link,
        )
        with self.assertRaises(AuthorityError):
            self.store.link_session(
                self.alice, conversation_id(), item.work_item_id, attempt_id,
                request_id="link-rpc-3", idempotency_key="stable-link-1",
            )

        reopened = SecureWorkItemStore(
            self.db, principal_directory=self.directory
        )
        reopened.initialize()
        self.assertEqual(
            reopened.link_session(
                self.alice, sid, item.work_item_id, attempt_id,
                request_id="link-rpc-4", idempotency_key="stable-link-1",
            ),
            link,
        )
        unlinked = reopened.unlink_session(
            self.alice, sid, expected_link_id=link.link_id,
            request_id="unlink-rpc-1", idempotency_key="stable-unlink-1",
        )
        restarted = SecureWorkItemStore(
            self.db, principal_directory=self.directory
        )
        restarted.initialize()
        self.assertEqual(
            restarted.unlink_session(
                self.alice, sid, expected_link_id=link.link_id,
                request_id="unlink-rpc-2", idempotency_key="stable-unlink-1",
            ),
            unlinked,
        )
        with self.assertRaises(AuthorityError):
            restarted.unlink_session(
                self.alice, sid, expected_link_id="sl_" + str(uuid.uuid4()),
                request_id="unlink-rpc-3", idempotency_key="stable-unlink-1",
            )


    def test_create_and_operation_receipt_rollback_together_before_commit(self):
        with patch.object(
            self.store,
            "_operation_complete",
            side_effect=RuntimeError("receipt completion failed"),
        ):
            with self.assertRaises(RuntimeError):
                self.store.create_work_item(
                    self.alice, request_id="atomic-rpc-1", idempotency_key="atomic-create-key"
                )

        reopened = SecureWorkItemStore(
            self.db, principal_directory=self.directory
        )
        reopened.initialize()
        conn = reopened._connect()
        try:
            work_item_count = conn.execute(
                "SELECT count(*) FROM work_items"
            ).fetchone()[0]
            receipt_count = conn.execute(
                "SELECT count(*) FROM authority_operation_receipts "
                "WHERE request_id = ?",
                ("atomic-create-key",),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(work_item_count, 0)
        self.assertEqual(receipt_count, 0)

        created = reopened.create_work_item(
            self.alice, request_id="atomic-rpc-2", idempotency_key="atomic-create-key"
        )
        self.assertTrue(created.work_item_id.startswith("wi_"))
        conn = reopened._connect()
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM authority_operation_receipts "
                    "WHERE request_id = ? AND state = 'completed'",
                    ("atomic-create-key",),
                ).fetchone()[0],
                1,
            )
        finally:
            conn.close()

    def test_process_restart_during_indeterminate_transaction_rolls_back_and_replays(self):
        import signal
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "crash-recovery.sqlite3"
            ready = Path(directory) / "transaction-open"
            idempotency_key = str(uuid.uuid4())
            child = r"""
import os
import sys
import tempfile
import time
from pathlib import Path
from src.session_ops.authority import Principal, SecureWorkItemStore

database, ready, tenant_id, principal_id, idempotency_key = sys.argv[1:]
store = SecureWorkItemStore(database)
store.initialize()

def publish_marker(path, contents):
    fd, temporary = tempfile.mkstemp(dir=str(Path(path).parent), prefix=".marker.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

def hold_before_receipt_commit(conn, principal, tool_name, receipt_key, result):
    if not conn.in_transaction:
        raise RuntimeError("crash marker reached outside the uncommitted transaction")
    if conn.execute("SELECT count(*) FROM work_items").fetchone()[0] != 1:
        raise RuntimeError("expected work item mutation is not present in the open transaction")
    receipt = conn.execute(
        "SELECT state, result_json, completed_at FROM authority_operation_receipts WHERE request_id=?",
        (receipt_key,),
    ).fetchone()
    if receipt is None or receipt["state"] != "in_progress" or receipt["result_json"] is not None or receipt["completed_at"] is not None:
        raise RuntimeError("expected an uncommitted in_progress receipt before completion")
    publish_marker(ready, "WAITING_FOR_TERMINATION")
    while True:
        time.sleep(1)

store._operation_complete = hold_before_receipt_commit
store.create_work_item(
    Principal(tenant_id, principal_id),
    request_id="rpc-before-crash",
    idempotency_key=idempotency_key,
)
"""
            process = subprocess.Popen(
                [
                    sys.executable, "-c", child, str(database), str(ready),
                    self.alice.tenant_id, self.alice.principal_id, idempotency_key,
                ],
                cwd=str(ROOT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 10
                _wait_for_crash_marker(
                    ready, "WAITING_FOR_TERMINATION", deadline, process,
                    "child did not reach the uncommitted mutation/receipt transaction",
                )
                self.assertIsNone(process.poll(), "child exited before termination was requested")
                process.kill()
                _stdout, stderr = process.communicate(timeout=5)
                expected_returncode = -signal.SIGKILL if os.name == "posix" else 1
                self.assertEqual(process.returncode, expected_returncode, stderr)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=5)

            reopened = SecureWorkItemStore(
                database, principal_directory=self.directory
            )
            reopened.initialize()
            conn = reopened._connect()
            try:
                self.assertEqual(conn.execute("SELECT count(*) FROM work_items").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT count(*) FROM authority_operation_receipts").fetchone()[0], 0)
            finally:
                conn.close()
            replay = reopened.create_work_item(
                self.alice,
                request_id="rpc-after-process-restart",
                idempotency_key=idempotency_key,
            )
            conn = reopened._connect()
            try:
                work_items = conn.execute(
                    "SELECT work_item_id FROM work_items"
                ).fetchall()
                receipts = conn.execute(
                    "SELECT state FROM authority_operation_receipts WHERE request_id=?",
                    (idempotency_key,),
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(len(work_items), 1)
            self.assertEqual(work_items[0]["work_item_id"], replay.work_item_id)
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["state"], "completed")


class LandingEvidenceTests(Base):
    def test_caller_supplied_evidence_is_rejected(self) -> None:
        item = self.store.create_work_item(self.alice)
        sid = conversation_id()
        fake = {
            "conversation_id": sid,
            "match": "confirmed",
            "quarantine_evidence_complete": True,
        }
        with self.assertRaises(QuarantineNotCleared):
            self.store.link_session(self.alice, sid, item.work_item_id, fake)

    def test_caller_supplied_evidence_is_rejected_even_with_valid_landing(
        self,
    ) -> None:
        item = self.store.create_work_item(self.alice)
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        fake = {
            "conversation_id": sid,
            "match": "confirmed",
            "quarantine_evidence_complete": True,
        }

        with self.assertRaises(QuarantineNotCleared):
            self.store.link_session(
                self.alice,
                sid,
                item.work_item_id,
                attempt_id,
                evidence=fake,
            )

        conn = self.store._connect()
        try:
            landing = conn.execute(
                "SELECT consumed_at, rejected_at FROM authority_landing_events "
                "WHERE session_id = ? AND work_item_id = ? AND attempt_id = ?",
                (sid, item.work_item_id, attempt_id),
            ).fetchone()
            link_count = conn.execute(
                "SELECT count(*) FROM session_links WHERE session_id = ?",
                (sid,),
            ).fetchone()[0]
        finally:
            conn.close()

        self.assertIsNotNone(landing)
        self.assertIsNone(landing["consumed_at"])
        self.assertIsNone(landing["rejected_at"])
        self.assertEqual(link_count, 0)

        # The same trusted landing event must be usable without caller evidence.
        link = self.store.link_session(
            self.alice, sid, item.work_item_id, attempt_id
        )
        self.assertEqual(link.session_id, sid)

    def test_link_requires_server_recorded_landing(self) -> None:
        item = self.store.create_work_item(self.alice)
        with self.assertRaises(QuarantineNotCleared):
            self.store.link_session(
                self.alice,
                conversation_id(),
                item.work_item_id,
                "att_" + str(uuid.uuid4()),
            )

    def test_confirmed_complete_landing_can_be_consumed_once(self) -> None:
        item = self.store.create_work_item(self.alice)
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        link = self.store.link_session(
            self.alice, sid, item.work_item_id, attempt_id
        )
        self.assertEqual(link.session_id, sid)
        with self.assertRaises(QuarantineNotCleared):
            self.store.link_session(
                self.alice, sid, item.work_item_id, attempt_id
            )

    def test_mismatch_ambiguous_and_incomplete_landing_fail_closed(self) -> None:
        item = self.store.create_work_item(self.alice)
        for match, complete in (
            ("mismatch", True),
            ("ambiguous", True),
            ("confirmed", False),
        ):
            sid = conversation_id()
            attempt_id = self.record_landing(
                sid, item.work_item_id, match, complete
            )
            with self.subTest(match=match, complete=complete):
                with self.assertRaises(QuarantineNotCleared):
                    self.store.link_session(
                        self.alice,
                        sid,
                        item.work_item_id,
                        attempt_id,
                    )

    def test_session_link_requires_write_authority(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "bob", "write")
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        with self.assertRaises(NotAuthorized):
            self.store.link_session(
                self.bob, sid, item.work_item_id, attempt_id
            )

    def test_duplicate_active_link_is_rejected(self) -> None:
        item = self.store.create_work_item(self.alice)
        sid = conversation_id()
        first_attempt = self.record_landing(sid, item.work_item_id)
        self.store.link_session(
            self.alice, sid, item.work_item_id, first_attempt
        )

        other = self.store.create_work_item(self.alice)
        second_attempt = self.record_landing(sid, other.work_item_id)
        with self.assertRaises(SessionAlreadyLinked):
            self.store.link_session(
                self.alice, sid, other.work_item_id, second_attempt
            )

    def test_terminal_work_item_cannot_receive_link(self) -> None:
        item = self.store.create_work_item(self.alice)
        # Exercise the terminal-state guard independently of the public
        # AuthorityStore API, which deliberately no longer exposes this write.
        self.store._store.set_status(item.work_item_id, "completed")
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        with self.assertRaises(InvalidTransition):
            self.store.link_session(
                self.alice, sid, item.work_item_id, attempt_id
            )


class UnlinkAndVisibilityTests(Base):
    def test_begin_immediate_blocks_second_writer_before_it_reads(self) -> None:
        item = self.store.create_work_item(self.alice)
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)

        # Two independently-created SQLite connections are essential here.
        conn_a = self.store._connect()
        conn_b = self.store._connect()
        self.addCleanup(conn_a.close)
        self.addCleanup(conn_b.close)

        conn_a.execute("BEGIN IMMEDIATE")
        conn_a.execute(
            "SELECT work_item_id FROM work_item_owners WHERE work_item_id = ?",
            (item.work_item_id,),
        ).fetchone()

        statements = []
        conn_b.set_trace_callback(statements.append)

        try:
            with patch.object(self.store, "_connect", return_value=conn_b):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    self.store.link_session(
                        self.alice,
                        sid,
                        item.work_item_id,
                        attempt_id,
                    )

            self.assertRegex(str(caught.exception).lower(), r"locked|busy")
            self.assertEqual(statements, ["BEGIN IMMEDIATE"])
        finally:
            if conn_a.in_transaction:
                conn_a.execute("ROLLBACK")

    def test_unlink_absent_and_unauthorized_are_indistinguishable(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "bob", "write")
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        link = self.store.link_session(
            self.alice, sid, item.work_item_id, attempt_id
        )
        unauthorized_result = self.store.unlink_session(
            self.bob, sid, expected_link_id=link.link_id
        )
        absent_result = self.store.unlink_session(
            self.bob, conversation_id(), expected_link_id="sl_" + str(uuid.uuid4())
        )
        self.assertIsNone(unauthorized_result)
        self.assertIsNone(absent_result)
        self.assertIsNotNone(self.store.get_active_link(self.alice, sid))

    def test_owner_can_unlink_and_link_disappears(self) -> None:
        item = self.store.create_work_item(self.alice)
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        link = self.store.link_session(
            self.alice, sid, item.work_item_id, attempt_id
        )
        removed = self.store.unlink_session(
            self.alice, sid, expected_link_id=link.link_id
        )
        self.assertIsNotNone(removed)
        self.assertIsNotNone(removed.unlinked_at)
        self.assertIsNone(self.store.get_active_link(self.alice, sid))

    def test_stale_expected_link_id_does_not_unlink(self) -> None:
        item = self.store.create_work_item(self.alice)
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        link = self.store.link_session(
            self.alice, sid, item.work_item_id, attempt_id
        )
        result = self.store.unlink_session(
            self.alice,
            sid,
            expected_link_id="sl_" + str(uuid.uuid4()),
        )
        self.assertIsNone(result)
        self.assertIsNotNone(self.store.get_active_link(self.alice, sid))
        self.assertTrue(link.link_id.startswith("sl_"))

    def test_active_link_is_hidden_from_stranger(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "bob", "read")
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        self.store.link_session(
            self.alice, sid, item.work_item_id, attempt_id
        )
        self.assertIsNotNone(self.store.get_active_link(self.alice, sid))
        self.assertIsNone(self.store.get_active_link(self.bob, sid))

    def test_read_grant_cannot_enumerate_session_links(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "bob", "read")
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        self.store.link_session(self.alice, sid, item.work_item_id, attempt_id)
        with self.assertRaises(NotAuthorized):
            self.store.list_sessions(self.bob, item.work_item_id)
        self.assertIsNone(self.store.get_active_link(self.bob, sid))


class PaginationTests(Base):
    def test_work_item_keyset_pages_without_duplicates(self) -> None:
        items = [
            self.store.create_work_item(self.alice) for _ in range(5)
        ]
        first = self.store.list_work_items(self.alice, limit=2)
        self.assertEqual(len(first), 2)
        self.assertIsNotNone(first.next_cursor)
        second = self.store.list_work_items(
            self.alice, limit=2, cursor=first.next_cursor
        )
        third = self.store.list_work_items(
            self.alice, limit=2, cursor=second.next_cursor
        )
        ids = [
            item.work_item_id
            for page in (first, second, third)
            for item in page
        ]
        self.assertEqual(len(ids), 5)
        self.assertEqual(
            set(ids), {item.work_item_id for item in items}
        )
        self.assertIsNone(third.next_cursor)

    def test_owner_self_grants_do_not_duplicate_rows(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "alice", "read")
        self.store.grant(self.alice, item.work_item_id, "alice", "write")
        ids = [
            value.work_item_id
            for value in self.store.list_work_items(self.alice, limit=50)
        ]
        self.assertEqual(ids.count(item.work_item_id), 1)

    def test_session_keyset_pages(self) -> None:
        item = self.store.create_work_item(self.alice)
        session_ids = [conversation_id() for _ in range(5)]
        for sid in session_ids:
            attempt_id = self.record_landing(sid, item.work_item_id)
            self.store.link_session(
                self.alice, sid, item.work_item_id, attempt_id
            )
        first = self.store.list_sessions(
            self.alice, item.work_item_id, limit=2
        )
        self.assertEqual(len(first), 2)
        self.assertIsNotNone(first.next_cursor)
        second = self.store.list_sessions(
            self.alice,
            item.work_item_id,
            limit=2,
            cursor=first.next_cursor,
        )
        third = self.store.list_sessions(
            self.alice,
            item.work_item_id,
            limit=2,
            cursor=second.next_cursor,
        )
        ids = [
            link.session_id
            for page in (first, second, third)
            for link in page
        ]
        self.assertEqual(len(ids), 5)
        self.assertEqual(set(ids), set(session_ids))
        self.assertIsNone(third.next_cursor)

    def test_page_size_and_cursor_bounds(self) -> None:
        for bad in (0, -1, 51):
            with self.subTest(limit=bad):
                with self.assertRaises(AuthorityError):
                    self.store.list_work_items(self.alice, limit=bad)
        with self.assertRaises(AuthorityError):
            self.store.list_work_items(
                self.alice, cursor="x" * 2049
            )
        with self.assertRaises(AuthorityError):
            self.store.list_sessions(
                self.alice,
                "wi_" + str(uuid.uuid4()),
                cursor="not-a-cursor",
            )

    def test_status_filter_is_validated(self) -> None:
        with self.assertRaises(AuthorityError):
            self.store.list_work_items(
                self.alice, status="unknown"
            )


class AuditTests(Base):
    def test_all_successful_mutations_are_audited(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.set_status(self.alice, item.work_item_id, "paused")
        self.store.grant(self.alice, item.work_item_id, "bob", "read")
        self.store.revoke(self.alice, item.work_item_id, "bob", "read")
        sid = conversation_id()
        attempt_id = self.record_landing(sid, item.work_item_id)
        link = self.store.link_session(
            self.alice, sid, item.work_item_id, attempt_id
        )
        self.store.unlink_session(
            self.alice, sid, expected_link_id=link.link_id
        )
        events = self.store.list_audit_events(item.work_item_id)
        actions = [event["action"] for event in events]
        self.assertEqual(
            actions,
            [
                "work_item.create",
                "work_item.update",
                "work_item.grant",
                "work_item.revoke",
                "session.link",
                "session.unlink",
            ],
        )
        self.assertTrue(all(event["outcome"] == "success" for event in events))
        self.assertTrue(
            all(event["principal_id"] == "alice" for event in events)
        )
        self.assertTrue(all(event["created_at"] for event in events))

    def test_audit_failure_rolls_back_status_mutation(self) -> None:
        item = self.store.create_work_item(self.alice)
        conn = self.store._connect()
        try:
            conn.execute(
                "CREATE TRIGGER fail_update_audit "
                "BEFORE INSERT ON authority_audit_events "
                "WHEN NEW.action = 'work_item.update' "
                "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
            )
        finally:
            conn.close()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.set_status(
                self.alice, item.work_item_id, "paused"
            )
        self.assertEqual(
            self.store.get_work_item(self.alice, item.work_item_id).status,
            "active",
        )

    def test_audit_rows_are_append_only(self) -> None:
        item = self.store.create_work_item(self.alice)
        conn = self.store._connect()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE authority_audit_events SET outcome='tampered' "
                    "WHERE work_item_id=?",
                    (item.work_item_id,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "DELETE FROM authority_audit_events WHERE work_item_id=?",
                    (item.work_item_id,),
                )
        finally:
            conn.close()


class PersistenceTests(Base):
    def test_authority_and_grants_survive_reopen(self) -> None:
        item = self.store.create_work_item(self.alice)
        self.store.grant(self.alice, item.work_item_id, "bob", "read")
        reopened = SecureWorkItemStore(
            self.db, principal_directory=self.directory
        )
        reopened.initialize()
        self.assertEqual(
            reopened.get_work_item(self.alice, item.work_item_id), item
        )
        self.assertEqual(
            reopened.get_work_item(self.bob, item.work_item_id), item
        )


if __name__ == "__main__":
    unittest.main()
