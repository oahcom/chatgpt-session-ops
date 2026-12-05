# SO–MA Cross-Repository Contract
Version: 1.0
Status: IMPLEMENTATION CONTRACT
SO tested baseline: oahcom/chatgpt-session-ops@e3fce89c28af36c73be3621d52fd7c7f4270bbe4
SO merge target: oahcom/chatgpt-session-ops@21eab66
MA pin: oahcom/ai-memory-adapter@9a98aba9a654f410fe5ac505f71b680204c20561

## 1. Scope and ownership

This document specifies the executable integration boundary between:

- Session Ops (SO): `oahcom/chatgpt-session-ops`
- Memory Adapter (MA): `oahcom/ai-memory-adapter`

The contract tests run from SO and use the exact pinned MA revision.

No MA production source is modified by this integration suite.

SO owns:

- WorkItem identity and lifecycle.
- Session-to-WorkItem authorization links.
- Invocation policy and caller-facing error classification.
- MCP event delivery.
- The integration test issuer used to independently verify the MA capability format.

MA owns:

- Memory persistence and retrieval.
- SQLite storage.
- Capability verification when capability enforcement is enabled.
- Scheduler event application and scheduler ledger state.

The integration test issuer is test-only. It is not a production credential issuer.

## 2. Invocation direction and process boundary

### 2.1 Runtime direction

The production memory invocation direction is:

    ChatGPT session.context
        |
        v
    SO MCP server
        |
        v
    _session_context
        |
        v
    MemoryAdapterClient.retrieve
        |
        v
    MA memory-stdio subprocess
        |
        v
    MA SQLite storage

SO spawns MA. MA does not spawn SO.

The SO repository now contains capability issuance and verification
implementation in `src/session_ops/capability.py`, including
`sign_capability`, `verify_capability`, `issue_capability`, and
`canonical_signing_bytes`. The fixed signing vector is also present in
`references/ma-capability-vectors.v1.json`.

`MemoryAdapterClient` (`src/session_ops/memory_adapter_ops.py` and
`src/session_ops/memory_adapter_process.py`) supports SO-side capability
issuance and injection (`Dark-Launched (Opt-in)`) when
`SO_MCP_MEMORY_CAPABILITY_ENABLED` and key configuration
(`SO_MCP_MEMORY_CAPABILITY_KEY` as >=64-char ASCII hex, or
`SO_MCP_MEMORY_CAPABILITY_KEY_FILE` via `load_capability_key_file` supporting
both >=64-char ASCII hex and >=32-byte raw binary symmetrically with MA
`--capability-key-file`, under POSIX `O_NOFOLLOW`/owner/`0600` checks) are
explicitly enabled.

By default (and as observed in `vm-43-ubuntu` production on 2026-12-05),
`SO_MCP_MEMORY_CONTRACT_VERSION` defaults to `0.1` and capability injection is
disabled. Consequently, an MA deployment configured with `--require-capability`
rejects default SO requests unless capability injection is explicitly enabled.

This is a real integration limitation, not a successful authorization
flow. test06 verifies fail-closed parser mapping under the explicitly enabled MA
`--require-capability` deployment mode; it does not verify successful
capability propagation or establish ordinary v0.1 compatibility behavior.
The `CAPABILITY_MISSING` response is an observed denial in that opt-in
configuration, not a claim that an otherwise valid v0.1 request ordinarily
requires an additional capability field. The v0.2 compatibility requirements
in the SO-side contract (`V2-COMPAT-01` and `V2-COMPAT-07`) remain applicable:
new capability requirements must not silently become mandatory fields for
existing v0.1 clients. Compatibility of `--require-capability` deployments
must be resolved explicitly in the corresponding MA deployment/protocol
contract; this test does not decide that policy.

### 2.2 JSON Lines framing

One process invocation handles exactly one request.

Input:

- One UTF-8 JSON object.
- One LF-terminated line.
- Maximum request size: 65,536 bytes.
- Maximum request_id size: 128 bytes.
- Maximum JSON nesting depth: 64.

Output:

- Exactly one UTF-8 JSON response object.
- Exactly one LF-terminated line.
- Maximum response size: 65,536 bytes.

Diagnostics are written to stderr, never mixed into the JSON response.

A successful application-level response does not imply that the
process exit code is nonzero on failure.

