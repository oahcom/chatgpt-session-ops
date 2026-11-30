# MCP Events: Job and WorkItem terminal events

## Design

The event path is owned by `chatgpt-session-ops`; it has no Sender Gateway, Sender client, polling bridge, or second job system.

1. The authenticated principal creates a WorkItem and may link one or more confirmed ChatGPT conversations to it with `session.link`. These are source sessions only; the ChatGPT-supplied webhook callback URL is the notification destination.
2. The immutable WorkItem owner calls `work_item.finish` with `completed` or `cancelled`. `SecureWorkItemStore.finish_work_item()` writes the terminal state, audit rows, session unlink records, and exactly one WorkItem completion event into one SQLite transaction.
3. `MCPEventsStore` stores the Job and WorkItem outboxes, subscriptions, and deliveries in the same database, but the resource identities are distinct. Job events use the internal ChatGPT execution-queue `job_id` from `chatgpt_jobs`; WorkItem events use `work_item_id` from `work_items`. A WorkItem ID is never queried as a Job ID. WorkItem payloads identify the WorkItem, terminal result, completion time, and linked conversation IDs; they never copy conversation content.
4. Only the immutable WorkItem owner may call `work_item.finish`. Delegated writers may update non-terminal status, but cannot complete/cancel the WorkItem or trigger its completion event. Job event ownership is independently checked against the authoritative `chatgpt_jobs` row. Event ownership and subscriptions are scoped to the exact tenant, principal, resource type, and resource ID.
5. The ChatGPT-provided webhook callback URL is the destination: ChatGPT binds it to the Work chat that created the subscription and delivers events back into that subscribed chat. The MCP server must not accept a caller-supplied `conversation_id` as a routing instruction. Job subscriptions optionally filter by `job_id`; WorkItem subscriptions optionally filter by `work_item_id`. Omitting the relevant filter subscribes that Work chat to all matching events owned by the authenticated tenant/principal. The WorkItem payload may include `source_conversation_ids` for context; these identify source sessions linked to the WorkItem and are never routing targets.
6. The former destination-`conversation_id` filter affects only subscriptions that were already stored before the v2 schema change (the pre-v2 legacy subscription set). On upgrade from schema v1, those legacy subscriptions are deactivated and their pending deliveries are failed closed; historical outbox rows are retained. This is a one-time compatibility boundary for the old filter semantics, not a restriction on all subscriptions. Subscriptions created under schema v2 or later are not deactivated by that migration and are not subject to the former destination-conversation filter: v2 accepts only the optional `job_id` application filter, while the ChatGPT-provided callback URL remains the delivery destination bound to the subscribed Work chat. The v2 migration does not run against already-v2 databases. The v4 schema separately binds the callback-verification cache to a keyed fingerprint of the exact subscription ID and webhook signing secret. A v3 database receives a new empty fingerprint column, so its next use must complete a fresh challenge without discarding the old cache column. Existing v2+ subscriptions remain active during the v4 migration, but old verification-cache rows have no fingerprint and therefore cannot bypass the next challenge after a subscription refresh, subscription-identity change, or secret change.
7. One in-process dispatcher delivers pending callbacks with bounded retries and Standard Webhooks signatures. Delivery is at-least-once, not end-to-end exactly-once: a crash after remote 2xx but before the local delivered commit can cause a retry. The stable `eventId` lets receivers deduplicate; failed delivery remains durable for retry.

The default callback POST has one **5-second monotonic end-to-end deadline** that starts before DNS resolution and is shared by DNS, TCP connect, TLS handshake, and response-body reads. DNS has its own 5-second cap but may use only the remaining request budget; it cannot add a second timeout window. DNS resolver threads are daemonized and bounded, and expired requests do not start new resolver work.

The event store key is separate from the database file. `SO_MCP_EVENTS_DB`, if configured, must resolve to the same file as the WorkItem database; a second database is rejected because it would break atomicity. `SO_MCP_EVENTS_KEY_FILE` must contain a raw 32-byte key in a regular, non-symlink file owned by the service user with exact mode `0400` or `0600`.

### Encryption-key lifecycle and recovery

