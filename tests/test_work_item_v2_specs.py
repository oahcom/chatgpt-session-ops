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

    def test_worker_assignment_reservation_preallocates_immutable_ids_and_is_idempotent(self):
        created = self.create()
        self.store.grant_work_item_capability_v1(
            self.owner, created["work_item_id"], "other", "worker", "assign Worker",
            str(uuid.uuid4()),
        )
        key = str(uuid.uuid4())
        first = self.store.reserve_work_item_assignment_v1(
            self.owner, created["work_item_id"], target_principal_id="other",
            role="worker", spec_version=1, base_sha="e" * 40,
            idempotency_key=key,
        )
        replay = self.store.reserve_work_item_assignment_v1(
            self.owner, created["work_item_id"], target_principal_id="other",
            role="worker", spec_version=1, base_sha="e" * 40,
            idempotency_key=key,
        )
        self.assertEqual(replay, first)
        self.assertEqual(first["state"], "PREPARED")
        self.assertFalse(first["dispatch_ready"])
        self.assertTrue(first["assignment_id"].startswith("wa_"))
        self.assertTrue(first["reservation_id"].startswith("war_"))
        self.assertTrue(first["attempt_id"].startswith("att_"))
        self.assertTrue(first["job_id"].startswith("cgj_"))
        self.assertEqual(len(first["prompt_policy_digest"]), 64)
        self.assertEqual(len(first["context_policy_digest"]), 64)
        self.assertEqual(len(first["capability_profile_digest"]), 64)
        conn = self.store._connect()
        try:
            self.assertEqual(
                conn.execute("SELECT state FROM work_item_assignment_reservations WHERE reservation_id=?",
                             (first["reservation_id"],)).fetchone()[0],
                "PREPARED",
            )
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            # AuthorityStore owns the reservation only. The DirectClient Job
            # row is created by the later provision step, not by reservation.
            self.assertNotIn("chatgpt_jobs", tables)
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM work_item_assignments WHERE assignment_id=?", (first["assignment_id"],)
            ).fetchone())
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM work_item_assignment_events WHERE reservation_id=?",
                (first["reservation_id"],),
            ).fetchone()[0], 1)
        finally:
            conn.close()
        changed = dict(base_sha="f" * 40)
        with self.assertRaises(AuthorityError):
            self.store.reserve_work_item_assignment_v1(
                self.owner, created["work_item_id"], target_principal_id="other",
                role="worker", spec_version=1, idempotency_key=key, **changed,
            )

    def test_worker_reservation_requires_capability_and_only_one_unresolved_generation(self):
        created = self.create()
        with self.assertRaises(NotAuthorized):
            self.store.reserve_work_item_assignment_v1(
                self.owner, created["work_item_id"], target_principal_id="other",
                role="worker", spec_version=1, base_sha="e" * 40,
                idempotency_key=str(uuid.uuid4()),
            )
        self.store.grant_work_item_capability_v1(
            self.owner, created["work_item_id"], "other", "worker", "assign Worker",
            str(uuid.uuid4()),
        )
        self.store.reserve_work_item_assignment_v1(
            self.owner, created["work_item_id"], target_principal_id="other",
            role="worker", spec_version=1, base_sha="e" * 40,
            idempotency_key=str(uuid.uuid4()),
        )
        with self.assertRaises(InvalidTransition):
            self.store.reserve_work_item_assignment_v1(
                self.owner, created["work_item_id"], target_principal_id="other",
                role="worker", spec_version=1, base_sha="f" * 40,
                idempotency_key=str(uuid.uuid4()),
            )

    def test_assignment_reservation_requires_current_spec_and_accepted_dependencies(self):
        dependency = self.create(primary_issue_number=184)
        child = self.create(primary_issue_number=185, dependencies=[dependency["work_item_id"]])
        self.store.grant_work_item_capability_v1(
            self.owner, child["work_item_id"], "other", "worker", "assign Worker",
            str(uuid.uuid4()),
        )
        with self.assertRaises(InvalidTransition):
            self.store.reserve_work_item_assignment_v1(
                self.owner, child["work_item_id"], target_principal_id="other",
                role="worker", spec_version=1, base_sha="e" * 40,
                idempotency_key=str(uuid.uuid4()),
            )
        with self.assertRaises(InvalidTransition):
            self.store.reserve_work_item_assignment_v1(
                self.owner, child["work_item_id"], target_principal_id="other",
                role="worker", spec_version=2, base_sha="e" * 40,
                idempotency_key=str(uuid.uuid4()),
            )

    def test_reviewer_reservation_requires_landed_worker_and_exact_verified_head(self):
        created = self.create()
        self.store.grant_work_item_capability_v1(
            self.owner, created["work_item_id"], "other", "reviewer", "assign Reviewer",
            str(uuid.uuid4()),
        )
        with self.assertRaises(InvalidTransition):
            self.store.reserve_work_item_assignment_v1(
                self.owner, created["work_item_id"], target_principal_id="other",
                role="reviewer", spec_version=1,
                worker_assignment_id="wa_00000000-0000-4000-8000-000000000001",
                target_head_sha="e" * 40, idempotency_key=str(uuid.uuid4()),
            )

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

    def test_capability_grant_revoke_is_owner_only_and_append_only(self):
        created = self.create()
        key = str(uuid.uuid4())
        grant = self.store.grant_work_item_capability_v1(
            self.owner, created["work_item_id"], "other", "worker",
            "assign worker role", key,
        )
        replay = self.store.grant_work_item_capability_v1(
            self.owner, created["work_item_id"], "other", "worker",
            "assign worker role", key,
        )
        self.assertEqual(replay["grant_id"], grant["grant_id"])
        with self.assertRaises(AuthorityError):
            self.store.grant_work_item_capability_v1(
                self.owner, created["work_item_id"], "owner", "reviewer",
                "Owner cannot review own work", str(uuid.uuid4()),
            )
        reservation_id, _assignment_id, _link_id = self._insert_active_assignment_fixture(
            created["work_item_id"], state="PREPARED"
        )
        revoked = self.store.revoke_work_item_capability_v1(
            self.owner, created["work_item_id"], grant["grant_id"],
            "worker assignment complete", str(uuid.uuid4()),
        )
        self.assertEqual(revoked["status"], "revoked")
        conn = sqlite3.connect(self.db)
        try:
            events = conn.execute(
                "SELECT event_type FROM work_item_capability_events WHERE grant_id=? ORDER BY created_at,event_id",
                (grant["grant_id"],),
            ).fetchall()
            grant_row = conn.execute(
                "SELECT revoked_at,revoked_by_principal_id FROM work_item_capability_grants WHERE grant_id=?",
                (grant["grant_id"],),
            ).fetchone()
            reservation_event = conn.execute(
                "SELECT event_type,from_state,to_state FROM work_item_assignment_events WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual([row[0] for row in events], ["granted", "revoked"])
        self.assertIsNotNone(grant_row[0])
        self.assertEqual(grant_row[1], self.owner.principal_id)
        self.assertEqual(tuple(reservation_event), ("reservation_revoked", "PREPARED", "REVOKED"))

    def _insert_active_assignment_fixture(self, work_item_id, state="PROVISIONED"):
        now = "2026-11-29T12:00:00.000000Z"
        reservation_id = "asr_" + str(uuid.uuid4())
        assignment_id = "asgn_" + str(uuid.uuid4())
        existing_grant = sqlite3.connect(self.db)
        try:
            grant_row = existing_grant.execute(
                "SELECT grant_id FROM work_item_capability_grants "
                "WHERE work_item_id=? AND principal_id='other' AND capability='worker' AND revoked_at IS NULL",
                (work_item_id,),
            ).fetchone()
        finally:
            existing_grant.close()
        if grant_row is None:
            grant = self.store.grant_work_item_capability_v1(
                self.owner, work_item_id, "other", "worker", "fixture worker capability",
                str(uuid.uuid4()),
            )
            capability_grant_id = grant["grant_id"]
        else:
            capability_grant_id = grant_row[0]
        link_id = "lnk_" + str(uuid.uuid4())
        session_id = "session-" + str(uuid.uuid4())
        attempt_id = "att_" + uuid.uuid4().hex
        job_id = "job_" + uuid.uuid4().hex
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "INSERT INTO work_item_assignment_reservations("
                "reservation_id,assignment_id,work_item_id,tenant_id,principal_id,requested_by_principal_id,capability_grant_id,role,generation,"
                "spec_version,worker_assignment_id,base_sha,target_head_sha,session_link_id,attempt_id,"
                "job_id,idempotency_key,request_digest,prompt_template_version,prompt_policy_digest,"
                "context_policy_digest,capability_profile_digest,state,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,'worker',1,1,NULL,NULL,NULL,?,?,?,?,?,1,?,?,?, ?,?,?)",
                (reservation_id, assignment_id, work_item_id, "tenant-a", "other", "owner", capability_grant_id, link_id,
                 attempt_id, job_id, str(uuid.uuid4()), "a" * 64, "b" * 64,
                 "c" * 64, "d" * 64, state, now, now),
            )
            conn.execute(
                "INSERT INTO session_links(link_id,session_id,work_item_id,linked_at) VALUES (?,?,?,?)",
                (link_id, session_id, work_item_id, now),
            )
            if state == "PROVISIONED":
                conn.execute(
                    "INSERT INTO work_item_assignments("
                    "assignment_id,reservation_id,work_item_id,tenant_id,principal_id,role,generation,"
                    "spec_version,session_id,session_link_id,worker_assignment_id,base_sha,target_head_sha,"
                    "prompt_template_version,prompt_policy_digest,context_policy_digest,capability_profile_digest,"
                    "status,created_at,activated_at) "
                    "VALUES (?,?,?,?,?,'worker',1,1,?,?,NULL,NULL,NULL,1,?,?,?,'active',?,?)",
                    (assignment_id, reservation_id, work_item_id, "tenant-a", "other", session_id,
                     link_id, "a" * 64, "b" * 64, "c" * 64, now, now),
                )
            conn.commit()
        finally:
            conn.close()
        return reservation_id, assignment_id, link_id

    def test_spec_update_supersedes_active_assignment_and_unlinks_session(self):
        created = self.create()
        _reservation_id, assignment_id, link_id = self._insert_active_assignment_fixture(created["work_item_id"])
        updated = self.store.update_work_item_spec_v1(
            self.owner, created["work_item_id"],
            **self.args(idempotency_key=str(uuid.uuid4()), objective="new spec after assignment"),
        )
        self.assertEqual(updated["spec_version"], 2)
        conn = sqlite3.connect(self.db)
        try:
            assignment = conn.execute(
                "SELECT status FROM work_item_assignments WHERE assignment_id=?", (assignment_id,)
            ).fetchone()
            link = conn.execute(
                "SELECT unlinked_at FROM session_links WHERE link_id=?", (link_id,)
            ).fetchone()
            event = conn.execute(
                "SELECT event_type FROM work_item_assignment_events WHERE assignment_id=?", (assignment_id,)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(assignment[0], "superseded")
        self.assertIsNotNone(link[0])
        self.assertEqual(event[0], "superseded")

    def test_capability_grant_replay_survives_target_disable(self):
        created = self.create()
        key = str(uuid.uuid4())
        first = self.store.grant_work_item_capability_v1(
            self.owner, created["work_item_id"], "other", "read_context",
            "grant context access", key,
        )
        self.store._principal_directory._records["other"] = PrincipalRecord(
            "other", "tenant-a", enabled=False
        )
        replay = self.store.grant_work_item_capability_v1(
            self.owner, created["work_item_id"], "other", "read_context",
            "grant context access", key,
        )
        self.assertEqual(replay["grant_id"], first["grant_id"])
        with self.assertRaises(AuthorityError):
            self.store.grant_work_item_capability_v1(
                self.owner, created["work_item_id"], "other", "worker",
                "disabled principal cannot receive a new grant", str(uuid.uuid4()),
            )

    def test_assignment_and_reservation_identity_cannot_be_deleted(self):
        created = self.create()
        reservation_id, assignment_id, _link_id = self._insert_active_assignment_fixture(created["work_item_id"])
        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Assignment identity is immutable"):
                conn.execute("DELETE FROM work_item_assignments WHERE assignment_id=?", (assignment_id,))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Assignment reservation history is immutable"):
                conn.execute("DELETE FROM work_item_assignment_reservations WHERE reservation_id=?", (reservation_id,))
        finally:
            conn.close()

    def test_primary_issue_identity_cannot_change_after_assignment(self):
        created = self.create()
        self._insert_active_assignment_fixture(created["work_item_id"])
        with self.assertRaisesRegex(AuthorityError, "immutable"):
            self.store.update_work_item_spec_v1(
                self.owner, created["work_item_id"],
                **self.args(idempotency_key=str(uuid.uuid4()), primary_issue_number=184),
            )

    def test_ambiguous_provision_reservation_blocks_spec_update(self):
        created = self.create()
        self._insert_active_assignment_fixture(created["work_item_id"], state="POST_STARTED")
        with self.assertRaisesRegex(InvalidTransition, "reconcile"):
            self.store.update_work_item_spec_v1(
                self.owner, created["work_item_id"],
                **self.args(idempotency_key=str(uuid.uuid4()), objective="must wait for reconciliation"),
            )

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