### 2.3 Process exit codes

| Exit code | Meaning |
|---|---|
| 0 | Request was processed; inspect JSON `ok` |
| 1 | Process-level stdin/read failure |
| 2 | CLI/configuration argument failure |

Application-level errors are returned in the JSON response and
normally retain process exit code 0.

SO must inspect the response envelope. It must not interpret exit 0
as proof that the operation succeeded.

## 3. MA request and response envelopes

### 3.1 Request

The v0.1 request envelope is:

    {
      "contract_version": "0.1",
      "request_id": "<non-empty string>",
      "operation": "store | retrieve",
      "payload": {}
    }

`MemoryAdapterClient` can issue and inject a generated capability via
`src/session_ops/capability.py` when `SO_MCP_MEMORY_CAPABILITY_ENABLED` is
enabled (`Dark-Launched (Opt-in)`); under the default `0.1` configuration,
capability injection remains disabled.

A capability-aware caller may supply:

    "capability": { ... }

The MA capability enforcement layer validates that object before
performing the requested operation.

### 3.2 Store payload

Required fields:

    {
      "work_item_id": "wi_<lowercase UUIDv4>",
      "session_id": "<non-empty string>",
      "content": "<non-empty string>",
      "provenance": {
        "source_type": "conversation | user_instruction | execution_result | external_reference",
        "source_id": "<non-empty string>",
        "captured_at": "<UTC RFC3339 timestamp>"
      }
    }

Metadata is optional and must not contain the reserved
`_so_contract` property.

### 3.3 Retrieve payload

    {
      "work_item_id": "wi_<lowercase UUIDv4>",
      "query": "<non-empty string>",
      "session_id": "<optional session filter or null>",
      "limit": 10,
      "threshold": 0.34
    }

An absent session_id means cross-session retrieval within the
specified WorkItem. A present session_id narrows retrieval.

### 3.4 Success response

    {
      "contract_version": "0.1",
      "request_id": "<matching request_id>",
      "ok": true,
      "result": {}
    }

Store result includes memory_id.

Retrieve result includes entries.

### 3.5 Error response

    {
      "contract_version": "0.1",
      "request_id": "<matching request_id>",
      "ok": false,
      "error": {
        "code": "<error code>",
        "message": "<human-readable message>",
        "retryable": false
      }
    }

`retryable` is a MA transport/application hint when supplied.
It is not permission to retry an operation whose semantics are
otherwise non-idempotent.

The SO client preserves recognized v0.1 error codes.
Unknown error codes are represented as UNKNOWN_ERROR_CODE and retain
their original value in MemoryAdapterError.raw_code.

## 4. Capability format

### 4.1 Fields

The MA capability structure uses deny-unknown-fields deserialization.

Required fields:

    {
      "capability_id": "cap-test-001",
      "issuer": "SO",
      "audience": "ma.memory-adapter",
      "subject": "worker-001",
      "role": "Worker",
      "work_item_ids": ["wi_<uuidv4>"],
      "session_ids": ["s001"],
      "operations": ["memory.store", "memory.retrieve"],
      "expires_at": 4102444800,
      "max_spawn_depth": 0,
      "current_spawn_depth": 0,
      "signature": "<64 lowercase hexadecimal characters>"
    }

`signature` is HMAC-SHA256 over the canonical binary representation.

### 4.2 Canonical binary representation

The byte sequence is:

    MA-CAPABILITY-V1\0
    + 5 length-prefixed UTF-8 strings:
        capability_id
        issuer
        audience
        subject
        role
    + 3 u64 big-endian list counts:
        work_item_ids count
        session_ids count
        operations count
    + each list item as a u64 big-endian byte length
      followed by UTF-8 bytes
    + expires_at as u64 big-endian
    + max_spawn_depth as u8
    + current_spawn_depth as u8

Each string length is an unsigned 64-bit big-endian byte count.

The signature is the lowercase hexadecimal encoding of
HMAC-SHA256(key, canonical_bytes).

### 4.3 Validation order

MA validates:

1. Structure and non-empty required fields.
2. Signature.
3. issuer equals SO.
4. audience equals ma.memory-adapter.
5. Spawn depth.
6. Expiration.
7. Operation allowlist.
8. Requested memory operation authorization.
9. Role restrictions.
10. WorkItem scope.
11. Session scope.

