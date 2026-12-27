"""Domain mixin: harvest_worker_recovery."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class HarvestWorkerRecoveryMixin:
    def _run_harvest_one(self, account_key: str, row: Any) -> None:
        try:
            if not self._closed:
                self._harvest_one(row)
        except Exception:
            logger.exception(
                "chatgpt_harvest_worker_error job_id=%s account=%s",
                row["job_id"],
                row["resolved_account"],
            )
        finally:
            with self._harvest_in_flight_lock:
                self._harvest_in_flight_accounts.discard(account_key)
            self._harvest_wakeup.set()

    def _scan_auth_unavailable_rows(self, force: bool) -> list[Any]:
        if self._closed or getattr(self, "_quarantine_storage_failed", False):
            return []
        now_monotonic = time.monotonic()
        with self._auth_recovery_lock:
            if (
                not force
                and self._auth_recovery_last_scan_at > 0.0
                and now_monotonic - self._auth_recovery_last_scan_at
                < CHATGPT_AUTH_RECOVERY_SCAN_INTERVAL_SECONDS
            ):
                return []
            self._auth_recovery_last_scan_at = now_monotonic
        with self._db_lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT account, updated_at
                FROM chatgpt_account_health
                WHERE state='auth_unavailable'
                ORDER BY account
                """
            ).fetchall()
        active_auth_unavailable = {row["account"] for row in rows}
        with self._auth_recovery_lock:
            for account in list(self._auth_recovery_seen_fingerprints):
                if account not in active_auth_unavailable:
                    self._auth_recovery_seen_fingerprints.pop(account, None)
            for account in list(self._auth_recovery_next_probe_at):
                if account not in active_auth_unavailable:
                    self._auth_recovery_next_probe_at.pop(account, None)
        return rows

    def _probe_and_recover_auth_unavailable_accounts(
        self,
        *,
        force: bool = False,
    ) -> list[str]:
        rows = self._scan_auth_unavailable_rows(force)
        if not rows:
            return []

        operator_disabled = set(
            self._load_rotation_state().get("operator_disabled", [])
        )

        recovered = []

        for row in rows:
            account = row["account"]

            if (
                self._closed
                or account in operator_disabled
                or not re.fullmatch(r"acct[1-9][0-9]*", str(account))
            ):
                continue

            fp_info = self._credential_fingerprint_with_mtime(account)
            if fp_info is None:
                continue

            fp, max_mtime = fp_info
            if not self._should_probe_auth_account(account, fp, max_mtime, row["updated_at"], force):
                continue

            try:
                self._sync_runtime_accounts()
            except Exception:
                logger.exception(
                    "chatgpt_account_auth_probe_runtime_sync_error",
                    extra={"account": account},
                )
                self._set_auth_probe_cooldown(account)
                continue

            fp_after_sync = self._credential_fingerprint_with_mtime(account)
            if fp_after_sync is None or fp_after_sync[0] != fp:
                logger.warning(
                    "chatgpt_account_auth_probe_generation_changed",
                    extra={"account": account, "stage": "post_sync"},
                )
                continue

            probe_result = self._run_auth_recovery_probe(account)
            if probe_result is None:
                continue
            api, status = probe_result

            fp_after_probe = self._credential_fingerprint_with_mtime(account)
            if fp_after_probe is None or fp_after_probe[0] != fp:
                logger.warning(
                    "chatgpt_account_auth_probe_generation_changed",
                    extra={"account": account, "stage": "post_probe"},
                )
                continue

            if self._apply_auth_recovery_result(account, fp, api, status):
                recovered.append(account)

        return recovered

    def _set_auth_probe_cooldown(self, account: str, seconds: float = CHATGPT_AUTH_RECOVERY_PROBE_COOLDOWN_SECONDS) -> None:
        with self._auth_recovery_lock:
            self._auth_recovery_next_probe_at[account] = time.monotonic() + seconds

    def _should_probe_auth_account(self, account: str, fp: str, max_mtime: float, updated_at: Any, force: bool) -> bool:
        try:
            updated_epoch = (
                datetime.fromisoformat(updated_at.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
                if updated_at else 0.0
            )
        except (TypeError, ValueError, AttributeError, OverflowError):
            updated_epoch = 0.0
        with self._auth_recovery_lock:
            seen_fp = self._auth_recovery_seen_fingerprints.get(account)
            if seen_fp is None:
                if not force and updated_epoch > 0.0 and max_mtime <= updated_epoch:
                    self._auth_recovery_seen_fingerprints[account] = fp
                    return False
            elif seen_fp == fp and not force:
                return False
            if not force and time.monotonic() < self._auth_recovery_next_probe_at.get(account, 0.0):
                return False
        return True

    @staticmethod
    def _close_probe_session(account: str, api: Any) -> None:
        if api is None:
            return
        try:
            close_session = getattr(getattr(api, "session", None), "close", None)
            if callable(close_session):
                close_session()
        except Exception:
            logger.exception("chatgpt_account_auth_probe_close_session_error", extra={"account": account})

    def _run_auth_recovery_probe(self, account: str) -> tuple[Any, Any] | None:
        api = None
        try:
            api = self._cli.ChatGPTAPI(account=account)
            status, _body = api.req("GET", self._cli.API_BASE + "/backend-api/models", timeout=CHATGPT_AUTH_RECOVERY_PROBE_TIMEOUT_SECONDS)
            return api, status
        except Exception:
            logger.exception("chatgpt_account_auth_probe_error", extra={"account": account})
            self._set_auth_probe_cooldown(account)
            return None
        finally:
            self._close_probe_session(account, api)

    def _recover_auth_account(self, account: str) -> bool:
        recovered_now = False

        def recover_if_not_disabled(state):
            nonlocal recovered_now
            if account in set(state.get("operator_disabled", [])):
                return
            with self._db_lock, self._connect() as conn:
                cur = conn.execute(
                    "UPDATE chatgpt_account_health SET state='active', "
                    "reason='auto-recovered after credential refresh and read-only probe', "
                    "updated_at=? WHERE account=? AND state='auth_unavailable'",
                    (_now(), account),
                )
            if cur.rowcount == 1:
                unavailable = state.get("unavailable")
                if isinstance(unavailable, dict):
                    unavailable.pop(account, None)
                failures = state.setdefault("failures", {})
                if not isinstance(failures, dict):
                    failures = {}
                    state["failures"] = failures
                failures[account] = 0
                recovered_now = True

        try:
            self._cli.mutate_rotation(recover_if_not_disabled)
        except Exception:
            logger.exception("chatgpt_account_auth_recovery_rotation_update_error", extra={"account": account})
            return False

        if recovered_now:
            with self._auth_recovery_lock:
                self._auth_recovery_seen_fingerprints.pop(account, None)
                self._auth_recovery_next_probe_at.pop(account, None)
            logger.info("chatgpt_account_auth_recovered", extra={"account": account})
        return recovered_now

    def _apply_auth_recovery_result(self, account: str, fp: str, api: Any, status: Any) -> bool:
        if status == 200:
            return self._recover_auth_account(account)
        if status in (401, 403):
            with self._auth_recovery_lock:
                self._auth_recovery_seen_fingerprints[account] = fp
                self._auth_recovery_next_probe_at.pop(account, None)
            logger.info("chatgpt_account_auth_probe_rejected", extra={"account": account, "status": status})
            return False
        retry_after = self._retry_after_seconds(api) if status == 429 else CHATGPT_AUTH_RECOVERY_PROBE_COOLDOWN_SECONDS
        self._set_auth_probe_cooldown(account, retry_after)
        logger.info("chatgpt_account_auth_probe_deferred", extra={"account": account, "status": status, "retry_after": retry_after})
        return False

    def _record_worker_heartbeat(self, *, force: bool = False) -> None:
        if (
            getattr(self, "execution_mode", "all") == "gateway"
            or getattr(self, "_closed", False)
        ):
            return

        now_mono = time.monotonic()
        last_at = getattr(self, "_worker_heartbeat_last_at", 0.0)
        if (
            not force
            and last_at > 0.0
            and now_mono - last_at < CHATGPT_WORKER_HEARTBEAT_INTERVAL_SECONDS
        ):
            return

        seq = getattr(self, "_worker_heartbeat_seq", 0) + 1
        try:
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO chatgpt_worker_heartbeat (
                        worker_role, pid, loop_seq, updated_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(worker_role) DO UPDATE SET
                        pid = excluded.pid,
                        loop_seq = excluded.loop_seq,
                        updated_at = excluded.updated_at
                    """,
                    (
                        "worker",
                        os.getpid(),
                        seq,
                        _now(),
                    ),
                )
            self._worker_heartbeat_seq = seq
            self._worker_heartbeat_last_at = now_mono
        except Exception:
            logger.warning(
                "Unable to record ChatGPT worker heartbeat",
                exc_info=True,
            )

    def _clear_worker_heartbeat(self) -> None:
        if getattr(self, "execution_mode", "all") == "gateway":
            return

        try:
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """
                    DELETE FROM chatgpt_worker_heartbeat
                    WHERE worker_role = 'worker' AND pid = ?
                    """,
                    (os.getpid(),),
                )
        except Exception:
            # Heartbeat cleanup must never make graceful shutdown fail.
            logger.warning(
                "Unable to clear ChatGPT worker heartbeat during shutdown",
                exc_info=True,
            )

    def worker_heartbeat_snapshot(
        self,
        *,
        stale_after_seconds: float = CHATGPT_WORKER_HEARTBEAT_STALE_SECONDS,
    ) -> dict[str, Any]:
        row = self._run_with_sqlite_cantopen_retry(
            lambda conn: conn.execute(
                """
                SELECT worker_role, pid, loop_seq, updated_at
                FROM chatgpt_worker_heartbeat
                WHERE worker_role IN ('worker', 'all')
                ORDER BY updated_at DESC
                LIMIT 1
                """
            ).fetchone(),
            readonly=True,
            with_db_lock=False,
        )

        if row is None:
            return {
                "present": False,
                "pid": None,
                "loop_seq": None,
                "updated_at": None,
                "age_seconds": None,
                "stale": True,
            }

        updated_at = row["updated_at"]
        try:
            parsed = datetime.fromisoformat(
                str(updated_at).replace("Z", "+00:00")
            )
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            epoch = parsed.astimezone(timezone.utc).timestamp()
            delta = time.time() - epoch

            if delta < -CHATGPT_WORKER_HEARTBEAT_MAX_FUTURE_SKEW_SECONDS:
                age_seconds = round(delta, 1)
                stale = True
            elif delta < 0:
                age_seconds = 0.0
                stale = False
            else:
                age_seconds = round(delta, 1)
                stale = age_seconds > float(stale_after_seconds)
        except (TypeError, ValueError, OverflowError, OSError):
            age_seconds = None
            stale = True

        return {
            "present": True,
            "pid": int(row["pid"]),
            "loop_seq": int(row["loop_seq"]),
            "updated_at": updated_at,
            "age_seconds": age_seconds,
            "stale": stale,
        }

    def _harvest_loop(self) -> None:
        while not self._closed:
            try:
                # Clear before querying so a concurrent wakeup is not lost.
                self._harvest_wakeup.clear()
                self._dispatch_queued_jobs()
                self._sweep_stuck_submitting_jobs()
                self._record_worker_heartbeat()
                self._probe_and_recover_auth_unavailable_accounts()
                self._process_snapshot_refresh_requests()
                now_ts = _now()
                with self._db_lock, self._connect() as conn:
                    due = conn.execute(
                        """SELECT * FROM chatgpt_jobs
                           WHERE status='running' AND phase='harvesting'
                             AND (harvest_after IS NULL OR harvest_after <= ?)
                           ORDER BY COALESCE(submitted_at, created_at) ASC,
                                    created_at ASC,
                                    COALESCE(harvest_after, submitted_at, created_at) ASC,
                                    job_id ASC
                           LIMIT 50""",
                        (now_ts,),
                    ).fetchall()
                if due:
                    self._dispatch_due_harvests(due)
                if self._closed:
                    break
                self._dispatch_due_reconciliations()
                if self._closed:
                    break
                if self._harvest_wakeup.is_set():
                    continue
                wait_seconds = self._compute_harvest_wait_seconds()
                if wait_seconds is None:
                    continue
                self._run_periodic_harvest_maintenance()
                self._harvest_wakeup.wait(timeout=wait_seconds)
            except Exception:
                logger.exception("chatgpt_harvest_loop_error")
                self._harvest_wakeup.wait(timeout=1.0)

    def _release_in_flight_accounts(self, batch: list[tuple[str, Any]]) -> None:
        with self._harvest_in_flight_lock:
            for account_key, _row in batch:
                self._harvest_in_flight_accounts.discard(account_key)

    def _submit_harvest_batch(self, executor: Any, dispatch_batch: list[tuple[str, Any]]) -> None:
        for idx, (account_key, row) in enumerate(dispatch_batch):
            if self._closed:
                self._release_in_flight_accounts(dispatch_batch[idx:])
                break
            try:
                executor.submit(self._run_harvest_one, account_key, row)
            except RuntimeError:
                self._release_in_flight_accounts(dispatch_batch[idx:])
                break

    def _dispatch_due_harvests(self, due: list[Any]) -> None:
        dispatch_batch: list[tuple[str, Any]] = []
        with self._harvest_in_flight_lock:
            seen_accounts = set(self._harvest_in_flight_accounts)
            for row in due:
                account = row["resolved_account"]
                account_key = str(account) if account and account != "gemini" else f"__no_account__:{row['job_id']}"
                if account_key in seen_accounts:
                    continue
                seen_accounts.add(account_key)
                self._harvest_in_flight_accounts.add(account_key)
                dispatch_batch.append((account_key, row))
        if not dispatch_batch:
            return
        executor = self._get_harvest_executor()
        if executor is None:
            self._release_in_flight_accounts(dispatch_batch)
            return
        self._submit_harvest_batch(executor, dispatch_batch)

    def _query_next_harvest_due(self) -> Any:
        prefix = "__no_account__:"
        with self._harvest_in_flight_lock:
            in_flight_real = sorted(a for a in self._harvest_in_flight_accounts if not a.startswith(prefix))
            in_flight_jobs = sorted(a[len(prefix):] for a in self._harvest_in_flight_accounts if a.startswith(prefix) and len(a) > len(prefix))
        clauses, params = ["status='running'", "phase='harvesting'"], []
        if in_flight_real:
            clauses.append(f"(resolved_account IS NULL OR resolved_account NOT IN ({','.join('?' for _ in in_flight_real)}))")
            params.extend(in_flight_real)
        if in_flight_jobs:
            clauses.append(f"job_id NOT IN ({','.join('?' for _ in in_flight_jobs)})")
            params.extend(in_flight_jobs)
        with self._db_lock, self._connect() as conn:
            next_row = conn.execute(f"SELECT MIN(harvest_after) AS next_due FROM chatgpt_jobs WHERE {' AND '.join(clauses)}", tuple(params)).fetchone()
        return next_row["next_due"] if next_row else None

    def _compute_harvest_wait_seconds(self) -> float | None:
        wait_seconds = 1.0
        next_due = self._query_next_harvest_due() if (not self._closed and not self._harvest_wakeup.is_set()) else None
        if self._harvest_wakeup.is_set():
            return None
        if next_due:
            try:
                due_at = datetime.fromisoformat(str(next_due).replace("Z", "+00:00"))
                if due_at.tzinfo is None:
                    due_at = due_at.replace(tzinfo=timezone.utc)
                wait_seconds = min(1.0, max(0.05, (due_at - datetime.now(timezone.utc)).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                wait_seconds = 0.25
        if self.execution_mode == "worker":
            wait_seconds = min(wait_seconds, CHATGPT_WORKER_QUEUED_POLL_INTERVAL_SECONDS)
        return wait_seconds

    def _run_periodic_harvest_maintenance(self) -> None:
        now_mono = time.monotonic()
        if now_mono - getattr(self, "_last_memory_reconcile_at", 0.0) >= 15.0:
            self._last_memory_reconcile_at = now_mono
            try:
                self.reconcile_memory_harvests(limit=5, max_duration_seconds=5.0, per_item_timeout_seconds=5.0, min_age_seconds=25.0)
            except Exception:
                logger.exception("chatgpt_harvest_memory_reconcile_error")
        if now_mono - getattr(self, "_last_snapshot_evict_at", 0.0) >= CHATGPT_SNAPSHOT_EVICT_INTERVAL_SECONDS:
            self._last_snapshot_evict_at = now_mono
            try:
                self._evict_stale_snapshots()
            except Exception:
                logger.exception("chatgpt_snapshot_evict_error")