The Events encryption key is **immutable for the lifetime of this database**. In-place key rotation is deliberately unsupported: replacing the key without re-encrypting every current and previous subscription secret makes those rows undecryptable. Startup stores a keyed SHA-256 check value in `event_key_metadata`; a later startup with a different key fails before the dispatcher starts. When upgrading a database created before this check existed, startup first verifies that the supplied key decrypts every stored subscription secret before recording the check value. The check value is not the encryption key and cannot be used to decrypt subscription secrets.

Back up the WorkItem/Events SQLite database with SQLite's online backup API (or another SQLite-consistent backup method). Do not copy only the main `.sqlite3` file while WAL mode is active: committed rows may still be in `-wal`. Keep the backup directory at mode `0700` or stricter and the backup file at `0600` or stricter; tighten and verify permissions immediately after the backup API returns. The source database directory is service-owned `0700`, and the DB/WAL/SHM/journal artifacts are `0600`; the application re-checks this on open and after Events transactions. Back up the exact 32-byte key separately in an encrypted secret manager or equivalent access-controlled secret backup. The database backup and its matching key form one recovery set; never place the raw key in the database backup, repository, logs, or ticket.

Restore the SQLite database to the new host using the SQLite backup API, restore the matching key file with owner-only mode `0400` or `0600`, then start MCP. Startup verifies the key/database pairing before enabling delivery. A database restored without its matching key must remain stopped; do not generate a replacement key and leave old subscriptions active. If the matching key is irrecoverably lost, stop MCP and take a fresh consistent database backup first. Then run this transaction against the WorkItem database:

```sql
BEGIN IMMEDIATE;
DELETE FROM event_deliveries;
DELETE FROM event_subscriptions;
DELETE FROM callback_verifications;
DELETE FROM event_key_metadata WHERE singleton=1;
COMMIT;
```

Keep `event_outbox` and all WorkItem data. Provision a new key and restart; all former subscriptions are gone and their ChatGPT Work conversations must explicitly subscribe again. Historical outbox rows are retained but are not automatically replayed as part of this recovery procedure.

There is no re-encryption migration, so interrupted rotation and rotation rollback are not supported operations. A wrong-key startup is fail-closed and does not modify the existing key metadata or subscription rows. Recovery is either restore the matching database/key pair or deliberately discard all subscriptions and re-establish them with a new key.

## Lifecycle boundary

`work_item.finish` is a narrow v0.1 Owner-only terminal operation. It prevents generic `work_item.update` from setting terminal statuses and atomically commits the terminal projection, audit, SessionLink unlink, stable idempotency receipt, and optional completion Outbox event. It is not the full Owner Acceptance/cancellation model: there is no immutable Acceptance record bound to WorkItemSpec, Assignment, head SHA, and required Evidence, and cancellation has no separate immutable cancellation record or required reason. A delivered `chatgpt.job.completed` event is a terminal-state notification, not Acceptance evidence. Keep #196/#166 open until those lifecycle semantics are implemented; the event publisher must ultimately be called by the authoritative Acceptance/cancellation transaction.

## Direct ChatGPT execution

- `chatgpt.session.create` and `chatgpt.session.send` use `ChatGPTDirectClient`, an in-process adapter over the repository's existing `scripts/chatgpt_send.py` implementation. There is no Sender Gateway, HTTP sidecar, mTLS client, or separate worker service.
- The adapter persists requests in `chatgpt_jobs` in the canonical WorkItem SQLite database and runs them through one bounded executor thread. Capacity is nine outstanding jobs total (one active plus eight queued); admission fails fast when full. This queue is deliberately retained to prevent bursts of MCP calls from overwhelming account/session operations.
- Every request supplies a stable UUIDv4 `idempotency_key`. The key is bound to the operation and canonical request hash; an exact retry returns the original job, while reuse with changed or unverifiable arguments is rejected. `chatgpt.job.get` reads the durable job state.
- On restart, queued jobs are resubmitted. A job that was `running` at process death is marked `OUTCOME_UNKNOWN` and is never replayed automatically because the remote side effect may already have happened.
- New-session account availability is checked before enqueue and again before execution. Existing-session sends require the conversation to belong to the authenticated tenant/principal and remain pinned to its recorded account. Anonymous fallback is disabled for the direct MCP runtime.
- A send that is not positively confirmed is reported as `OUTCOME_UNKNOWN`; the queue does not rotate to another account or automatically repeat the remote POST. `chatgpt.session.read` reads only sessions owned by the authenticated tenant/principal.
- ChatGPT execution Jobs and WorkItem lifecycle are distinct. Job terminal events use `chatgpt.job.completed`, `chatgpt.job.failed`, or `chatgpt.job.cancelled`; WorkItem lifecycle uses `chatgpt.work_item.completed` or `chatgpt.work_item.cancelled` with `work_item_id`.

