# MCP Events Operations

## 1. Purpose and operational scope

This runbook defines the operational metrics, alert rules, response procedures, and recovery boundaries for MCP Events in the single-process `so-mcp` deployment after Gateway retirement.

The active architecture is:

- One `so-mcp` process owns the Events runtime.
- The Events dispatcher runs in-process; it is not a separately managed worker service.
- Event creation and outbox insertion use the same SQLite database and an atomic transaction. An event must not be committed without its corresponding outbox work being committed in that transaction.
- Delivery attempts, leases, retries, callback outcomes, subscriptions, and dispatcher health are represented by the active Events store.
- The quarantined 75-row legacy Sender Outbox is not part of this runtime. **It must NEVER be replayed**, imported, or treated as an authoritative source of pending deliveries.

Do not operate this deployment as though it still has a separate Gateway or external dispatcher. Operational checks and recovery actions must target the active `so-mcp` process and its active SQLite store.

### Health endpoints

- `/healthz` is a liveness check. It answers whether the process is alive. It is not evidence that Events delivery is healthy.
- `/readyz` is the readiness endpoint. Its Events section reports the Events enablement state and the in-process dispatcher and store health snapshot. Use it for Events readiness and alert evaluation.

The health probe defaults to:

- URL: `http://127.0.0.1:8791/readyz`
- Output format: `json`
- Timeout: `5.0` seconds

A readiness response has the following nested structure:

```json
{
  "status": "ready",
  "reasons": [],
  "events": {
    "enabled": true,
    "dispatcher": {},
    "store": {
      "outbox": {},
      "subscriptions": {},
      "callbacks": {},
      "storage": {}
    }
  }
}
```

The actual dispatcher, outbox, subscription, callback, and storage objects contain the health metrics used by the probe. `dispatcher.last_loop_at` is a Unix timestamp represented as a floating-point number. `outbox.last_status_class` is a mapping of HTTP status classes to integer counts, with the allowlisted keys `2xx`, `3xx`, `4xx`, `5xx`, and `other`.

## 2. Probe operation

Run the standard-library-only probe from the repository root:

```bash
python3 scripts/check_so_mcp_events_health.py
```

The default command reads `http://127.0.0.1:8791/readyz` and emits compact JSON. To select text output:

```bash
python3 scripts/check_so_mcp_events_health.py --format text
```

To specify an endpoint or timeout:

```bash
python3 scripts/check_so_mcp_events_health.py \
  --url http://127.0.0.1:8791/readyz \
  --timeout 5
```

To require Events to be enabled:

```bash
python3 scripts/check_so_mcp_events_health.py --require-events-enabled
```

To evaluate a captured readiness payload without making an HTTP request:

```bash
python3 scripts/check_so_mcp_events_health.py \
  --snapshot-file /path/to/readyz-snapshot.json
```

Use `-` as the snapshot filename to read JSON from standard input:

```bash
cat /path/to/readyz-snapshot.json | \
  python3 scripts/check_so_mcp_events_health.py --snapshot-file -
```

The probe does not follow HTTP redirects. A 3xx response is reported as `RedirectRefused`. Invalid or non-object JSON payloads are reported as `InvalidPayload`. Error reports expose bounded error categories rather than exception messages, request headers, credentials, or response bodies.

### Exit codes

| Exit code | Status | Meaning |
|---:|---|---|
| `0` | `ok` | No active alert |
| `1` | `warning` | One or more warning alerts and no critical alert |
| `2` | `critical` | One or more critical alerts, or the probe cannot obtain a valid readiness snapshot |

When both warning and critical alerts exist, the report status and exit code are critical.

The JSON report includes `status`, `exit_code`, `http_status`, a bounded `summary`, and an `alerts` list. Each alert includes its exact `rule_id`, `severity`, `message`, and `runbook_ref`.

## 3. Architecture, shutdown, and recovery boundaries

### Single-process ownership

The in-process dispatcher is part of `so-mcp` lifecycle management. Do not start a second dispatcher against the same database as a recovery shortcut. Do not infer dispatcher health from `/healthz`; inspect `/readyz` and the probe's dispatcher metrics.

The service shutdown budget must retain:

```ini
TimeoutStopSec=1900
```

This accommodates the configured shutdown/drain behavior. Do not reduce the stop timeout as an ad hoc response to a stuck delivery without first establishing the actual shutdown and lease state.

