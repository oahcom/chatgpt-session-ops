import json
import os
import time
from unittest.mock import Mock, patch

from tests.test_so_mcp_p2_speed import ClientTestCase


class Test401CredentialRefreshAutoRecovery(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.make_client(enable_async_harvest=False)

    def _patch_api(self, mock_obj):
        p = patch.object(self.client._cli, "ChatGPTAPI", mock_obj)
        self.addCleanup(p.stop)
        return p.start()

    def _write_credentials(self, account="acct1", *, token="token-v1", cookies=None):
        account_dir = self.client.accounts_dir / account
        account_dir.mkdir(parents=True, exist_ok=True)
        (account_dir / "access_token.txt").write_text(token, encoding="utf-8")
        (account_dir / "cookies.json").write_text(
            json.dumps(cookies or {"session": "cookie-v1"}),
            encoding="utf-8",
        )
        return account_dir

    def _mark_unavailable(self, account="acct1"):
        assert self.client._mark_account_auth_unavailable(
            account, "upstream returned 401"
        )

    def _health_state(self, account="acct1"):
        with self.client._db_lock, self.client._connect() as conn:
            row = conn.execute(
                "SELECT state, reason FROM chatgpt_account_health WHERE account=?",
                (account,),
            ).fetchone()
        return None if row is None else (row["state"], row["reason"])

    def _set_operator_disabled(self, account="acct1"):
        def mutate(state):
            disabled = set(state.get("operator_disabled", []))
            disabled.add(account)
            state["operator_disabled"] = sorted(disabled)

        self.client._cli.mutate_rotation(mutate)

    def _rotation_state(self):
        return self.client._load_rotation_state()

    def _mock_probe(self, status):
        api = Mock()
        api.req.return_value = (status, {})
        api.session.close = Mock()
        self._patch_api(Mock(return_value=api))
        return api

    def test_unchanged_credentials_do_not_trigger_probe(self):
        self._write_credentials()
        self._mark_unavailable()
        api_factory = self._patch_api(Mock())
        self.client._auth_recovery_last_scan_at = 0.0

        recovered = self.client._probe_and_recover_auth_unavailable_accounts(
            force=False
        )

        self.assertEqual(recovered, [])
        api_factory.assert_not_called()
        self.assertEqual(self._health_state()[0], "auth_unavailable")

    def test_refreshed_credentials_probe_200_recovers_to_active_and_clears_rotation(self):
        self._write_credentials()
        self._mark_unavailable()

        def seed_rotation(state):
            state["unavailable"] = {
                "acct1": {"reason": "HTTP 401", "until": None}
            }
            state["failures"] = {"acct1": 7}

        self.client._cli.mutate_rotation(seed_rotation)
        self._write_credentials(token="token-v2")
        api = self._mock_probe(200)

        recovered = self.client._probe_and_recover_auth_unavailable_accounts()

        self.assertEqual(recovered, ["acct1"])
        self.assertEqual(self._health_state()[0], "active")
        rotation = self._rotation_state()
        self.assertNotIn("acct1", rotation.get("unavailable", {}))
        self.assertEqual(rotation.get("failures", {}).get("acct1"), 0)
        api.req.assert_called_once_with(
            "GET",
            self.client._cli.API_BASE + "/backend-api/models",
            timeout=15.0,
        )
        api.session.close.assert_called_once()
        self.assertNotIn("acct1", self.client._auth_recovery_seen_fingerprints)
        self.assertNotIn("acct1", self.client._auth_recovery_next_probe_at)

    def test_refreshed_credentials_probe_401_stays_unavailable_and_suppresses_repeat_probe(self):
        self._write_credentials()
        self._mark_unavailable()
        self._write_credentials(token="token-v2")
        api = self._mock_probe(401)

        recovered = self.client._probe_and_recover_auth_unavailable_accounts()

        self.assertEqual(recovered, [])
        self.assertEqual(self._health_state()[0], "auth_unavailable")
        self.assertEqual(
            self.client._auth_recovery_seen_fingerprints["acct1"],
            self.client._credential_fingerprint_with_mtime("acct1")[0],
        )
        api.req.assert_called_once()

        self.client._probe_and_recover_auth_unavailable_accounts(force=True)
        self.assertEqual(api.req.call_count, 2)

        self.client._auth_recovery_last_scan_at = 0.0
        self.client._probe_and_recover_auth_unavailable_accounts()
        self.assertEqual(api.req.call_count, 2)

    def test_refreshed_credentials_transient_probe_error_respects_cooldown_then_recovers(self):
        self._write_credentials()
        self._mark_unavailable()
        self._write_credentials(token="token-v2")

        api = Mock()
        api.req.side_effect = [
            RuntimeError("temporary network failure"),
            (200, {}),
        ]
        api.session.close = Mock()
        self._patch_api(Mock(return_value=api))

        recovered = self.client._probe_and_recover_auth_unavailable_accounts()

        self.assertEqual(recovered, [])
        self.assertEqual(self._health_state()[0], "auth_unavailable")
        self.assertIn("acct1", self.client._auth_recovery_next_probe_at)
        self.assertNotEqual(
            self.client._auth_recovery_seen_fingerprints["acct1"],
            self.client._credential_fingerprint_with_mtime("acct1")[0],
        )
        self.assertEqual(api.req.call_count, 1)

        self.client._auth_recovery_last_scan_at = 0.0
        self.client._auth_recovery_next_probe_at["acct1"] = (
            time.monotonic() + 60.0
        )
        self.client._probe_and_recover_auth_unavailable_accounts()
        self.assertEqual(api.req.call_count, 1)

        self.client._auth_recovery_next_probe_at["acct1"] = 0.0
        self.client._auth_recovery_last_scan_at = 0.0
        recovered = self.client._probe_and_recover_auth_unavailable_accounts()

        self.assertEqual(recovered, ["acct1"])
        self.assertEqual(self._health_state()[0], "active")
        self.assertEqual(api.req.call_count, 2)

    def test_operator_disabled_account_is_never_probed_or_recovered(self):
        self._write_credentials()
        self._mark_unavailable()
        self._write_credentials(token="token-v2")
        self._set_operator_disabled()
        api_factory = self._patch_api(Mock())

        recovered = self.client._probe_and_recover_auth_unavailable_accounts(
            force=True
        )

        self.assertEqual(recovered, [])
        api_factory.assert_not_called()
        self.assertEqual(self._health_state()[0], "auth_unavailable")
        self.assertIn("acct1", self._rotation_state()["operator_disabled"])

    def test_restart_with_newer_credential_mtime_probes_and_recovers(self):
        account_dir = self._write_credentials()
        self._mark_unavailable()

        old_timestamp = time.time() - 120.0
        for filename in ("access_token.txt", "cookies.json"):
            os.utime(
                account_dir / filename,
                (old_timestamp, old_timestamp),
            )

        self.client._auth_recovery_seen_fingerprints.clear()
        self.client._auth_recovery_next_probe_at.clear()
        self.client._auth_recovery_last_scan_at = 0.0

        updated_timestamp = time.time() + 2.0
        for filename in ("access_token.txt", "cookies.json"):
            os.utime(
                account_dir / filename,
                (updated_timestamp, updated_timestamp),
            )

        api = self._mock_probe(200)
        recovered = self.client._probe_and_recover_auth_unavailable_accounts()

        self.assertEqual(recovered, ["acct1"])
        self.assertEqual(self._health_state()[0], "active")
        api.req.assert_called_once()
        api.session.close.assert_called_once()

    def test_credential_change_during_probe_does_not_suppress_or_recover_stale_generation(self):
        self._write_credentials()
        self._mark_unavailable()
        fp_v1 = self.client._credential_fingerprint_with_mtime("acct1")[0]

        self._write_credentials(token="token-v2")
        fp_v2 = self.client._credential_fingerprint_with_mtime("acct1")[0]

        api = Mock()
        api.session.close = Mock()

        def change_credentials_during_probe(*args, **kwargs):
            self._write_credentials(token="token-v3")
            return 401, {}

        api.req.side_effect = change_credentials_during_probe

        patch_api = patch.object(
            self.client._cli,
            "ChatGPTAPI",
            Mock(return_value=api),
        )
        self.addCleanup(patch_api.stop)
        patch_api.start()

        self.client._auth_recovery_last_scan_at = 0.0
        recovered = self.client._probe_and_recover_auth_unavailable_accounts(
            force=True
        )

        self.assertEqual(recovered, [])
        self.assertEqual(
            self.client._auth_recovery_seen_fingerprints.get("acct1"),
            fp_v1,
        )
        self.assertNotEqual(
            self.client._auth_recovery_seen_fingerprints.get("acct1"),
            fp_v2,
        )
        self.assertEqual(self._health_state()[0], "auth_unavailable")

        api.req.side_effect = lambda *args, **kwargs: (
            self._write_credentials(token="token-v4") or (200, {})
        )

        self.client._auth_recovery_last_scan_at = 0.0
        recovered = self.client._probe_and_recover_auth_unavailable_accounts(
            force=True
        )

        self.assertEqual(recovered, [])
        self.assertEqual(self._health_state()[0], "auth_unavailable")
        self.assertEqual(
            self.client._auth_recovery_seen_fingerprints.get("acct1"),
            fp_v1,
        )


    def test_concurrent_operator_disabled_inside_mutate_rotation_blocks_sqlite_recovery(self):
        self._write_credentials()
        self._mark_unavailable()
        self._write_credentials(token="token-v2")

        api = Mock()
        api.req.return_value = (200, {})
        api.session.close = Mock()

        patch_api = patch.object(
            self.client._cli,
            "ChatGPTAPI",
            Mock(return_value=api),
        )
        self.addCleanup(patch_api.stop)
        patch_api.start()

        original_mutate_rotation = self.client._cli.mutate_rotation

        def mutate_with_operator_disable(callback):
            def wrapped(state):
                disabled = set(state.get("operator_disabled", []))
                disabled.add("acct1")
                state["operator_disabled"] = sorted(disabled)
                callback(state)

            return original_mutate_rotation(wrapped)

        patch_mutate = patch.object(
            self.client._cli,
            "mutate_rotation",
            side_effect=mutate_with_operator_disable,
        )
        self.addCleanup(patch_mutate.stop)
        patch_mutate.start()

        recovered = self.client._probe_and_recover_auth_unavailable_accounts(
            force=True
        )

        self.assertEqual(recovered, [])
        self.assertEqual(self._health_state()[0], "auth_unavailable")

        rotation = self._rotation_state()
        self.assertIn("acct1", rotation["operator_disabled"])


    def test_sync_runtime_and_close_session_exceptions_do_not_corrupt_state_or_crash(self):
        self._write_credentials()
        self._mark_unavailable()
        fp_v1 = self.client._credential_fingerprint_with_mtime("acct1")[0]
        self._write_credentials(token="token-v2")

        sync_patch = patch.object(
            self.client,
            "_sync_runtime_accounts",
            side_effect=RuntimeError("runtime sync failed"),
        )
        self.addCleanup(sync_patch.stop)
        sync_patch.start()

        api_factory = Mock()
        patch_api = patch.object(
            self.client._cli,
            "ChatGPTAPI",
            api_factory,
        )
        self.addCleanup(patch_api.stop)
        patch_api.start()

        recovered = self.client._probe_and_recover_auth_unavailable_accounts(
            force=True
        )

        self.assertEqual(recovered, [])
        self.assertEqual(self._health_state()[0], "auth_unavailable")
        self.assertIn("acct1", self.client._auth_recovery_next_probe_at)
        self.assertEqual(
            self.client._auth_recovery_seen_fingerprints.get("acct1"),
            fp_v1,
        )
        api_factory.assert_not_called()

        sync_patch.stop()

        api = Mock()
        api.req.return_value = (200, {})
        api.session.close.side_effect = RuntimeError("close failed")

        api_factory.return_value = api
        self.client._auth_recovery_last_scan_at = 0.0

        recovered = self.client._probe_and_recover_auth_unavailable_accounts(
            force=True
        )

        self.assertEqual(recovered, ["acct1"])
        self.assertEqual(self._health_state()[0], "active")
        api.req.assert_called_once()
        api.session.close.assert_called_once()


    def test_stale_suppression_cleared_when_account_leaves_auth_unavailable(self):
        self._write_credentials()
        self._mark_unavailable()
        self._write_credentials(token="token-v2")

        api = Mock()
        api.req.return_value = (401, {})
        api.session.close = Mock()

        patch_api = patch.object(
            self.client._cli,
            "ChatGPTAPI",
            Mock(return_value=api),
        )
        self.addCleanup(patch_api.stop)
        patch_api.start()

        self.client._auth_recovery_last_scan_at = 0.0
        recovered = self.client._probe_and_recover_auth_unavailable_accounts(
            force=True
        )

        self.assertEqual(recovered, [])
        self.assertIn("acct1", self.client._auth_recovery_seen_fingerprints)

        with self.client._db_lock, self.client._connect() as conn:
            conn.execute(
                """
                UPDATE chatgpt_account_health
                SET state='active',
                    reason='externally recovered',
                    updated_at=?
                WHERE account=?
                """,
                ("2026-12-03T10:00:00+00:00", "acct1"),
            )

        self.client._auth_recovery_last_scan_at = 0.0
        self.client._probe_and_recover_auth_unavailable_accounts(force=True)

        self.assertNotIn("acct1", self.client._auth_recovery_seen_fingerprints)
        self.assertNotIn("acct1", self.client._auth_recovery_next_probe_at)
        self.assertEqual(self._health_state()[0], "active")