## Reliability and security

- Event creation and terminal WorkItem state commit or roll back together. A process crash cannot leave a completed WorkItem without its outbox event.
- Tenant and principal identity come from verified MCP authentication, never from event payload arguments. Subscription identity is the authenticated tenant/principal, event name, callback URL, and optional WorkItem filter; there is no caller-supplied destination conversation ID. Owner-level aggregation is strictly scoped by the authenticated tenant/principal in the outbox query; another owner’s events cannot enter the subscription. Before each callback, current WorkItem read/write access for the event owner is rechecked; an authorization failure is terminal for that delivery and sends no callback.
- Subscription secrets are AES-GCM encrypted. Callback challenge verification and per-delivery Standard Webhooks signatures are enforced. Subscribe challenge I/O and unsubscribe database mutations run off the ASGI event loop.
- Every `MCPEventsStore` instance for the same canonical database path shares a process-wide reader/writer delivery barrier. Up to eight global callbacks and two callbacks per subscription may run concurrently; unsubscribe takes the exclusive side and waits for every in-flight callback before deactivating the subscription. Lease tokens and subscription generations fence stale workers. This unsubscribe barrier is process-local; the SQLite leases still coordinate claims across processes.
- Callback destinations require public HTTPS; DNS is validated and the selected public address is pinned for the request. Redirects and ambient proxies are not used.
- DNS resolution is bounded to 5 seconds; the pinned HTTPS callback connection has a 5-second wall-clock watchdog that interrupts TCP connect, TLS handshake, response headers, and response-body reads. The socket timeout remains an additional inactivity guard.
- Delivery uses persistent leases, bounded retry/backoff, idempotent event IDs, and retention cleanup. One dispatcher coordinator supervised by the MCP ASGI lifespan uses at most eight bounded delivery workers, batch size 32 by default (maximum 128), per-subscription concurrency two, and a five-second fallback scan. Post-commit wakeup notifications accelerate scans but are not authoritative.
- Dispatcher shutdown waits at most 30 seconds for an in-flight batch and up to 30 seconds for worker/coordinator termination. Uvicorn has a 5-second graceful request-shutdown budget. The 1900-second systemd stop budget covers in-flight ChatGPT sends (up to 1800 seconds), request drain, and bounded event drain.

## Verification

- Local full-suite run on the current source tree: **1,419 passed, 13 skipped, 1,612 subtests passed**. The unittest discovery pass ran **1,409 tests** with 13 expected skips; the direct-client pytest suite ran **20 passed**; tools/tests guards ran **58 passed**.
- Python compilation and `git diff --check` passed. The SO-MCP unit has no unit-specific `systemd-analyze verify` errors; the host may emit unrelated warnings for other installed system units.
- GitHub Actions run **#908** on ancestor head `091ca8a` passed all four jobs, including direct-client pytest, real MCP SDK integration, and real memory-stdio E2E. Run **#910** is validating parent head `90b9dc3`; the new exact PR head must receive its own green CI run before merge.
- These checks do not replace real ChatGPT Work callback/resumption acceptance, actual OAuth scope verification, production deployment preflight, or the staged `TimeoutStopSec=1900` migration. PR #163 remains Draft until those external gates are closed.

## Phase 2A terminal-event convergence

`event_outbox` is the sole authoritative outbound event source, and `MCPEventDispatcher` is the sole outbound delivery dispatcher. The persistent outbox is authoritative; wakeup notifications are hints only and periodic scans recover missed wakeups. Delivery remains at-least-once; receivers deduplicate by stable `eventId`.

Job terminal transitions are emitted atomically with the `chatgpt_jobs` status update in the same SQLite transaction. `chatgpt_jobs.terminal_version` advances for each distinct terminal status transition. The logical event key is `chatgpt.job.terminal:<job_id>:<terminal_version>`. External `eventId` retains the `evt_` prefix contract. Event names are distinct: `chatgpt.job.completed` for succeeded Jobs, `chatgpt.job.failed` for failed Jobs, and `chatgpt.job.cancelled` when `error_json.code` is `CANCELLED` (without changing the existing Job status CHECK contract).

