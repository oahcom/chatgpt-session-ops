"""Domain mixin: harvest_pacing_executor."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class HarvestPacingExecutorMixin:
    @staticmethod
    def _harvest_elapsed_seconds(
        row: Any, now: datetime | None = None
    ) -> float:
        """Return elapsed wall-clock seconds since submission."""
        keys = row.keys() if hasattr(row, "keys") else ()
        value = (
            (row["submitted_at"] if "submitted_at" in keys else None)
            or (row["created_at"] if "created_at" in keys else None)
        )
        if not value:
            return 0.0
        try:
            submitted = datetime.fromisoformat(
                str(value).replace("Z", "+00:00")
            )
            if submitted.tzinfo is None:
                submitted = submitted.replace(tzinfo=timezone.utc)
            current = now or datetime.now(timezone.utc)
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            return max(
                0.0,
                (current - submitted).total_seconds(),
            )
        except (TypeError, ValueError, OverflowError):
            return 0.0

    @staticmethod
    def _compute_harvest_backoff_seconds(
        attempts: int,
        elapsed_seconds: float,
        *,
        is_error: bool = False,
    ) -> float:
        """Adaptive polling: dense early probes, bounded later retries."""
        attempts = max(1, int(attempts))
        elapsed = max(0.0, float(elapsed_seconds))

        if elapsed < 60.0:
            early = (4.0, 5.0, 6.0, 7.0, 8.0, 10.0)
            delay = early[min(attempts - 1, len(early) - 1)]
        elif elapsed < 120.0:
            delay = min(14.0, 8.0 + (attempts - 6) * 0.5)
        elif elapsed < 180.0:
            delay = min(15.0, 10.0 + (attempts - 12) * 0.5)
        else:
            delay = min(20.0, 10.0 + (attempts - 18) * 0.5)

        if is_error:
            delay = min(25.0, delay + 5.0)

        return max(2.0, min(25.0 if is_error else 20.0, delay))

    def _record_harvest_rate_limit(
        self, account: str, retry_after: float | None = None
    ) -> tuple[float, float]:
        with self._harvest_rate_limit_lock:
            strikes = self._harvest_account_429_strikes.get(account, 0) + 1
            self._harvest_account_429_strikes[account] = strikes
            self._harvest_account_429_generations[account] = (
                self._harvest_account_429_generations.get(account, 0) + 1
            )
            cooldown_seconds = (60.0, 90.0, 120.0)[min(strikes - 1, 2)]
            try:
                retry_after_seconds = float(retry_after)
                if math.isfinite(retry_after_seconds):
                    cooldown_seconds = max(
                        cooldown_seconds,
                        min(180.0, max(0.0, retry_after_seconds)),
                    )
            except (TypeError, ValueError, OverflowError):
                pass
            cooldown_seconds += self._jitter_fn(0.0, 5.0)
            cooldown_until = time.time() + cooldown_seconds
            self._harvest_account_cooldowns[account] = cooldown_until
        # A concurrent harvest worker may have already written a shorter
        # exponential retry before this 429 was observed. Clamp durable due
        # times here as well, so a later observer cannot see a probe scheduled
        # inside the newly extended account cooldown.
        try:
            target = self._format_harvest_after(cooldown_until + self._jitter_fn(0.5, 3.0))
            with self._db_lock, self._connect() as conn:
                rows = conn.execute(
                    "SELECT job_id,harvest_after FROM chatgpt_jobs WHERE status='running' "
                    "AND operation='session.create' AND resolved_account=? AND phase='harvesting'",
                    (account,),
                ).fetchall()
                target_epoch = datetime.fromisoformat(target.replace("Z", "+00:00")).timestamp()
                for row in rows:
                    current = row["harvest_after"]
                    try:
                        current_epoch = datetime.fromisoformat(current.replace("Z", "+00:00")).timestamp() if current else 0.0
                    except (TypeError, ValueError, AttributeError):
                        current_epoch = 0.0
                    if current_epoch < target_epoch:
                        conn.execute("UPDATE chatgpt_jobs SET harvest_after=? WHERE job_id=? AND status='running'",
                                     (target, row["job_id"]))
                rows = conn.execute(
                    "SELECT job_id,next_probe_at "
                    "FROM chatgpt_job_reconciliations "
                    "WHERE account_id=? AND state IN ('pending','leased')",
                    (account,),
                ).fetchall()
                for row in rows:
                    current = row["next_probe_at"]
                    try:
                        current_epoch = (
                            datetime.fromisoformat(
                                current.replace("Z", "+00:00")
                            ).timestamp() if current else 0.0
                        )
                    except (TypeError, ValueError, AttributeError):
                        current_epoch = 0.0
                    if current_epoch < target_epoch:
                        conn.execute(
                            "UPDATE chatgpt_job_reconciliations "
                            "SET next_probe_at=?,updated_at=? "
                            "WHERE job_id=? AND state IN ('pending','leased')",
                            (target, _now(), row["job_id"]),
                        )
        except Exception:
            logger.exception("chatgpt_harvest_429_schedule_clamp_failed account=%s", account)
        self._persist_account_cooldown(account, cooldown_until)
        return cooldown_until, cooldown_seconds

    def _get_harvest_cooldown_until(self, account: str) -> float:
        lock = getattr(self, "_harvest_rate_limit_lock", None)
        cooldowns = getattr(self, "_harvest_account_cooldowns", None)
        mem_until = 0.0
        if lock is not None and cooldowns is not None:
            with lock:
                mem_until = float(cooldowns.get(account, 0.0) or 0.0)
        db_until = 0.0
        if account and hasattr(self, "_connect"):
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                        (account,),
                    ).fetchone()
                if row is not None and row["cooldown_until"]:
                    dt = self._parse_iso_utc(row["cooldown_until"])
                    if dt is not None:
                        db_until = dt.timestamp()
                        if db_until > mem_until and lock is not None and cooldowns is not None:
                            with lock:
                                if db_until > float(cooldowns.get(account, 0.0) or 0.0):
                                    cooldowns[account] = db_until
                                    generations = getattr(self, "_harvest_account_429_generations", None)
                                    if generations is not None:
                                        generations[account] = generations.get(account, 0) + 1
            except Exception as exc:
                if "no such table" in str(exc).lower():
                    db_until = 0.0
                else:
                    logger.warning(
                        "chatgpt_account_cooldown_read_failed account=%s exc=%s",
                        account,
                        type(exc).__name__,
                    )
                    db_until = time.time() + 5.0
        return max(mem_until, db_until)

    def _get_harvest_account_min_interval_seconds(self) -> float:
        raw = getattr(
            self,
            "_harvest_account_min_interval_seconds",
            os.getenv("SO_MCP_HARVEST_ACCOUNT_MIN_INTERVAL_SEC", "4.5"),
        )
        try:
            value = float(raw)
            if not math.isfinite(value):
                return 4.5
        except (TypeError, ValueError, OverflowError):
            return 4.5
        return max(0.0, min(value, 60.0))

    def _get_harvest_initial_delay_seconds(self) -> float:
        raw = getattr(
            self,
            "_harvest_initial_delay_seconds",
            os.getenv("SO_MCP_HARVEST_INITIAL_DELAY_SEC", "4.0"),
        )
        try:
            value = float(raw)
            if not math.isfinite(value):
                return 4.0
        except (TypeError, ValueError, OverflowError):
            return 4.0
        return max(0.0, min(value, 60.0))

    def _record_harvest_account_get(
        self, account: str, at_epoch: float | None = None
    ) -> float:
        ts = time.time() if at_epoch is None else float(at_epoch)
        with self._harvest_rate_limit_lock:
            prev = self._harvest_account_last_get.get(account, 0.0)
            if ts > prev:
                self._harvest_account_last_get[account] = ts
            return self._harvest_account_last_get[account]

    def _get_harvest_pacing_until(self, account: str) -> float:
        min_interval = self._get_harvest_account_min_interval_seconds()
        if min_interval <= 0.0:
            return 0.0
        with self._harvest_rate_limit_lock:
            last_get = self._harvest_account_last_get.get(account, 0.0)
        if last_get <= 0.0:
            return 0.0
        return last_get + min_interval

    def _get_harvest_get_lock(self, account: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._harvest_get_locks.get(account)
            if lock is None:
                lock = threading.Lock()
                self._harvest_get_locks[account] = lock
            return lock

    def _get_harvest_rate_limit_generation(self, account: str) -> int:
        with self._harvest_rate_limit_lock:
            return self._harvest_account_429_generations.get(account, 0)

    def _clear_harvest_rate_limit_strikes(
        self, account: str, expected_generation: int
    ) -> bool:
        with self._harvest_rate_limit_lock:
            if self._harvest_account_429_generations.get(account, 0) != expected_generation:
                return False
            self._harvest_account_429_strikes.pop(account, None)
            prev_cooldown = self._harvest_account_cooldowns.pop(
                account, None
            )
        self._persist_account_cooldown(
            account,
            None,
            expected_cooldown_until=prev_cooldown,
            expected_generation=expected_generation,
        )
        return True

    @staticmethod
    def _format_harvest_after(target_epoch: float) -> str:
        return datetime.fromtimestamp(
            math.ceil(target_epoch), tz=timezone.utc
        ).isoformat(timespec="seconds").replace("+00:00", "Z")

    def _get_harvest_executor(self) -> ThreadPoolExecutor | None:
        with self._lifecycle_lock:
            if self._closed:
                return None
            if self._harvest_executor is None:
                self._harvest_executor = ThreadPoolExecutor(
                    max_workers=min(8, max(2, int(self.max_workers))),
                    thread_name_prefix="chatgpt-harvest-worker",
                )
            return self._harvest_executor
