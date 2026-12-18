"""Domain mixin: harvest_pacing_executor."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class HarvestPacingExecutorMixin:
    def _ensure_harvest_rate_limit_state(self) -> None:
        """Initialize rate-limit state lazily for real clients and lightweight test stubs."""
        lock = getattr(self, "_harvest_rate_limit_lock", None)
        if lock is None:
            lock = threading.RLock()
            setattr(self, "_harvest_rate_limit_lock", lock)
        with lock:
            for name in (
                "_harvest_account_429_strikes",
                "_harvest_account_429_generations",
                "_harvest_account_cooldowns",
                "_harvest_account_clean_streaks",
                "_harvest_account_last_429",
                "_harvest_account_last_get",
                "_submit_account_cooldowns",
                "_harvest_job_cooldown_seconds",
            ):
                if getattr(self, name, None) is None:
                    setattr(self, name, {})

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
            return max(0.0, (current - submitted).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0

    @staticmethod
    def _compute_harvest_backoff_seconds(
        attempts: int,
        elapsed_seconds: float,
        *,
        is_error: bool = False,
        strikes: int = 0,
    ) -> float:
        """Adaptive polling with a bounded penalty for account-level 429 history."""
        attempts = max(1, int(attempts))
        elapsed = max(0.0, float(elapsed_seconds))
        strikes = max(0, int(strikes))

        if elapsed < 60.0:
            early = (4.0, 5.0, 6.0, 7.0, 8.0, 10.0)
            delay = early[min(attempts - 1, len(early) - 1)]
        elif elapsed < 120.0:
            delay = min(14.0, 8.0 + max(0, attempts - 6) * 0.5)
        elif elapsed < 180.0:
            delay = min(30.0, 14.0 + max(0, attempts - 10) * 1.5)
        else:
            delay = min(45.0, 20.0 + max(0, attempts - 14) * 2.0)

        if strikes:
            delay *= 1.0 + 0.5 * min(strikes, 2)

        if is_error:
            error_cap = 25.0 if elapsed < 120.0 and strikes == 0 else 50.0
            delay = min(error_cap, delay + 5.0)
            return max(2.0, min(error_cap, delay))

        return max(2.0, min(45.0, delay))

    def _get_harvest_rate_limit_strikes(self, account: str) -> int:
        self._ensure_harvest_rate_limit_state()
        with self._harvest_rate_limit_lock:
            return max(
                0,
                int(self._harvest_account_429_strikes.get(account, 0) or 0),
            )

    def _get_effective_harvest_min_interval_seconds(self, account: str) -> float:
        base = self._get_harvest_account_min_interval_seconds()
        strikes = self._get_harvest_rate_limit_strikes(account)
        if strikes <= 0:
            return min(60.0, base)
        return min(60.0, base * (2 ** min(strikes, 3)))

    def _get_harvest_429_max_compensation_seconds(self, max_seconds: float) -> float:
        raw = getattr(
            self,
            "_harvest_429_max_compensation_seconds",
            os.getenv("SO_MCP_HARVEST_429_MAX_COMPENSATION_SEC", ""),
        )
        default_cap = min(max(1.0, float(max_seconds)), 1800.0)
        if raw is None or str(raw).strip() == "":
            return default_cap
        try:
            value = float(raw)
            if not math.isfinite(value):
                return default_cap
        except (TypeError, ValueError, OverflowError):
            return default_cap
        return max(0.0, min(value, 3600.0))

    def _record_harvest_job_cooldown_wait(
        self,
        job_id: str,
        *,
        cooldown_until: float,
        duration_seconds: float,
    ) -> float:
        self._ensure_harvest_rate_limit_state()
        if not job_id or not math.isfinite(cooldown_until) or not math.isfinite(duration_seconds):
            return 0.0
        now = time.time()
        started_at = min(now, float(cooldown_until))
        with self._harvest_rate_limit_lock:
            completed, active_start, active_until = self._harvest_job_cooldown_seconds.get(
                job_id, (0.0, 0.0, 0.0)
            )
            if active_until > 0.0 and now >= active_until:
                completed += max(0.0, active_until - active_start)
                active_start, active_until = 0.0, 0.0
            if float(cooldown_until) <= active_until:
                return completed + (
                    max(0.0, min(now, active_until) - active_start)
                    if active_until > 0.0
                    else 0.0
                )
            if active_until > 0.0:
                active_until = float(cooldown_until)
            else:
                active_start = started_at
                active_until = float(cooldown_until)
            self._harvest_job_cooldown_seconds[job_id] = (
                completed,
                active_start,
                active_until,
            )
            return completed + max(0.0, min(now, active_until) - active_start)

    def _clear_harvest_job_cooldown_wait(self, job_id: str) -> None:
        self._ensure_harvest_rate_limit_state()
        if not job_id:
            return
        with self._harvest_rate_limit_lock:
            self._harvest_job_cooldown_seconds.pop(job_id, None)

    def _get_harvest_effective_deadlines(
        self,
        row: Any,
        max_seconds: float,
        *,
        account_in_cooldown: bool = False,
    ) -> tuple[float, float, float]:
        self._ensure_harvest_rate_limit_state()
        keys = row.keys() if hasattr(row, "keys") else ()
        job_id = row["job_id"] if "job_id" in keys else ""
        now = time.time()
        with self._harvest_rate_limit_lock:
            completed, active_start, active_until = self._harvest_job_cooldown_seconds.get(
                job_id, (0.0, 0.0, 0.0)
            )
            mem_wait = float(completed)
            if active_until > 0.0:
                mem_wait += max(0.0, min(now, active_until) - active_start)
        try:
            db_deferrals = int(row["rate_limit_deferrals"] or 0) if "rate_limit_deferrals" in keys else 0
        except (TypeError, ValueError):
            db_deferrals = 0
        completed_deferrals = max(0, db_deferrals - (1 if account_in_cooldown else 0))
        db_wait = completed_deferrals * 60.0
        max_comp = self._get_harvest_429_max_compensation_seconds(max_seconds)
        compensation = min(max_comp, max(mem_wait, db_wait))
        effective_soft_max = max_seconds + compensation
        effective_hard_max = effective_soft_max + min(max_seconds, 600.0)
        return effective_soft_max, effective_hard_max, compensation

    def _reset_harvest_clean_200_streak(self, account: str) -> None:
        self._ensure_harvest_rate_limit_state()
        with self._harvest_rate_limit_lock:
            self._harvest_account_clean_streaks[account] = 0

    @staticmethod
    def _parse_iso_epoch_or_zero(value: Any) -> float:
        if not value:
            return 0.0
        try:
            return datetime.fromisoformat(
                value.replace("Z", "+00:00")
            ).timestamp()
        except (TypeError, ValueError, AttributeError):
            return 0.0

    @staticmethod
    def _compute_harvest_rate_limit_cooldown_seconds(
        strikes: int, retry_after: float | None
    ) -> float:
        cooldown_seconds = (60.0, 90.0, 120.0)[min(strikes - 1, 2)]
        try:
            retry_after_seconds = float(retry_after)
            if math.isfinite(retry_after_seconds):
                cooldown_seconds = max(
                    cooldown_seconds,
                    min(3600.0, max(0.0, retry_after_seconds)),
                )
        except (TypeError, ValueError, OverflowError):
            pass
        return cooldown_seconds

    def _bump_harvest_rate_limit_memory_state(
        self, account: str, retry_after: float | None
    ) -> tuple[float, float]:
        with self._harvest_rate_limit_lock:
            strikes = self._harvest_account_429_strikes.get(account, 0) + 1
            self._harvest_account_429_strikes[account] = strikes
            self._harvest_account_429_generations[account] = (
                self._harvest_account_429_generations.get(account, 0) + 1
            )
            self._harvest_account_clean_streaks[account] = 0
            self._harvest_account_last_429[account] = time.time()

            cooldown_seconds = self._compute_harvest_rate_limit_cooldown_seconds(
                strikes, retry_after
            )
            cooldown_seconds += self._jitter_fn(0.0, 5.0)
            cooldown_until = time.time() + cooldown_seconds
            prev_mem = float(
                self._harvest_account_cooldowns.get(account, 0.0) or 0.0
            )
            cooldown_until = max(cooldown_until, prev_mem)
            self._harvest_account_cooldowns[account] = cooldown_until
            return cooldown_until, cooldown_seconds

    def _read_persisted_harvest_cooldown_safe(
        self, conn: Any, account: str, effective_cooldown: float
    ) -> float:
        try:
            cd_row = conn.execute(
                "SELECT cooldown_until FROM chatgpt_account_cooldowns "
                "WHERE account=?",
                (account,),
            ).fetchone()
            if cd_row is None or not cd_row["cooldown_until"]:
                return effective_cooldown
            dt = self._parse_iso_utc(cd_row["cooldown_until"])
            if dt is None:
                return effective_cooldown
            return max(effective_cooldown, dt.timestamp())
        except Exception:
            return effective_cooldown

    def _clamp_harvesting_jobs(
        self,
        conn: Any,
        account: str,
        effective_cooldown: float,
        effective_interval: float,
    ) -> float:
        job_cols = {
            col["name"]
            for col in conn.execute(
                "PRAGMA table_info(chatgpt_jobs)"
            ).fetchall()
        }
        order_expr = (
            "COALESCE(submitted_at, created_at) ASC, created_at ASC, job_id ASC"
            if "submitted_at" in job_cols
            else "created_at ASC, job_id ASC"
        )
        rows = conn.execute(
            "SELECT job_id, harvest_after FROM chatgpt_jobs "
            "WHERE status='running' AND resolved_account=? "
            "AND phase='harvesting' "
            f"ORDER BY {order_expr}",
            (account,),
        ).fetchall()

        target_base = effective_cooldown + self._jitter_fn(1.0, 3.0)
        first_foreground_target: float | None = None
        reorder_multi = len(rows) > 1
        for idx, row in enumerate(rows):
            target_epoch = target_base + idx * effective_interval
            target = self._format_harvest_after(target_epoch)
            current_epoch = self._parse_iso_epoch_or_zero(row["harvest_after"])
            effective_deadline = (
                target_epoch
                if reorder_multi
                else max(current_epoch, target_epoch)
            )
            if (
                first_foreground_target is None
                or effective_deadline < first_foreground_target
            ):
                first_foreground_target = effective_deadline
            if reorder_multi or current_epoch < target_epoch:
                conn.execute(
                    "UPDATE chatgpt_jobs SET harvest_after=? "
                    "WHERE job_id=? AND status='running' "
                    "AND phase='harvesting'",
                    (target, row["job_id"]),
                )
        return (
            first_foreground_target
            if first_foreground_target is not None
            else target_base
        )

    def _clamp_reconcile_jobs(
        self,
        conn: Any,
        account: str,
        reconcile_base: float,
        effective_interval: float,
    ) -> None:
        reconcile_target = self._format_harvest_after(
            reconcile_base + effective_interval + self._jitter_fn(1.0, 3.0)
        )
        reconcile_target_epoch = datetime.fromisoformat(
            reconcile_target.replace("Z", "+00:00")
        ).timestamp()
        reconcile_rows = conn.execute(
            "SELECT job_id, next_probe_at "
            "FROM chatgpt_job_reconciliations "
            "WHERE account_id=? AND state IN ('pending','leased')",
            (account,),
        ).fetchall()
        for row in reconcile_rows:
            current_epoch = self._parse_iso_epoch_or_zero(row["next_probe_at"])
            if current_epoch < reconcile_target_epoch:
                conn.execute(
                    "UPDATE chatgpt_job_reconciliations "
                    "SET next_probe_at=?, updated_at=? "
                    "WHERE job_id=? AND state IN ('pending','leased')",
                    (reconcile_target, _now(), row["job_id"]),
                )

    def _sync_harvest_cooldown_in_memory(
        self,
        account: str,
        candidate_until: float,
        *,
        bump_generation: bool = False,
    ) -> None:
        with self._harvest_rate_limit_lock:
            cur_mem = float(
                self._harvest_account_cooldowns.get(account, 0.0) or 0.0
            )
            if candidate_until <= cur_mem:
                return
            self._harvest_account_cooldowns[account] = candidate_until
            if bump_generation:
                self._harvest_account_429_generations[account] = (
                    self._harvest_account_429_generations.get(account, 0) + 1
                )

    def _verify_persisted_harvest_cooldown(
        self, account: str, effective_cooldown: float
    ) -> bool:
        try:
            with self._db_lock, self._connect() as conn:
                row = conn.execute(
                    "SELECT cooldown_until FROM chatgpt_account_cooldowns "
                    "WHERE account=?",
                    (account,),
                ).fetchone()
            if row is None or not row["cooldown_until"]:
                return False
            persisted_until = self._parse_iso_utc(row["cooldown_until"])
            return (
                persisted_until is not None
                and persisted_until.timestamp() >= effective_cooldown - 1.0
            )
        except Exception:
            return False

    def _record_harvest_rate_limit(
        self,
        account: str,
        retry_after: float | None = None,
        *,
        return_persisted: bool = False,
    ) -> tuple[float, float] | tuple[float, float, bool]:
        self._ensure_harvest_rate_limit_state()
        cooldown_until, cooldown_seconds = (
            self._bump_harvest_rate_limit_memory_state(account, retry_after)
        )

        # Clamp every running harvesting job for this account, irrespective
        # of whether it originated from session.send or session.create.
        effective_interval = self._get_effective_harvest_min_interval_seconds(
            account
        )
        effective_cooldown = cooldown_until
        try:
            with self._db_lock, self._connect() as conn:
                effective_cooldown = self._read_persisted_harvest_cooldown_safe(
                    conn, account, effective_cooldown
                )
                reconcile_base = self._clamp_harvesting_jobs(
                    conn, account, effective_cooldown, effective_interval
                )
                self._clamp_reconcile_jobs(
                    conn, account, reconcile_base, effective_interval
                )
        except Exception:
            logger.exception(
                "chatgpt_harvest_429_schedule_clamp_failed account=%s",
                account,
            )

        if effective_cooldown > cooldown_until:
            self._sync_harvest_cooldown_in_memory(account, effective_cooldown)

        # Verify durable row since _persist_account_cooldown() absorbs errors.
        self._persist_account_cooldown(account, effective_cooldown)
        persisted = self._verify_persisted_harvest_cooldown(
            account, effective_cooldown
        )
        if not persisted and callable(
            getattr(self, "_quarantine_account", None)
        ):
            self._quarantine_account(
                account,
                "harvest 429 cooldown persistence failed",
                cooldown_seconds=cooldown_seconds,
            )
        if return_persisted:
            return effective_cooldown, cooldown_seconds, persisted
        return effective_cooldown, cooldown_seconds

    def _record_harvest_incomplete_200(
        self, account: str, expected_generation: int
    ) -> bool:
        """Count a clean HTTP 200 only when it belongs to the current 429 generation."""
        self._ensure_harvest_rate_limit_state()
        cooldown_to_clear = None
        with self._harvest_rate_limit_lock:
            if (
                self._harvest_account_429_generations.get(account, 0)
                != expected_generation
            ):
                return False
            strikes = self._harvest_account_429_strikes.get(account, 0)
            if strikes <= 0:
                return False

            self._harvest_account_clean_streaks[account] = (
                self._harvest_account_clean_streaks.get(account, 0) + 1
            )
            last_429 = self._harvest_account_last_429.get(account, 0.0)
            old_enough = last_429 > 0 and time.time() - last_429 >= 120.0
            clean_enough = (
                self._harvest_account_clean_streaks[account] >= 2
            )
            if not (clean_enough or old_enough):
                return True

            strikes -= 1
            if strikes > 0:
                self._harvest_account_429_strikes[account] = strikes
                self._harvest_account_clean_streaks[account] = 0
            else:
                self._harvest_account_429_strikes.pop(account, None)
                self._harvest_account_clean_streaks.pop(account, None)
                self._harvest_account_last_429.pop(account, None)
                cooldown_to_clear = self._harvest_account_cooldowns.pop(
                    account, None
                )

        if cooldown_to_clear is not None:
            self._persist_account_cooldown(
                account,
                None,
                expected_cooldown_until=cooldown_to_clear,
                expected_generation=expected_generation,
            )
        return True

    def _record_submit_rate_limit(
        self, account: str, cooldown_until: float
    ) -> bool:
        self._ensure_harvest_rate_limit_state()
        with self._harvest_rate_limit_lock:
            prev = float(self._submit_account_cooldowns.get(account, 0.0) or 0.0)
            effective_until = max(prev, float(cooldown_until))
            self._submit_account_cooldowns[account] = effective_until
        if not account or not hasattr(self, "_connect"):
            return False
        try:
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "INSERT INTO chatgpt_submit_account_cooldowns(account,cooldown_until,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(account) DO UPDATE SET cooldown_until=CASE "
                    "WHEN chatgpt_submit_account_cooldowns.cooldown_until IS NULL "
                    "OR chatgpt_submit_account_cooldowns.cooldown_until<excluded.cooldown_until "
                    "THEN excluded.cooldown_until ELSE chatgpt_submit_account_cooldowns.cooldown_until END,"
                    "updated_at=excluded.updated_at",
                    (account, self._format_harvest_after(effective_until), _now()),
                )
            return True
        except Exception:
            logger.warning("chatgpt_submit_cooldown_persist_failed account=%s", account, exc_info=True)
            return False

    def _get_submit_cooldown_until(self, account: str) -> float:
        self._ensure_harvest_rate_limit_state()
        if account and hasattr(self, "_connect"):
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT cooldown_until FROM chatgpt_submit_account_cooldowns WHERE account=?",
                        (account,),
                    ).fetchone()
                if row is not None and row["cooldown_until"]:
                    parsed = self._parse_iso_utc(row["cooldown_until"])
                    if parsed is not None:
                        db_until = parsed.timestamp()
                        with self._harvest_rate_limit_lock:
                            cur = float(self._submit_account_cooldowns.get(account, 0.0) or 0.0)
                            mem_until = max(cur, db_until)
                            if mem_until > cur:
                                self._submit_account_cooldowns[account] = mem_until
                        return mem_until
            except Exception as exc:
                logger.warning("chatgpt_submit_cooldown_read_failed account=%s exc=%s", account, type(exc).__name__)
                with self._harvest_rate_limit_lock:
                    cur = float(self._submit_account_cooldowns.get(account, 0.0) or 0.0)
                return max(cur, time.time() + 5.0)
        with self._harvest_rate_limit_lock:
            return float(self._submit_account_cooldowns.get(account, 0.0) or 0.0)

    def _read_db_harvest_cooldown(
        self, account: str, mem_until: float
    ) -> float:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT cooldown_until FROM chatgpt_account_cooldowns "
                    "WHERE account=?",
                    (account,),
                ).fetchone()
            if row is None or not row["cooldown_until"]:
                return 0.0
            dt = self._parse_iso_utc(row["cooldown_until"])
            if dt is None:
                return 0.0
            db_until = dt.timestamp()
            if db_until > mem_until:
                self._sync_harvest_cooldown_in_memory(
                    account, db_until, bump_generation=True
                )
            return db_until
        except Exception as exc:
            if "no such table" in str(exc).lower():
                return 0.0
            logger.warning(
                "chatgpt_account_cooldown_read_failed account=%s exc=%s",
                account,
                type(exc).__name__,
            )
            return time.time() + 5.0

    def _get_harvest_cooldown_until(self, account: str) -> float:
        self._ensure_harvest_rate_limit_state()
        with self._harvest_rate_limit_lock:
            mem_until = float(
                self._harvest_account_cooldowns.get(account, 0.0) or 0.0
            )
        db_until = (
            self._read_db_harvest_cooldown(account, mem_until)
            if (account and hasattr(self, "_connect"))
            else 0.0
        )
        return max(mem_until, db_until)

    def _get_harvest_account_min_interval_seconds(self) -> float:
        raw = getattr(
            self,
            "_harvest_account_min_interval_seconds",
            os.getenv("SO_MCP_HARVEST_ACCOUNT_MIN_INTERVAL_SEC", "8.0"),
        )
        try:
            value = float(raw)
            if not math.isfinite(value):
                return 8.0
        except (TypeError, ValueError, OverflowError):
            return 8.0
        return max(0.0, min(value, 60.0))

    def _get_harvest_initial_delay_seconds(self) -> float:
        raw = getattr(
            self,
            "_harvest_initial_delay_seconds",
            os.getenv("SO_MCP_HARVEST_INITIAL_DELAY_SEC", "8.0"),
        )
        try:
            value = float(raw)
            if not math.isfinite(value):
                return 8.0
        except (TypeError, ValueError, OverflowError):
            return 8.0
        return max(0.0, min(value, 60.0))

    def _persist_harvest_account_get(self, account: str, ts: float) -> float:
        db_lock = getattr(self, "_db_lock", None)
        lock_ctx = db_lock if db_lock is not None else contextlib.nullcontext()
        try:
            with lock_ctx, self._connect() as conn:
                conn.execute(
                    """INSERT INTO chatgpt_account_harvest_pacing(
                           account, last_get_at, updated_at
                       ) VALUES(?, ?, ?)
                       ON CONFLICT(account) DO UPDATE SET
                           last_get_at = CASE
                               WHEN chatgpt_account_harvest_pacing.last_get_at > excluded.last_get_at
                               THEN chatgpt_account_harvest_pacing.last_get_at
                               ELSE excluded.last_get_at
                           END,
                           updated_at = excluded.updated_at""",
                    (account, ts, _now()),
                )
                row = conn.execute(
                    "SELECT last_get_at FROM chatgpt_account_harvest_pacing WHERE account=?",
                    (account,),
                ).fetchone()
            if row is not None and row["last_get_at"] is not None:
                db_last = float(row["last_get_at"])
                if math.isfinite(db_last) and db_last > 0.0:
                    return db_last
        except Exception as exc:
            if "no such table" not in str(exc).lower():
                logger.warning(
                    "chatgpt_account_harvest_pacing_persist_failed account=%s exc=%s",
                    account,
                    type(exc).__name__,
                )
        return ts

    def _read_db_harvest_last_get(
        self, account: str, mem_last_get: float
    ) -> float:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT last_get_at FROM chatgpt_account_harvest_pacing "
                    "WHERE account=?",
                    (account,),
                ).fetchone()
            if row is None or row["last_get_at"] is None:
                return 0.0
            db_last = float(row["last_get_at"])
            if not math.isfinite(db_last) or db_last <= 0.0:
                return 0.0
            if db_last > mem_last_get:
                with self._harvest_rate_limit_lock:
                    cur = float(
                        self._harvest_account_last_get.get(account, 0.0) or 0.0
                    )
                    if db_last > cur:
                        self._harvest_account_last_get[account] = db_last
            return db_last
        except Exception as exc:
            if "no such table" in str(exc).lower():
                return 0.0
            logger.warning(
                "chatgpt_account_harvest_pacing_read_failed account=%s exc=%s",
                account,
                type(exc).__name__,
            )
            return 0.0

    def _record_harvest_account_get(
        self, account: str, at_epoch: float | None = None
    ) -> float:
        self._ensure_harvest_rate_limit_state()
        ts = time.time() if at_epoch is None else float(at_epoch)
        with self._harvest_rate_limit_lock:
            prev = float(self._harvest_account_last_get.get(account, 0.0) or 0.0)
            effective = ts if ts > prev else prev
            self._harvest_account_last_get[account] = effective
        if account and hasattr(self, "_connect"):
            persisted = self._persist_harvest_account_get(account, effective)
            if persisted > effective:
                with self._harvest_rate_limit_lock:
                    cur = float(
                        self._harvest_account_last_get.get(account, 0.0) or 0.0
                    )
                    if persisted > cur:
                        self._harvest_account_last_get[account] = persisted
                    effective = float(
                        self._harvest_account_last_get.get(account, 0.0) or 0.0
                    )
        return effective

    def _clear_harvest_account_get(self, account: str | None = None) -> None:
        self._ensure_harvest_rate_limit_state()
        with self._harvest_rate_limit_lock:
            if account is None:
                self._harvest_account_last_get.clear()
            else:
                self._harvest_account_last_get.pop(account, None)
        if hasattr(self, "_connect"):
            db_lock = getattr(self, "_db_lock", None)
            lock_ctx = db_lock if db_lock is not None else contextlib.nullcontext()
            try:
                with lock_ctx, self._connect() as conn:
                    if account is None:
                        conn.execute("DELETE FROM chatgpt_account_harvest_pacing")
                    else:
                        conn.execute(
                            "DELETE FROM chatgpt_account_harvest_pacing WHERE account=?",
                            (account,),
                        )
            except Exception as exc:
                if "no such table" not in str(exc).lower():
                    logger.warning(
                        "chatgpt_account_harvest_pacing_clear_failed account=%s exc=%s",
                        account,
                        type(exc).__name__,
                    )

    def _get_harvest_pacing_until(self, account: str) -> float:
        self._ensure_harvest_rate_limit_state()
        min_interval = self._get_effective_harvest_min_interval_seconds(account)
        if min_interval <= 0.0:
            return 0.0
        with self._harvest_rate_limit_lock:
            mem_last_get = float(
                self._harvest_account_last_get.get(account, 0.0) or 0.0
            )
        db_last_get = (
            self._read_db_harvest_last_get(account, mem_last_get)
            if (account and hasattr(self, "_connect"))
            else 0.0
        )
        last_get = max(mem_last_get, db_last_get)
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
        self._ensure_harvest_rate_limit_state()
        with self._harvest_rate_limit_lock:
            return self._harvest_account_429_generations.get(account, 0)

    def _clear_harvest_rate_limit_strikes(
        self, account: str, expected_generation: int
    ) -> bool:
        self._ensure_harvest_rate_limit_state()
        with self._harvest_rate_limit_lock:
            if (
                self._harvest_account_429_generations.get(account, 0)
                != expected_generation
            ):
                return False
            prev_cooldown = self._harvest_account_cooldowns.pop(
                account, None
            )
            self._harvest_account_429_strikes.pop(account, None)
            self._harvest_account_clean_streaks.pop(account, None)
            self._harvest_account_last_429.pop(account, None)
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