### SQLite consistency and backups

Event creation and outbox insertion depend on same-SQLite atomicity. Backups and recovery must preserve a consistent database state, including the relationship between Events and their outbox records.

Use the paired SQLite online backup API and the immutable key-file recovery procedure documented in:

- `docs/DEPLOY-so-mcp.md`
- `docs/mcp-events-poc.md`

The `SO_MCP_EVENTS_KEY_FILE` is an immutable recovery dependency for encrypted subscription material. Preserve the correct key file with the corresponding database backup. Do not rotate, replace, regenerate, or edit it as an improvised repair for decryption failures. A database backup without its matching key-file recovery material is not a complete recovery set.

Follow the deployment and proof-of-concept documents for the supported backup, restore, and key-file procedures. Do not substitute a raw live-database file copy for the documented paired SQLite online backup process.

### Prohibited manual recovery actions

Never:

- Manually edit delivery lease fields or lease timestamps in SQLite.
- Manually edit encrypted subscription rows or attempt to reconstruct their ciphertext.
- Reset, rewind, or replay the event cursor to compensate for `events_without_subscribers`.
- Replay the quarantined 75-row legacy Sender Outbox.
- Start an additional dispatcher against the production database.
- Delete pending, failed, or dead-letter rows to make readiness appear healthy.

These actions can break delivery ownership, duplicate work, invalidate encryption assumptions, or conceal lost fan-out. Use the supported application lifecycle, retry, backup, and recovery mechanisms instead.

An `events_without_subscribers` count is an observation about fan-out at event creation time. It is not a backlog that can be repaired by replaying a cursor. Investigate subscription coverage and event routing for future events; do not retroactively replay the cursor.

## 4. Alert thresholds

The following are the exact default values from `AlertThresholds`. All thresholds can be overridden with the corresponding command-line option, using the field name with underscores converted to hyphens.

| Threshold option | Default | Operational meaning |
|---|---:|---|
| `max_loop_age_seconds` | `60.0` | Maximum dispatcher heartbeat age |
| `warn_pending_age_seconds` | `60.0` | Pending-age warning threshold |
| `crit_pending_age_seconds` | `120.0` | Pending-age critical threshold |
| `warn_pending_count` | `20` | Pending-count warning threshold |
| `crit_pending_count` | `100` | Pending-count critical threshold |
| `crit_consecutive_errors` | `1` | Consecutive dispatcher errors trigger critical |
| `crit_retry_exhausted` | `1` | Retry exhaustion triggers critical |
| `warn_callback_5xx` | `3` | Callback HTTP 5xx warning threshold |
| `crit_callback_5xx` | `10` | Callback HTTP 5xx critical threshold |
| `warn_callback_410` | `1` | Callback HTTP 410 warning threshold |
| `crit_callback_410` | `5` | Callback HTTP 410 critical threshold |
| `warn_callback_413` | `1` | Callback HTTP 413 warning threshold |
| `crit_callback_413` | `5` | Callback HTTP 413 critical threshold |
| `warn_callback_verification_failures` | `1` | Callback verification warning threshold |
| `crit_callback_verification_failures` | `5` | Callback verification critical threshold |
| `crit_secret_decryption_failures` | `1` | Secret decryption failures trigger critical |
| `warn_sqlite_busy_errors` | `1` | SQLite busy/locking warning threshold |
| `crit_sqlite_busy_errors` | `5` | SQLite busy/locking critical threshold |
| `warn_events_without_subscribers` | `1` | Events without matching subscribers trigger warning |
| `warn_wal_bytes` | `52428800` (50 MiB) | SQLite WAL warning threshold |
| `crit_wal_bytes` | `209715200` (200 MiB) | SQLite WAL critical threshold |

The probe validates that thresholds are finite and non-negative. Where warning and critical pairs exist, the warning value must not exceed the critical value.

Threshold comparisons use greater-than-or-equal semantics, except the dispatcher heartbeat check, which alerts when its calculated age is strictly greater than `max_loop_age_seconds`.

## 5. Alert rules and runbooks

Each rule below uses the exact identifier emitted by the probe. The `runbook_ref` value points to the corresponding anchor in this document.

### Probe and readiness failures

<a id="probe-errors"></a>
#### `probe_error`

**Severity:** critical.

The probe could not obtain a valid readiness snapshot, received an unexpected HTTP status, or found an invalid Events state.

**Response:**

