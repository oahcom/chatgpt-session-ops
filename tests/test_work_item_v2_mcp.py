import tempfile
import uuid
import unittest
from pathlib import Path

from src.session_ops.authority import Principal, PrincipalRecord, SecureWorkItemStore, StaticPrincipalDirectory
from src.session_ops.mcp_auth import AuthContext
from src.session_ops.mcp_server import MCPToolService, TOOL_SCHEMAS, _validate_arguments


class WorkItemV2MCPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = SecureWorkItemStore(
            Path(self.tmp.name) / "authority.sqlite3",
            principal_directory=StaticPrincipalDirectory([
                PrincipalRecord("owner-a", "tenant-a"),
                PrincipalRecord("worker-a", "tenant-a"),
            ]),
        )
        self.store.initialize()
        self.principal = Principal("tenant-a", "owner-a")
        self.auth = AuthContext(
            principal=self.principal,
            scopes=["session_ops.work_item.write", "session_ops.work_item.read", "session_ops.work_item.delegate"],
            issuer="https://issuer.example.test",
            subject="owner-a",
            realm_namespace="test",
        )
        self.service = MCPToolService(self.store)

    def args(self):
        return {
            "kind": "development",
            "objective": "Add a v2 spec creation API",
            "in_scope": ["Create WorkItemSpec", "Persist source Issue digest"],
            "non_goals": ["Enable production tools"],
            "acceptance_criteria": ["Atomic creation", "Idempotent replay"],
            "priority": 1,
            "primary_issue_repo": "oahcom/chatgpt-session-ops",
            "primary_issue_number": 166,
            "source_issue_snapshot": {
                "title": "WorkItem v2 implementation",
                "body": "Implement v2 model",
                "state": "open",
                "labels": ["architecture"],
            },
            "source_issue_observed_at": "2026-11-29T12:00:00Z",
            "source_issue_updated_at": "2026-11-29T11:00:00Z",
            "knowledge_commit": "c" * 40,
            "knowledge_digest": "d" * 64,
            "knowledge_claims": ["adr-001:spec"],
            "idempotency_key": str(uuid.uuid4()),
        }

    def test_versioned_tools_are_registered_and_schema_validates(self):
        self.assertIn("work_item.create.v1", TOOL_SCHEMAS)
        self.assertIn("work_item.get.v1", TOOL_SCHEMAS)
        self.assertIn("work_item.list.v1", TOOL_SCHEMAS)
        self.assertIn("work_item.assignment.reserve.v1", TOOL_SCHEMAS)
        self.assertIn("work_item.capability.grant.v1", TOOL_SCHEMAS)
        self.assertIn("work_item.capability.revoke.v1", TOOL_SCHEMAS)
        _validate_arguments("work_item.create.v1", self.args())

    def test_create_and_get_v1_round_trip_through_mcp_service(self):
        created = self.service.dispatch("work_item.create.v1", self.args(), self.auth)
        self.assertTrue(created["ok"], created)
        work_item_id = created["data"]["work_item_id"]
        loaded = self.service.dispatch(
            "work_item.get.v1", {"work_item_id": work_item_id}, self.auth
        )
        self.assertTrue(loaded["ok"], loaded)
        self.assertEqual(loaded["data"]["workflow_version"], 1)
        self.assertEqual(loaded["data"]["spec"]["objective"], "Add a v2 spec creation API")

    def test_assignment_reservation_v1_is_exposed_and_owner_only(self):
        created = self.service.dispatch("work_item.create.v1", self.args(), self.auth)
        self.assertTrue(created["ok"], created)
        work_item_id = created["data"]["work_item_id"]
        grant = self.service.dispatch(
            "work_item.capability.grant.v1",
            {"work_item_id": work_item_id, "target_principal_id": "worker-a",
             "capability": "worker", "reason": "reserve Worker",
             "idempotency_key": str(uuid.uuid4())},
            self.auth,
        )
        self.assertTrue(grant["ok"], grant)
        reserved = self.service.dispatch(
            "work_item.assignment.reserve.v1",
            {"work_item_id": work_item_id, "target_principal_id": "worker-a",
             "role": "worker", "spec_version": 1, "base_sha": "e" * 40,
             "idempotency_key": str(uuid.uuid4())},
            self.auth,
        )
        self.assertTrue(reserved["ok"], reserved)
        self.assertEqual(reserved["data"]["state"], "PREPARED")
        self.assertFalse(reserved["data"]["dispatch_ready"])
        worker_auth = AuthContext(
            principal=Principal("tenant-a", "worker-a"),
            scopes=["session_ops.work_item.write"], issuer="https://issuer.example.test",
            subject="worker-a", realm_namespace="test",
        )
        denied = self.service.dispatch(
            "work_item.assignment.reserve.v1",
            {"work_item_id": work_item_id, "target_principal_id": "worker-a",
             "role": "worker", "spec_version": 1, "base_sha": "f" * 40,
             "idempotency_key": str(uuid.uuid4())},
            worker_auth,
        )
        self.assertFalse(denied["ok"])

    def test_spec_update_v1_is_exposed_and_appends_revision(self):
        created = self.service.dispatch("work_item.create.v1", self.args(), self.auth)
        self.assertTrue(created["ok"], created)
        args = self.args()
        args["idempotency_key"] = str(uuid.uuid4())
        args["work_item_id"] = created["data"]["work_item_id"]
        args["objective"] = "Updated objective"
        updated = self.service.dispatch("work_item.spec.update.v1", args, self.auth)
        self.assertTrue(updated["ok"], updated)
        self.assertEqual(updated["data"]["spec_version"], 2)

    def test_list_v1_returns_only_owner_v1_work_items(self):
        created = self.service.dispatch("work_item.create.v1", self.args(), self.auth)
        self.assertTrue(created["ok"], created)
        listed = self.service.dispatch("work_item.list.v1", {}, self.auth)
        self.assertTrue(listed["ok"], listed)
        self.assertEqual([x["work_item_id"] for x in listed["data"]["items"]], [created["data"]["work_item_id"]])

    def test_capability_delegation_tools_round_trip(self):
        created = self.service.dispatch("work_item.create.v1", self.args(), self.auth)
        self.assertTrue(created["ok"], created)
        work_item_id = created["data"]["work_item_id"]
        grant = self.service.dispatch("work_item.capability.grant.v1", {
            "work_item_id": work_item_id,
            "target_principal_id": "worker-a",
            "capability": "worker",
            "reason": "context access",
            "idempotency_key": str(uuid.uuid4()),
        }, self.auth)
        self.assertTrue(grant["ok"], grant)
        revoke = self.service.dispatch("work_item.capability.revoke.v1", {
            "work_item_id": work_item_id,
            "grant_id": grant["data"]["grant_id"],
            "reason": "remove context access",
            "idempotency_key": str(uuid.uuid4()),
        }, self.auth)
        self.assertTrue(revoke["ok"], revoke)

    def test_v1_creation_requires_write_scope(self):
        read_only = AuthContext(
            principal=self.principal,
            scopes=["session_ops.work_item.read"],
            issuer="https://issuer.example.test",
            subject="owner-a",
            realm_namespace="test",
        )
        result = self.service.dispatch("work_item.create.v1", self.args(), read_only)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "PERMISSION_DENIED")


if __name__ == "__main__":
    unittest.main()
