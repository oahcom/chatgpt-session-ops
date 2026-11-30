# MCP remote-session enqueue idempotency

`chatgpt.session.create` and `chatgpt.session.send` persist a job before
returning success. `chatgpt_jobs` stores the operation, authenticated tenant
and principal, idempotency key, canonical payload digest, job ID, status, and
terminal result. The durable uniqueness scope is tenant + principal + key;
reusing a key for a different operation or payload returns `CONFLICT`. A
same-key/same-payload retry returns the original job ID and its current or
terminal durable receipt. This survives an MCP process restart because the
receipt is in the MCP-owned SQLite database.

For `chatgpt.session.send`, an HTTP 200 response is not sufficient to mark the
job successful. The direct client also requires `reply_complete is True` and
`send_truncated` to be false. A missing or false completeness signal is stored
as `failed` with `outcome_unknown=true`; the remote submission is not repeated.
Replaying the same idempotency key returns that same terminal receipt. The
caller must inspect the existing conversation before deciding whether a new
send is appropriate.

## Preferred client contract

Clients should generate and persist a UUIDv4 `idempotency_key` before making
the call, and send the same key on every retry, including after reconnect or
process restart. The key is bound to the authenticated tenant/principal and
canonical operation payload. Do not generate a new key after a timeout or lost
response. This is the only contract that safely identifies one logical user
intent across arbitrary reconnects and newly allocated JSON-RPC request IDs.

## Legacy compatibility boundary

Older connectors may omit `idempotency_key`. For those calls, the MCP server
derives a deterministic opaque 128-bit key from the authenticated
tenant/principal, tool, MCP session ID, and JSON-RPC request ID before argument
validation. The implementation takes the first 16 bytes of SHA-256 over those
NUL-delimited fields and sets the UUID version/variant bits to the UUIDv4
layout for compatibility; because the underlying bytes are deterministic,
this is not a standards-generated random UUIDv4 and must not be described as
one. This
preserves idempotency for an exact transport retry that repeats the same
request ID within the same MCP session, including when the MCP process restarts
and the durable job database is retained.

This fallback is deliberately weaker: it cannot identify a retry that uses a
new JSON-RPC request ID or a newly negotiated MCP session. Such a retry is a
new key and may enqueue a second remote operation. The server cannot infer
whether a new request ID represents a retry or a distinct user intent. Legacy
clients that cannot persist a caller key therefore have no cross-session or
new-request-ID retry guarantee; they must reconcile using `chatgpt.job.get`
when they have the job ID, or migrate to explicit idempotency keys. Never claim
that per-invocation or request-scoped UUID generation deduplicates arbitrary
retries.

No production service, credentials, configuration, or database was changed
for this contract.
