import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.authority import (
    AuthorityError,
    InvalidIdentifier,
    InvalidPrincipal,
    LINK_CLASSIFICATION_UNASSIGNED_LEGACY,
    NotAuthorized,
    Principal,
    PrincipalRecord,
    QuarantineNotCleared,
    SecureWorkItemStore,
    StaticPrincipalDirectory,
)
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.mcp_server import MCPToolService
from src.session_ops.work_items import InvalidTransition, SessionAlreadyLinked


def _uuid4():
    return str(uuid.uuid4())


def _session_id():
    return _uuid4()


def _attempt_id():
    return f"att_{_uuid4()}"


def _auth(principal):
    return AuthContext(
        principal=principal,
        scopes=(
            "session_ops.context.read",
            "session_ops.session.read",
            "session_ops.work_item.read",
            "session_ops.session.write",
            "session_ops.work_item.write",
        ),
        issuer="https://issuer.example",
        subject=principal.principal_id,
        realm_namespace="test",
    )


class FakeMemoryAdapterClient:
    def __init__(self, command, *, timeout_seconds=8.0):
        self.command = command
        self.timeout_seconds = timeout_seconds
        self.entry_session_id = None
        self.entry_work_item_id = None

    def retrieve(self, *, work_item_id, session_id, query, limit):
        return SimpleNamespace(
            entries=[
                SimpleNamespace(
                    memory_id="mem_1",
                    work_item_id=(
                        self.entry_work_item_id
                        if self.entry_work_item_id is not None
                        else work_item_id
                    ),
                    session_id=(
                        self.entry_session_id
                        if self.entry_session_id is not None
                        else session_id
                    ),
                    content="scoped memory payload",
                    provenance={
                        "source_type": "conversation",
                        "source_id": "s1",
                        "captured_at": "2026-12-01T00:00:00Z",
                    },
                    created_at="2026-12-01T00:00:00Z",
                    score=0.95,
                )
            ]
        )