1. Confirm that the `so-mcp` process is running.
2. Check the service logs for startup, endpoint, SQLite, or serialization errors.
3. Confirm that the configured readiness URL is reachable from the probe execution environment.
4. Inspect the `/readyz` response directly, taking care not to publish credentials or sensitive payloads.
5. If the endpoint returns malformed JSON, investigate the server response rather than editing or fabricating a snapshot.

The probe uses bounded error categories. A `RedirectRefused` category means a 3xx response was deliberately not followed. An `InvalidPayload` category means the response was not a valid JSON object.

#### `snapshot_unavailable`

**Severity:** critical.

The server explicitly reports that it could not produce an Events health snapshot.

**Response:**

1. Check the `so-mcp` logs for the snapshot collection failure.
2. Check database availability and SQLite errors.
3. Verify that the Events store can produce its health snapshot.
4. Restore service through the supported application and database recovery procedures if the underlying store is damaged.

<a id="readiness-degraded"></a>
#### `http_503`

**Severity:** critical.

The readiness endpoint returned HTTP 503.

**Response:**

1. Inspect the `status` and `reasons` fields in the readiness payload, if available.
2. Review the specific Events alerts below.
3. Check the service logs and active SQLite health.
4. Do not treat a successful `/healthz` response as proof that Events readiness has recovered.

#### `server_degraded`

**Severity:** critical.

The readiness payload reports `status: degraded` without a more specific mapped critical Events reason.

**Response:**

1. Inspect the readiness `reasons` list.
2. Compare it with the dispatcher, outbox, callback, and storage metrics in the same snapshot.
3. Identify the underlying subsystem and follow its corresponding runbook.
4. Verify that `/readyz` reports ready after remediation.

<a id="events-disabled"></a>
#### `events_disabled_required`

**Severity:** critical.

Events are disabled while the probe was explicitly invoked with `--require-events-enabled`.

**Response:**

1. Confirm whether Events are intended to be enabled in this deployment.
2. Verify the service configuration and deployment environment.
3. If Events are required, correct the configuration through the deployment process and restart the service as documented.
4. Re-run the probe with `--require-events-enabled`.

If Events are intentionally disabled, do not use `--require-events-enabled` for that deployment's health policy.

### Dispatcher health

<a id="dispatcher-stopped"></a>
#### `dispatcher_stopped`

**Severity:** critical.

The in-process Events dispatcher reports that it is not running.

**Response:**

1. Check `so-mcp` startup and shutdown logs.
2. Confirm Events are enabled.
3. Inspect dispatcher startup and stop counters and the last exception category.
4. Restart only through the supported `so-mcp` service lifecycle.
5. Verify that the dispatcher reports running and its heartbeat advances.

<a id="dispatcher-stale"></a>
#### `dispatcher_stale`

**Severity:** critical.

The dispatcher heartbeat is older than `max_loop_age_seconds`, which defaults to `60.0` seconds.

**Response:**

1. Check whether the process is blocked, overloaded, or shutting down.
2. Inspect pending work, consecutive errors, and SQLite busy/locking metrics.
3. Review service logs around the last heartbeat.
4. Do not manually modify leases to make the dispatcher appear active.
5. Confirm that the heartbeat advances after remediation.

#### `dispatcher_not_progressing`

**Severity:** critical.

The outbox has pending work but the dispatcher has no recorded heartbeat.

**Response:**

1. Check dispatcher startup and lifecycle logs.
2. Confirm that the in-process dispatcher is enabled and running.
3. Inspect database access and initialization errors.
4. Use the supported service lifecycle to restore the dispatcher.
5. Verify that a heartbeat is recorded and pending work progresses.

<a id="dispatcher-errors"></a>
#### `consecutive_errors`

**Severity:** critical.

The dispatcher has reached the `crit_consecutive_errors` threshold, which defaults to `1`.

**Response:**

1. Inspect the dispatcher's last exception category and timestamp.
2. Review service logs for the corresponding failure.
3. Check callback availability, subscription decryption, and SQLite health.
4. Correct the underlying fault before restarting the service.
5. Verify that the consecutive error count stops increasing and normal progress resumes.

### Pending outbox and retry health

<a id="pending-backlog"></a>
#### `pending_age_warning`

**Severity:** warning.

The oldest pending delivery age is at least `warn_pending_age_seconds` (default `60.0`) and below the critical threshold.

**Response:**

