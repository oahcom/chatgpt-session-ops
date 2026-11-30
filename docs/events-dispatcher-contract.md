# Dispatcher integration contract (MCP events)

The operator-facing event interface is:

- `chatgpt.events.list` — read-only event and delivery snapshots.
- `chatgpt.events.ack` — explicit terminal acknowledgement of existing deliveries.

### Event identity and idempotency

Use `event_key` as the logical event identity across retries and delivery attempts.

For ChatGPT Job terminal events, `event_key` is:

`chatgpt.job.terminal:<job_id>:<terminal_version>`

This is the preferred logical deduplication key because it is stable across delivery retries and represents one specific terminal transition. `event_id` is the persisted transport identity. Keep both: use `event_key` for logical deduplication and `event_id` when calling `chatgpt.events.ack`.

For WorkItem terminal events, `event_key` is:

`chatgpt.work_item.terminal:<work_item_id>`

WorkItem terminal events do not carry `terminal_version`.

### Listing and pagination

Call `chatgpt.events.list` with `page_size` between 1 and 50. Optional filters are:

- `name`
- `job_id`
- `work_item_id`
- `status`: `pending`, `sending`, `delivered`, or `failed`
- `after_created_at`: Unix epoch seconds

For each returned item, retain:

- `event_id`
- `event_key`
- `name`
- `created_at`
- `terminal_version`
- `delivery_status`
- `attempts`
- `last_status`
- `next_attempt_at`
- `lease_until`
- `subscription_id`
- `is_dead_letter`

If `has_more` is true, call `chatgpt.events.list` again with the returned `next_cursor`, preserving the same filters and caller identity. The cursor is opaque. Do not decode, edit, or reuse it with a different principal, tenant, or filter set.

An event with no matching subscription is returned with `subscription_id = null` and `delivery_status = null`; it has no delivery to acknowledge.

### Dead-letter classification

Treat `is_dead_letter = true` as the authoritative dead-letter indicator. It is true exactly when `delivery_status = "failed"`.

Do not infer dead-letter status only from `attempts >= 5`: permanent HTTP statuses such as 403, 410, and 413 can fail a delivery before the retry ceiling.

### Acknowledgement

After the Dispatcher has durably recorded its own processing result for a specific delivery, call `chatgpt.events.ack` with:

- `event_id`: the exact event ID from the list result
- `subscription_id`: the exact delivery subscription ID
- `outcome`: `delivered` or `failed`
- `idempotency_key`: a caller-generated UUIDv4

Persist the UUIDv4 before sending the ack request. If the ack response is lost, retry the exact same event, subscription, outcome, and idempotency key. Do not generate a new key for a retry.

`delivered` means the Dispatcher has completed its processing and durably committed its deduplication/side-effect result. `failed` means it has durably classified the delivery as permanently failed. A transient processing failure is not an ack: retain it for retry in the Dispatcher and do not acknowledge it as failed.

An acknowledgement changes only `event_deliveries`. It does not rewrite or delete the outbox event and does not resend the callback. A different outcome or idempotency key after a delivery has been acknowledged conflicts; it does not overwrite the first result.

The store uses a SQLite write transaction and conditional updates against the observed delivery generation, status, and lease token. If the dispatcher has already completed or the delivery generation/lease changed, the ack returns `CONFLICT`. Refresh with `chatgpt.events.list`; never retry a conflict by changing the outcome or generating a new idempotency key.

For Job events, acknowledge terminal versions in ascending order per `job_id` and subscription. An older terminal version arriving after a newer version has already been delivered is rejected with `TERMINAL_VERSION_REGRESSION`. A non-contiguous forward version is rejected with `TERMINAL_VERSION_GAP`.

### Scope and capability boundary

`chatgpt.events.list` requires `EVENTS_READ_SCOPE`.

`chatgpt.events.ack` requires `EVENTS_WRITE_SCOPE`.

The MCP interface deliberately exposes no event create, update, delete, redeliver, or subscription-management tool. Event publication remains owned by the existing transactional producers and the internal dispatcher.