The accepted operations are store and retrieve.

`session.create`, `verdict.submit`, and `merge` are rejected.

Worker permits store and retrieve.

Reviewer permits retrieve only.

### 4.4 Independent fixed vector

The Python reference issuer must assert:

    canonical byte length:
        240

    HMAC-SHA256:
        a8fb496b9595793017ff37d3cec609d18951ce3fc638be67bc8fbc5bbdaad72c

The same capability must then be accepted by the real pinned MA
memory-stdio executable for both `store` and `retrieve`; the retrieve
assertion reads back the record created by the authorized store in the
same isolated SQLite database.

The fixed vector and the real binary check are separate evidence.

## 5. Scheduler event envelope

The scheduler event envelope has exactly six fields:

    {
      "schema_version": 1,
      "event_id": "evt-<64 lowercase hex>",
      "event_type": "WORK_ITEM_MERGED",
      "occurred_at": "<timezone-aware timestamp>",
      "work_item_id": "AID-2026-001",
      "payload": {
        "merge_sha": "<40 to 64 lowercase hex>"
      }
    }

Additional fields are rejected.

The event ID is deterministic:

    evt- + sha256(
        work_item_id + ":" + event_type
    ).hexdigest()

Only WORK_ITEM_MERGED is accepted by the pinned scheduler.

A timezone-naive occurred_at is rejected.

## 6. Scheduler ledger files

The scheduler root contains:

    scheduler/
      work-items.json
      state.json
      .scheduler.lock

### 6.1 work-items.json

Top-level structure:

    {
      "schema_version": 1,
      "items": []
    }

Each item requires:

- id: AID-YYYY-NNN
- repository: non-empty string
- depends_on: list
- paths: non-empty unique list
- status: PLANNED, READY, ACTIVE, REBASE_REQUIRED,
  BLOCKED, or MERGED

### 6.2 state.json

The state is initialized using the actual module's empty_state()
function.

Relevant state fields include:

- revision
- events.consumed
- events.dead_letters
- pending

The scheduler owns serialization and atomic writes.

Tests must not replace the scheduler implementation with a mock ledger.

### 6.3 Event application and replay

Successful application writes pending state, persists state,
updates work-items.json, clears pending state, and persists again.

A consumed event with the same payload returns the original result
without calling save_state and without advancing revision.

A consumed event ID with a different payload raises
SchedulerError with EXIT_BLOCKED (3).

A corrected dead-letter event can be retried with the same
deterministic event ID when it was not previously consumed.

The test asserts the actual final revision behavior separately
from the revision recorded in the first application result.

## 7. Error-code mapping

Three distinct error layers must not be conflated.

### 7.1 MA memory-stdio JSON errors

The MA JSON error envelope carries:

    error.code
    error.message
    error.retryable

The following categories are used by this integration contract.

| MA code family / code | SO classification | Automatic retry |
|---|---|---|
| CAPABILITY_MISSING | Rejection | No |
| CAPABILITY_INVALID | Rejection | No |
| CAPABILITY_EXPIRED | Rejection | No |
| CAPABILITY_DEPTH_EXCEEDED | Rejection | No |
| CAPABILITY_SCOPE_DENIED | Rejection | No |
| CAPABILITY_OPERATION_DENIED | Rejection | No |
| CAPABILITY_SESSION_DENIED | Rejection | No |
| CAPABILITY_ISSUER_DENIED | Rejection | No |
| CAPABILITY_AUDIENCE_DENIED | Rejection | No |
| VERDICT_SELF_REVIEW_DENIED | Rejection | No |
| MERGE_UNAUTHORIZED | Rejection | No |
| INVALID_REQUEST | Rejection | No |
| INVALID_ID / INVALID_SCOPE | Rejection | No |
| SCOPE_VIOLATION | Rejection | No |
| INVALID_CONTENT / INVALID_PROVENANCE | Rejection | No |
| UNSUPPORTED_VERSION | Contract incompatibility | No |
| INVALID_OPERATION | Rejection | No |
| STORAGE_ERROR | Operational failure | Only under an explicit safe retry policy |
| ADAPTER_UNAVAILABLE | Operational failure | Bounded retry may be considered |
| ADAPTER_TIMEOUT | Operational failure | Bounded retry may be considered only if operation semantics permit |
| ADAPTER_CRASHED | Operational failure | Bounded retry may be considered only if operation semantics permit |
| SERIALIZATION_ERROR | Protocol failure | No automatic retry |
| INTERNAL_ERROR | Internal failure | No automatic retry by default |
| Unknown MA code | Unknown | No |

