import hashlib
import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from src.session_ops.authority import (
    AuthorityError,
    InvalidTransition,
    NotAuthorized,
    Principal,
    PrincipalRecord,
    SecureWorkItemStore,
    StaticPrincipalDirectory,
)


class WorkItemV2SpecTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "work-items.sqlite3"
        self.store = SecureWorkItemStore(
            self.db,
            principal_directory=StaticPrincipalDirectory([
                PrincipalRecord("owner", "tenant-a"),
                PrincipalRecord("other", "tenant-a"),
                PrincipalRecord("foreign", "tenant-b"),
            ]),
        )
        self.store.initialize()
        self.owner = Principal("tenant-a", "owner")
        self.other = Principal("tenant-a", "other")
        self.foreign = Principal("tenant-b", "foreign")

    def args(self, **overrides):
        value = {
            "kind": "development",
            "objective": "Implement bounded feature",
            "in_scope": ["Persist immutable WorkItemSpec", "Validate dependency edges"],
            "non_goals": ["Deploy to production"],
            "acceptance_criteria": ["Tests pass", "Owner can retrieve exact Spec"],
            "priority": 2,
            "primary_issue_repo": "oahcom/chatgpt-session-ops",
            "primary_issue_number": 183,
            "source_issue_snapshot": {
                "title": "Implement WorkItem v2",
                "body": "Detailed issue body",
                "state": "open",
                "labels": ["p1", "work-item"],
            },
            "source_issue_observed_at": "2026-11-29T12:00:00Z",
            "source_issue_updated_at": "2026-11-29T11:59:00Z",
            "knowledge_commit": "a" * 40,
            "knowledge_digest": "b" * 64,
            "knowledge_claims": ["claim:workitem-spec-v1"],
            "dependencies": [],
            "idempotency_key": str(uuid.uuid4()),
        }
        value.update(overrides)
        return value

    def create(self, principal=None, **overrides):
        return self.store.create_work_item_v1(principal or self.owner, **self.args(**overrides))

    def test_development_work_item_persists_immutable_spec_and_issue_digest(self):
        result = self.create()
        self.assertEqual(result["workflow_version"], 1)
        self.assertEqual(result["kind"], "development")
        self.assertEqual(result["spec_version"], 1)
        self.assertEqual(result["primary_issue"]["url"], "https://github.com/oahcom/chatgpt-session-ops/issues/183")
        snapshot = {
            "title": "Implement WorkItem v2",
            "body": "Detailed issue body",
            "state": "open",
            "labels": ["p1", "work-item"],
        }
        expected = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(result["primary_issue"]["snapshot_digest"], expected)
        loaded = self.store.get_work_item_v1(self.owner, result["work_item_id"])
        self.assertEqual(loaded["spec"]["objective"], "Implement bounded feature")
        self.assertEqual(loaded["spec"]["acceptance_criteria"], ["Tests pass", "Owner can retrieve exact Spec"])

    def test_create_is_idempotent_and_payload_change_conflicts(self):
        args = self.args()
        first = self.store.create_work_item_v1(self.owner, **args)
        replay = self.store.create_work_item_v1(self.owner, **args)
        self.assertEqual(replay["work_item_id"], first["work_item_id"])
        changed = dict(args, objective="different objective")
        with self.assertRaises(AuthorityError):
            self.store.create_work_item_v1(self.owner, **changed)

    def test_operational_work_item_may_omit_primary_issue(self):
        result = self.create(kind="operational", primary_issue_repo=None, primary_issue_number=None,
                             source_issue_snapshot=None, source_issue_observed_at=None,
                             source_issue_updated_at=None)
        self.assertIsNone(result["primary_issue"])
        self.assertEqual(result["kind"], "operational")

    def test_development_requires_allowlisted_issue_provenance(self):
        with self.assertRaises(AuthorityError):
            self.create(primary_issue_repo="attacker/other")
        with self.assertRaises(AuthorityError):
            self.create(primary_issue_number=True)

    def test_dependencies_must_be_same_tenant_and_existing(self):
        dependency = self.store.create_work_item(self.owner)
        result = self.create(dependencies=[dependency.work_item_id])
        self.assertEqual(result["spec"]["dependencies"], [dependency.work_item_id])
        foreign_dependency = self.store.create_work_item(self.foreign)
        with self.assertRaises(NotAuthorized):
            self.create(dependencies=[foreign_dependency.work_item_id])

    def test_duplicate_dependencies_are_rejected(self):
        dependency = self.store.create_work_item(self.owner)
        with self.assertRaises(AuthorityError):
            self.create(dependencies=[dependency.work_item_id, dependency.work_item_id])

    def test_spec_and_dependency_rows_are_append_only(self):
        result = self.create()
        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE work_item_specs SET objective='mutated' WHERE work_item_id=?", (result["work_item_id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM work_item_specs WHERE work_item_id=?", (result["work_item_id"],))
        finally:
            conn.close()

    def test_spec_update_appends_version_and_keeps_old_version_immutable(self):
        created = self.create()
        update_args = self.args(
            idempotency_key=str(uuid.uuid4()),
            objective="Revised bounded objective",
            in_scope=["Add immutable Spec update"],
            acceptance_criteria=["Version pointer advances atomically"],
        )
        updated = self.store.update_work_item_spec_v1(
            self.owner, created["work_item_id"], **update_args
        )
        self.assertEqual(updated["spec_version"], 2)
        loaded = self.store.get_work_item_v1(self.owner, created["work_item_id"])
        self.assertEqual(loaded["current_spec_version"], 2)
        self.assertEqual(loaded["spec"]["objective"], "Revised bounded objective")
        conn = sqlite3.connect(self.db)
        try:
            versions = conn.execute(
                "SELECT version,objective FROM work_item_specs WHERE work_item_id=? ORDER BY version",
                (created["work_item_id"],),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(versions, [(1, "Implement bounded feature"), (2, "Revised bounded objective")])

    def test_spec_update_rejects_dependency_cycle_transactionally(self):
        first = self.create()
        second = self.create(
            primary_issue_number=184,
            dependencies=[first["work_item_id"]],
        )
        update_args = self.args(
            idempotency_key=str(uuid.uuid4()),
            dependencies=[second["work_item_id"]],
        )
        with self.assertRaisesRegex(AuthorityError, "cycle"):
            self.store.update_work_item_spec_v1(
                self.owner, first["work_item_id"], **update_args
            )
        loaded = self.store.get_work_item_v1(self.owner, first["work_item_id"])
        self.assertEqual(loaded["current_spec_version"], 1)
        self.assertEqual(loaded["spec"]["dependencies"], [])

    def test_spec_update_is_owner_only_and_idempotent(self):
        created = self.create()
        update_args = self.args(idempotency_key=str(uuid.uuid4()), objective="Owner revised objective")
        first = self.store.update_work_item_spec_v1(
            self.owner, created["work_item_id"], **update_args
        )
        replay = self.store.update_work_item_spec_v1(
            self.owner, created["work_item_id"], **update_args
        )
        self.assertEqual(replay["spec_id"], first["spec_id"])
        with self.assertRaises(NotAuthorized):
            self.store.update_work_item_spec_v1(
                self.other, created["work_item_id"], **self.args(idempotency_key=str(uuid.uuid4()))
            )

    def test_v0_1_tools_cannot_read_or_mutate_v1_lifecycle(self):
        created = self.create()
        work_item_id = created["work_item_id"]
        with self.assertRaises(NotAuthorized):
            self.store.get_work_item(self.owner, work_item_id)
        page = self.store.list_work_items(self.owner)
        self.assertNotIn(work_item_id, [item.work_item_id for item in page])
        with self.assertRaises(NotAuthorized):
            self.store.set_status(self.owner, work_item_id, "paused")
        with self.assertRaises(InvalidTransition):
            self.store.finish_work_item(self.owner, work_item_id, "completed")
        with self.assertRaises(InvalidTransition):
            self.store.grant(self.owner, work_item_id, "other", "read")
        attempt_id = "att_" + str(uuid.uuid4())
        with self.assertRaises(InvalidTransition):
            self.store.link_session(
                self.owner, str(uuid.uuid4()), work_item_id, attempt_id
            )
        with self.assertRaises(NotAuthorized):
            self.store.list_sessions(self.owner, work_item_id)

    def test_legacy_work_item_is_not_synthesized_into_v2(self):
        legacy = self.store.create_work_item(self.owner)
        self.store.initialize()
        with self.assertRaises(NotAuthorized):
            self.store.get_work_item_v1(self.owner, legacy.work_item_id)
        conn = sqlite3.connect(self.db)
        try:
            legacy_row = conn.execute(
                "SELECT workflow_version,kind,current_spec_version FROM work_items WHERE work_item_id=?",
                (legacy.work_item_id,),
            ).fetchone()
            self.assertEqual(tuple(legacy_row), (0, "legacy_unclassified", 0))
            self.assertEqual(conn.execute("SELECT count(*) FROM work_item_specs WHERE work_item_id=?", (legacy.work_item_id,)).fetchone()[0], 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
