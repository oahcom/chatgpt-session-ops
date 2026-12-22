"""Bounded, persistent-first MCP event outbox dispatcher."""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any


class MCPEventDispatcher:
    """The sole outbound dispatcher; notifications only accelerate outbox scans."""

    GLOBAL_CONCURRENCY = 8

    def __init__(
        self,
        events_store: Any,
        *,
        authorize: Any = None,
        poll_seconds: float = 5.0,
        delivery_batch_size: int = 32,
        cleanup_interval_seconds: float = 3600,
        retention_seconds: int | None = None,
        consumer: Any = None,
        reconciler: Any = None,
        reconcile_interval_seconds: float | None = None,
    ) -> None:
        if not 0.05 <= float(poll_seconds) <= 60:
            raise ValueError("poll_seconds must be in 0.05..60")
        if (
            isinstance(delivery_batch_size, bool)
            or not isinstance(delivery_batch_size, int)
            or not 1 <= delivery_batch_size <= 128
        ):
            raise ValueError("delivery_batch_size must be in 1..128")
        if not 60 <= float(cleanup_interval_seconds) <= 86400:
            raise ValueError("cleanup_interval_seconds must be in 60..86400")
        if retention_seconds is not None and (
            isinstance(retention_seconds, bool)
            or not isinstance(retention_seconds, int)
            or not 86400 <= retention_seconds <= 365 * 24 * 60 * 60
        ):
            raise ValueError("retention_seconds must be in 1..365 days")
        if reconcile_interval_seconds is None:
            reconcile_interval_seconds = cleanup_interval_seconds
        if not 60 <= float(reconcile_interval_seconds) <= 86400:
            raise ValueError("reconcile_interval_seconds must be in 60..86400")

        self.events_store = events_store
        self.authorize = authorize
        self.consumer = consumer
        self.reconciler = reconciler
        self.poll_seconds = float(poll_seconds)
        self.delivery_batch_size = delivery_batch_size
        self.cleanup_interval_seconds = float(cleanup_interval_seconds)
        self.retention_seconds = retention_seconds
        self.reconcile_interval_seconds = float(reconcile_interval_seconds)
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None
        # A generation is a durable in-process hint: unlike Event.clear(),
        # it cannot erase a producer notification that races a scan/wait.
        self._wakeup_condition = threading.Condition()
        self._wakeup_generation = 0
        self._lock = threading.Lock()
        self._operation_lock = threading.Lock()
        self._metrics_lock = threading.Lock()
        self._metrics = {
            "start_count": 0,
            "stop_count": 0,
            "loop_count": 0,
            "last_loop_at": None,
            "last_delivery_at": None,
            "last_exception_category": None,
            "last_exception_at": None,
            "consecutive_errors": 0,
            "delivery_count": 0,
            "last_batch_size": 0,
            "consumed_count": 0,
            "reconciled_count": 0,
        }

    def _record_error(self, exc: BaseException) -> None:
        with self._metrics_lock:
            self._metrics["last_exception_category"] = type(exc).__name__
            self._metrics["last_exception_at"] = time.time()
            self._metrics["consecutive_errors"] += 1

    def _record_loop(
        self,
        delivered: int,
        had_error: bool,
        consumed: int = 0,
        reconciled: int = 0,
    ) -> None:
        now = time.time()
        with self._metrics_lock:
            self._metrics["loop_count"] += 1
            self._metrics["last_loop_at"] = now
            self._metrics["last_batch_size"] = delivered
            self._metrics["delivery_count"] += delivered
            self._metrics["consumed_count"] += consumed
            self._metrics["reconciled_count"] += reconciled
            if delivered:
                self._metrics["last_delivery_at"] = now
            if not had_error:
                self._metrics["consecutive_errors"] = 0

    def notify_dispatcher(self) -> None:
        """Record a post-commit wakeup without a clearable boolean race."""
        with self._wakeup_condition:
            self._wakeup_generation += 1
            self._wakeup_condition.notify_all()

    def health_snapshot(self) -> dict[str, Any]:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            with self._metrics_lock:
                snapshot = {"running": running, **dict(self._metrics)}
        metrics = getattr(self.events_store, "delivery_metrics_snapshot", None)
        if callable(metrics):
            try:
                snapshot.update(metrics())
            except Exception as exc:
                snapshot["metrics_error_category"] = type(exc).__name__
        return snapshot

    def _deliver_batch(
        self,
        executor: ThreadPoolExecutor,
        stop_event: threading.Event,
    ) -> tuple[int, bool]:
        delivered = 0
        had_error = False
        remaining = self.delivery_batch_size
        if remaining <= 0 or stop_event.is_set():
            return delivered, had_error
        try:
            probe_delivered = int(
                self.events_store.deliver_pending(
                    limit=1,
                    authorize=self.authorize,
                )
            )
        except Exception as exc:
            had_error = True
            self._record_error(exc)
            d = f" sqlite_errorcode={exc.sqlite_errorcode} sqlite_errorname={exc.sqlite_errorname}" if hasattr(exc, "sqlite_errorcode") else ""
            logging.error(
                "MCP webhook delivery failed; exception_category=%s%s",
                type(exc).__name__,
                d,
            )
            return delivered, had_error
        delivered += probe_delivered
        remaining -= 1
        last_claimed_fn = getattr(self.events_store, "last_delivery_claimed_count", None)
        raw_claimed = last_claimed_fn() if callable(last_claimed_fn) else None
        probe_claimed = probe_delivered if raw_claimed is None else int(raw_claimed)
        if probe_claimed == 0:
            return delivered, had_error
        while remaining > 0 and not stop_event.is_set():
            width = min(self.GLOBAL_CONCURRENCY, remaining)
            futures = [
                executor.submit(
                    self.events_store.deliver_pending,
                    limit=1,
                    authorize=self.authorize,
                )
                for _ in range(width)
            ]
            wave_delivered = 0
            for future in futures:
                try:
                    wave_delivered += int(future.result())
                except Exception as exc:
                    had_error = True
                    self._record_error(exc)
                    d = f" sqlite_errorcode={exc.sqlite_errorcode} sqlite_errorname={exc.sqlite_errorname}" if hasattr(exc, "sqlite_errorcode") else ""
                    logging.error("MCP webhook delivery failed; exception_category=%s%s", type(exc).__name__, d)
            delivered += wave_delivered
            remaining -= width
            if wave_delivered == 0:
                break
        return delivered, had_error

    def _run_cleanup_step(
        self, stop_event: threading.Event, last_cleanup: float
    ) -> tuple[float, bool, bool]:
        now = time.monotonic()
        if now - last_cleanup < self.cleanup_interval_seconds:
            return last_cleanup, False, False
        try:
            with self._operation_lock:
                if stop_event.is_set():
                    return last_cleanup, False, True
                if self.retention_seconds is None:
                    cleanup_stats = self.events_store.cleanup_expired()
                else:
                    cleanup_stats = self.events_store.cleanup_expired(
                        retention_seconds=self.retention_seconds
                    )
            if isinstance(cleanup_stats, dict):
                counts = tuple(
                    int(cleanup_stats.get(k, 0) or 0)
                    for k in ("expired_subscriptions", "deleted_deliveries", "deleted_events", "deleted_subscriptions", "deleted_verifications")
                )
                if any(counts):
                    logging.info(
                        "MCP event retention cleanup: expired_subscriptions=%d deleted_deliveries=%d deleted_events=%d deleted_subscriptions=%d deleted_verifications=%d",
                        *counts,
                    )
        except Exception as exc:
            self._record_error(exc)
            logging.error(
                "MCP event retention cleanup failed; exception_category=%s",
                type(exc).__name__,
            )
            backoff_cleanup = now - self.cleanup_interval_seconds + min(
                60.0, self.cleanup_interval_seconds
            )
            return backoff_cleanup, True, False
        return now, False, False

    def _run_delivery_step(
        self, executor: ThreadPoolExecutor, stop_event: threading.Event
    ) -> tuple[int, bool, bool]:
        try:
            with self._operation_lock:
                if stop_event.is_set():
                    return 0, False, True
                delivered, delivery_error = self._deliver_batch(executor, stop_event)
                return delivered, delivery_error, False
        except Exception as exc:
            self._record_error(exc)
            logging.error(
                "MCP webhook delivery loop failed; exception_category=%s",
                type(exc).__name__,
            )
            return 0, True, False

    def _run_consumer_step(self, stop_event: threading.Event) -> tuple[int, bool]:
        if self.consumer is None or stop_event.is_set():
            return 0, False
        try:
            return int(self.consumer()), False
        except Exception as exc:
            self._record_error(exc)
            logging.error(
                "MCP WorkItem event consumption failed; exception_category=%s",
                type(exc).__name__,
            )
            return 0, True

    def _run_reconcile_step(
        self, stop_event: threading.Event, last_reconcile: float
    ) -> tuple[int, float, bool]:
        now = time.monotonic()
        if (
            self.reconciler is None
            or stop_event.is_set()
            or now - last_reconcile < self.reconcile_interval_seconds
        ):
            return 0, last_reconcile, False
        try:
            return int(self.reconciler()), now, False
        except Exception as exc:
            self._record_error(exc)
            logging.error(
                "MCP GET-only Job reconciliation failed; exception_category=%s",
                type(exc).__name__,
            )
            backoff_reconcile = now - self.reconcile_interval_seconds + min(
                60.0, self.reconcile_interval_seconds
            )
            return 0, backoff_reconcile, True

    def _wait_for_next_scan(self, observed_generation: int) -> int:
        with self._wakeup_condition:
            current_generation = self._wakeup_generation
            if current_generation != observed_generation:
                # A commit was announced during/after this scan.
                # Consume the generation and immediately rescan.
                return current_generation
            # Condition.wait atomically releases the lock. A
            # producer cannot notify in a gap between predicate
            # check and actually entering the wait.
            self._wakeup_condition.wait(self.poll_seconds)
            return self._wakeup_generation

    def _run(self, stop_event: threading.Event) -> None:
        last_cleanup = float("-inf")
        last_reconcile = float("-inf")
        set_wakeup = getattr(self.events_store, "set_dispatcher_wakeup", None)
        if callable(set_wakeup):
            set_wakeup(self.notify_dispatcher)
        observed_generation = 0
        with ThreadPoolExecutor(
            max_workers=self.GLOBAL_CONCURRENCY,
            thread_name_prefix="mcp-event-delivery",
        ) as executor:
            while not stop_event.is_set():
                last_cleanup, had_error, stopped = self._run_cleanup_step(
                    stop_event, last_cleanup
                )
                if stopped or stop_event.is_set():
                    break
                delivered, delivery_error, stopped = self._run_delivery_step(
                    executor, stop_event
                )
                if stopped:
                    break
                had_error = had_error or delivery_error
                consumed, consume_error = self._run_consumer_step(stop_event)
                had_error = had_error or consume_error
                reconciled, last_reconcile, reconcile_error = self._run_reconcile_step(
                    stop_event, last_reconcile
                )
                had_error = had_error or reconcile_error
                self._record_loop(delivered, had_error, consumed, reconciled)
                if (
                    delivered == 0
                    and consumed == 0
                    and reconciled == 0
                    and not stop_event.is_set()
                ):
                    observed_generation = self._wait_for_next_scan(observed_generation)

        if callable(set_wakeup):
            set_wakeup(None)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            stop_event = threading.Event()
            thread = threading.Thread(
                target=self._run,
                args=(stop_event,),
                name="mcp-events",
                daemon=False,
            )
            self._stop_event = stop_event
            self._thread = thread
            thread.start()
            with self._metrics_lock:
                self._metrics["start_count"] += 1

    def stop(self) -> None:
        with self._lock:
            stop_event, thread = self._stop_event, self._thread
            if stop_event is not None:
                stop_event.set()
                self.notify_dispatcher()
                if not self._operation_lock.acquire(timeout=30):
                    raise TimeoutError(
                        "MCP event dispatcher did not leave its in-flight operation"
                    )
                self._operation_lock.release()
                with self._metrics_lock:
                    self._metrics["stop_count"] += 1
            if thread is not None and thread.is_alive():
                thread.join(timeout=30)
                if thread.is_alive():
                    raise RuntimeError("MCP event dispatcher thread did not terminate")
            if self._thread is thread:
                self._thread = None
                self._stop_event = None
