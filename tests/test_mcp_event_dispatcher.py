import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.mcp_event_dispatcher import MCPEventDispatcher


class Store:
    def __init__(self):
        self.cleanup_calls = 0
        self.delivery_calls = []
        self.delivered = threading.Event()

    def cleanup_expired(self):
        self.cleanup_calls += 1
        raise RuntimeError("temporary sqlite maintenance failure")

    def deliver_pending(self, *, limit, authorize=None):
        self.delivery_calls.append((limit, authorize))
        self.delivered.set()
        return 0


class MCPEventDispatcherTests(unittest.TestCase):
    def test_default_batch_and_global_concurrency_are_bounded(self):
        class ConcurrentStore:
            def __init__(self):
                self.active = self.maximum = self.completed = 0
                self.lock = threading.Lock()
                self.finished = threading.Event()

            def cleanup_expired(self):
                return {}

            def deliver_pending(self, *, limit, authorize=None):
                self.asserted_limit = limit
                with self.lock:
                    if self.completed >= 32:
                        self.finished.set()
                        return 0
                    self.active += 1
                    self.maximum = max(self.maximum, self.active)
                time.sleep(0.01)
                with self.lock:
                    self.completed += 1
                    self.active -= 1
                    if self.completed >= 32:
                        self.finished.set()
                return 1

        store = ConcurrentStore()
        dispatcher = MCPEventDispatcher(store, cleanup_interval_seconds=3600)
        self.assertEqual(dispatcher.delivery_batch_size, 32)
        self.assertEqual(dispatcher.poll_seconds, 5.0)
        dispatcher.start()
        try:
            self.assertTrue(store.finished.wait(3))
            self.assertGreater(store.maximum, 1)
            self.assertLessEqual(store.maximum, 8)
            self.assertEqual(store.completed, 32)
        finally:
            dispatcher.stop()

    def test_batch_upper_bound_is_128(self):
        with self.assertRaises(ValueError):
            MCPEventDispatcher(Store(), delivery_batch_size=129)
        self.assertEqual(MCPEventDispatcher(Store(), delivery_batch_size=128).delivery_batch_size, 128)

    def test_wakeup_hint_triggers_immediate_scan(self):
        class WakeStore(Store):
            def set_dispatcher_wakeup(self, callback):
                self.wakeup = callback

        store = WakeStore()
        dispatcher = MCPEventDispatcher(store, poll_seconds=5, cleanup_interval_seconds=3600)
        dispatcher.start()
        try:
            deadline = time.monotonic() + 1
            while not hasattr(store, "wakeup") and time.monotonic() < deadline:
                time.sleep(0.005)
            before = len(store.delivery_calls)
            store.wakeup()
            deadline = time.monotonic() + 1
            while len(store.delivery_calls) == before and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertGreater(len(store.delivery_calls), before)
        finally:
            dispatcher.stop()

    def test_condition_generation_closes_scan_to_wait_notification_race(self):
        """A commit+notify at the wait boundary must cause an immediate rescan."""
        about_to_wait = threading.Event()
        allow_wait = threading.Event()
        producer_started = threading.Event()
        second_scan = threading.Event()

        class GatedCondition(threading.Condition):
            def wait(self, timeout=None):
                # Dispatcher owns the condition lock after checking the
                # generation predicate but before Condition.wait releases it.
                about_to_wait.set()
                if not allow_wait.wait(2):
                    raise AssertionError("test did not release condition wait gate")
                return super().wait(timeout)

        class TransactionalStore(Store):
            def __init__(self):
                super().__init__()
                self.wakeup = None
                self.calls = 0
                self.persisted = False

            def set_dispatcher_wakeup(self, callback):
                self.wakeup = callback

            def deliver_pending(self, *, limit, authorize=None):
                self.calls += 1
                if self.calls == 1:
                    return 0
                if self.persisted:
                    second_scan.set()
                    self.persisted = False
                    return 1
                return 0

            def commit_then_notify(self):
                # Model durable visibility before invoking the post-commit hook.
                self.persisted = True
                self.wakeup()

        store = TransactionalStore()
        dispatcher = MCPEventDispatcher(
            store, poll_seconds=5, delivery_batch_size=1,
            cleanup_interval_seconds=3600,
        )
        dispatcher._wakeup_condition = GatedCondition()
        dispatcher.start()
        try:
            self.assertTrue(about_to_wait.wait(1), "dispatcher did not reach wait boundary")

            def producer():
                producer_started.set()
                store.commit_then_notify()

            producer_thread = threading.Thread(target=producer)
            producer_thread.start()
            self.assertTrue(producer_started.wait(1))
            # Condition.wait atomically releases the lock; producer can then
            # increment generation and notify without a check/wait gap.
            allow_wait.set()
            self.assertTrue(second_scan.wait(1), "committed event was not scanned immediately")
            producer_thread.join(timeout=1)
            self.assertFalse(producer_thread.is_alive())
            self.assertGreaterEqual(store.calls, 2)
        finally:
            allow_wait.set()
            dispatcher.stop()

    def test_lost_wakeup_recovers_on_periodic_scan(self):
        class DelayedStore(Store):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def deliver_pending(self, *, limit, authorize=None):
                self.calls += 1
                if self.calls >= 2:
                    self.delivered.set()
                return 0

        store = DelayedStore()
        dispatcher = MCPEventDispatcher(store, poll_seconds=0.05, cleanup_interval_seconds=3600)
        dispatcher.start()
        try:
            self.assertTrue(store.delivered.wait(1))
            self.assertGreaterEqual(store.calls, 2)
        finally:
            dispatcher.stop()

    def test_dispatcher_logs_exception_categories_without_callback_urls(self):
        sensitive_url = "https://events.example.test/callback/opaque-secret-token"

        class FailingStore:
            def __init__(self):
                self.delivery_calls = 0
                self.lock = threading.Lock()

            def cleanup_expired(self):
                raise RuntimeError(sensitive_url)

            def deliver_pending(self, *, limit, authorize=None):
                with self.lock:
                    self.delivery_calls += 1
                    first = self.delivery_calls == 1
                if first:
                    raise OSError(sensitive_url)
                return 0

        class OneIterationStopEvent:
            def __init__(self):
                self.calls = 0

            def is_set(self):
                self.calls += 1
                return self.calls > 5

            def wait(self, _timeout):
                return None

        dispatcher = MCPEventDispatcher(FailingStore(), poll_seconds=0.05)
        with patch("src.session_ops.mcp_event_dispatcher.logging.error") as log_error:
            dispatcher._run(OneIterationStopEvent())

        self.assertEqual(log_error.call_count, 2)
        rendered = " ".join(str(call.args) for call in log_error.call_args_list)
        self.assertIn("RuntimeError", rendered)
        self.assertIn("OSError", rendered)
        self.assertNotIn(sensitive_url, rendered)
        snapshot = dispatcher.health_snapshot()
        self.assertEqual(snapshot["last_exception_category"], "OSError")
        self.assertEqual(snapshot["consecutive_errors"], 2)

    def test_single_dispatcher_delivers_local_events_without_collector(self):
        store = Store()
        authorize = lambda **_kwargs: True
        dispatcher = MCPEventDispatcher(
            store,
            authorize=authorize,
            poll_seconds=0.05,
            delivery_batch_size=1,
            cleanup_interval_seconds=60,
        )
        # Simulate a freshly booted host whose monotonic uptime is below the
        # configured cleanup interval. The first cleanup must not depend on
        # the host's uptime.
        fake_time = SimpleNamespace(monotonic=lambda: 1.0, time=time.time)
        with patch("src.session_ops.mcp_event_dispatcher.time", fake_time):
            dispatcher.start()
            try:
                self.assertTrue(store.delivered.wait(1))
                self.assertEqual(dispatcher._thread.name, "mcp-events")
                self.assertFalse(dispatcher._thread.daemon)
                self.assertEqual(store.cleanup_calls, 1)
                self.assertEqual(store.delivery_calls[0], (1, authorize))
            finally:
                dispatcher.stop()
        self.assertIsNone(dispatcher._thread)

    def test_start_is_idempotent_and_stop_joins_the_only_thread(self):
        store = Store()
        dispatcher = MCPEventDispatcher(store, poll_seconds=0.05)
        dispatcher.start()
        first_thread = dispatcher._thread
        dispatcher.start()
        self.assertIs(dispatcher._thread, first_thread)
        dispatcher.stop()
        self.assertFalse(first_thread.is_alive())
        self.assertIsNone(dispatcher._thread)

    def test_concurrent_start_cannot_be_orphaned_by_previous_stop(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingStore(Store):
            def deliver_pending(self, *, limit, authorize=None):
                entered.set()
                release.wait(timeout=2)
                return 0

        dispatcher = MCPEventDispatcher(BlockingStore(), poll_seconds=0.05)
        dispatcher.start()
        first_thread = dispatcher._thread
        self.assertTrue(entered.wait(1))

        stopper = threading.Thread(target=dispatcher.stop)
        starter = threading.Thread(target=dispatcher.start)
        stopper.start()
        self.assertTrue(dispatcher._stop_event.wait(1))
        starter.start()
        self.assertTrue(starter.is_alive(), "start must wait for stop/join to finish")

        release.set()
        stopper.join(timeout=2)
        starter.join(timeout=2)
        self.assertFalse(stopper.is_alive())
        self.assertFalse(starter.is_alive())
        second_thread = dispatcher._thread
        self.assertIsNotNone(second_thread)
        self.assertIsNot(first_thread, second_thread)
        self.assertTrue(second_thread.is_alive())

        dispatcher.stop()
        self.assertFalse(second_thread.is_alive())
        self.assertIsNone(dispatcher._thread)

    def test_stop_fails_closed_when_inflight_operation_does_not_finish(self):
        class BusyLock:
            def acquire(self, timeout=None):
                return False
            def release(self):
                raise AssertionError("release must not be called")

        class LiveThread:
            def is_alive(self):
                return True
            def join(self, timeout=None):
                raise AssertionError("join must not run while operation lock is busy")

        dispatcher = MCPEventDispatcher(Store())
        dispatcher._operation_lock = BusyLock()
        dispatcher._stop_event = threading.Event()
        dispatcher._thread = LiveThread()
        with self.assertRaises(TimeoutError):
            dispatcher.stop()

    def test_stop_fails_if_thread_remains_alive_after_join(self):
        class AvailableLock:
            def acquire(self, timeout=None):
                return True
            def release(self):
                return None

        class StuckThread:
            def is_alive(self):
                return True
            def join(self, timeout=None):
                return None

        dispatcher = MCPEventDispatcher(Store())
        dispatcher._operation_lock = AvailableLock()
        dispatcher._stop_event = threading.Event()
        dispatcher._thread = StuckThread()
        with self.assertRaises(RuntimeError):
            dispatcher.stop()