1. Inspect pending count and dispatcher heartbeat.
2. Check callback endpoint availability and recent callback outcomes.
3. Check whether retries or SQLite contention are slowing progress.
4. Monitor whether the oldest pending age decreases.

#### `pending_age_critical`

**Severity:** critical.

The oldest pending delivery age is at least `crit_pending_age_seconds` (default `120.0`).

**Response:**

1. Treat this as a delivery backlog requiring investigation.
2. Check dispatcher progress and consecutive errors.
3. Inspect callback 5xx, 410, 413, and verification failure counts.
4. Check SQLite busy/locking errors.
5. Restore the failing dependency or service component and confirm that the backlog drains.

#### `pending_count_warning`

**Severity:** warning.

The pending delivery count is at least `warn_pending_count` (default `20`) and below the critical threshold.

**Response:**

1. Inspect the oldest pending age and dispatcher heartbeat.
2. Determine whether the count is increasing or draining.
3. Check callback response metrics and SQLite contention.
4. Continue monitoring until the count returns below the warning threshold.

#### `pending_count_critical`

**Severity:** critical.

The pending delivery count is at least `crit_pending_count` (default `100`).

**Response:**

1. Check dispatcher progress and service logs.
2. Identify callback or storage failures preventing delivery.
3. Correct the underlying issue and allow the supported dispatcher to drain pending work.
4. Do not delete outbox rows or manually edit leases to reduce the count.

<a id="retry-exhaustion"></a>
#### `retry_exhausted`

**Severity:** critical.

The retry-exhausted count is at least `crit_retry_exhausted` (default `1`).

**Response:**

1. Inspect the affected delivery's failure information through supported application diagnostics.
2. Determine whether the destination is invalid, unavailable, or rejecting requests.
3. Correct the callback endpoint or subscription configuration through supported interfaces.
4. Use only the application's supported retry or dead-letter handling procedures.
5. Never manually rewrite delivery state or replay the legacy Sender Outbox.

### Callback outcomes

<a id="callback-failures"></a>
#### `callback_5xx_warning` and `callback_5xx_critical`

**Severity:** warning at `warn_callback_5xx` (default `3`); critical at `crit_callback_5xx` (default `10`).

The callback HTTP 5xx count has reached the configured threshold.

**Response:**

1. Check destination service availability and its server-side logs.
2. Inspect network and timeout failures.
3. Determine whether failures affect one subscription or multiple destinations.
4. Confirm that callbacks recover and retry processing makes progress.

<a id="callback-410"></a>
#### `callback_410_warning` and `callback_410_critical`

**Severity:** warning at `warn_callback_410` (default `1`); critical at `crit_callback_410` (default `5`).

The callback destination returned HTTP 410.

**Response:**

1. Treat 410 as a destination or subscription lifecycle signal, not a transient server error.
2. Verify that the callback URL and subscription are still valid.
3. Coordinate endpoint replacement or subscription retirement with the owning service.
4. Use supported subscription management procedures; do not edit encrypted subscription rows.

<a id="callback-413"></a>
#### `callback_413_warning` and `callback_413_critical`

**Severity:** warning at `warn_callback_413` (default `1`); critical at `crit_callback_413` (default `5`).

The callback destination returned HTTP 413.

**Response:**

1. Inspect the destination's request-size limits.
2. Determine whether the event payload or destination configuration is incompatible.
3. Coordinate a supported payload or endpoint change.
4. Verify successful callback delivery after the correction.

<a id="callback-verification"></a>
#### `callback_verification_warning` and `callback_verification_critical`

**Severity:** warning at `warn_callback_verification_failures` (default `1`); critical at `crit_callback_verification_failures` (default `5`).

Callback request verification failures have reached the configured threshold.

**Response:**

1. Check the destination's signature or verification implementation.
2. Verify that the correct subscription secret is available to the application.
3. Check for mismatched deployment versions or incompatible verification configuration.
4. Do not expose, print, or manually rewrite secret material.
5. Confirm verification succeeds after correcting the configuration.

<a id="secret-decryption"></a>
#### `secret_decryption_failures`

**Severity:** critical at `crit_secret_decryption_failures` (default `1`).

The application encountered one or more callback secret decryption failures.

**Response:**

