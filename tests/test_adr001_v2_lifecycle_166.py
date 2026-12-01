import json
import re
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from src.session_ops.authority import (
    InvalidTransition,
    Principal,
    PrincipalRecord,
    SecureWorkItemStore,
    StaticPrincipalDirectory,
)
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.mcp_server import MCPToolService
from src.session_ops.scopes import SUPPORTED_SCOPES
from src.session_ops.work_items import InvalidWorkItemKind, WorkItemStore


def uid():
    return str(uuid.uuid4())


def idem():
    return uid()


def sha256():
    return "a" * 64


def git_sha(char="b"):
    return char * 40


class ADR001V2Lifecycle166Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "authority.sqlite3")

        self.owner_id = "owner-" + uid()
        self.worker_id = "worker-" + uid()
        self.reviewer_id = "reviewer-" + uid()
        self.other_id = "other-" + uid()
        self.tenant_id = "tenant-" + uid()

        self.owner = Principal(self.tenant_id, self.owner_id)
        self.worker = Principal(self.tenant_id, self.worker_id)
        self.reviewer = Principal(self.tenant_id, self.reviewer_id)
        self.other = Principal(self.tenant_id, self.other_id)

        records = [
            PrincipalRecord(
                principal_id=p.principal_id,
                tenant_id=p.tenant_id,
            )
            for p in (self.owner, self.worker, self.reviewer, self.other)
        ]
        self.directory = StaticPrincipalDirectory(records)
        self.store = SecureWorkItemStore(
            self.db_path,
            principal_directory=self.directory,
        )
        self.store.initialize()
        self.service = MCPToolService(self.store)

        self.auth = self.context(self.owner)

    def context(self, principal):
        return AuthContext(
            principal=principal,
            scopes=frozenset(SUPPORTED_SCOPES),
            issuer="https://identity.example.test/realms/test",
            subject=principal.principal_id,
            realm_namespace="test",
        )

    def dispatch(self, name, args, principal=None):
        return self.service.dispatch(
            name,
            args,
            self.context(principal or self.owner),
        )

    def data(self, result):
        self.assertIsInstance(result, dict)
        if "data" in result:
            return result["data"]
        return result

    def code(self, result):
        if isinstance(result, dict):
            return result.get("code") or result.get("error", {}).get("code")
        return None

    def expect_code(self, code, name, args, principal=None):
        result = self.dispatch(name, args, principal)
        self.assertEqual(
            self.code(result),
            code,
            msg=f"{name}: expected {code}, got {result!r}",
        )
        return result

    def create(self, kind="operational", issue=True):
        args = {
            "kind": kind,
            "idempotency_key": idem(),
        }
        if issue:
            args.update({
                "repository_full_name": "oahcom/example",
                "issue_number": 123,
                "issue_url": "https://github.com/oahcom/example/issues/123",
            })
        result = self.dispatch("work_item.create", args)
        self.assertNotEqual(self.code(result), "INVALID_ARGUMENT", result)
        value = self.data(result)
        self.assertIn("work_item_id", value)
        return value

    def create_operational(self):
        return self.create("operational", False)["work_item_id"]

    def create_development(self):
        return self.create("development", True)["work_item_id"]

    def spec_args(self, wi_id, **overrides):
        args = {
            "work_item_id": wi_id,
            "objective": "Deliver a verifiable implementation",
            "scope": "Implement the required lifecycle behavior",
            "non_goals": ["No unrelated refactoring"],
            "acceptance_criteria": ["All lifecycle tests pass"],
            "priority": "p1",
            "dependency_work_item_ids": [],
            "schema_version": 1,
            "knowledge_commit": git_sha(),
            "knowledge_digest": sha256(),
            "idempotency_key": idem(),
        }
        args.update(overrides)
        return args

    def create_spec(self, wi_id, **overrides):
        result = self.dispatch(
            "work_item.spec.create",
            self.spec_args(wi_id, **overrides),
        )
        self.assertNotIn(
            self.code(result),
            ("INVALID_ARGUMENT", "NOT_FOUND", "CONFLICT"),
            result,
        )
        return self.data(result)

    def assignment_and_link(self, wi_id, assignee_id, role):
        asg = self.store.create_assignment(
            self.owner, wi_id, assignee_id, role
        )
        session_id = str(uuid.uuid4())
        attempt_id = "att_" + str(uuid.uuid4())
        self.store._record_trusted_landing(
            session_id,
            "confirmed",
            True,
            wi_id,
            attempt_id,
            tenant_id=self.owner.tenant_id,
            principal_id=assignee_id,
            assignment_id=asg.assignment_id,
            assignment_generation=asg.generation,
        )
        self.store.link_session(
            Principal(self.owner.tenant_id, assignee_id),
            session_id,
            wi_id,
            attempt_id,
            assignment_id=asg.assignment_id,
            assignment_generation=asg.generation,
        )
        return asg, session_id

    def acceptance_args(
        self,
        wi_id,
        spec_version=1,
        worker_assignment_id=None,
        reviewer_assignment_id=None,
        **overrides,
    ):
        args = {
            "work_item_id": wi_id,
            "spec_version": spec_version,
            "worker_assignment_id": worker_assignment_id or "asg_" + uid(),
            "reviewer_assignment_id": reviewer_assignment_id or "asg_" + uid(),
            "accepted_head_sha": git_sha(),
            "evidence_refs": ["test://evidence/acceptance"],
            "expected_updated_at": self.store.get_work_item(
                self.owner, wi_id
            ).updated_at,
            "idempotency_key": idem(),
        }
        args.update(overrides)
        return args

    def accept(self, args):
        return self.dispatch("work_item.accept", args)

    def db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def test_work_item_create_kinds_and_issue_refs(self):
        linked = self.create("development", True)
        self.assertEqual(linked["kind"], "development")
        self.assertEqual(linked["github_ref_state"], "linked")

        omitted = self.dispatch("work_item.create", {
            "repository_full_name": "oahcom/example",
            "issue_number": 124,
            "issue_url": "https://github.com/oahcom/example/issues/124",
            "idempotency_key": idem(),
        })
        self.assertNotEqual(self.code(omitted), "INVALID_ARGUMENT")
        self.assertEqual(self.data(omitted)["kind"], "development")

        self.expect_code(
            "INVALID_ARGUMENT",
            "work_item.create",
            {"kind": "development", "idempotency_key": idem()},
        )

        operational = self.create("operational", False)
        self.assertEqual(operational["kind"], "operational")
        self.assertEqual(operational["github_ref_state"], "legacy_unlinked")

        self.expect_code(
            "INVALID_ARGUMENT",
            "work_item.create",
            {
                "kind": "operational",
                "repository_full_name": "oahcom/example",
                "idempotency_key": idem(),
            },
        )

        self.expect_code(
            "INVALID_ARGUMENT",
            "work_item.create",
            {"kind": "legacy_unclassified", "idempotency_key": idem()},
        )

    def test_invalid_kind_rejected_by_both_stores(self):
        with self.assertRaises(InvalidWorkItemKind):
            WorkItemStore(Path(self.db_path)).create_work_item(
                kind="legacy_unclassified"
            )
        with self.assertRaises(InvalidWorkItemKind):
            self.store.create_work_item(
                self.owner, kind="legacy_unclassified"
            )

    def test_legacy_work_item_migration_preserves_existing_data(self):
        legacy_db = str(Path(self.tmp.name) / "legacy.sqlite3")
        conn = sqlite3.connect(legacy_db)
        conn.execute("""
            CREATE TABLE work_items (
                work_item_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                github_repository_full_name TEXT,
                github_issue_number INTEGER,
                github_issue_url TEXT,
                github_ref_state TEXT NOT NULL DEFAULT 'legacy_unlinked'
            )
        """)
        original = (
            "wi_legacy",
            "active",
            "2025-01-01T00:00:00Z",
            "2025-01-02T00:00:00Z",
            None,
            None,
            None,
            "legacy_unlinked",
        )
        conn.execute(
            "INSERT INTO work_items VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            original,
        )
        conn.commit()
        conn.close()

        WorkItemStore(legacy_db).initialize()
        migrated = SecureWorkItemStore(
            legacy_db, principal_directory=self.directory
        )
        migrated.initialize()

        conn = sqlite3.connect(legacy_db)
        row = conn.execute(
            "SELECT kind, status, created_at, updated_at "
            "FROM work_items WHERE work_item_id = ?",
            ("wi_legacy",),
        ).fetchone()
        conn.close()

        self.assertEqual(row, (
            "legacy_unclassified",
            "active",
            original[2],
            original[3],
        ))

    def test_work_item_kind_and_github_reference_are_immutable(self):
        wi_id = self.create_operational()
        conn = self.db()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE work_items SET kind = 'operational' "
                "WHERE work_item_id = ?",
                (wi_id,),
            )
        conn.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE work_items SET github_issue_number = 999 "
                "WHERE work_item_id = ?",
                (wi_id,),
            )
        conn.close()

    def test_spec_versions_and_get_latest(self):
        wi_id = self.create_operational()
        v1 = self.create_spec(wi_id)
        v2 = self.create_spec(
            wi_id,
            objective="Second immutable version",
            idempotency_key=idem(),
        )
        self.assertEqual(v1["spec_version"], 1)
        self.assertEqual(v2["spec_version"], 2)

        latest = self.dispatch("work_item.spec.get", {
            "work_item_id": wi_id,
        })
        old = self.dispatch("work_item.spec.get", {
            "work_item_id": wi_id,
            "spec_version": 1,
        })
        self.assertEqual(self.data(latest)["spec_version"], 2)
        self.assertEqual(self.data(old)["spec_version"], 1)

    def test_spec_and_dependency_immutability_triggers(self):
        wi_id = self.create_operational()
        dep_id = self.create_operational()
        spec = self.create_spec(
            wi_id,
            dependency_work_item_ids=[dep_id],
        )
        conn = self.db()
        for sql, params in (
            (
                "UPDATE work_item_specs SET objective = 'changed' "
                "WHERE spec_id = ?",
                (spec["spec_id"],),
            ),
            (
                "DELETE FROM work_item_specs WHERE spec_id = ?",
                (spec["spec_id"],),
            ),
            (
                "UPDATE work_item_spec_dependencies "
                "SET dependency_work_item_id = ? WHERE spec_id = ?",
                (wi_id, spec["spec_id"]),
            ),
            (
                "DELETE FROM work_item_spec_dependencies WHERE spec_id = ?",
                (spec["spec_id"],),
            ),
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(sql, params)
            conn.rollback()
        conn.close()

    def test_spec_self_dependency_conflicts(self):
        wi_id = self.create_operational()
        self.expect_code(
            "CONFLICT",
            "work_item.spec.create",
            self.spec_args(wi_id, dependency_work_item_ids=[wi_id]),
        )

    def test_spec_duplicate_dependency_invalid(self):
        wi_id = self.create_operational()
        dep_id = self.create_operational()
        self.expect_code(
            "INVALID_ARGUMENT",
            "work_item.spec.create",
            self.spec_args(
                wi_id, dependency_work_item_ids=[dep_id, dep_id]
            ),
        )

    def test_two_node_dependency_cycle_conflicts(self):
        a = self.create_operational()
        b = self.create_operational()
        self.create_spec(a, dependency_work_item_ids=[b])
        self.expect_code(
            "CONFLICT",
            "work_item.spec.create",
            self.spec_args(b, dependency_work_item_ids=[a]),
        )

    def test_three_node_dependency_cycle_conflicts(self):
        a = self.create_operational()
        b = self.create_operational()
        c = self.create_operational()
        self.create_spec(a, dependency_work_item_ids=[b])
        self.create_spec(b, dependency_work_item_ids=[c])
        self.expect_code(
            "CONFLICT",
            "work_item.spec.create",
            self.spec_args(c, dependency_work_item_ids=[a]),
        )

    def test_cross_tenant_dependency_is_not_found(self):
        wi_id = self.create_operational()
        other_tenant = "tenant-" + uid()
        other_owner = Principal(other_tenant, "owner-" + uid())
        other_directory = StaticPrincipalDirectory([
            PrincipalRecord(
                principal_id=other_owner.principal_id,
                tenant_id=other_tenant,
            )
        ])
        other_store = SecureWorkItemStore(
            self.db_path, principal_directory=other_directory
        )
        foreign = other_store.create_work_item(
            other_owner, kind="operational"
        )
        self.expect_code(
            "NOT_FOUND",
            "work_item.spec.create",
            self.spec_args(wi_id, dependency_work_item_ids=[
                foreign.work_item_id
            ]),
        )

    def test_non_owner_cannot_create_or_get_specs(self):
        wi_id = self.create_operational()
        args = self.spec_args(wi_id)
        result = self.dispatch("work_item.spec.create", args, self.other)
        self.assertEqual(self.code(result), "NOT_FOUND")

        self.create_spec(wi_id)
        self.expect_code(
            "NOT_FOUND",
            "work_item.spec.get",
            {"work_item_id": wi_id},
            self.other,
        )

    def test_delegated_writer_cannot_create_specs(self):
        wi_id = self.create_operational()
        self.store.grant(
            self.owner, wi_id, self.worker_id, "write"
        )
        self.expect_code(
            "NOT_FOUND",
            "work_item.spec.create",
            self.spec_args(wi_id),
            self.worker,
        )

    def test_spec_idempotent_replay_and_changed_payload(self):
        wi_id = self.create_operational()
        args = self.spec_args(wi_id)
        first = self.dispatch("work_item.spec.create", args)
        second = self.dispatch("work_item.spec.create", args)
        self.assertEqual(self.data(first)["spec_id"], self.data(second)["spec_id"])
        self.assertEqual(
            self.data(first)["spec_version"],
            self.data(second)["spec_version"],
        )

        changed = dict(args, objective="Changed objective")
        self.expect_code("CONFLICT", "work_item.spec.create", changed)

    def test_acceptance_completes_atomically_and_is_idempotent(self):
        wi_id = self.create_operational()
        spec = self.create_spec(wi_id)
        worker, worker_session = self.assignment_and_link(
            wi_id, self.worker_id, "worker"
        )
        reviewer, reviewer_session = self.assignment_and_link(
            wi_id, self.reviewer_id, "reviewer"
        )
        args = self.acceptance_args(
            wi_id,
            spec_version=spec["spec_version"],
            worker_assignment_id=worker.assignment_id,
            reviewer_assignment_id=reviewer.assignment_id,
        )

        first = self.accept(args)
        self.assertNotIn(self.code(first), ("CONFLICT", "INVALID_ARGUMENT"), first)
        second = self.accept(args)
        self.assertEqual(self.data(first), self.data(second))

        conn = self.db()
        acceptance = conn.execute(
            "SELECT acceptance_id, work_item_id, spec_version "
            "FROM work_item_acceptances WHERE work_item_id = ?",
            (wi_id,),
        ).fetchone()
        item = conn.execute(
            "SELECT status FROM work_items WHERE work_item_id = ?",
            (wi_id,),
        ).fetchone()
        assignments = conn.execute(
            "SELECT status FROM session_assignments "
            "WHERE work_item_id = ?",
            (wi_id,),
        ).fetchall()
        links = conn.execute(
            "SELECT COUNT(*) FROM session_links "
            "WHERE work_item_id = ? AND unlinked_at IS NULL",
            (wi_id,),
        ).fetchone()[0]
        events = {
            row[0]
            for row in conn.execute(
                "SELECT action FROM authority_audit_events WHERE work_item_id = ?",
                (wi_id,),
            ).fetchall()
        }
        conn.close()

        self.assertIsNotNone(acceptance)
        self.assertEqual(item["status"], "completed")
        self.assertTrue(all(row["status"] == "completed" for row in assignments))
        self.assertEqual(links, 0)
        self.assertIn("work_item.accept", events)
        self.assertIn("session.auto_unlink_terminal", events)

    def test_acceptance_immutability_triggers(self):
        wi_id = self.create_operational()
        spec = self.create_spec(wi_id)
        worker, _ = self.assignment_and_link(
            wi_id, self.worker_id, "worker"
        )
        reviewer, _ = self.assignment_and_link(
            wi_id, self.reviewer_id, "reviewer"
        )
        result = self.accept(self.acceptance_args(
            wi_id,
            spec_version=spec["spec_version"],
            worker_assignment_id=worker.assignment_id,
            reviewer_assignment_id=reviewer.assignment_id,
        ))
        self.assertNotIn(self.code(result), ("CONFLICT", "INVALID_ARGUMENT"), result)
        acceptance_id = self.data(result)["acceptance"]["acceptance_id"]

        conn = self.db()
        for sql in (
            "UPDATE work_item_acceptances SET accepted_head_sha = ? "
            "WHERE acceptance_id = ?",
            "DELETE FROM work_item_acceptances WHERE acceptance_id = ?",
        ):
            params = (
                (git_sha("c"), acceptance_id)
                if "UPDATE" in sql else (acceptance_id,)
            )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(sql, params)
            conn.rollback()
        conn.close()

    def test_accept_non_owner_and_delegated_writer_are_hidden(self):
        wi_id = self.create_operational()
        self.create_spec(wi_id)
        args = self.acceptance_args(wi_id)
        self.expect_code("NOT_FOUND", "work_item.accept", args, self.other)

        self.store.grant(self.owner, wi_id, self.worker_id, "write")
        self.expect_code("NOT_FOUND", "work_item.accept", args, self.worker)

    def test_accept_stale_spec_version_conflicts(self):
        wi_id = self.create_operational()
        self.create_spec(wi_id)
        self.create_spec(wi_id, objective="v2")
        worker, _ = self.assignment_and_link(
            wi_id, self.worker_id, "worker"
        )
        reviewer, _ = self.assignment_and_link(
            wi_id, self.reviewer_id, "reviewer"
        )
        self.expect_code(
            "CONFLICT",
            "work_item.accept",
            self.acceptance_args(
                wi_id, 1,
                worker.assignment_id, reviewer.assignment_id,
            ),
        )

    def test_accept_unsatisfied_hard_dependency_and_legacy_completion(self):
        dependency = self.create_operational()
        target = self.create_operational()
        self.create_spec(target, dependency_work_item_ids=[dependency])
        worker, _ = self.assignment_and_link(
            target, self.worker_id, "worker"
        )
        reviewer, _ = self.assignment_and_link(
            target, self.reviewer_id, "reviewer"
        )
        args = self.acceptance_args(
            target,
            worker_assignment_id=worker.assignment_id,
            reviewer_assignment_id=reviewer.assignment_id,
        )
        self.expect_code("CONFLICT", "work_item.accept", args)

        self.expect_code(
            "INVALID_ARGUMENT",
            "work_item.update",
            {
                "work_item_id": dependency,
                "status": "completed",
                "idempotency_key": idem(),
            },
        )
        finish = self.dispatch("work_item.finish", {
            "work_item_id": dependency,
            "status": "completed",
            "idempotency_key": idem(),
        })
        self.assertNotEqual(self.code(finish), "INVALID_ARGUMENT", finish)

        # Legacy completion without an Acceptance remains unsatisfied.
        second_target = self.create_operational()
        self.create_spec(second_target, dependency_work_item_ids=[dependency])
        worker2, _ = self.assignment_and_link(
            second_target, self.worker_id, "worker"
        )
        reviewer2, _ = self.assignment_and_link(
            second_target, self.reviewer_id, "reviewer"
        )
        self.expect_code(
            "CONFLICT",
            "work_item.accept",
            self.acceptance_args(
                second_target,
                worker_assignment_id=worker2.assignment_id,
                reviewer_assignment_id=reviewer2.assignment_id,
            ),
        )

    def test_accept_dependency_after_accepted_dependency_succeeds(self):
        dependency = self.create_operational()
        target = self.create_operational()
        self.create_spec(dependency)
        self.create_spec(target, dependency_work_item_ids=[dependency])

        dw, _ = self.assignment_and_link(
            dependency, self.worker_id, "worker"
        )
        dr, _ = self.assignment_and_link(
            dependency, self.reviewer_id, "reviewer"
        )
        dependency_result = self.accept(self.acceptance_args(
            dependency,
            worker_assignment_id=dw.assignment_id,
            reviewer_assignment_id=dr.assignment_id,
        ))
        self.assertNotEqual(self.code(dependency_result), "CONFLICT")

        tw, _ = self.assignment_and_link(
            target, self.worker_id, "worker"
        )
        tr, _ = self.assignment_and_link(
            target, self.reviewer_id, "reviewer"
        )
        target_result = self.accept(self.acceptance_args(
            target,
            worker_assignment_id=tw.assignment_id,
            reviewer_assignment_id=tr.assignment_id,
        ))
        self.assertNotEqual(self.code(target_result), "CONFLICT")

    def test_accept_separation_of_duty(self):
        wi_id = self.create_operational()
        self.create_spec(wi_id)
        worker, _ = self.assignment_and_link(
            wi_id, self.worker_id, "worker"
        )
        self.expect_code(
            "CONFLICT",
            "work_item.accept",
            self.acceptance_args(
                wi_id,
                worker_assignment_id=worker.assignment_id,
                reviewer_assignment_id=worker.assignment_id,
            ),
        )

    def test_accept_wrong_assignment_role_conflicts(self):
        wi_id = self.create_operational()
        self.create_spec(wi_id)
        worker, _ = self.assignment_and_link(
            wi_id, self.worker_id, "reviewer"
        )
        reviewer, _ = self.assignment_and_link(
            wi_id, self.reviewer_id, "reviewer"
        )
        self.expect_code(
            "CONFLICT",
            "work_item.accept",
            self.acceptance_args(
                wi_id,
                worker_assignment_id=worker.assignment_id,
                reviewer_assignment_id=reviewer.assignment_id,
            ),
        )

    def test_accept_unlinked_assignment_conflicts(self):
        wi_id = self.create_operational()
        self.create_spec(wi_id)
        worker = self.store.create_assignment(
            self.owner, wi_id, self.worker_id, "worker"
        )
        reviewer, _ = self.assignment_and_link(
            wi_id, self.reviewer_id, "reviewer"
        )
        self.expect_code(
            "CONFLICT",
            "work_item.accept",
            self.acceptance_args(
                wi_id,
                worker_assignment_id=worker.assignment_id,
                reviewer_assignment_id=reviewer.assignment_id,
            ),
        )

    def test_accept_revoked_assignment_conflicts(self):
        wi_id = self.create_operational()
        self.create_spec(wi_id)
        worker, _ = self.assignment_and_link(
            wi_id, self.worker_id, "worker"
        )
        reviewer, _ = self.assignment_and_link(
            wi_id, self.reviewer_id, "reviewer"
        )
        self.store.revoke_assignment(self.owner, worker.assignment_id)
        self.expect_code(
            "CONFLICT",
            "work_item.accept",
            self.acceptance_args(
                wi_id,
                worker_assignment_id=worker.assignment_id,
                reviewer_assignment_id=reviewer.assignment_id,
            ),
        )

    def test_accept_invalid_sha_and_empty_evidence(self):
        wi_id = self.create_operational()
        self.create_spec(wi_id)
        worker, _ = self.assignment_and_link(
            wi_id, self.worker_id, "worker"
        )
        reviewer, _ = self.assignment_and_link(
            wi_id, self.reviewer_id, "reviewer"
        )
        base = self.acceptance_args(
            wi_id,
            worker_assignment_id=worker.assignment_id,
            reviewer_assignment_id=reviewer.assignment_id,
        )
        self.expect_code(
            "INVALID_ARGUMENT",
            "work_item.accept",
            dict(base, accepted_head_sha="invalid"),
        )
        self.expect_code(
            "INVALID_ARGUMENT",
            "work_item.accept",
            dict(base, evidence_refs=[]),
        )

    def test_accept_stale_updated_at_conflicts(self):
        wi_id = self.create_operational()
        self.create_spec(wi_id)
        worker, _ = self.assignment_and_link(
            wi_id, self.worker_id, "worker"
        )
        reviewer, _ = self.assignment_and_link(
            wi_id, self.reviewer_id, "reviewer"
        )
        args = self.acceptance_args(
            wi_id,
            worker_assignment_id=worker.assignment_id,
            reviewer_assignment_id=reviewer.assignment_id,
            expected_updated_at="2000-01-01T00:00:00Z",
        )
        self.expect_code("CONFLICT", "work_item.accept", args)

    def test_accept_already_terminal_work_item_conflicts(self):
        wi_id = self.create_operational()
        self.create_spec(wi_id)
        worker, _ = self.assignment_and_link(
            wi_id, self.worker_id, "worker"
        )
        reviewer, _ = self.assignment_and_link(
            wi_id, self.reviewer_id, "reviewer"
        )
        finish = self.dispatch("work_item.finish", {
            "work_item_id": wi_id,
            "status": "cancelled",
            "idempotency_key": idem(),
        })
        self.assertNotEqual(self.code(finish), "INVALID_ARGUMENT", finish)
        self.expect_code(
            "CONFLICT",
            "work_item.accept",
            self.acceptance_args(
                wi_id,
                worker_assignment_id=worker.assignment_id,
                reviewer_assignment_id=reviewer.assignment_id,
            ),
        )

    def test_direct_terminal_update_rejected_at_mcp_and_store(self):
        for status in ("completed", "cancelled"):
            wi_id = self.create_operational()
            self.expect_code(
                "INVALID_ARGUMENT",
                "work_item.update",
                {
                    "work_item_id": wi_id,
                    "status": status,
                    "idempotency_key": idem(),
                },
            )
            with self.assertRaises(InvalidTransition):
                self.store.set_status(
                    self.owner,
                    wi_id,
                    status,
                    request_id=idem(),
                )


if __name__ == "__main__":
    unittest.main()