A MA capability denial is never an operational transient error.

### 7.2 Scheduler process exit codes

| Exit code | Meaning | SO classification |
|---|---|---|
| 0 | Successful command | Success |
| 2 | Configuration failure | Rejection/configuration |
| 3 | Blocked event or policy conflict | Conflict/rejection |
| 4 | Token failure | Rejection |
| 5 | Integrity failure | Rejection/security |
| 6 | Git operation failure | Operational failure |
| 7 | State revision conflict | Conflict |

Scheduler exit codes are process-level results. They are not MA
memory-stdio JSON error codes and must not be inserted into the
MA error-code whitelist.

### 7.3 Capability error family

The capability family is security-sensitive:

    CAPABILITY_MISSING
    CAPABILITY_INVALID
    CAPABILITY_KEY_UNAVAILABLE
    CAPABILITY_EXPIRED
    CAPABILITY_DEPTH_EXCEEDED
    CAPABILITY_SCOPE_DENIED
    CAPABILITY_OPERATION_DENIED
    CAPABILITY_SESSION_DENIED
    CAPABILITY_ISSUER_DENIED
    CAPABILITY_AUDIENCE_DENIED
    VERDICT_SELF_REVIEW_DENIED
    MERGE_UNAUTHORIZED

These codes represent authorization or configuration boundaries,
not retryable transport failures.

`CAPABILITY_KEY_UNAVAILABLE` is an operational configuration
failure, but remains fail-closed and must not be treated as permission
to execute without capability.

### 7.4 SO error representation

SO uses:

    MemoryAdapterError.code
    MemoryAdapterError.request_id
    MemoryAdapterError.message
    MemoryAdapterError.raw_code

For a known MA code:

    code = original MA code
    raw_code = None

For an unknown MA code:

    code = UNKNOWN_ERROR_CODE
    raw_code = exact received MA error.code value

The raw code is diagnostic data only. It is not trusted as a
recognized SO control-flow code.

The SO caller must treat UNKNOWN_ERROR_CODE as non-retryable until
an explicit compatibility decision is made.

## 8. Closed error-code set and extension policy

### 8.1 Versioned allowlist

The MA v0.1 recognized code set remains closed and version-specific.

A recognized code is trusted only when it appears in the explicit
SO v0.1 KNOWN_ERROR_CODES set.

The set must not be expanded by accepting arbitrary strings or
automatically trusting all codes beginning with CAPABILITY_.

### 8.2 Explicit passthrough

Unknown codes are not passed through as MemoryAdapterError.code.

They are preserved only in raw_code and are exposed through the
explicit UNKNOWN_ERROR_CODE classification.

This prevents an unreviewed MA string from becoming a trusted SO
control-flow value.

### 8.3 Preventing drift

MA code additions must be accompanied by:

1. A MA contract/version change or an explicit compatible contract
   amendment.
2. An updated SO error-code mapping specification.
3. An explicit update to the SO KNOWN_ERROR_CODES set.
4. A positive mapping test for the new code.
5. A negative unknown-code test proving that unrecognized codes
   still map to UNKNOWN_ERROR_CODE.
6. A cross-repository test against the pinned MA revision.

The MA pin and the mapping test make the tested dependency
reproducible. They do not automatically synchronize the two
repositories.

CI must fail if the actual pinned MA emits an unknown code in a
scenario whose expected SO mapping is specified.

### 8.4 Required testable rule

The following is a normative assertion:

    Given an MA error response with ok == false and an error.code
    not present in KNOWN_ERROR_CODES,
    the SO MemoryAdapterError.code MUST equal UNKNOWN_ERROR_CODE,
    MemoryAdapterError.raw_code MUST equal the received error.code,
    and MemoryAdapterError.code MUST NOT equal INTERNAL_ERROR.

The integration test must additionally demonstrate that the real
pinned MA binary returns CAPABILITY_MISSING for a request without
capability while capability enforcement is enabled.