1. Confirm that `SO_MCP_EVENTS_KEY_FILE` points to the expected immutable key file.
2. Verify that the key file belongs to the same recovery set as the active database.
3. Check file availability and service-account permissions without displaying the key contents.
4. Consult `docs/DEPLOY-so-mcp.md` and `docs/mcp-events-poc.md` for the paired database and key-file recovery procedure.
5. Do not generate a replacement key, rotate the key as an improvised repair, or edit encrypted subscription rows.
6. If recovery is required, use the documented paired SQLite online backup and immutable key-file recovery process.

### SQLite contention and storage

<a id="sqlite-contention"></a>
#### `sqlite_busy_warning` and `sqlite_busy_critical`

**Severity:** warning at `warn_sqlite_busy_errors` (default `1`); critical at `crit_sqlite_busy_errors` (default `5`).

SQLite busy or locking errors have reached the configured threshold.

**Response:**

1. Check whether more than one process is attempting to own or write the active database.
2. Confirm that the deployment uses the single-process `so-mcp` architecture.
3. Inspect service logs and database health.
4. Check that backup activity follows the documented SQLite online backup procedure.
5. Do not start another dispatcher or manually alter leases to work around contention.

<a id="fanout-gaps"></a>
#### `events_without_subscribers`

**Severity:** warning at `warn_events_without_subscribers` (default `1`).

The outbox health snapshot reports events created without matching subscribers. This rule is warning-only in the probe.

**Response:**

1. Determine which event types and subscription coverage are expected for the affected period.
2. Review subscription registration, filters, expiry, and routing configuration through supported application diagnostics.
3. Confirm whether the observed count is expected for events that legitimately have no subscribers.
4. Correct subscription coverage for future events if needed.
5. Do not replay or rewind the event cursor to backfill these events. Do not manually create delivery rows or replay the quarantined legacy Sender Outbox.

<a id="sqlite-wal-growth"></a>
#### `wal_bytes_warning` and `wal_bytes_critical`

**Severity:** warning at `warn_wal_bytes` (default `52428800`, 50 MiB); critical at `crit_wal_bytes` (default `209715200`, 200 MiB).

The SQLite write-ahead log has reached the configured size threshold.

**Response:**

1. Inspect database and WAL sizes from the health snapshot.
2. Check for long-running readers, sustained write load, and SQLite busy/locking errors.
3. Review service logs for checkpoint or storage errors.
4. Follow the documented SQLite maintenance and backup procedures.
5. Do not delete or truncate the WAL file manually while the database is active.

## 6. Metrics represented in the readiness snapshot

The probe emits a bounded summary of the nested `/readyz` Events data. The summary includes:

- Events enablement.
- Dispatcher running state, start/stop/loop counts, heartbeat and delivery timestamps, exception category, consecutive errors, delivery count, batch size, consumed count, and reconciled count.
- Outbox event counts, events without subscribers, pending/sending/delivered/failed/dead-letter counts, retry exhaustion, attempts, oldest pending age, and status-class counts.
- Subscription active, expired, and inactive counts.
- Callback count and latency totals/maxima, HTTP status counters, verification failures, subscription refreshes, secret decryption failures, and SQLite busy errors.
- Storage database and WAL byte counts.

The probe preserves `outbox.last_status_class` as an allowlisted mapping with only `2xx`, `3xx`, `4xx`, `5xx`, and `other` keys. If the source value is not a dictionary, the summary reports an empty mapping.

Only known fields and bounded error categories are included. Unknown fields and arbitrary exception details are not copied into the report.

## 7. Incident closure checklist

Before closing an Events incident, confirm:

- `/healthz` is responsive and `/readyz` reports the expected readiness state.
- The Events enabled state matches deployment intent.
- The in-process dispatcher is running and its heartbeat is advancing.
- Pending count and oldest pending age are stable or decreasing.
- Retry exhaustion and callback failure metrics are understood and addressed.
- Subscription and callback configuration is valid.
- No secret material or encrypted subscription rows were manually edited.
- No delivery leases were manually modified.
- The quarantined 75-row legacy Sender Outbox was not replayed.
- No event cursor was rewound or replayed to address `events_without_subscribers`.
- Any database recovery used the paired SQLite online backup API and the matching immutable `SO_MCP_EVENTS_KEY_FILE` recovery material.
- The probe exits with the expected status and no unresolved critical alerts.

For deployment-specific lifecycle, backup, and key-file recovery details, consult `docs/DEPLOY-so-mcp.md` and `docs/mcp-events-poc.md`.