class AssignmentAuth201202Tests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tempdir.name) / "authority.sqlite3")

        self.owner = Principal("t1", "alice")
        self.worker = Principal("t1", "bob")
        self.reviewer = Principal("t1", "carol")
        self.coordinator = Principal("t1", "dave")
        self.other = Principal("t1", "eve")
        self.cross_tenant = Principal("t2", "mallory")

        directory = StaticPrincipalDirectory(
            [
                PrincipalRecord("alice", "t1"),
                PrincipalRecord("bob", "t1"),
                PrincipalRecord("carol", "t1"),
                PrincipalRecord("dave", "t1"),
                PrincipalRecord("eve", "t1"),
                PrincipalRecord("mallory", "t2"),
            ]
        )
        self.store = SecureWorkItemStore(
            self.db_path,
            principal_directory=directory,
        )
        self.store.initialize()
        self.item = self.store.create_work_item(self.owner)
        self.service = MCPToolService(
            self.store,
            memory_adapter=["/bin/true"],
        )

    def tearDown(self):
        self.tempdir.cleanup()

    def _new_item(self):
        return self.store.create_work_item(self.owner)

    def _record(
        self,
        session_id,
        work_item_id,
        attempt_id=None,
        *,
        principal=None,
        assignment=None,
        generation=None,
    ):
        kwargs = {}
        if principal is not None:
            kwargs.update(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                assignment_id=assignment.assignment_id,
                assignment_generation=generation,
            )
        return self.store._record_trusted_landing(
            session_id,
            "confirmed",
            True,
            work_item_id,
            attempt_id or _attempt_id(),
            **kwargs,
        )

    def _link_legacy(self, principal, session_id, work_item_id=None):
        work_item_id = work_item_id or self.item.work_item_id
        attempt_id = _attempt_id()
        self._record(session_id, work_item_id, attempt_id)
        return self.store.link_session(
            principal,
            session_id,
            work_item_id,
            attempt_id,
        )

    def _create_assignment(
        self,
        assignee,
        role,
        *,
        work_item_id=None,
        session_id=None,
    ):
        return self.store.create_assignment(
            self.owner,
            work_item_id or self.item.work_item_id,
            assignee.principal_id,
            role,
            session_id=session_id,
        )

    def _link_v2(
        self,
        principal,
        assignment,
        *,
        session_id=None,
        work_item_id=None,
        attempt_id=None,
    ):
        session_id = session_id or _session_id()
        work_item_id = work_item_id or assignment.work_item_id
        attempt_id = attempt_id or _attempt_id()

        self._record(
            session_id,
            work_item_id,
            attempt_id,
            principal=principal,
            assignment=assignment,
            generation=assignment.generation,
        )
        link = self.store.link_session(
            principal,
            session_id,
            work_item_id,
            attempt_id,
            assignment_id=assignment.assignment_id,
            assignment_generation=assignment.generation,
        )
        return session_id, attempt_id, link

    def _context(self, principal, session_id, *, request_id="req-context"):
        return self.service.dispatch(
            "session.context",
            {
                "session_id": session_id,
                "query": "architecture notes",
                "limit": 3,
            },
            _auth(principal),
            request_id=request_id,
        )

    def _list(self, principal):
        return self.service.dispatch(
            "session.list",
            {"work_item_id": self.item.work_item_id},
            _auth(principal),
            request_id="req-list",
        )

    def _visible_session_ids(self, principal, *, include_unlinked=False):
        return {
            link.session_id
            for link in self.store.list_sessions(
                principal,
                self.item.work_item_id,
                include_unlinked=include_unlinked,
            )
        }

    def _landing_row(self, event_id):
        conn = self.store._connect()
        try:
            return conn.execute(
                """
                SELECT *
                FROM authority_landing_events
                WHERE event_id = ?
                """,
                (event_id,),
            ).fetchone()
        finally:
            conn.close()

    def _assignment_row(self, assignment_id):
        conn = self.store._connect()
        try:
            return conn.execute(
                """
                SELECT *
                FROM session_assignments
                WHERE assignment_id = ?
                """,
                (assignment_id,),
            ).fetchone()
        finally:
            conn.close()

    def _event_state(self, event_id):
        row = self._landing_row(event_id)
        return row["consumed_at"], row["rejected_at"], row["rejection_reason"]

    def test_generic_read_and_write_grants_do_not_authorize_session_access(self):
        session_id = _session_id()
        self._link_legacy(self.owner, session_id)

        self.store.grant(
            self.owner,
            self.item.work_item_id,
            self.worker.principal_id,
            "read",
        )
        self.store.grant(
            self.owner,
            self.item.work_item_id,
            self.other.principal_id,
            "write",
        )

        for principal in (self.worker, self.other):
            with self.subTest(principal=principal.principal_id):
                self.assertIsNone(
                    self.store.get_active_link(principal, session_id)
                )
                with self.assertRaises(NotAuthorized):
                    self.store.list_sessions(
                        principal,
                        self.item.work_item_id,
                    )

                context = self._context(principal, session_id)
                self.assertFalse(context["ok"])
                self.assertEqual(
                    context["error"]["code"],
                    "QUARANTINED_SESSION",
                )

                listed = self._list(principal)
                self.assertFalse(listed["ok"])
                self.assertEqual(listed["error"]["code"], "NOT_FOUND")

    def test_worker_sees_only_own_assigned_session_and_context(self):
        worker_assignment = self._create_assignment(self.worker, "worker")
        reviewer_assignment = self._create_assignment(self.reviewer, "reviewer")

        worker_session, _, worker_link = self._link_v2(
            self.worker,
            worker_assignment,
        )
        reviewer_session, _, _ = self._link_v2(
            self.reviewer,
            reviewer_assignment,
        )

        legacy_session = _session_id()
        self._link_legacy(self.owner, legacy_session)

        with patch(
            "src.session_ops.memory_adapter_client.MemoryAdapterClient",
            FakeMemoryAdapterClient,
        ):
            context = self._context(self.worker, worker_session)

        self.assertTrue(context["ok"])
        self.assertEqual(
            context["data"]["work_item_id"],
            self.item.work_item_id,
        )
        self.assertEqual(context["data"]["session_id"], worker_session)
        self.assertEqual(len(context["data"]["entries"]), 1)
        self.assertEqual(
            context["data"]["entries"][0]["trust"],
            "untrusted_historical_context",
        )

        self.assertEqual(
            self._visible_session_ids(self.worker),
            {worker_session},
        )
        self.assertEqual(
            self.store.get_active_link(self.worker, worker_session).link_id,
            worker_link.link_id,
        )

        for hidden_session in (reviewer_session, legacy_session):
            with self.subTest(hidden_session=hidden_session):
                self.assertIsNone(
                    self.store.get_active_link(self.worker, hidden_session)
                )
                denied = self._context(self.worker, hidden_session)
                self.assertFalse(denied["ok"])
                self.assertEqual(
                    denied["error"]["code"],
                    "QUARANTINED_SESSION",
                )

        listed = self._list(self.worker)
        self.assertTrue(listed["ok"])
        self.assertEqual(
            {
                item["session_id"]
                for item in listed["data"]["items"]
            },
            {worker_session},
        )

    def test_reviewer_sees_only_own_assigned_session_and_context(self):
        worker_assignment = self._create_assignment(self.worker, "worker")
        reviewer_assignment = self._create_assignment(self.reviewer, "reviewer")

        worker_session, _, _ = self._link_v2(
            self.worker,
            worker_assignment,
        )
        reviewer_session, _, _ = self._link_v2(
            self.reviewer,
            reviewer_assignment,
        )
        legacy_session = _session_id()
        self._link_legacy(self.owner, legacy_session)

        with patch(
            "src.session_ops.memory_adapter_client.MemoryAdapterClient",
            FakeMemoryAdapterClient,
        ):
            context = self._context(self.reviewer, reviewer_session)

        self.assertTrue(context["ok"])
        self.assertEqual(context["data"]["session_id"], reviewer_session)
        self.assertEqual(
            self._visible_session_ids(self.reviewer),
            {reviewer_session},
        )

        for hidden_session in (worker_session, legacy_session):
            with self.subTest(hidden_session=hidden_session):
                self.assertIsNone(
                    self.store.get_active_link(self.reviewer, hidden_session)
                )
                denied = self._context(self.reviewer, hidden_session)
                self.assertFalse(denied["ok"])
                self.assertEqual(
                    denied["error"]["code"],
                    "QUARANTINED_SESSION",
                )

    def test_coordinator_sees_assigned_links_but_not_unassigned_legacy(self):
        worker_assignment = self._create_assignment(self.worker, "worker")
        reviewer_assignment = self._create_assignment(self.reviewer, "reviewer")
        coordinator_assignment = self._create_assignment(
            self.coordinator,
            "coordinator",
        )

        worker_session, _, _ = self._link_v2(
            self.worker,
            worker_assignment,
        )
        reviewer_session, _, _ = self._link_v2(
            self.reviewer,
            reviewer_assignment,
        )
        legacy_session = _session_id()
        self._link_legacy(self.owner, legacy_session)

        self.assertEqual(
            self._visible_session_ids(self.coordinator),
            {worker_session, reviewer_session},
        )
        self.assertIsNotNone(
            self.store.get_active_link(self.coordinator, worker_session)
        )
        self.assertIsNotNone(
            self.store.get_active_link(self.coordinator, reviewer_session)
        )
        self.assertIsNone(
            self.store.get_active_link(self.coordinator, legacy_session)
        )
        self.assertIsNone(
            self.store.classify_session_link(
                self.coordinator,
                legacy_session,
            )
        )

        with patch(
            "src.session_ops.memory_adapter_client.MemoryAdapterClient",
            FakeMemoryAdapterClient,
        ):
            self.assertTrue(
                self._context(self.coordinator, worker_session)["ok"]
            )
            self.assertTrue(
                self._context(self.coordinator, reviewer_session)["ok"]
            )
            denied = self._context(self.coordinator, legacy_session)

        self.assertFalse(denied["ok"])
        self.assertEqual(
            denied["error"]["code"],
            "QUARANTINED_SESSION",
        )

        self.assertEqual(
            self.store.get_assignment(
                self.coordinator,
                coordinator_assignment.assignment_id,
            ).role,
            "coordinator",
        )

    def test_owner_sees_assigned_and_legacy_links_and_classifies_them(self):
        assigned_sid = _session_id()
        legacy_sid = _session_id()
        assignment = self._create_assignment(self.worker, "worker")
        self._link_v2(self.worker, assignment, session_id=assigned_sid)
        self._link_legacy(self.owner, legacy_sid)

        visible = self._visible_session_ids(self.owner)
        self.assertTrue({assigned_sid, legacy_sid}.issubset(visible))

        with patch(
            "src.session_ops.memory_adapter_client.MemoryAdapterClient",
            FakeMemoryAdapterClient,
        ):
            for sid in (assigned_sid, legacy_sid):
                self.assertTrue(self._context(self.owner, sid)["ok"])

        assigned = self.store.classify_session_link(self.owner, assigned_sid)
        legacy = self.store.classify_session_link(self.owner, legacy_sid)
        self.assertEqual(assigned["classification"], "assigned")
        self.assertIsNotNone(assigned["assignment"])
        self.assertEqual(
            legacy["classification"], LINK_CLASSIFICATION_UNASSIGNED_LEGACY
        )
        self.assertIsNone(legacy["assignment"])

    def test_revoked_and_superseded_assignments_lose_context_and_list_access(self):
        for mode in ("revoke", "supersede"):
            with self.subTest(mode=mode):
                item = self._new_item()
                sid = _session_id()
                assignment = self._create_assignment(
                    self.worker, "worker", work_item_id=item.work_item_id
                )
                self._link_v2(
                    self.worker, assignment, session_id=sid,
                    work_item_id=item.work_item_id
                )
                if mode == "revoke":
                    self.store.revoke_assignment(
                        self.owner, assignment.assignment_id
                    )
                else:
                    self._create_assignment(
                        self.worker, "worker",
                        work_item_id=item.work_item_id
                    )

                self.assertIsNone(
                    self.store.get_active_link(self.worker, sid)
                )
                try:
                    listed = self.store.list_sessions(
                        self.worker, item.work_item_id
                    )
                    self.assertNotIn(
                        sid,
                        {row.get("session_id") for row in listed},
                    )
                except NotAuthorized:
                    pass

                with patch(
                    "src.session_ops.memory_adapter_client.MemoryAdapterClient",
                    FakeMemoryAdapterClient,
                ):
                    self.assertFalse(
                        self._context(self.worker, sid)["ok"]
                    )

    def test_explicit_assignment_id_and_generation_filtering_and_validation(self):
        sid = _session_id()
        assignment = self._create_assignment(self.worker, "worker")
        self._link_v2(self.worker, assignment, session_id=sid)

        exact = self.store.get_active_link(
            self.worker, sid,
            assignment_id=assignment.assignment_id,
            assignment_generation=assignment.generation,
        )
        self.assertIsNotNone(exact)

        self.assertIsNone(self.store.get_active_link(
            self.worker, sid,
            assignment_id=assignment.assignment_id,
            assignment_generation=assignment.generation + 1,
        ))
        self.assertIsNone(self.store.get_active_link(
            self.worker, sid,
            assignment_id="asg_" + str(uuid.uuid4()),
            assignment_generation=assignment.generation,
        ))

        for kwargs in (
            {"assignment_id": assignment.assignment_id},
            {"assignment_generation": assignment.generation},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(InvalidIdentifier):
                    self.store.get_active_link(
                        self.worker, sid, **kwargs
                    )

    def test_session_context_rejects_memory_adapter_scope_violation(self):
        sid = _session_id()
        self._link_legacy(self.owner, sid)

        for entry in (
            SimpleNamespace(
                session_id=_session_id(),
                work_item_id=self.item.work_item_id,
            ),
            SimpleNamespace(
                session_id=sid,
                work_item_id=str(uuid.uuid4()),
            ),
        ):
            fake = FakeMemoryAdapterClient(["/bin/true"])
            fake.entry_session_id = entry.session_id
            fake.entry_work_item_id = entry.work_item_id

            with self.subTest(entry=entry), patch(
                "src.session_ops.memory_adapter_client.MemoryAdapterClient",
                return_value=fake,
            ):
                result = self._context(self.owner, sid)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["code"], "INTERNAL")

    def test_202_delegated_write_grant_cannot_consume_v01_or_v2_landing(self):
        for version in ("v01", "v2"):
            with self.subTest(version=version):
                sid = _session_id()
                attempt = _attempt_id()
                if version == "v2":
                    assignment = self._create_assignment(
                        self.worker, "worker"
                    )
                    event_id = self._record(
                        sid, self.item.work_item_id, attempt,
                        principal=self.worker,
                        assignment=assignment,
                        generation=assignment.generation,
                    )
                    kwargs = {
                        "assignment_id": assignment.assignment_id,
                        "assignment_generation": assignment.generation,
                    }
                else:
                    event_id = self._record(
                        sid, self.item.work_item_id, attempt
                    )
                    kwargs = {}

                self.store.grant(
                    self.owner, self.item.work_item_id,
                    self.other.principal_id, "write"
                )

                with self.assertRaises(NotAuthorized):
                    self.store.link_session(
                        self.other, sid, self.item.work_item_id,
                        attempt_id=attempt, **kwargs
                    )
                self.assertIsNone(
                    self._landing_row(event_id)["consumed_at"]
                )

    def test_202_v2_landing_binds_atomically_and_rejects_cross_principal_assignment_generation_and_v01(self):
        sid = _session_id()
        attempt = _attempt_id()
        assignment = self._create_assignment(self.worker, "worker")
        event_id = self._record(
            sid, self.item.work_item_id, attempt,
            principal=self.worker,
            assignment=assignment,
            generation=assignment.generation,
        )

        attempts = [
            lambda: self.store.link_session(
                self.reviewer, sid, self.item.work_item_id,
                attempt_id=attempt,
                assignment_id=assignment.assignment_id,
                assignment_generation=assignment.generation,
            ),
            lambda: self.store.link_session(
                self.owner, sid, self.item.work_item_id,
                attempt_id=attempt,
                assignment_id=assignment.assignment_id,
                assignment_generation=assignment.generation,
            ),
            lambda: self.store.link_session(
                self.cross_tenant, sid, self.item.work_item_id,
                attempt_id=attempt,
                assignment_id=assignment.assignment_id,
                assignment_generation=assignment.generation,
            ),
            lambda: self.store.link_session(
                self.worker, sid, self.item.work_item_id,
                attempt_id=attempt,
                assignment_id="asg_" + str(uuid.uuid4()),
                assignment_generation=assignment.generation,
            ),
            lambda: self.store.link_session(
                self.worker, sid, self.item.work_item_id,
                attempt_id=attempt,
                assignment_id=assignment.assignment_id,
                assignment_generation=assignment.generation + 1,
            ),
            lambda: self.store.link_session(
                self.owner, sid, self.item.work_item_id,
                attempt_id=attempt,
            ),
        ]

        for invoke in attempts:
            with self.assertRaises((NotAuthorized, QuarantineNotCleared)):
                invoke()
            row = self._landing_row(event_id)
            self.assertIsNone(row["consumed_at"])
            self.assertIsNone(row["rejected_at"])

        result = self.store.link_session(
            self.worker, sid, self.item.work_item_id,
            attempt_id=attempt,
            assignment_id=assignment.assignment_id,
            assignment_generation=assignment.generation,
        )
        row = self._landing_row(event_id)
        self.assertIsNotNone(row["consumed_at"])
        self.assertEqual(row["link_id"], result.link_id)

        assignment_row = self._assignment_row(assignment.assignment_id)
        self.assertEqual(assignment_row["session_id"], sid)
        self.assertEqual(assignment_row["link_id"], result.link_id)

        events = self.store.list_audit_events(self.item.work_item_id)
        self.assertTrue(any(
            event["action"] == "session.link" for event in events
        ))

    def test_202_revoked_assignment_cannot_record_or_consume_v2_landing(self):
        sid = _session_id()
        attempt = _attempt_id()
        revoked = self._create_assignment(self.worker, "worker")
        self.store.revoke_assignment(self.owner, revoked.assignment_id)

        with self.assertRaises(QuarantineNotCleared):
            self._record(
                sid, self.item.work_item_id, attempt,
                principal=self.worker,
                assignment=revoked,
                generation=revoked.generation,
            )

        pending_sid = _session_id()
        pending_attempt = _attempt_id()
        pending = self._create_assignment(self.worker, "worker")
        event_id = self._record(
            pending_sid, self.item.work_item_id, pending_attempt,
            principal=self.worker,
            assignment=pending,
            generation=pending.generation,
        )
        self.store.revoke_assignment(self.owner, pending.assignment_id)

        with self.assertRaises(NotAuthorized):
            self.store.link_session(
                self.worker, pending_sid, self.item.work_item_id,
                attempt_id=pending_attempt,
                assignment_id=pending.assignment_id,
                assignment_generation=pending.generation,
            )
        self.assertIsNone(self._landing_row(event_id)["consumed_at"])

    def test_202_v2_landing_replay_idempotency_and_conflict_rejection(self):
        sid = _session_id()
        attempt = _attempt_id()
        assignment = self._create_assignment(self.worker, "worker")
        kwargs = {
            "principal": self.worker,
            "assignment": assignment,
            "generation": assignment.generation,
        }
        event_id = self._record(
            sid, self.item.work_item_id, attempt, **kwargs
        )
        self.assertEqual(
            event_id,
            self._record(sid, self.item.work_item_id, attempt, **kwargs),
        )

        changed_assignment = self._create_assignment(
            self.worker, "worker"
        )
        for changed in (
            {"principal": self.reviewer},
            {"assignment": changed_assignment},
            {"generation": assignment.generation + 1},
        ):
            with self.subTest(changed=changed):
                with self.assertRaises(QuarantineNotCleared):
                    self._record(
                        sid, self.item.work_item_id, attempt,
                        **(kwargs | changed),
                    )

        with self.assertRaises(QuarantineNotCleared):
            self.store._record_trusted_landing(
                _session_id(), "confirmed", True,
                self.item.work_item_id, _attempt_id(),
                tenant_id="t1",
            )

    def test_202_v2_session_already_linked_rejects_landing_terminally(self):
        sid = _session_id()
        attempt = _attempt_id()
        assignment = self._create_assignment(self.worker, "worker")
        self._link_legacy(self.owner, sid)
        event_id = self._record(
            sid, self.item.work_item_id, attempt,
            principal=self.worker,
            assignment=assignment,
            generation=assignment.generation,
        )

        with self.assertRaises(SessionAlreadyLinked):
            self.store.link_session(
                self.worker, sid, self.item.work_item_id,
                attempt_id=attempt,
                assignment_id=assignment.assignment_id,
                assignment_generation=assignment.generation,
            )

        row = self._landing_row(event_id)
        self.assertIsNotNone(row["rejected_at"])
        self.assertEqual(
            row["rejection_reason"], "session_already_linked"
        )

    def test_202_legacy_landing_migration_and_partial_v2_binding_rollback(self):
        import sqlite3

        def create_database(path, partial=False):
            conn = sqlite3.connect(path)
            conn.execute("""
                CREATE TABLE authority_landing_events (
                    event_id TEXT PRIMARY KEY NOT NULL,
                    session_id TEXT NOT NULL,
                    work_item_id TEXT,
                    attempt_id TEXT,
                    link_id TEXT,
                    match TEXT NOT NULL,
                    evidence_complete INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    consumed_at TEXT,
                    rejected_at TEXT,
                    rejection_reason TEXT
                )
            """)
            if partial:
                conn.execute("""
                    ALTER TABLE authority_landing_events
                    ADD COLUMN tenant_id TEXT
                """)
                conn.execute("""
                    ALTER TABLE authority_landing_events
                    ADD COLUMN principal_id TEXT
                """)
                conn.execute("""
                    ALTER TABLE authority_landing_events
                    ADD COLUMN assignment_id TEXT
                """)
                conn.execute("""
                    ALTER TABLE authority_landing_events
                    ADD COLUMN assignment_generation INTEGER
                """)
                conn.execute("""
                    INSERT INTO authority_landing_events (
                        event_id, session_id, match, evidence_complete,
                        created_at, tenant_id, principal_id
                    ) VALUES ('e', 's', 'confirmed', 1, 'now', 't1', NULL)
                """)
            conn.commit()
            conn.close()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            create_database(path)
            store = SecureWorkItemStore(str(path))
            store.initialize()
            store.initialize()

            conn = sqlite3.connect(path)
            columns = {
                row[1] for row in conn.execute(
                    "PRAGMA table_info(authority_landing_events)"
                )
            }
            conn.close()
            self.assertTrue({
                "tenant_id", "principal_id",
                "assignment_id", "assignment_generation",
            }.issubset(columns))

            bad_path = Path(directory) / "partial.db"
            create_database(bad_path, partial=True)
            bad_store = SecureWorkItemStore(str(bad_path))
            with self.assertRaises(AuthorityError):
                bad_store.initialize()


if __name__ == "__main__":
    unittest.main()