Because `CAPABILITY_MISSING` is registered in SO's closed
`KNOWN_ERROR_CODES` set (`src/session_ops/memory_adapter_protocol.py`),
the resulting SO error must satisfy (`test_cross_repo_contract.py` test06):

    code == "CAPABILITY_MISSING"
    raw_code is None
    code != "INTERNAL_ERROR"

This rule prevents a fail-closed authorization response from being
silently converted into an ordinary internal/transient failure.

## 9. Existing unknown-code test compatibility

The existing test `test_unknown_error_code_is_not_trusted` must remain.

Its previous assertion:

    ctx.exception.code == "INTERNAL_ERROR"

is replaced with:

    ctx.exception.code == "UNKNOWN_ERROR_CODE"
    ctx.exception.raw_code == "SOMETHING_ELSE"

The test still proves that an arbitrary MA code is not trusted as
a recognized SO control-flow code.

It additionally proves that the original value is not erased.

The test must not be deleted, skipped, weakened, or replaced by a
success assertion.

## 10. Four distinct identity and idempotency keys

These identifiers are not interchangeable.

| Identifier | Owner | Scope | Purpose |
|---|---|---|---|
| request_id | SO client | One MA request/response correlation | Correlates a response with its invocation |
| event_id | Scheduler | One deterministic WorkItem event | Deduplicates scheduler event application |
| webhook-id | SO MCP delivery | One webhook delivery event | Identifies an event delivery attempt and its signature context |
| work_item_id | SO | One WorkItem across sessions and memory records | Establishes durable business scope and identity |

### 10.1 request_id

The MA v0.1 request_id is correlation metadata.

It is not a durable write receipt.

The pinned MA storage implementation does not provide a request_id
unique constraint or an atomic receipt/write transaction.

A repeated store request may create multiple memory records.

Therefore request_id must never be described as proof of store
idempotency.

### 10.2 event_id

The scheduler event_id is deterministic from:

    work_item_id + ":" + event_type

It deduplicates scheduler event application in
state.events.consumed.

It does not deduplicate MA memory writes.

### 10.3 webhook-id

The SO webhook-id identifies the event delivery.

The signed webhook context includes:

    event_id + "." + timestamp + "." + body

The webhook delivery retry/lease mechanism is distinct from
scheduler event consumption and MA request processing.

### 10.4 work_item_id

work_item_id is a business identity and authorization scope.

It is not an operation idempotency token.

It scopes memory records and capability authorization.

### 10.5 Timeout and retry ownership

SO MemoryAdapterClient owns the subprocess timeout for one MA
invocation.

SO MCP event delivery owns webhook delivery attempts and leases.

The scheduler owns event application and state revision conflicts.

MA owns its SQLite operation and returns application errors.

A retry at one layer does not imply that another layer has
deduplicated its side effect.

Before retrying a store operation after timeout or process failure,
the caller must account for the possibility that MA committed the
write but the response was lost.

No layer may claim exactly-once memory persistence based solely
on request_id, event_id, webhook-id, or work_item_id.

## 11. Required integration test paths

The cross-repository suite must execute at least six tests:

1. Independent Python capability signing vector, real MA verifier, and
   successful capability-authorized `store` followed by `retrieve` against
   the same isolated SQLite database.
2. Scheduler event replay idempotency and conflicting payload rejection.
3. Out-of-order scheduler events against authoritative configuration.
4. Dead-letter correction and same-event retry.
5. Scheduler CAS conflict: first mismatch, code 7, one actual attempt.
6. Real MA CAPABILITY_MISSING response mapped by the real SO
   error parser to CAPABILITY_MISSING (with raw_code None and never INTERNAL_ERROR).

The suite must execute at least six tests and report zero skips.

The suite is independent of SO's existing `tests/` unittest count
guard and must remain outside `tests/`.

## 12. Known exclusions

This suite does not implement or claim:

- MA v0.2.
- Durable MA request_id receipts.
- Exactly-once memory writes.
- Production activation of capability propagation (client support is Dark-Launched / Opt-in, disabled by default on `vm-43-ubuntu`).
- ChatGPT network/session integration.
- A scheduler CAS clarification: state revision conflicts are single-attempt
  failures, not three-attempt retries.

These are separate changes and must not be inferred from a green
cross-repository contract test.
