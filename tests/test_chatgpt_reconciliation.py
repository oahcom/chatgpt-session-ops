import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing

from src.session_ops.chatgpt_reconciliation import (
    AccountLease,
    AccountReconciliationLeases,
)


class FakeClock:
    def __init__(self, value=1000.0):
        self.value = float(value)
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.value

    def advance(self, seconds):
        with self.lock:
            self.value += seconds


class AccountReconciliationLeasesTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = os.path.join(
            self.temp_dir.name, "leases.sqlite3"
        )
        self.clock = FakeClock()

        self.first = AccountReconciliationLeases(
            self.connect,
            owner_id="worker-one",
            clock=self.clock,
        )
        self.second = AccountReconciliationLeases(
            self.connect,
            owner_id="worker-two",
            clock=self.clock,
        )
        self.first.install()
        self.second.install()

    def tearDown(self):
        self.temp_dir.cleanup()

    def connect(self):
        conn = sqlite3.connect(
            self.database_path,
            timeout=10,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        return conn

    def test_acquire_returns_lease(self):
        lease = self.first.acquire("acct1")
        self.assertIsInstance(lease, AccountLease)
        self.assertEqual(lease.account, "acct1")
        self.assertEqual(lease.owner_id, "worker-one")
        self.assertEqual(lease.generation, 1)
        self.assertTrue(self.first.is_current(lease))

    def test_second_worker_cannot_acquire_active_lease(self):
        lease = self.first.acquire("acct1")
        self.assertIsNotNone(lease)
        self.assertIsNone(self.second.acquire("acct1"))

    def test_different_accounts_have_independent_leases(self):
        first_lease = self.first.acquire("acct1")
        second_lease = self.second.acquire("acct2")
        self.assertIsNotNone(first_lease)
        self.assertIsNotNone(second_lease)
        self.assertNotEqual(first_lease.account, second_lease.account)

    def test_expired_lease_can_be_taken_over_with_new_generation(self):
        old_lease = self.first.acquire("acct1", lease_seconds=5)
        self.assertIsNotNone(old_lease)

        self.clock.advance(5)
        new_lease = self.second.acquire("acct1")

        self.assertIsNotNone(new_lease)
        self.assertEqual(new_lease.generation, old_lease.generation + 1)
        self.assertNotEqual(new_lease.lease_token, old_lease.lease_token)
        self.assertFalse(self.first.is_current(old_lease))
        self.assertTrue(self.second.is_current(new_lease))

    def test_old_worker_cannot_release_new_worker_lease(self):
        old_lease = self.first.acquire("acct1", lease_seconds=5)
        self.clock.advance(5)
        new_lease = self.second.acquire("acct1")

        self.assertFalse(self.first.release(old_lease))
        self.assertTrue(self.second.is_current(new_lease))

    def test_release_allows_reacquisition_and_increments_generation(self):
        first_lease = self.first.acquire("acct1")
        self.assertTrue(self.first.release(first_lease))

        second_lease = self.second.acquire("acct1")
        self.assertIsNotNone(second_lease)
        self.assertEqual(second_lease.generation, first_lease.generation + 1)

    def test_release_is_idempotently_rejected(self):
        lease = self.first.acquire("acct1")
        self.assertTrue(self.first.release(lease))
        self.assertFalse(self.first.release(lease))
        self.assertFalse(self.first.is_current(lease))

    def test_renew_preserves_token_and_generation(self):
        lease = self.first.acquire("acct1", lease_seconds=5)
        self.clock.advance(2)

        renewed = self.first.renew(lease, lease_seconds=30)

        self.assertIsNotNone(renewed)
        self.assertEqual(renewed.lease_token, lease.lease_token)
        self.assertEqual(renewed.generation, lease.generation)
        self.assertEqual(renewed.lease_until, self.clock() + 30)
        self.assertTrue(self.first.is_current(renewed))

    def test_expired_lease_cannot_be_renewed(self):
        lease = self.first.acquire("acct1", lease_seconds=5)
        self.clock.advance(5)
        self.assertIsNone(self.first.renew(lease))

    def test_stale_generation_cannot_be_renewed(self):
        old_lease = self.first.acquire("acct1", lease_seconds=5)
        self.clock.advance(5)
        self.second.acquire("acct1")
        self.assertIsNone(self.first.renew(old_lease))

    def test_expiry_boundary_is_not_current(self):
        lease = self.first.acquire("acct1", lease_seconds=5)
        self.clock.advance(5)
        self.assertFalse(self.first.is_current(lease))

    def test_generation_survives_release_and_reacquire(self):
        first_lease = self.first.acquire("acct1")
        self.assertTrue(self.first.release(first_lease))
        second_lease = self.first.acquire("acct1")
        self.assertEqual(second_lease.generation, 2)

    def test_each_acquisition_has_unique_token(self):
        first_lease = self.first.acquire("acct1")
        self.first.release(first_lease)
        second_lease = self.first.acquire("acct1")
        self.assertNotEqual(first_lease.lease_token, second_lease.lease_token)

    def test_invalid_account_is_rejected(self):
        for account in ("", "acct0", "acct-1", "account1", "acct1/../x", None):
            with self.subTest(account=account):
                with self.assertRaises(ValueError):
                    self.first.acquire(account)

    def test_invalid_lease_duration_is_rejected(self):
        for duration in (0, 4, 301, -1, True, 5.5, "10"):
            with self.subTest(duration=duration):
                with self.assertRaises(ValueError):
                    self.first.acquire("acct1", lease_seconds=duration)

    def test_invalid_renew_duration_is_rejected(self):
        lease = self.first.acquire("acct1")
        for duration in (0, 4, 301, True, 5.5, "10"):
            with self.subTest(duration=duration):
                with self.assertRaises(ValueError):
                    self.first.renew(lease, lease_seconds=duration)

    def test_lease_table_has_one_row_per_account(self):
        self.first.acquire("acct1")
        self.first.acquire("acct2")
        with closing(self.connect()) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM chatgpt_reconcile_leases"
            ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_concurrent_acquisition_has_single_winner(self):
        barrier = threading.Barrier(2)
        results = []
        results_lock = threading.Lock()

        def acquire(service):
            barrier.wait()
            result = service.acquire("acct1")
            with results_lock:
                results.append(result)

        threads = [
            threading.Thread(target=acquire, args=(self.first,)),
            threading.Thread(target=acquire, args=(self.second,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sum(result is not None for result in results), 1)


if __name__ == "__main__":
    unittest.main()
