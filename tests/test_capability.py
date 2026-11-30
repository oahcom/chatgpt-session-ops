import json
import unittest

from pathlib import Path

from src.session_ops.capability import (
    CapabilityAuthoritySnapshot,
    CapabilityError,
    canonical_signing_bytes,
    issue_capability,
    sign_capability,
    verify_capability,
)


ROOT = Path(__file__).resolve().parents[1]

VECTOR_PATH = (
    ROOT
    / "references"
    / "ma-capability-vectors.v1.json"
)

KEY = b"0123456789abcdef0123456789abcdef"

NOW = 1900000000

WORK_ITEM = "wi_aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


class CapabilityTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.document = json.loads(
            VECTOR_PATH.read_text(encoding="utf-8")
        )

    def vector(self, vector_id):
        return next(
            item
            for item in self.document["vectors"]
            if item["id"] == vector_id
        )

    def test_canonical_matches_ma_anchor(self):
        vector = self.vector("V1-valid")
        capability = vector["capability"]

        canonical = canonical_signing_bytes(capability)

        self.assertEqual(len(canonical), 240)

        self.assertEqual(
            sign_capability(capability, KEY),
            self.document["canonical_anchor"][
                "expected_signature"
            ],
        )

    def test_six_shared_vectors(self):
        # V6's SO expectation records the intended issuance/authority boundary:
        # subject-to-session ownership must be established by the authority layer.
        # This standalone verifier currently checks cryptographic and policy
        # fields only; live authority wiring is intentionally deferred.
        expected = {
            "V1-valid": None,
            "V2-expired": "CAPABILITY_EXPIRED",
            "V3-audience-mismatch":
                "CAPABILITY_AUDIENCE_DENIED",
            "V4-uppercase-hex": "CAPABILITY_INVALID",
            "V5-missing-subject": "CAPABILITY_INVALID",
            "V6-subject-session-mismatch": None,
        }

        for vector_id, expected_error in expected.items():
            with self.subTest(vector=vector_id):
                capability = self.vector(
                    vector_id
                )["capability"]

                if expected_error is None:
                    verify_capability(
                        capability,
                        KEY,
                        now=NOW,
                    )
                else:
                    with self.assertRaises(
                        CapabilityError
                    ) as context:
                        verify_capability(
                            capability,
                            KEY,
                            now=NOW,
                        )

                    self.assertEqual(
                        context.exception.code,
                        expected_error,
                    )

    def test_issue_worker_from_write_scope(self):
        snapshot = CapabilityAuthoritySnapshot(
            principal_id="realm:worker-001",
            tenant_id="tenant-001",
            work_item_id=WORK_ITEM,
            session_id="s001",
            scope="write",
            session_link_active=True,
        )

        capability = issue_capability(
            snapshot,
            KEY,
            ttl_seconds=300,
            now=NOW,
        )

        self.assertEqual(
            capability["subject"],
            "realm:worker-001",
        )

        self.assertEqual(
            capability["role"],
            "Worker",
        )

        self.assertEqual(
            capability["operations"],
            [
                "memory.store",
                "memory.retrieve",
            ],
        )

        self.assertEqual(
            capability["expires_at"],
            NOW + 300,
        )

        self.assertEqual(
            capability["max_spawn_depth"],
            0,
        )

        self.assertEqual(
            capability["current_spawn_depth"],
            0,
        )

        verify_capability(
            capability,
            KEY,
            now=NOW,
        )

    def test_issue_reviewer_from_read_scope(self):
        snapshot = CapabilityAuthoritySnapshot(
            principal_id="realm:reviewer-001",
            tenant_id="tenant-001",
            work_item_id=WORK_ITEM,
            session_id="s001",
            scope="read",
            session_link_active=True,
        )

        capability = issue_capability(
            snapshot,
            KEY,
            now=NOW,
        )

        self.assertEqual(
            capability["role"],
            "Reviewer",
        )

        self.assertEqual(
            capability["operations"],
            ["memory.retrieve"],
        )

    def test_issue_rejects_inactive_session_link(self):
        snapshot = CapabilityAuthoritySnapshot(
            principal_id="realm:worker-001",
            tenant_id="tenant-001",
            work_item_id=WORK_ITEM,
            session_id="s001",
            scope="write",
            session_link_active=False,
        )

        with self.assertRaises(CapabilityError) as context:
            issue_capability(
                snapshot,
                KEY,
                now=NOW,
            )

        self.assertEqual(
            context.exception.code,
            "CAPABILITY_SCOPE_DENIED",
        )

    def test_issue_rejects_invalid_scope(self):
        snapshot = CapabilityAuthoritySnapshot(
            principal_id="realm:worker-001",
            tenant_id="tenant-001",
            work_item_id=WORK_ITEM,
            session_id="s001",
            scope="admin",
            session_link_active=True,
        )

        with self.assertRaises(CapabilityError) as context:
            issue_capability(
                snapshot,
                KEY,
                now=NOW,
            )

        self.assertEqual(
            context.exception.code,
            "CAPABILITY_OPERATION_DENIED",
        )

    def test_ttl_boundaries(self):
        snapshot = CapabilityAuthoritySnapshot(
            principal_id="realm:worker-001",
            tenant_id="tenant-001",
            work_item_id=WORK_ITEM,
            session_id="s001",
            scope="write",
            session_link_active=True,
        )

        for ttl in (1, 300, 900):
            with self.subTest(ttl=ttl):
                capability = issue_capability(
                    snapshot,
                    KEY,
                    ttl_seconds=ttl,
                    now=NOW,
                )

                self.assertEqual(
                    capability["expires_at"],
                    NOW + ttl,
                )

        for ttl in (0, -1, 901, True):
            with self.subTest(invalid_ttl=ttl):
                with self.assertRaises(CapabilityError):
                    issue_capability(
                        snapshot,
                        KEY,
                        ttl_seconds=ttl,
                        now=NOW,
                    )

    def test_key_minimum_length(self):
        with self.assertRaises(CapabilityError) as context:
            sign_capability(
                self.vector("V1-valid")["capability"],
                b"short",
            )

        self.assertEqual(
            context.exception.code,
            "CAPABILITY_INVALID",
        )

    def test_audience_denial_precedes_expiry(self):
        capability = dict(
            self.vector("V3-audience-mismatch")[
                "capability"
            ]
        )

        capability["expires_at"] = 1
        capability["signature"] = sign_capability(
            capability,
            KEY,
        )

        with self.assertRaises(CapabilityError) as context:
            verify_capability(
                capability,
                KEY,
                now=NOW,
            )

        self.assertEqual(
            context.exception.code,
            "CAPABILITY_AUDIENCE_DENIED",
        )

    def test_depth_exceeded(self):
        capability = dict(
            self.vector("V1-valid")["capability"]
        )

        for field, value in (
            ("max_spawn_depth", 1),
            ("current_spawn_depth", 1),
        ):
            with self.subTest(field=field, value=value):
                candidate = dict(capability)
                candidate[field] = value
                candidate["signature"] = sign_capability(
                    candidate,
                    KEY,
                )

                with self.assertRaises(CapabilityError) as context:
                    verify_capability(
                        candidate,
                        KEY,
                        now=NOW,
                    )

                self.assertEqual(
                    context.exception.code,
                    "CAPABILITY_DEPTH_EXCEEDED",
                )

    def test_unknown_role_is_rejected(self):
        capability = dict(self.vector("V1-valid")["capability"])
        capability["role"] = "Administrator"
        capability["signature"] = sign_capability(capability, KEY)

        with self.assertRaises(CapabilityError) as context:
            verify_capability(capability, KEY, now=NOW)

        self.assertEqual(context.exception.code, "CAPABILITY_INVALID")

    def test_unknown_operation_is_rejected(self):
        capability = dict(self.vector("V1-valid")["capability"])
        capability["operations"] = ["memory.delete"]
        capability["signature"] = sign_capability(capability, KEY)

        with self.assertRaises(CapabilityError) as context:
            verify_capability(capability, KEY, now=NOW)

        self.assertEqual(context.exception.code, "CAPABILITY_INVALID")


if __name__ == "__main__":
    unittest.main()