WorkItem lifecycle notifications use separate `chatgpt.work_item.completed` / `chatgpt.work_item.cancelled` names, `work_item_id`, and `chatgpt.work_item.terminal:<work_item_id>` identity. They are never represented as Job events. Manually finalizing a WorkItem does not imply Job success.

The historical table is `job_event_outbox` and appears in legacy inspection/archive tooling only. Historical inspection is read-only; historical `no_subscribers` rows are not replayed, unknown production rows are not migrated, archive snapshots are preserved, and no historical drain is claimed without database evidence.

The repository's A10 target-conversation-ID and A27 thinking-model-selection requirements retain their existing definitions and regression tests. They do not establish separate original Phase-2 A10/A27 definitions.

## Phase 2A dispatcher implementation

The dispatcher uses a fixed eight-worker executor and submits one durable claim per worker per wave, up to the configured batch bound. The store claims under `BEGIN IMMEDIATE`; per-subscription in-flight counts cap claims at two, and a same-entity earlier-pending check prevents later events for a Job/WorkItem from overtaking an earlier event. Remote I/O occurs after the claim transaction commits. The shared reader/writer barrier allows concurrent deliveries while making unsubscribe wait for in-flight callbacks. Metrics expose pending queue depth, oldest pending event age, retry count, expired leases, subscribers with backlog, maximum subscriber backlog, and total subscriber backlog.

### Phase 2A final verification (2026-11-30)

- `git diff --check`: passed.
- `python3 -m pytest -q tests tools/tests --disable-warnings`: **1,984 passed, 14 skipped, 1,694 subtests passed**.
- `python3 -m unittest discover -s tests -q`: **1,573 tests ran, 14 skipped; OK**.
- Targeted dispatcher/outbox coverage includes global eight-worker bounding, per-subscriber two-in-flight enforcement, slow-subscriber isolation, same-entity ordering, unsubscribe waiting for in-flight deliveries, post-commit wakeup, periodic lost-wakeup recovery, and delivery metrics.


### Authoritative terminal publication and metrics

- `chatgpt.job.completed`, `chatgpt.job.failed`, and `chatgpt.job.cancelled` are produced only by the SQLite `chatgpt_jobs` terminal-transition trigger. A nonterminal-to-terminal transition increments `terminal_version`, writes one canonical outbox row, and creates only deliveries for subscriptions matching tenant, principal, event name, and optional `job_id` filter in the same transaction. Repeated terminal updates do not create another event; a later retry transition through a nonterminal state advances the version and creates a new event. The existing recoverable `FINALIZATION_PENDING` failure marker is also treated as an intermediate observation when its existing finalizer later changes the Job to `succeeded`; the trigger emits that new completed version without rewriting the submission/finalization state machine.
- The trigger derives event name, status, `error_code`, `completed_at`, `outcome_unknown`, and `terminal_version` from the persisted Job row. A failed row is classified as cancelled only when its persisted `error_json.code` is `CANCELLED`. The legacy explicit Job publishers are disabled; `publish_job_terminal_in_transaction()` remains a validation-only compatibility entry point and never writes an event.
- `chatgpt.work_item.completed` and `chatgpt.work_item.cancelled` remain a separate WorkItem publisher path. It reads the authoritative WorkItem row, owner, terminal status, timestamp, and linked source sessions on the caller's active connection and does not commit that transaction.
- Job delivery authorization re-reads the authoritative `chatgpt_jobs` row and verifies the allowed event/status mapping and exact `terminal_version`; payload claims cannot grant access. Job and WorkItem identity fields are type-separated.
- Dispatcher metrics: `queue_depth` counts **pending only**; `outstanding` counts `pending + sending`. For compatibility, `retry_count` remains the count of pending deliveries whose `attempts > 0` (not a sum of attempts). The new `outstanding_retry_count` is the current cumulative retry-attempt count across pending + sending deliveries (`SUM(max(attempts - 1, 0))`); it is not a historical lifetime counter. Completed and permanently failed deliveries are excluded from outstanding retry counts.
