# GitHub-to-Session Wakeup Ingress Contract v1

Status: CONTRACT / NORMALIZER TEST STUB ONLY

## 1. Scope

This contract covers two GitHub-originated event families:

- `pr.check_completed`
- `review.submitted`

It does not change required GitHub checks, does not rename the `test` check,
does not automatically merge a PR, and does not itself send a session wakeup.

## 2. Event source normalization

| GitHub webhook | Accepted action | Existing wakeup source type | Normalized event |
| --- | --- | --- | --- |
| `check_suite` | `completed` | `check_suite.completed` | `pr.check_completed` |
| `check_run` | `completed` | `check_suite.completed` | `pr.check_completed` |
| `pull_request_review` | `submitted` | `review.completed` | `review.submitted` |

The existing `wakeup.normalize_event_type()` mapping is retained.

All webhook requests must pass `X-Hub-Signature-256` verification over the
original raw request body before JSON parsing or normalization.

## 3. WorkItem resolution

A webhook is not deliverable until the ingress service resolves exactly one
WorkItem using:

`(repository.full_name, pull_request.number) -> work_item_id`

Zero matches or multiple matches are rejected and audited. The ingress must
not infer WorkItem identity from branch names, PR titles, review text, or
untrusted webhook fields.

The resolved `work_item_id` is persisted in event payload data.

## 4. Idempotency

The producer event identity is deterministic:

- check suite: `github:check_suite:<suite_id>:completed`
- check run: `github:check_run:<check_run_id>:completed`
- review: `github:pull_request_review:<review_id>:submitted`

The persisted idempotency key is SHA-256 of that identity.

GitHub delivery ID is retained separately for audit and redelivery tracing.
The outbox event key must be unique and replay with the same key but different
canonical payload must be rejected.

## 5. Outbox transaction

After verification and WorkItem resolution, the producer must atomically:

1. Insert one `event_outbox` row with the deterministic event key.
2. Insert `event_deliveries` for matching active subscriptions.
3. Store repository, PR number, head SHA, conclusion/review state, provider ID,
   delivery ID, normalized event type, and `work_item_id`.
4. Notify the running dispatcher after commit.

A duplicate identical event is a replay and must not create a second delivery.
A duplicate key with different canonical data is an integrity error.

## 6. Subscription contract

The subscription names `pr.check_completed` and `review.submitted` may be
added to the closed `subscribe()` allowlist only after the producer and
WorkItem resolver are deployed.

Both events are WorkItem-scoped. If a subscription filter is provided, the
only accepted filter key is `work_item_id`; ownership checks must apply.

Session delivery must explicitly provide `delivery.mode=session`,
`delivery.account`, and `delivery.target_role`. These values come from the
authenticated subscription request and must never be overridden by webhook
payload data.

## 7. Database migration

No SQL migration is required for the current schema because event names are
stored in generic text columns and the closed event-name policy is enforced
in Python `subscribe()`.

Do not bump `EVENT_SCHEMA_VERSION` solely to add these event names.

If a future schema adds a constrained event-name enum or CHECK constraint,
that migration must be supplied separately and must preserve existing
subscription and outbox rows.

## 8. Dispatcher and delivery acceptance

Production acceptance requires all of the following:

- The service entrypoint constructs the MCPEventDispatcher.
- The service entrypoint calls `start()` exactly once and `stop()` on shutdown.
- `health_snapshot().running` is true.
- A test event is durably inserted into outbox and a matching delivery row.
- The dispatcher claims the delivery.
- `work_item_id`, `target_account`, and `target_role` are present.
- The wakeup inflight row is created with deterministic UUIDv5 identity.
- The send path returns a matching DECISION_RECEIPT_V1.
- The event delivery reaches delivered and inflight reaches accepted.
- Duplicate webhook delivery does not send a second session wakeup.

## 9. Explicit non-goals

This contract does not:

- add a GitHub workflow to required checks;
- change the existing `test` required context;
- automatically merge a PR;
- auto-release a circuit breaker;
- send a session wakeup from a test stub;
- treat a check-suite success as proof that a PR is mergeable.
