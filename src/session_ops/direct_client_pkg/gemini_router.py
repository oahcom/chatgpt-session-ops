"""Multi-node Gemini bridge router with per-node semaphores, health probe, and circuit breaker."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .gemini_config import (
    GeminiNodeConfig,
    GeminiRuntimeConfig,
    LOCAL_VM43_BRIDGE_PORT,
)
from .gemini_transport import (
    GeminiBridgeError,
    GeminiBridgeResult,
    InterruptibleHTTPClient,
)

logger = logging.getLogger("so-mcp")


class GeminiExhaustedPreSubmit(RuntimeError):
    """All Gemini nodes failed or were unavailable strictly before remote submission."""

    def __init__(self, message: str, *, error_code: str = "GEMINI_NO_HEALTHY_NODES", retry_after: float = 10.0) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after


def read_mem_available_mb() -> int | None:
    """Read Linux /proc/meminfo MemAvailable in MiB; returns None on non-Linux."""
    if os.name != "posix" or not os.path.isfile("/proc/meminfo"):
        return None
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) // 1024
    except (OSError, ValueError):
        return None
    return None


@dataclass
class GeminiNodeState:
    config: GeminiNodeConfig
    semaphore: threading.BoundedSemaphore
    lock: threading.Lock = field(default_factory=threading.Lock)
    in_flight: int = 0
    cb_state: str = "CLOSED"  # CLOSED | OPEN | HALF_OPEN
    consecutive_failures: int = 0
    open_until: float = 0.0
    cooldown_multiplier: int = 1
    half_open_in_flight: bool = False
    healthy: bool = True
    remote_idle_clients: int = 1
    host_constrained: bool = False
    avg_latency_ms: float = 1000.0
    last_probe_at: float = 0.0

    def available_permits(self) -> int:
        with self.lock:
            return max(0, self.config.max_concurrency - self.in_flight)

    def can_accept_now(self, now: float) -> tuple[bool, bool]:
        """Return (allowed, is_half_open_probe)."""
        with self.lock:
            if self.cb_state == "CLOSED":
                return True, False
            if self.cb_state == "OPEN":
                if now < self.open_until:
                    return False, False
                self.cb_state = "HALF_OPEN"
                self.half_open_in_flight = True
                return True, True
            # HALF_OPEN: allow only one probe at a time
            if not self.half_open_in_flight:
                self.half_open_in_flight = True
                return True, True
            return False, False

    def record_success(self, latency_ms: int) -> None:
        with self.lock:
            self.cb_state = "CLOSED"
            self.consecutive_failures = 0
            self.open_until = 0.0
            self.cooldown_multiplier = 1
            self.half_open_in_flight = False
            self.healthy = True
            self.avg_latency_ms = 0.7 * self.avg_latency_ms + 0.3 * max(1.0, float(latency_ms))

    def record_failure(self, *, now: float, threshold: int, base_cooldown_sec: float) -> None:
        with self.lock:
            if self.cb_state == "OPEN" and now < self.open_until:
                return
            was_half_open = self.cb_state == "HALF_OPEN"
            self.half_open_in_flight = False
            self.consecutive_failures += 1
            if was_half_open or self.consecutive_failures >= threshold:
                self.cb_state = "OPEN"
                cooldown = min(300.0, base_cooldown_sec * self.cooldown_multiplier)
                self.open_until = now + cooldown
                self.cooldown_multiplier = min(8, self.cooldown_multiplier * 2)
                self.healthy = False
                logger.warning(
                    "gemini_node_circuit_open node=%s cooldown_sec=%.1f failures=%d",
                    self.config.url,
                    cooldown,
                    self.consecutive_failures,
                )

    def release_half_open_without_result(self) -> None:
        with self.lock:
            if self.cb_state == "HALF_OPEN":
                self.half_open_in_flight = False


class GeminiRouter:
    """Multi-node Gemini router with bounded semaphores, health probe, and failover."""

    def __init__(
        self,
        config: GeminiRuntimeConfig,
        *,
        shutdown_event: threading.Event,
        transport: InterruptibleHTTPClient | None = None,
        mem_available_fn: Callable[[], int | None] = read_mem_available_mb,
        start_probe_thread: bool = True,
    ) -> None:
        self.config = config
        self._shutdown_event = shutdown_event
        self.transport = transport or InterruptibleHTTPClient(
            shutdown_event=shutdown_event,
            max_reply_bytes=config.max_reply_bytes,
            bridge_token=config.bridge_token,
            forbidden_port=config.forbidden_port,
        )
        self._mem_available_fn = mem_available_fn
        self._slot_cond = threading.Condition()
        self._nodes: list[GeminiNodeState] = [
            GeminiNodeState(
                config=node,
                semaphore=threading.BoundedSemaphore(node.max_concurrency),
            )
            for node in config.nodes
        ]
        self._probe_thread: threading.Thread | None = None
        if start_probe_thread and self._nodes:
            self._probe_thread = threading.Thread(
                target=self._health_probe_loop,
                name="gemini-health-probe",
                daemon=True,
            )
            self._probe_thread.start()

    def stop(self, *, wait_timeout: float = 5.0) -> None:
        self._shutdown_event.set()
        self.transport.close_active_sockets()
        with self._slot_cond:
            self._slot_cond.notify_all()
        if self._probe_thread is not None and self._probe_thread.is_alive():
            self._probe_thread.join(timeout=max(0.1, wait_timeout))

    def _health_probe_loop(self) -> None:
        while not self._shutdown_event.is_set():
            for node in self._nodes:
                if self._shutdown_event.is_set():
                    return
                self._probe_one(node)
            self._shutdown_event.wait(timeout=self.config.health_interval_sec)

    def _probe_one(self, node: GeminiNodeState) -> None:
        now = time.monotonic()
        try:
            payload = self.transport.probe_health(
                node.config, timeout_sec=self.config.health_timeout_sec
            )
            ok = payload.get("ok") is not False
            idle = int(payload.get("idleClients") or payload.get("liveClients") or 0)
            constrained = bool(payload.get("hostConstrained") or payload.get("overloaded"))
            with node.lock:
                node.last_probe_at = now
                node.remote_idle_clients = max(0, idle)
                node.host_constrained = constrained
                if ok and not constrained:
                    node.healthy = True
                    if node.cb_state == "OPEN" and now >= node.open_until:
                        node.cb_state = "HALF_OPEN"
                        node.half_open_in_flight = False
                elif not ok:
                    pass
            if not ok or constrained:
                node.record_failure(
                    now=now,
                    threshold=self.config.cb_failure_threshold,
                    base_cooldown_sec=self.config.cb_cooldown_sec,
                )
        except GeminiBridgeError as exc:
            if exc.interrupted:
                return
            node.record_failure(
                now=now,
                threshold=self.config.cb_failure_threshold,
                base_cooldown_sec=self.config.cb_cooldown_sec,
            )

    def _is_local_node_memory_constrained(self, node: GeminiNodeState) -> bool:
        if node.config.port != LOCAL_VM43_BRIDGE_PORT:
            return False
        avail = self._mem_available_fn()
        if avail is None:
            return False
        if avail < self.config.local_min_free_mb:
            logger.warning(
                "gemini_local_node_skipped_low_mem node=%s mem_available_mb=%d min_free_mb=%d",
                node.config.url,
                avail,
                self.config.local_min_free_mb,
            )
            return True
        return False

    def _try_acquire_candidate(
        self, excluded_urls: set[str]
    ) -> tuple[GeminiNodeState | None, bool, bool]:
        """Try to acquire a semaphore slot on the best eligible node.

        Returns (node, is_half_open_probe, any_eligible_exists).
        """
        now = time.monotonic()
        eligible: list[GeminiNodeState] = []
        for node in self._nodes:
            if node.config.url in excluded_urls:
                continue
            if self._is_local_node_memory_constrained(node):
                continue
            with node.lock:
                is_open = node.cb_state == "OPEN" and now < node.open_until
                is_half_open_busy = node.cb_state == "HALF_OPEN" and node.half_open_in_flight
            if is_open or is_half_open_busy:
                continue
            eligible.append(node)

        if not eligible:
            return None, False, False

        # Filter host_constrained only if non-constrained alternatives exist.
        non_constrained = [n for n in eligible if not n.host_constrained]
        pool = non_constrained or eligible

        def _sort_key(n: GeminiNodeState) -> tuple[int, int, int, float]:
            return (
                -n.config.priority,
                0 if n.available_permits() > 0 else 1,
                -n.remote_idle_clients,
                n.avg_latency_ms,
            )

        pool.sort(key=_sort_key)
        for node in pool:
            allowed, is_probe = node.can_accept_now(now)
            if not allowed:
                continue
            if node.semaphore.acquire(blocking=False):
                with node.lock:
                    node.in_flight += 1
                return node, is_probe, True
            if is_probe:
                node.release_half_open_without_result()
        return None, False, True

    def _release_node_slot(self, node: GeminiNodeState) -> None:
        with node.lock:
            node.in_flight = max(0, node.in_flight - 1)
        node.semaphore.release()
        with self._slot_cond:
            self._slot_cond.notify_all()

    def dispatch(
        self,
        *,
        prompt: str,
        routing_policy: str,
        on_attempt_prepared: Callable[[str, int], str] | None = None,
        on_before_post: Callable[[str], None] | None = None,
        on_attempt_pre_submit_error: Callable[[str, GeminiBridgeError, int], None] | None = None,
        on_attempt_outcome_unknown: Callable[[str, GeminiBridgeError, int], None] | None = None,
    ) -> tuple[GeminiBridgeResult, str, str | None]:
        """Dispatch a prompt across configured Gemini nodes with preSubmit-only failover.

        Returns (GeminiBridgeResult, node_url, receipt_id).
        Raises GeminiExhaustedPreSubmit when all nodes fail strictly before submission,
        or GeminiBridgeError(pre_submit=False) when outcome is unknown.
        """
        if not self._nodes:
            raise GeminiExhaustedPreSubmit(
                "no Gemini bridge nodes configured",
                error_code="GEMINI_NO_NODES_CONFIGURED",
            )
        wait_budget = (
            min(self.config.queue_wait_timeout_sec, self.config.fallback_wait_sec)
            if routing_policy == "gemini_first"
            else self.config.queue_wait_timeout_sec
        )
        wait_deadline = time.monotonic() + wait_budget
        excluded_urls: set[str] = set()
        attempt_seq = 0
        last_error: GeminiBridgeError | None = None

        while True:
            if self._shutdown_event.is_set():
                raise GeminiBridgeError(
                    "worker shutting down while waiting for Gemini slot",
                    error_code="WORKER_INTERRUPTED",
                    pre_submit=True,
                    retryable=True,
                    interrupted=True,
                )
            node, is_probe, any_eligible = self._try_acquire_candidate(excluded_urls)
            if node is None:
                if not any_eligible:
                    msg = str(last_error) if last_error else "all Gemini nodes are open or unavailable"
                    raise GeminiExhaustedPreSubmit(
                        msg,
                        error_code=last_error.error_code if last_error else "GEMINI_ALL_NODES_UNAVAILABLE",
                    )
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0:
                    raise GeminiExhaustedPreSubmit(
                        f"timed out waiting {wait_budget:.1f}s for Gemini node capacity",
                        error_code="GEMINI_QUEUE_WAIT_TIMEOUT",
                    )
                with self._slot_cond:
                    self._slot_cond.wait(timeout=min(0.25, remaining))
                continue

            attempt_seq += 1
            receipt_id: str | None = None
            probe_settled = False
            t0 = time.monotonic()
            try:
                receipt_id = (
                    on_attempt_prepared(node.config.url, attempt_seq)
                    if on_attempt_prepared is not None
                    else None
                )
                result = self.transport.send_prompt(
                    node.config,
                    prompt=prompt,
                    connect_timeout_sec=self.config.connect_timeout_sec,
                    first_byte_timeout_sec=self.config.first_byte_timeout_sec,
                    total_timeout_sec=self.config.total_timeout_sec,
                    on_before_post=(
                        (lambda rid=receipt_id: on_before_post(rid))
                        if (on_before_post is not None and receipt_id is not None)
                        else None
                    ),
                )
                node.record_success(result.latency_ms)
                probe_settled = True
                return result, node.config.url, receipt_id
            except GeminiBridgeError as exc:
                latency_ms = int((time.monotonic() - t0) * 1000)
                if exc.interrupted and exc.pre_submit:
                    if on_attempt_pre_submit_error is not None and receipt_id is not None:
                        on_attempt_pre_submit_error(receipt_id, exc, latency_ms)
                    raise
                if exc.pre_submit:
                    node.record_failure(
                        now=time.monotonic(),
                        threshold=self.config.cb_failure_threshold,
                        base_cooldown_sec=self.config.cb_cooldown_sec,
                    )
                    probe_settled = True
                    if on_attempt_pre_submit_error is not None and receipt_id is not None:
                        on_attempt_pre_submit_error(receipt_id, exc, latency_ms)
                    excluded_urls.add(node.config.url)
                    last_error = exc
                    continue
                # pre_submit=False: remote side effect may have occurred. Never failover.
                # Still record node failure (unless locally interrupted by SIGTERM)
                # so half-open blackholes re-open the circuit instead of hammering it.
                if not exc.interrupted:
                    node.record_failure(
                        now=time.monotonic(),
                        threshold=self.config.cb_failure_threshold,
                        base_cooldown_sec=self.config.cb_cooldown_sec,
                    )
                    probe_settled = True
                if on_attempt_outcome_unknown is not None and receipt_id is not None:
                    on_attempt_outcome_unknown(receipt_id, exc, latency_ms)
                raise
            finally:
                if is_probe and not probe_settled:
                    node.release_half_open_without_result()
                self._release_node_slot(node)
