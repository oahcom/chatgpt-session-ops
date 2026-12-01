# Phase 2B: asynchronous POST acceptance and leased GET reconciliation

## Acceptance boundary

`POSTING` is durably recorded before the conversation POST. On HTTP 200, the
response-header callback atomically records the accepted message ID, submission
timestamp, HTTP status, Job phase `RECONCILE_PENDING`, and a `pending`
`chatgpt_job_reconciliations` row. The Job status vocabulary remains
`queued/running/succeeded/failed`; `RECONCILE_PENDING` is a phase, not a Job
status. After that commit, the submit worker returns without reading SSE or
performing a GET. The reconciliation row is the durable scheduling source of
truth.

## Durable state and A15 ownership

`chatgpt_job_reconciliations` has one row per accepted Job and stores the pinned
account, canonical `user_message_id`, `submitted_at`, HTTP 200, state,
`next_probe_at`, attempts, claim holder/fencing token, last error and update
time. `chatgpt_reconcile_leases` stores one account lease with UUID holder,
monotonically increasing fencing token and expiry.

The reconciler first acquires a nonblocking Linux `flock` on the same permanent
account lock sidecar used by submit workers (`account_submit_lock_path(account)`
plus `.lock.flock`). It then acquires the SQLite lease in a short transaction.
The existing account submit lock also takes this flock, so POST and GET
critical sections exclude each other across processes. A failed flock or a
valid competing SQLite lease results in zero GETs. Lock files live beside the
configured runtime `account-rotation.json`; account IDs are represented only
by the existing stable SHA-256-derived lock filename.

Leases expire after 90 seconds and renew every 20 seconds. Each new acquisition
increments the persisted fencing token. Claims are checked before and after
each GET and immediately before evidence persistence/finalization. A stale
holder cannot commit, terminalize a Job, or release a newer lease. Process
death releases flock in the kernel; expiry and the next fencing token permit
safe recovery of abandoned `leased` rows.

## Probe policy

The worker has bounded independent capacity and performs only the existing
authenticated conversation/status GETs. GET connect/read/total timeouts are
5/15/25 seconds. Retry delay is persisted full jitter:
`uniform(0, min(2 * 2^n, 120))` seconds. HTTP 429 additionally honors the pinned
account cooldown. Defaults are 140 attempts or 7200 seconds from `submitted_at`
(`SO_RECONCILE_MAX_ATTEMPTS` and `SO_RECONCILE_MAX_AGE_SECONDS`, each validated
as at least one).

Confirmed terminal evidence uses the existing authoritative finalization path
and trigger-owned terminal event. Transient errors and incomplete assistant
turns return to `pending` with persisted scheduling. Exhaustion, conversation
404, or pinned-account auth rejection 401/403 moves the row to
`outcome_unknown` and finalizes the Job as failed with `outcome_unknown=1` and
non-retryable `OUTCOME_UNKNOWN`. Existing #253/#265 account quarantine effects
are retained for 401/403. No state after `POST_STARTED` can authorize another
POST; `outcome_unknown` is terminal for automated reconciliation and replay.

## Restart, shutdown and observability

Startup discovery selects due `pending` rows and `leased` rows whose account
lease expired. Shutdown stops new claims, lets in-flight GETs finish or aborts
them without a stale commit, and leaves unfinished rows durable. Pending
counts must be reported separately from total outstanding work; outstanding
work includes both `pending` and `leased`, while `outcome_unknown` is terminal
and excluded from active scheduling. Operational inspection should query
`state`, `next_probe_at`, `probe_attempts`, `submitted_at`, lease expiry and
fencing token together; never infer POST safety from a missing reconciliation
row or missing response metadata.
