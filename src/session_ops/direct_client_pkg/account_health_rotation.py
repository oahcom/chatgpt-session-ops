"""Domain mixin: account_health_rotation."""

from __future__ import annotations

from .common import *  # noqa: F401,F403


class AccountHealthRotationMixin:
    def _account_health(self, account: str) -> tuple[str, str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state, reason FROM chatgpt_account_health WHERE account=?",
                (account,),
            ).fetchone()
        return (row["state"], row["reason"]) if row else ("active", "")

    def _retry_after_seconds(self, api, body=None) -> float:
        retry_after = getattr(api, "_retry_after", None)
        try:
            value = retry_after(60, body) if callable(retry_after) else self._cli.COOLDOWN_429
            value = float(value)
        except Exception:
            value = float(self._cli.COOLDOWN_429)
        if not math.isfinite(value):
            value = float(self._cli.COOLDOWN_429)
        return max(5.0, min(value, 3600.0))

    def _quarantine_account(self, account: str, reason: str, *, cooldown_seconds=None):
        """Persist an emergency cooldown independently of rotation and SQLite state."""
        try:
            cooldown = float(self._cli.COOLDOWN_429 if cooldown_seconds is None else cooldown_seconds)
        except (TypeError, ValueError, OverflowError):
            cooldown = float(self._cli.COOLDOWN_429)
        cooldown = max(5.0, min(cooldown, 3600.0))
        deadline = time.time() + cooldown
        self._emergency_unavailable_accounts.add(account)
        self._emergency_quarantine_deadlines[account] = deadline
        marker_persisted = False
        try:
            self._persist_emergency_quarantine()
            marker_persisted = True
        except Exception:
            pass
        database_persisted = False
        try:
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """INSERT INTO chatgpt_account_health(account,state,reason,updated_at)
                       VALUES(?, 'cooldown_persistence_failed', ?, ?)
                       ON CONFLICT(account) DO UPDATE SET
                           state=excluded.state, reason=excluded.reason,
                           updated_at=excluded.updated_at""",
                    (account, reason, _now()),
                )
            database_persisted = True
        except Exception:
            pass
        if not marker_persisted and not database_persisted:
            # Neither durable fallback accepted the quarantine. Disable every
            # subsequent account admission in this process rather than risk a
            # second send. The definitive upstream 429 remains RESOURCE_EXHAUSTED.
            self._quarantine_storage_failed = True
            try:
                self._persist_quarantine_fatal_marker(account, reason)
            except Exception:
                # No persistence channel is available. Keep this process
                # disabled and emit a critical operator-visible error; a later
                # restart will also fail if the fatal marker was written.
                pass
            print(
                "CRITICAL: account quarantine could not be persisted; "
                "all subsequent ChatGPT sends are disabled and startup is "
                "interlocked when the fatal marker can be written",
                file=sys.stderr,
                flush=True,
            )

    def _has_active_emergency_quarantine(
        self, account: str, *, now: float | None = None
    ) -> bool:
        now_epoch = time.time() if now is None else now
        deadlines = getattr(self, "_emergency_quarantine_deadlines", None)
        if isinstance(deadlines, dict) and account in deadlines:
            try:
                return float(deadlines[account]) > now_epoch
            except (TypeError, ValueError, OverflowError):
                return True
        return account in getattr(self, "_emergency_unavailable_accounts", set())

    def _recover_expired_cooldown_quarantines(
        self,
        *,
        rotation: dict[str, Any] | None = None,
        refresh_emergency: bool = True,
    ) -> list[str]:
        """Auto-recover accounts stuck in cooldown_persistence_failed once expired."""
        if getattr(self, "_closed", False) or getattr(
            self, "_quarantine_storage_failed", False
        ):
            return []
        try:
            with self._connect() as conn:
                pending = conn.execute(
                    "SELECT 1 FROM chatgpt_account_health "
                    "WHERE state='cooldown_persistence_failed' LIMIT 1"
                ).fetchone()
        except Exception:
            return []
        if pending is None:
            return []
        expired_marker_accounts: set[str] = set()
        marker_path = getattr(self, "_emergency_quarantine_path", None)
        if marker_path is not None and os.path.exists(marker_path):
            try:
                raw_marker = json.loads(Path(marker_path).read_text(encoding="utf-8"))
                now_check = time.time()
                for acct_name, entry in (raw_marker.get("accounts") or {}).items():
                    if isinstance(entry, dict) and float(entry.get("until", 0)) <= now_check:
                        expired_marker_accounts.add(acct_name)
            except Exception:
                pass
        if refresh_emergency and hasattr(self, "_emergency_quarantine_path"):
            try:
                self._refresh_emergency_quarantine()
            except Exception:
                return []
        if rotation is None:
            try:
                rotation = self._load_rotation_state()
            except Exception:
                return []
        env_disabled_fn = getattr(self._cli, "_env_disabled_accounts", None)
        env_disabled = (
            set(env_disabled_fn()) if callable(env_disabled_fn) else set()
        )
        operator_disabled = (
            set(rotation.get("operator_disabled", [])) | env_disabled
        )
        now_epoch = time.time()
        now_ts = _now()
        recovered: list[str] = []
        try:
            with self._db_lock, self._connect() as conn:
                rows = conn.execute(
                    """SELECT account, reason, updated_at
                       FROM chatgpt_account_health
                       WHERE state='cooldown_persistence_failed'
                       ORDER BY account"""
                ).fetchall()
                for row in rows:
                    account = row["account"]
                    if (
                        not account
                        or account in operator_disabled
                        or self._has_active_emergency_quarantine(
                            account, now=now_epoch
                        )
                        or self._cli.is_unavailable(rotation, account)
                    ):
                        continue
                    cd_row = conn.execute(
                        """SELECT cooldown_until
                           FROM chatgpt_account_cooldowns
                           WHERE account=?""",
                        (account,),
                    ).fetchone()
                    submit_cd_row = conn.execute(
                        """SELECT cooldown_until
                           FROM chatgpt_submit_account_cooldowns
                           WHERE account=?""",
                        (account,),
                    ).fetchone()
                    has_expired_db_cd = False
                    active_db_cd = False
                    for r_cd in (cd_row, submit_cd_row):
                        if r_cd is not None and r_cd["cooldown_until"]:
                            parsed = self._parse_iso_utc(r_cd["cooldown_until"])
                            if parsed is None or parsed.timestamp() > now_epoch:
                                active_db_cd = True
                                break
                            has_expired_db_cd = True
                    if active_db_cd:
                        continue
                    if not has_expired_db_cd and account not in expired_marker_accounts:
                        if "submit" in (row["reason"] or "").lower():
                            upd_parsed = self._parse_iso_utc(row["updated_at"]) if row["updated_at"] else None
                            if upd_parsed is None or (now_epoch - upd_parsed.timestamp()) < 60.0:
                                continue
                    cur = conn.execute(
                        """UPDATE chatgpt_account_health
                           SET state='active',
                               reason='auto-recovered after cooldown quarantine expired',
                               updated_at=?
                           WHERE account=? AND state='cooldown_persistence_failed'""",
                        (now_ts, account),
                    )
                    if cur.rowcount == 1:
                        recovered.append(account)
        except Exception:
            logger.warning(
                "chatgpt_account_cooldown_quarantine_recovery_failed",
                exc_info=True,
            )
            return []
        for account in recovered:
            logger.info(
                "chatgpt_account_cooldown_quarantine_recovered",
                extra={"account": account},
            )
        return recovered

    def _cooldown_bound_account_after_429(
        self, account: str, *, cooldown_seconds=None, scope: str = "legacy"
    ) -> bool:
        """Persist a definitive, bounded 429 cooldown for a pinned account."""
        if scope not in ("legacy", "harvest", "submit"): raise ValueError("invalid 429 cooldown scope")
        reason = "HTTP 429 限速冷却"
        try:
            cooldown = float(
                self._cli.COOLDOWN_429
                if cooldown_seconds is None else cooldown_seconds
            )
        except (TypeError, ValueError, OverflowError):
            cooldown = float(self._cli.COOLDOWN_429)
        if not math.isfinite(cooldown):
            cooldown = float(self._cli.COOLDOWN_429)
        cooldown = max(5.0, min(cooldown, 3600.0))
        if scope == "submit":
            persisted = self._record_submit_rate_limit(account, time.time() + cooldown)
            if not persisted:
                self._quarantine_account(account, "submit 429 cooldown persistence failed", cooldown_seconds=cooldown)
            return persisted
        if scope == "harvest":
            _u, _b, persisted = self._record_harvest_rate_limit(account, retry_after=cooldown, return_persisted=True)
            return persisted

        def record_rate_limit(state):
            failures = state.setdefault("failures", {})
            failures[account] = int(failures.get(account, 0) or 0) + 1
            self._cli.mark_unavailable(
                state, account, reason, int(cooldown)
            )

        # Keep the upstream-derived duration separate from the persisted
        # rotation entry. mutate_rotation may return an empty mapping when its
        # lock/write path fails without raising; that must not erase Retry-After.
        requested_cooldown = cooldown
        cooldown_persisted = False
        try:
            rotation = self._cli.mutate_rotation(record_rate_limit)
            persisted_entry = (
                rotation.get("unavailable", {}).get(account)
                if isinstance(rotation, dict) else None
            )
            cooldown_persisted = bool(
                persisted_entry and persisted_entry.get("reason") == reason
            )
        except Exception:
            # The upstream 429 is authoritative even if local state persistence fails.
            cooldown_persisted = False
        if not cooldown_persisted:
            self._quarantine_account(
                account,
                "HTTP 429 received but rotation cooldown persistence failed; "
                "manual account recovery required",
                cooldown_seconds=requested_cooldown,
            )
        self._persist_account_cooldown(account, time.time() + requested_cooldown)
        return cooldown_persisted

    def _persist_account_cooldown(
        self, account: str, cooldown_until_epoch: float | None,
        *, expected_cooldown_until: float | None = None,
        expected_generation: int | None = None,
    ) -> bool:
        if not account:
            return False
        clearing = cooldown_until_epoch is None
        cooldown_ts = (
            self._format_harvest_after(cooldown_until_epoch)
            if cooldown_until_epoch is not None and cooldown_until_epoch > 0
            else None
        )
        now_ts = _now()
        try:
            # Never nest _harvest_rate_limit_lock inside _db_lock (prevents AB-BA deadlock).
            if clearing and expected_generation is not None:
                with self._harvest_rate_limit_lock:
                    if (
                        self._harvest_account_429_generations.get(account, 0)
                        != expected_generation
                        or self._harvest_account_cooldowns.get(account) is not None
                    ):
                        return True
            with self._db_lock, self._connect() as conn:
                if clearing:
                    if expected_cooldown_until is not None:
                        expected_ts = self._format_harvest_after(
                            expected_cooldown_until
                        )
                        conn.execute(
                            """UPDATE chatgpt_account_cooldowns
                               SET cooldown_until=NULL, updated_at=?
                               WHERE account=?
                                 AND NULLIF(cooldown_until,'') IS ?""",
                            (now_ts, account, expected_ts),
                        )
                    elif expected_generation is not None:
                        # Cross-process CAS: when this process holds no prior
                        # cooldown timestamp, only clear already-expired rows so
                        # we never wipe an active cooldown written by another worker.
                        conn.execute(
                            """UPDATE chatgpt_account_cooldowns
                               SET cooldown_until=NULL, updated_at=?
                               WHERE account=?
                                 AND NULLIF(cooldown_until,'') IS NOT NULL
                                 AND NULLIF(cooldown_until,'') <= ?""",
                            (now_ts, account, now_ts),
                        )
                    else:
                        conn.execute(
                            """UPDATE chatgpt_account_cooldowns
                               SET cooldown_until=NULL, updated_at=?
                               WHERE account=?""",
                            (now_ts, account),
                        )
                    if not self._has_active_emergency_quarantine(account):
                        conn.execute(
                            """UPDATE chatgpt_account_health
                               SET state='active',
                                   reason='auto-recovered after cooldown persistence succeeded',
                                   updated_at=?
                               WHERE account=?
                                 AND state='cooldown_persistence_failed'
                                 AND NOT EXISTS (
                                     SELECT 1 FROM chatgpt_account_cooldowns
                                     WHERE account=?
                                       AND NULLIF(cooldown_until, '') IS NOT NULL
                                       AND NULLIF(cooldown_until, '') > ?
                                 )""",
                            (now_ts, account, account, now_ts),
                        )
                    return True
                conn.execute(
                    """INSERT INTO chatgpt_account_cooldowns(
                           account, cooldown_until, updated_at
                       ) VALUES(?, ?, ?)
                       ON CONFLICT(account) DO UPDATE SET
                           cooldown_until = CASE
                               WHEN NULLIF(chatgpt_account_cooldowns.cooldown_until, '') IS NOT NULL
                                AND excluded.cooldown_until IS NOT NULL
                                AND chatgpt_account_cooldowns.cooldown_until > excluded.cooldown_until
                               THEN chatgpt_account_cooldowns.cooldown_until
                               ELSE excluded.cooldown_until
                           END,
                           updated_at = excluded.updated_at""",
                    (account, cooldown_ts, now_ts),
                )
                if not self._has_active_emergency_quarantine(account):
                    conn.execute(
                        """UPDATE chatgpt_account_health
                           SET state='active',
                               reason='auto-recovered after cooldown persistence succeeded',
                               updated_at=?
                           WHERE account=?
                             AND state='cooldown_persistence_failed'""",
                        (now_ts, account),
                    )
            return True
        except Exception:
            logger.warning(
                "chatgpt_account_cooldown_persist_failed account=%s",
                account,
                exc_info=True,
            )
            return False

    def _read_account_cooldown_remaining_seconds(
        self, account: str | None, *, worker_stale: bool | None
    ) -> float | None:
        if not account:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT cooldown_until FROM chatgpt_account_cooldowns WHERE account=?",
                    (account,),
                ).fetchone()
        except Exception:
            return None
        stale_or_unknown = worker_stale is not False
        if row is None:
            return None if stale_or_unknown else 0.0
        raw_ts = row["cooldown_until"]
        if not raw_ts:
            return None if stale_or_unknown else 0.0
        try:
            dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            remaining = dt.timestamp() - time.time()
            if remaining > 0:
                return round(remaining, 1)
            return None if stale_or_unknown else 0.0
        except (TypeError, ValueError, OverflowError):
            return None

    def _pre_submit_retry_delay(self, retry_number: int) -> float:
        ceiling = min(
            self._pre_submit_retry_max_delay,
            self._pre_submit_retry_base_delay * (2 ** max(0, retry_number - 1)),
        )
        if ceiling <= 0:
            return 0.0
        try:
            delay = float(self._jitter_fn(0.0, ceiling))
        except (TypeError, ValueError, OverflowError):
            delay = ceiling
        if not math.isfinite(delay):
            delay = ceiling
        return max(0.0, min(delay, ceiling))

    def _pre_submit_retry_state_allows(
        self,
        job_id: str,
        *,
        attempt_id: str | None = None,
        require_prepared_receipt: bool = False,
    ) -> bool:
        """Re-read durable state before a pre-submit retry.

        A lower-level NOT_SUBMITTED signal is insufficient on its own:
        a previous attempt may already have crossed the durable POST boundary.
        """
        try:
            with self._db_lock, self._connect() as conn:
                job = conn.execute(
                    """
                    SELECT status, submitted_at, outcome_unknown,
                           active_attempt_id
                    FROM chatgpt_jobs
                    WHERE job_id=?
                    """,
                    (job_id,),
                ).fetchone()
                if job is None:
                    return False
                if (
                    job["status"] != "running"
                    or job["submitted_at"] is not None
                    or bool(job["outcome_unknown"])
                ):
                    return False
                if attempt_id is not None and job["active_attempt_id"] != attempt_id:
                    return False
                if require_prepared_receipt:
                    if not attempt_id:
                        return False
                    receipt = conn.execute(
                        """
                        SELECT state
                        FROM chatgpt_session_create_receipts
                        WHERE job_id=? AND attempt_id=?
                        """,
                        (job_id, attempt_id),
                    ).fetchone()
                    if receipt is None or receipt["state"] != "PREPARED":
                        return False
                return True
        except (sqlite3.Error, KeyError, TypeError):
            # Fail closed: a failed durable-state check must never authorize replay.
            return False

    @staticmethod
    def _is_pre_submit_transient_requirements_failure(api, status) -> bool:
        stage = getattr(api, "last_send_stage", None)
        if stage != "requirements":
            return False
        certainty = getattr(api, "last_send_certainty", None)
        if certainty != "NOT_SUBMITTED":
            return False
        failure_status = getattr(api, "last_failure_status", None)
        if failure_status is not None:
            status = failure_status
        return (
            status == 0
            or (
                type(status) is int
                and status >= 500
            )
        )

    def _load_rotation_state(self):
        """Read account rotation state before any send; failures are pre-submit."""
        try:
            return self._cli.load_rotation()
        except Exception as exc:
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "account rotation state cannot be read; send was not attempted",
            ) from exc

    def _active_accounts(self):
        # The vault is intentionally read-only. Validate cookie/token structure
        # from the runtime mirror; writable state remains under runtime_dir.
        if getattr(self, "execution_mode", "all") != "gateway":
            self._sync_runtime_accounts()
        # Validate the canonical vault paths, not the runtime mirror: runtime
        # credential links intentionally point back to the vault, while the
        # vault itself must contain real directories and regular files.
        accounts = self._cli.discover_configured_accounts(str(self.accounts_dir.parent))
        rotation = self._load_rotation_state()
        env_disabled_fn = getattr(self._cli, "_env_disabled_accounts", None)
        env_disabled = set(env_disabled_fn()) if callable(env_disabled_fn) else set()
        operator_disabled = (
            set(rotation.get("operator_disabled", []))
            | env_disabled
        )
        with self._connect() as conn:
            health = {row["account"]: row["state"] for row in conn.execute("SELECT account,state FROM chatgpt_account_health")}
        if getattr(self, "_quarantine_storage_failed", False):
            raise SessionOpsError(
                "DEPENDENCY_UNAVAILABLE",
                "account quarantine persistence failed; all ChatGPT sends are disabled",
            )
        if hasattr(self, "_emergency_quarantine_path"):
            self._refresh_emergency_quarantine()
        if any(
            state == "cooldown_persistence_failed"
            for state in health.values()
        ):
            for recovered_account in self._recover_expired_cooldown_quarantines(
                rotation=rotation, refresh_emergency=False
            ):
                health[recovered_account] = "active"
        emergency_unavailable = set(
            getattr(self, "_emergency_unavailable_accounts", set())
        )
        return tuple(
            account for account in accounts
            if health.get(account, "active") == "active"
            and account not in operator_disabled
            and account not in emergency_unavailable
            and not self._cli.is_unavailable(rotation, account)
        )

    def _validate_create_account(self, requested_account: str) -> tuple[str, ...]:
        """Fail before enqueue when a pinned account is unhealthy or unavailable."""
        active = self._active_accounts()
        if requested_account == "auto":
            if not active:
                raise SessionOpsError("RESOURCE_EXHAUSTED", "no active logged-in accounts")
            return active
        if not re.fullmatch(r"acct[1-9][0-9]*", requested_account):
            raise SessionOpsError("INVALID_ARGUMENT", "invalid account")
        if requested_account not in active:
            state, reason = self._account_health(requested_account)
            env_disabled_fn = getattr(self._cli, "_env_disabled_accounts", None)
            env_disabled = set(env_disabled_fn()) if callable(env_disabled_fn) else set()
            operator_disabled = (
                set(self._load_rotation_state().get("operator_disabled", []))
                | env_disabled
            )
            if requested_account in operator_disabled:
                detail = f"account {requested_account} is operator-disabled"
            elif requested_account not in self._available_credential_accounts():
                detail = f"account {requested_account} has no complete credential set"
            else:
                detail = f"account {requested_account} is unavailable ({state})"
                if reason:
                    detail += f": {reason}"
            raise SessionOpsError("RESOURCE_EXHAUSTED", detail)
        if requested_account != "auto" and self._get_submit_cooldown_until(requested_account) > time.time():
            raise SessionOpsError("RESOURCE_EXHAUSTED", f"account {requested_account} is in submit cooldown", retryable=True)
        return active

    def _admissible_accounts(self, accounts) -> list[str]:
        if getattr(self, "_quarantine_storage_failed", False) or (hasattr(self, "_quarantine_fatal_path") and os.path.lexists(self._quarantine_fatal_path)):
            raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "account quarantine persistence failed; sends disabled")
        if hasattr(self, "_emergency_quarantine_path") and hasattr(getattr(self, "_cli", None), "_file_lock"):
            self._refresh_emergency_quarantine()
        cand = [a for a in accounts if a not in getattr(self, "_emergency_unavailable_accounts", ())]
        if not cand or not hasattr(self, "database_path"): return cand
        with self._connect() as conn:
            st = {r["account"]: r["state"] for r in conn.execute(f"SELECT account,state FROM chatgpt_account_health WHERE account IN ({','.join('?' * len(cand))})", cand)}
        return [a for a in cand if st.get(a, "active") == "active"]

    def _available_credential_accounts(self):
        self._sync_runtime_accounts()
        return tuple(self._cli.discover_configured_accounts(str(self.accounts_dir.parent)))

    def _write_prompt(self, prompt: str):
        if not isinstance(prompt, str) or not prompt or len(prompt) > 32768:
            raise SessionOpsError("INVALID_ARGUMENT", "prompt must contain 1..32768 characters")
        filename = uuid.uuid4().hex + ".txt"
        path = self.prompt_dir / filename
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        dir_fd = os.open(self.prompt_dir, dir_flags)
        fd = None
        try:
            directory_stat = os.fstat(dir_fd)
            if not stat.S_ISDIR(directory_stat.st_mode):
                raise SessionOpsError("DEPENDENCY_UNAVAILABLE", "prompt directory is not a directory")
            os.fchmod(dir_fd, 0o700)
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(filename, flags, 0o600, dir_fd=dir_fd)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = None
                fh.write(prompt)
        except BaseException:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(filename, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        finally:
            os.close(dir_fd)
        return str(path)
