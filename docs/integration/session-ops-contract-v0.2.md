<!-- SO-MA-VENDOR-PROVENANCE
status: synchronized
upstream_repository: oahcom/ai-memory-adapter
upstream_branch: main
upstream_reviewed_head_sha: 6281b426cbde1539c2466af4d045101b170efe0c
upstream_contract_path: docs/integration/session-ops-contract-v0.2.md
upstream_contract_blob_sha: 9988824e1897d629f9ef8dbb6af2fde4ebead565
upstream_contract_bytes: 144377
vendored_body_sha256: 8a6e8774eb056c3567cc079b232052815828725433cc75e2dfa689b3fc703f03
vendored_body_bytes: 144377
vendored_body_lines: 3070
source_revision: 6281b426cbde1539c2466af4d045101b170efe0c
divergence: 
-->

# SO–MA Direct Memory Integration Contract

Version: 0.2.1  
Protocol version: 0.2  
Status: PROPOSED — INCREMENTAL DEVELOPMENT CONTRACT  
Owner: Session Ops (protocol consumer)  
Counterparty: Memory Adapter (protocol provider)  
Effective: 2026-11-30  
Supersedes: PR #50 (merge commit 5aa726a77ab0b3108fdafd975b0c03b170fbd961); v0.1 remains supported.

---

## 1. Purpose and compatibility boundary

### 1.1 Purpose

This document defines the v0.2 incremental integration contract between:

- `chatgpt-session-ops` (SO), the protocol consumer.
- `ai-memory-adapter` (MA), the protocol provider.

The purpose of v0.2 is to evolve MA from a text-fragment persistence layer into a typed engineering working-memory compiler supporting cross-session, role-scoped, deterministic context delivery.

The target architecture separates:

1. Deterministic event-loop and dispatch execution.
2. LLM reasoning and decision-making.
3. Objective execution evidence and publication authority.
4. Persistent typed engineering memory.
5. Role-specific context compilation.

MA provides memory persistence, retrieval, validation, deduplication and context compilation. It does not become an execution authority, WorkItem lifecycle manager, CI authority or merge authority.

### 1.2 Architecture ownership

SO owns:

- WorkItem identity and lifecycle.
- Session-to-WorkItem association.
- Role assignment and authorization.
- Frozen Spec authority.
- WorkItem state transitions.
- Fix-round policy and limits.
- Selection of information submitted to MA.
- MCP capability issuance.
- Dispatch and session rotation.

The deterministic execution plane owns:

- Actual test execution.
- Git state inspection.
- CI result production.
- Repository and commit identity verification.
- Execution output and fingerprint generation.
- Fenced publication of verified execution evidence.

MA owns:

- Typed engineering memory persistence.
- Immutable invariant and ruling enforcement.
- Finding lifecycle records.
- Attempt and anti-pattern persistence.
- Exact execution-anchor preservation.
- WorkItem-scoped retrieval.
- Role-scoped context compilation.
- Character-budget enforcement.
- Content deduplication.
- Provenance and verification-state preservation.

MA MUST NOT independently determine authoritative WorkItem lifecycle state.

MA MUST NOT manufacture execution results or infer successful verification from conversation content.

### 1.3 Backward compatibility

V2-COMPAT-01: MA MUST continue accepting valid v0.1 requests without requiring any additional fields.

V2-COMPAT-02: MA MUST preserve the v0.1 request envelope, response envelope, operation names, field meanings and validation semantics.

V2-COMPAT-03: The v0.1 `store` and `retrieve` operations MUST retain their existing semantics when invoked with `contract_version: "0.1"`.

V2-COMPAT-04: The v0.1 `session_id` and `work_item_id` retrieval rules MUST NOT be weakened.

V2-COMPAT-05: MA MUST NOT reinterpret a missing v0.1 `work_item_id` as a v0.2 global retrieval request.

V2-COMPAT-06: MA MUST NOT require clients to migrate existing memories before v0.2 operations become available.

V2-COMPAT-07: New v0.2 capabilities MUST be additive. An implementation MUST NOT change the behavior of existing v0.1 clients to expose new functionality.

V2-COMPAT-08: A v0.2 implementation MUST support both protocol versions during the compatibility period.

V2-COMPAT-09: The protocol version MUST be explicitly declared in every request and response. It MUST NOT be inferred from the executable version, database schema version or Cargo package version.

V2-COMPAT-10: An implementation MUST reject an unsupported major version. An unsupported minor version MUST return `UNSUPPORTED_VERSION`.

### 1.4 Non-goals

The following remain outside this contract:

- WorkItem creation and lifecycle management.
- WorkItem DAG construction.
- WorkItem write-lock leases.
- Repository write authorization.
- Sandbox execution implementation.
- Fenced Publication Broker implementation.
- CI orchestration.
- Git operations and merge execution.
- Fix-round policy thresholds.
- MCP capability issuance and enforcement outside MA.
- Session scheduling and event-loop implementation.
- Autonomous merge decisions.
- Global administrative memory pruning.

---

## 2. Protocol transport and framing

### 2.1 Transport invariants

V2-TRANSPORT-01: v0.2 MUST use the existing UTF-8 JSON Lines transport.

V2-TRANSPORT-02: An invocation MUST process exactly one request.

V2-TRANSPORT-03: The first complete JSON request line MUST be the only request processed by that invocation.

V2-TRANSPORT-04: A newline terminates a request line. EOF also terminates a final non-empty request line without a trailing newline.

V2-TRANSPORT-05: MA MUST NOT execute a second request from the same stdin stream.

V2-TRANSPORT-06: MA MUST NOT wait for stdin EOF after receiving a complete request line.

V2-TRANSPORT-07: Input following the first request line MUST NOT be processed.

V2-TRANSPORT-08: The client MUST NOT be required to close stdin before receiving the response.

V2-TRANSPORT-09: A successfully emitted response MUST consist of exactly one JSON response line on stdout.

V2-TRANSPORT-10: stdout MUST contain protocol data only.

V2-TRANSPORT-11: stderr MUST contain diagnostic information only.

V2-TRANSPORT-12: Interactive prompts and build output MUST NOT appear on stdout.

V2-TRANSPORT-13: A successfully emitted application-level error response MUST use process exit code 0.

V2-TRANSPORT-14: Process launch failure, timeout and abnormal termination MUST remain transport errors handled by the SO client.

### 2.2 Request envelope

Every v0.2 request MUST use the following envelope structure. The `contract_version`, `operation` and `request_id` fields are mandatory. Operation-specific fields MUST be supplied as top-level fields of the request envelope.

A v0.2 typed Store request MUST contain top-level `scope` and `memory` fields. A v0.2 typed Retrieve request MUST contain top-level `scope` and `filter` fields. The operation-specific fields MUST NOT be wrapped in an envelope-level `payload` object.

The following example shows a v0.2 typed Retrieve list request:

```json
{
  "contract_version": "0.2",
  "operation": "retrieve",
  "request_id": "req-20261130-context-source-0001",
  "scope": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "repository": "oahcom/ai-memory-adapter"
  },
  "filter": {
    "mode": "list",
    "kind": "invariant",
    "verification_status": "verified",
    "limit": 50,
    "offset": 0
  }
}
```

The envelope fields are:

| Field | Type | Constraint |
|---|---|---|
| contract_version | string | Exactly `0.2` |
| request_id | string | Non-empty; globally unique across all validated request scopes. |
| operation | string | Exactly `store` or `retrieve` |
| scope | object | The top-level scope object MUST contain exactly `work_item_id` and `repository`. Both fields MUST be validated according to V2-CANON-05. Additional fields are rejected. There is no `mode` and no `session_id`. |
| memory | object | Required top-level object for v0.2 typed Store; MUST conform exactly to the `StoreMemory` request fields defined in §4.2. |
| filter | object | Required top-level object for v0.2 typed Retrieve; MUST conform to the selector and filter rules defined in §9.2. |

The v0.2 typed Store request `memory` object MUST contain exactly `kind`, `schema_version`, `content_hash`, `created_by`, `provenance`, `verification_status` and `payload`. The `payload` field inside `memory` is the type-specific record payload. It is not an envelope-level wrapper.

An envelope-level `payload` field MUST NOT be used to carry v0.2 typed Store or Retrieve operation fields. A v0.2 typed request that supplies `scope`, `memory` or `filter` only inside an envelope-level `payload` object MUST be rejected. An implementation MUST NOT reinterpret such a request as a valid v0.2 typed request.

V2-TRANSPORT-15: All v0.1 envelope framing and validation requirements MUST continue to apply to v0.1 requests. The v0.2 typed request structure defined in this section MUST be validated independently. Preserving v0.1 compatibility MUST NOT cause a v0.2 typed request to be interpreted using the v0.1 envelope structure.

V2-TRANSPORT-16: Unknown operations MUST return `INVALID_OPERATION`.

V2-TRANSPORT-17: Unknown fields MUST NOT be allowed to weaken scope, provenance, immutability or authorization constraints.

V2-TRANSPORT-18: Every accepted request MUST produce exactly one correlated response.
### 2.3 Response envelope

Successful response:

```json
{
  "contract_version": "0.2",
  "request_id": "req_100",
  "ok": true,
  "result": {}
}
```

Failed response:

```json
{
  "contract_version": "0.2",
  "request_id": "req_100",
  "ok": false,
  "error": {
    "code": "INVALID_ROLE",
    "message": "The requested role is not supported.",
    "retryable": false
  }
}
```

V2-TRANSPORT-19: A v0.2 response MUST contain the exact request protocol version and request ID.

V2-TRANSPORT-20: A response MUST contain either `result` or `error`, never both.

V2-TRANSPORT-21: A successful response MUST mean that the requested persistence or compilation operation completed successfully. It MUST NOT imply that an unverified memory became verified.

---

## 3. Identifier and common data conventions

### 3.1 Identifiers

The following identifiers are distinct and MUST NOT be interchanged:

| Identifier | Meaning | Authority |
|---|---|---|
| session_id | Conversation/session identity | SO |
| work_item_id | Continuous engineering work identity | SO |
| memory_id | Individual stored memory identity | MA |
| request_id | Protocol invocation correlation | SO |
| finding_id | Logical defect identity | SO or authorized finding creator |
| attempt_id | Individual implementation attempt | SO or authorized attempt creator |
| anchor_id | Exact execution evidence identity | Execution plane |
| compile_id | Context compilation identity | MA |
| event_id | Immutable convergence event identity | SO |

### 3.2 WorkItem identity

V2-ID-01: `work_item_id` MUST follow the v0.1 format:

`wi_<UUIDv4>`

V2-ID-02: MA MUST NOT create, infer, rename or replace WorkItem identifiers.

V2-ID-03: All v0.2 WorkItem-scoped records MUST contain a valid `work_item_id`.

V2-ID-04: A record's `work_item_id` MUST be immutable after creation.

### 3.3 Common serialization conventions

V2-DATA-01: All timestamps MUST use UTC RFC3339 serialization.

V2-DATA-02: All SHA-256 digests MUST use 64 lowercase hexadecimal characters.

V2-DATA-03: Git commit identifiers MUST be full commit identifiers, not abbreviated display hashes.

V2-DATA-04: All JSON object fields defined as required MUST be present, including fields whose values are explicitly `null`.

V2-DATA-05: Arrays MUST preserve their defined ordering.

V2-DATA-06: Enumerated values MUST use their exact lowercase or uppercase spellings as specified by the individual model.

V2-DATA-07: Unknown typed-memory kinds MUST be rejected rather than silently converted into ordinary text memories.

V2-DATA-08: All persisted typed records MUST preserve their original creation timestamp and provenance.

V2-DATA-09: Serialization and deserialization MUST preserve every defined field without lossy conversion.

---

## 4. Typed Engineering Memory

### 4.1 Overview

v0.2 introduces the following first-class engineering-memory types. The names below are conceptual model names (PascalCase), not wire discriminator values:

| Conceptual model name | Authoritative wire `kind` value |
|---|---|
| `Invariant` | `invariant` |
| `Ruling` | `ruling` |
| `OpenFinding` | `open_finding` |
| `AttemptRecord` | `attempt_record` |
| `AntiPattern` | `anti_pattern` |
| `ExactAnchor` | `exact_anchor` |
| `FrozenSpec` | `frozen_spec` |
| `DeterministicCheckOutput` | `deterministic_check_output` |

The lowercase values in the `kind` column are the sole authoritative wire type discriminator values, as normatively defined in §4.2. Conceptual PascalCase names MUST NOT be used as wire discriminator values. Implementations MUST NOT introduce alternative discriminator fields or spellings.

Each record MUST be independently addressable, typed, validated and associated with an explicit WorkItem.

The existing `memories` table remains the compatibility storage layer for ordinary v0.1 memories. Typed engineering records MUST NOT depend on parsing arbitrary prose to recover their semantic type.

### 4.2 Common typed-memory envelope

Every typed record MUST have the following logical envelope:

```json
{
  "memory_id": "550e8400-e29b-41d4-a716-446655440000",
  "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
  "kind": "invariant",
  "schema_version": 1,
  "content_hash": "64-lowercase-hex",
  "created_at": "2026-11-30T10:00:00Z",
  "created_by": {
    "actor_id": "so-owner",
    "role": "coordinator",
    "session_id": "session-001"
  },
  "provenance": {
    "source_type": "user_instruction",
    "source_id": "issue-1822",
    "captured_at": "2026-11-30T10:00:00Z"
  },
  "verification_status": "unverified",
  "payload": {}
}
```

The object above is the persisted typed-memory envelope. The Store request carries the same envelope fields except `memory_id`, `work_item_id` and `created_at`. Those three fields are assigned by MA as follows:

- `memory_id`: generated by MA as a UUIDv4 when the request is first accepted. It is serialized as 36 lowercase ASCII characters in canonical hyphenated UUID form.
- `work_item_id`: copied from the validated `payload.scope.work_item_id`.
- `created_at`: generated by MA as a UTC RFC3339 timestamp at first successful persistence.

The Store request `memory` object MUST contain exactly these fields:

- `kind`
- `schema_version`
- `content_hash`
- `created_by`
- `provenance`
- `verification_status`
- `payload`

Unknown fields MUST be rejected. `memory_id`, `work_item_id`, `record_type`, `record_id` and `created_at` MUST NOT appear in the Store request `memory` object.

`kind` MUST be exactly one of the following lowercase strings:

- `invariant`
- `ruling`
- `open_finding`
- `attempt_record`
- `anti_pattern`
- `exact_anchor`
- `frozen_spec`
- `deterministic_check_output`

The `kind` field is the sole common-envelope type discriminator. `record_type` is not a v0.2 envelope field. A record-specific identifier MUST remain inside its type-specific `payload`, using the field name defined by that record type, such as `invariant_id`, `ruling_id`, `finding_id`, `attempt_id`, `anti_pattern_id`, `anchor_id`, `spec_id` or `check_id`. There is no generic `record_id` field.

`schema_version` MUST be the integer `1` for every record type defined by this revision. A request with any other value MUST be rejected with `INVALID_TYPED_MEMORY`.

The Store request `payload.scope` MUST contain exactly `work_item_id` and `repository`. The `work_item_id` stored in the persisted envelope MUST equal `payload.scope.work_item_id`.

V2-TM-01: Every persisted typed record MUST contain the complete persisted typed-memory envelope defined in this section.

V2-TM-02: `memory_id` MUST be a globally unique UUIDv4 generated by MA. A caller MUST NOT supply or select `memory_id`.

V2-TM-03: `content_hash` MUST be the SHA-256 digest of the canonical JSON representation of the following object: `work_item_id`, `kind`, `schema_version`, `created_by`, `provenance`, `verification_status` and `payload`. It MUST exclude `memory_id`, `created_at`, `content_hash` itself and storage-specific fields. The canonicalization procedure MUST be the procedure specified in V2-CANON-01 through V2-CANON-07. The serialized digest MUST be 64 lowercase hexadecimal characters without a prefix.

Amended by V2-TM-66 through V2-TM-71.


V2-TM-66: The content_hash preimage MUST be a flat JSON object. It MUST NOT contain a nested payload object or a nested scope object. Its common fields MUST be exactly the following fields, when present:

- schema_version: copied from the typed-memory envelope;
- kind: copied from the typed-memory envelope;
- work_item_id: copied from the persisted envelope and equal to payload.scope.work_item_id;
- repository: copied from payload.scope.repository.

V2-TM-67: In addition to the common fields defined by V2-TM-66, the preimage MUST contain every defined field of the record's type-specific payload, except payload.scope. Each such field MUST be represented by a flat JSON member whose key is the literal string `payload.` followed by the exact payload field name. For example, payload.invariant_id and payload.statement are independent JSON member names. A dotted key is a literal JSON string key and MUST NOT be interpreted as a nested object path.

V2-TM-68: payload.scope MUST NOT appear in the content_hash preimage. Its work_item_id and repository values are already represented by the common fields defined in V2-TM-66. The preimage MUST NOT contain created_by, provenance, verification_status, memory_id, created_at, content_hash, or any storage-specific field.

V2-TM-69: The complete set of preimage members MUST be the union of the common fields defined by V2-TM-66 and the type-specific payload fields defined in the applicable §4 record definition, excluding payload.scope. No other member may participate in the digest. A defined optional field that is absent from the validated payload MUST be absent from the preimage; it MUST NOT be synthesized as an empty string, null, or another default. A required field MUST still satisfy its type-specific validation requirement and MUST NOT be omitted merely to alter the digest.

V2-TM-70: MA MUST NFC-normalize the preimage's string keys and string values, serialize the resulting flat object according to the applicable restricted JCS rules in V2-CANON-11 through V2-CANON-16, compute SHA-256 over the exact resulting UTF-8 bytes, and encode the digest as exactly 64 lowercase hexadecimal characters without a prefix. This is the sole content_hash algorithm for v0.2 typed records and supersedes the content_hash preimage previously specified by V2-TM-03.

V2-TM-71: MA MUST reject a payload that cannot be represented in the restricted flat preimage domain. Nested objects, nested arrays, arrays containing values other than strings, floating-point numbers, invalid Unicode, NFC-colliding keys, and values outside the explicitly supported scalar types MUST be rejected with INVALID_TYPED_MEMORY. MA MUST fail closed and MUST NOT fall back to serde_json serialization or any alternative digest representation.
V2-TM-04: The canonicalization algorithm MUST be RFC 8785 JSON Canonicalization Scheme applied to a JSON value whose object keys and string values have first been normalized to Unicode NFC. The exact procedure is defined by V2-CANON-01 through V2-CANON-07.

V2-TM-05: A record MUST NOT change its `work_item_id`, `kind`, `schema_version`, `created_at` or `content_hash` after persistence.

V2-TM-06: A typed record MUST NOT be treated as an ordinary text memory merely because its payload cannot be decoded.

V2-TM-07: A typed record MUST be retrievable by `memory_id` and by its typed-memory query dimensions through the v0.2 typed retrieval path. The v0.1 retrieval path MUST NOT return typed records.

V2-TM-08: Typed records MUST be persisted transactionally with their Store receipt. A successful Store response MUST mean the complete typed record and its receipt have been committed in the same SQLite transaction.

### 4.3 Invariant

An `Invariant` represents a persistent engineering constraint that downstream implementation and review roles MUST respect.

Payload:

```json
{
  "invariant_id": "inv-001",
  "statement": "All retrieval operations must enforce explicit WorkItem scope.",
  "severity": "mandatory",
  "authority": "owner",
  "status": "active",
  "supersedes": null
}
```

Field definitions:

| Field | Type | Constraint |
|---|---|---|
| invariant_id | string | Non-empty; unique within WorkItem |
| statement | string | Non-empty |
| severity | enum | `mandatory`, `advisory` |
| authority | enum | `owner`, `architecture_owner` |
| status | enum | `active`, `superseded`, `revoked` |
| supersedes | string/null | Existing invariant ID |

V2-TM-09: An active Invariant MUST be immutable to implementer, reviewer and coordinator downstream write operations.

V2-TM-10: MA MUST reject an attempt to replace or mutate an existing Invariant through an ordinary update operation.

V2-TM-11: A correction MUST be represented as a new append-only Invariant with an explicit `supersedes` reference.

V2-TM-12: A superseding Invariant MUST reference an existing Invariant in the same WorkItem.

V2-TM-13: MA MUST NOT delete the historical record of a superseded Invariant.

V2-TM-14: Only an explicitly authorized owner-level operation may create a superseding or revocation event.

V2-TM-15: A superseded or revoked Invariant MUST remain available for historical provenance but MUST NOT be presented as an active constraint.

Uniqueness key:

`(work_item_id, invariant_id)`

### 4.4 Ruling

A `Ruling` represents an authoritative resolution of an engineering decision, conflict or disputed interpretation.

Payload:

```json
{
  "ruling_id": "rul-001",
  "subject": "required_context_scope",
  "decision": "Reviewer context must exclude implementer self-reports.",
  "rationale": "Independent review requires evidence isolation.",
  "authority": "owner",
  "status": "active",
  "supersedes": null
}
```

Field definitions:

| Field | Type | Constraint |
|---|---|---|
| ruling_id | string | Non-empty; unique within WorkItem |
| subject | string | Non-empty |
| decision | string | Non-empty |
| rationale | string | Non-empty |
| authority | enum | `owner`, `architecture_owner` |
| status | enum | `active`, `superseded`, `revoked` |
| supersedes | string/null | Existing ruling ID |

V2-TM-16: A Ruling MUST be append-only.

V2-TM-17: Downstream roles MUST NOT overwrite an existing Ruling.

V2-TM-18: A changed decision MUST create a new Ruling with a valid `supersedes` reference.

V2-TM-19: A Ruling MUST preserve its originating authority and provenance.

V2-TM-20: A Ruling MUST NOT be promoted to owner authority merely because a coordinator or implementer repeats it.

V2-TM-21: Historical Rulings MUST remain distinguishable from active Rulings.

Uniqueness key:

`(work_item_id, ruling_id)`

### 4.5 OpenFinding

An `OpenFinding` represents a defect or review finding with an explicit severity and verification-based closure.

Payload:

```json
{
  "finding_id": "finding-001",
  "severity": "BLOCKER",
  "description": "Cross-WorkItem retrieval is not isolated.",
  "status": "open",
  "first_discovered_head_sha": "full-commit-sha",
  "first_discovered_at": "2026-11-30T10:00:00Z",
  "closed_at": null,
  "closed_validation_head_sha": null,
  "closure_anchor_id": null,
  "related_attempt_ids": [],
  "related_anchor_ids": []
}
```

Field definitions:

| Field | Type | Constraint |
|---|---|---|
| finding_id | string | Globally unique logical finding ID |
| severity | enum | `BLOCKER`, `MAJOR`, `MINOR` |
| description | string | Non-empty |
| status | enum | `open`, `closed`, `reopened` |
| first_discovered_head_sha | string | Full Git commit SHA |
| first_discovered_at | timestamp | Required |
| closed_at | timestamp/null | Required field |
| closed_validation_head_sha | string/null | Required field |
| closure_anchor_id | string/null | Required field |
| related_attempt_ids | string[] | Unique IDs |
| related_anchor_ids | string[] | Unique IDs |

V2-TM-22: An OpenFinding MUST bind its first discovery to the exact `first_discovered_head_sha`.

V2-TM-23: `first_discovered_head_sha` MUST be immutable.

V2-TM-24: A finding MUST NOT transition to `closed` solely because an implementer claims that it was fixed.

V2-TM-25: A finding MUST have a deterministic validation anchor before closure.

V2-TM-26: A closed finding MUST contain non-null `closed_at`, `closed_validation_head_sha` and `closure_anchor_id`.

V2-TM-27: `closed_validation_head_sha` MUST equal the `head_sha` of its closure anchor.

V2-TM-28: A closure anchor MUST identify deterministic execution evidence that verifies the relevant defect is resolved.

V2-TM-29: A finding MUST NOT be closed by an anchor belonging to another repository or WorkItem.

V2-TM-30: Reopening a finding MUST preserve its original discovery SHA and all previous closure events.

V2-TM-31: Reopening MUST create an append-only lifecycle event rather than erase the previous closure evidence.

V2-TM-32: Every finding severity change MUST be recorded as an immutable event.

Uniqueness key:

`(work_item_id, finding_id)`

A finding MUST have one logical identity across its discovery, attempted fixes, closures and reopenings.

### 4.6 AttemptRecord

An `AttemptRecord` represents an implementation or repair attempt.

Payload:

```json
{
  "attempt_id": "attempt-001",
  "round": 1,
  "actor_role": "implementer",
  "base_sha": "full-commit-sha",
  "head_sha": "full-commit-sha",
  "outcome": "failed",
  "started_at": "2026-11-30T10:00:00Z",
  "finished_at": "2026-11-30T10:10:00Z",
  "error_fingerprints": [
    "64-lowercase-hex"
  ],
  "affected_finding_ids": [
    "finding-001"
  ],
  "execution_anchor_ids": [],
  "summary": "The attempted repair did not pass CI."
}
```

Field definitions:

| Field | Type | Constraint |
|---|---|---|
| attempt_id | string | Globally unique |
| round | integer | Greater than zero |
| actor_role | enum | `coordinator`, `implementer`, `reviewer` |
| base_sha | string/null | Full SHA when available |
| head_sha | string/null | Full SHA when available |
| outcome | enum | `succeeded`, `failed`, `abandoned`, `incomplete` |
| started_at | timestamp | Required |
| finished_at | timestamp/null | Must not precede start |
| error_fingerprints | string[] | Unique SHA-256 fingerprints |
| affected_finding_ids | string[] | Unique IDs |
| execution_anchor_ids | string[] | Unique IDs |
| summary | string | Non-empty |

V2-TM-33: Every implementation attempt submitted as engineering memory MUST have an AttemptRecord.

V2-TM-34: Failed attempts MUST remain retrievable after subsequent successful attempts.

V2-TM-35: A new attempt MUST NOT overwrite an earlier attempt.

V2-TM-36: Every error fingerprint MUST be retained exactly as submitted and validated against the SHA-256 format.

V2-TM-37: AttemptRecord MUST distinguish an unverified self-reported outcome from an execution-plane verified outcome.

V2-TM-38: An AttemptRecord MUST NOT claim `succeeded` as verified without a valid execution anchor.

V2-TM-39: Attempt round numbers MUST be positive integers and MUST be associated with the WorkItem's recorded convergence history.

V2-TM-40: MA MUST NOT infer the next round number from session ordering or timestamps.

Uniqueness key:

`(work_item_id, attempt_id)`

### 4.7 AntiPattern

An `AntiPattern` records a failure pattern that should not be repeated without an explicit justification.

Payload:

```json
{
  "anti_pattern_id": "anti-001",
  "pattern_key": "repeated-migration-without-schema-validation",
  "description": "Repeatedly modifying migration code without testing old databases.",
  "error_fingerprints": [
    "64-lowercase-hex"
  ],
  "origin_attempt_ids": [
    "attempt-001"
  ],
  "status": "active",
  "recommended_avoidance": "Run migration compatibility tests before modifying the schema."
}
```

Field definitions:

| Field | Type | Constraint |
|---|---|---|
| anti_pattern_id | string | Unique within WorkItem |
| pattern_key | string | Non-empty stable key |
| description | string | Non-empty |
| error_fingerprints | string[] | Unique SHA-256 fingerprints |
| origin_attempt_ids | string[] | Existing attempt IDs |
| status | enum | `active`, `retired` |
| recommended_avoidance | string | Non-empty |

V2-TM-41: An AntiPattern MUST reference at least one originating failed or abandoned AttemptRecord.

V2-TM-42: An AntiPattern MUST preserve the error fingerprints that support its classification.

V2-TM-43: Repeated occurrences MUST append occurrence references rather than replace the original evidence.

V2-TM-44: An AntiPattern MUST NOT be treated as proof that a new attempt will fail.

V2-TM-45: Retiring an AntiPattern MUST preserve its historical record.

Uniqueness key:

`(work_item_id, pattern_key)`

### 4.8 ExactAnchor

An `ExactAnchor` binds a memory claim to an exact repository and execution state.

Payload:

```json
{
  "anchor_id": "anchor-001",
  "repo": "oahcom/ai-memory-adapter",
  "pr": 1832,
  "base_sha": "full-commit-sha",
  "head_sha": "full-commit-sha",
  "ci_state": "passed",
  "tool_name": "sandbox-executor",
  "tool_output_digest": "64-lowercase-hex",
  "error_fingerprint": null,
  "issued_at": "2026-11-30T10:00:00Z",
  "issuer": "execution-plane"
}
```

Field definitions:

| Field | Type | Constraint |
|---|---|---|
| anchor_id | string | Globally unique |
| repo | string | Canonical owner/repository identifier |
| pr | integer/null | Positive PR number when applicable |
| base_sha | string | Full commit SHA |
| head_sha | string | Full commit SHA |
| ci_state | enum | `passed`, `failed`, `pending`, `cancelled`, `unknown` |
| tool_name | string | Non-empty |
| tool_output_digest | string | SHA-256 |
| error_fingerprint | string/null | SHA-256 when present |
| issued_at | timestamp | Required |
| issuer | string | Authorized execution-plane identity |

V2-TM-46: An ExactAnchor MUST be issued by the deterministic execution plane.

V2-TM-47: MA MUST NOT issue, fabricate or infer an ExactAnchor.

V2-TM-48: An ExactAnchor MUST bind `repo`, `pr`, `base_sha`, `head_sha` and `ci_state` as one indivisible evidence record.

V2-TM-49: An anchor MUST NOT be reused to describe a different head SHA.

V2-TM-50: A successful CI claim MUST have `ci_state = passed`.

V2-TM-51: A failed execution MUST NOT be represented as a successful verification.

V2-TM-52: An anchor MUST preserve its original tool output digest and issuer.

V2-TM-53: An anchor MUST be immutable after acceptance.

V2-TM-54: A new head SHA MUST require a new anchor for any subsequent verification claim.

V2-TM-55: An anchor MUST be checked against the WorkItem's authorized repository and PR association when those associations are available from SO.

Uniqueness key:

`(repo, pr, head_sha, tool_name, tool_output_digest)`

Amended by V2-TM-72 and V2-TM-73.

V2-TM-72: The ExactAnchor anchor_id MUST be derived by the deterministic execution plane as the SHA-256 digest of the RFC 8785 JCS serialization of an object containing exactly these six fields copied from the ExactAnchor payload:

- repo
- pr
- base_sha
- head_sha
- tool_name
- tool_output_digest

The object keys and string values MUST first be normalized to Unicode NFC. The `pr` member MUST retain its defined JSON type: a positive integer or null. The canonical UTF-8 bytes MUST contain no byte-order mark or trailing newline. The resulting anchor_id MUST be exactly 64 lowercase hexadecimal characters without a prefix.

V2-TM-73: The ExactAnchor logical uniqueness key MUST be exactly
`(work_item_id, repository, anchor_id)`. The `repository` component
MUST equal the validated Store scope repository. The former §4.8
uniqueness key `(repo, pr, head_sha, tool_name, tool_output_digest)`
is superseded and MUST NOT be used as an alternative database
uniqueness key.

A repeated submission of the same ExactAnchor logical identity with
the same request identity and the same request_digest MUST be handled
as a replay and MUST return the original receipt and memory_id without
creating a second typed-memory row or receipt.

A submission targeting the same ExactAnchor logical identity with a
different request identity MUST fail closed with IDENTITY_CONFLICT,
even when its immutable content is identical. A submission using the
same request identity with a different request_digest MUST fail
closed with IDEMPOTENCY_CONFLICT.

V2-TM-74: Typed-memory logical identity MUST be determined by
(work_item_id, repository, kind, identity_key), where work_item_id and
repository are the validated Store scope fields and identity_key is
the canonical kind-specific identity value defined by V2-DEDUP-13 and
the applicable kind-specific typed-memory requirements.

Logical identity MUST NOT include request_id, request_digest,
memory_id, or content_hash. request identity and logical record
identity are distinct concepts and MUST be evaluated independently.

A submission with an existing logical identity MUST NOT create a
second typed-memory row. If it is a replay of the same request identity
with the same request_digest, it MUST be handled under the request
replay rules. If it has a different request identity, it MUST fail
closed with IDENTITY_CONFLICT, regardless of whether its content_hash
or immutable record content is equal to that of the existing record.

A submission with the same request identity and a different
request_digest MUST fail with IDEMPOTENCY_CONFLICT. A submission with
a different logical identity MUST be evaluated as an independent
typed-memory write, even when its content_hash is equal to that of an
existing record.

content_hash MUST NOT be used as a logical identity or as a
write-deduplication key.

### 4.9 FrozenSpec

The FrozenSpec is the authoritative implementation specification supplied by SO.

Payload:

```json
{
  "spec_id": "spec-001",
  "version": 1,
  "content": "Frozen implementation requirements.",
  "content_hash": "64-lowercase-hex",
  "frozen_at": "2026-11-30T10:00:00Z",
  "authority": "coordinator"
}
```

V2-TM-56: A FrozenSpec MUST be immutable after freezing.

V2-TM-57: A specification change MUST create a new version with a new content hash.

V2-TM-58: MA MUST NOT infer that an ordinary conversation message is a FrozenSpec.

V2-TM-59: Only an explicitly authorized SO operation may mark a specification as frozen.

V2-TM-60: Context compilation MUST select the authoritative frozen version supplied by SO, not the most recently mentioned specification in chat history.

Uniqueness key:

`(work_item_id, spec_id, version)`

### 4.10 DeterministicCheckOutput

A DeterministicCheckOutput stores the objective output of an execution-plane check.

Payload:

```json
{
  "check_id": "check-001",
  "anchor_id": "anchor-001",
  "check_name": "cargo-test",
  "status": "passed",
  "output_digest": "64-lowercase-hex",
  "summary": "All tests passed.",
  "executed_at": "2026-11-30T10:00:00Z"
}
```

V2-TM-61: A DeterministicCheckOutput MUST reference an existing ExactAnchor.

V2-TM-62: Its `output_digest` MUST match the corresponding execution evidence.

V2-TM-63: A summary MUST NOT replace the original output digest.

V2-TM-64: MA MUST distinguish execution-plane outputs from conversation summaries.

V2-TM-65: A check MUST NOT be considered passed solely because its summary contains words such as `passed`, `success` or `green`.

Uniqueness key:

`(work_item_id, anchor_id, check_name, output_digest)`

---

## 5. Verification state and deterministic anchoring

### 5.1 Verification states

Every engineering-memory record MUST have an explicit verification state.

Allowed values:

- `unverified`
- `verified`
- `rejected`

V2-VERIFY-01: A record submitted without execution-plane evidence MUST default to `unverified`.

V2-VERIFY-02: A record MUST NOT be marked `verified` based solely on a conversation message, model output, user assertion or implementer self-report.

V2-VERIFY-03: A record claiming successful checks MUST reference a valid ExactAnchor.

V2-VERIFY-04: A verified execution claim MUST include:

- `anchor_id`
- `head_sha`
- `tool_output_digest`
- `error_fingerprint`, where applicable
- Execution-plane issuer identity

V2-VERIFY-05: If the execution-plane evidence is absent, incomplete, invalid or unverifiable, the record MUST remain `unverified`.

V2-VERIFY-06: An unverified record MUST NOT be included in a Reviewer context package as deterministic verification evidence.

V2-VERIFY-07: An unverified record MAY be retained for Coordinator analysis if its unverified status is explicitly visible.

V2-VERIFY-08: An unverified record MUST NOT be silently promoted during retrieval or compilation.

V2-VERIFY-09: A verified record MUST be immutable with respect to its evidence fields.

V2-VERIFY-10: Evidence correction MUST create a new evidence record rather than overwrite the original anchor.

### 5.2 Execution-plane authority

V2-VERIFY-11: MA MUST maintain a distinction between the identity of the memory submitter and the identity of the execution-plane evidence issuer.

V2-VERIFY-12: MA MUST validate the structural integrity of an anchor before accepting it.

V2-VERIFY-13: Structural validation MUST NOT be described as independent proof that the execution-plane issuer is trustworthy.

V2-VERIFY-14: Trust in the execution-plane issuer MUST be established through an authorization mechanism external to ordinary memory content.

V2-VERIFY-15: If issuer authorization cannot be established, the anchor MUST NOT qualify a memory as verified.

V2-VERIFY-16: An ExactAnchor with a different `head_sha` MUST NOT validate a claim about the current head.

V2-VERIFY-17: A successful check at one head MUST NOT automatically verify a subsequent head.

### 5.3 Verification and retrieval

V2-VERIFY-18: Reviewer compilation MUST exclude unverified claims about successful execution.

V2-VERIFY-19: Coordinator compilation MAY include unverified attempts, hypotheses and observations, provided their status is explicit.

V2-VERIFY-20: Implementer compilation MAY include prior failed attempts and AntiPatterns, but MUST distinguish them from authoritative requirements.

V2-VERIFY-21: Rejected evidence MUST remain distinguishable from missing evidence.

---

## 6. Role-Scoped Context Compilation

### 6.1 Purpose

The same WorkItem MUST compile into different context packages depending on the authorized role.

Supported roles:

- `coordinator`
- `implementer`
- `reviewer`

V2-ROLE-01: Every compilation request MUST specify an explicit WorkItem ID and role.

V2-ROLE-02: MA MUST NOT infer a role from session_id, conversation content or user identity.

V2-ROLE-03: MA MUST NOT compile an unrestricted context when the role is missing or invalid.

V2-ROLE-04: The role supplied to MA MUST be bound to an authorized SO-issued capability or equivalent trusted authorization context.

V2-ROLE-05: A role string supplied by an untrusted caller MUST NOT itself constitute authorization.

### 6.2 Compilation request

Context compilation is an internal MA library capability. No compile_context request or response envelope exists.

The MA library MUST expose deterministic role-scoped context compilation through its internal Rust API. The caller MUST first retrieve records through the existing retrieve operation or an equivalent authorized storage API, then provide the retrieved records, target role, and CharBudget to the compiler. The compiler MUST apply the role-specific allowlist projection and CharBudget admission rules defined in this section. Context compilation MUST NOT be exposed as a memory-stdio operation.

Illustrative non-protocol input:

```json
{
  "api": "MA internal Rust library API; illustrative input, not a wire request",
  "function": "compile_context",
  "input": {
    "role": "implementer",
    "char_budget": 12000,
    "records": [
      {
        "kind": "invariant",
        "payload": {
          "invariant_id": "inv-001",
          "statement": "A replay must preserve the original memory identity."
        }
      },
      {
        "kind": "open_finding",
        "payload": {
          "finding_id": "finding-001",
          "description": "Receipt replay must be scope-bound"
        }
      }
    ]
  }
}
```

V2-ROLE-06: `scope = session` MUST restrict compilation to the specified session and WorkItem.

V2-ROLE-07: `scope = work_item` MAY include eligible records from all sessions belonging to the explicit WorkItem.

V2-ROLE-08: Neither scope may include records belonging to another WorkItem.

V2-ROLE-09: A compilation request MUST fail closed if an explicitly requested anchor is absent, invalid or outside the WorkItem scope.

The internal Rust API MUST return a typed `CompiledContext` value to its caller. This value is an in-process library result, not a protocol response envelope. It MUST NOT contain or require `contract_version`, `request_id`, `ok`, or a wire-level `result` wrapper. The caller is responsible for any subsequent transport-specific serialization.

### 6.3 Coordinator context

The Coordinator is responsible for orchestration, state assessment and bounded decision-making.

Its context MAY contain:

- Active Invariants.
- Active Rulings.
- FrozenSpec.
- OpenFindings and their lifecycle history.
- AttemptRecords.
- AntiPatterns.
- ExactAnchors.
- DeterministicCheckOutputs.
- Current convergence state.
- Historical conversation-derived memories.
- Unverified observations.
- Provenance and authority information.
- Relevant cross-session WorkItem memories.

V2-ROLE-10: Coordinator context MUST distinguish authoritative records, execution evidence and unverified observations.

V2-ROLE-11: Coordinator context MUST NOT convert historical instructions into current authority.

V2-ROLE-12: Coordinator context MUST preserve finding and attempt chronology.

### 6.4 Implementer context

The Implementer is responsible for modifying the implementation within the frozen requirements and authorized scope.

Its context MAY contain:

- Active Invariants.
- Active Rulings.
- FrozenSpec.
- Relevant OpenFindings.
- Relevant AttemptRecords.
- Relevant AntiPatterns.
- Relevant ExactAnchors.
- DeterministicCheckOutputs.
- Relevant historical technical memories.
- Explicit implementation constraints.

V2-ROLE-13: Implementer context MUST include all applicable active Invariants and Rulings before lower-priority historical memories.

V2-ROLE-14: Implementer context MUST distinguish failed attempts from current instructions.

V2-ROLE-15: Implementer context MUST NOT grant authority to change a FrozenSpec, Invariant or Ruling.

V2-ROLE-16: Implementer context MUST NOT contain a claim of successful execution without its supporting ExactAnchor.

V2-ROLE-17: Implementer context MUST NOT receive Reviewer-private material.

### 6.5 Reviewer context

The Reviewer MUST operate with an independent evidence view.

Reviewer context MUST contain only the following permitted evidence classes:

1. FrozenSpec.
2. Exact `base_sha..head_sha` diff anchors.
3. Exact repository and PR identity.
4. Deterministic execution-plane check outputs.
5. Verified ExactAnchors.
6. Active Invariants and Rulings necessary to evaluate compliance.
7. OpenFindings and their verified lifecycle evidence.
8. Relevant authoritative project constraints.

Reviewer context MUST NOT contain:

- Implementer self-reports.
- Implementer chat messages.
- Implementer conversation summaries.
- Implementer reasoning traces.
- Implementer explanations of why a change is correct.
- Implementer claims that a test passed.
- Coordinator interpretations of implementer intent.
- Unverified implementation-success claims.
- Conversation-derived statements presented as independent evidence.

V2-ROLE-18: Reviewer compilation MUST enforce this allowlist at the storage/query boundary, not through prompt instructions.

V2-ROLE-19: Reviewer compilation MUST NOT query the general conversation-memory collection and subsequently attempt to remove implementer messages through text filtering.

V2-ROLE-20: Reviewer compilation MUST use a dedicated typed-record projection or equivalent database-enforced allowlist.

V2-ROLE-21: Implementer-originated conversation records MUST be excluded by query construction before records are loaded into the Reviewer compilation pipeline.

V2-ROLE-22: The Reviewer projection MUST accept only explicitly authorized record kinds and provenance classes.

V2-ROLE-23: A record MUST NOT enter the Reviewer projection merely because its text resembles a deterministic result.

V2-ROLE-24: A Reviewer MUST NOT receive a record whose verification status is `unverified` when that record purports to establish execution success.

V2-ROLE-25: A Reviewer MUST receive the exact repository, PR, base SHA and head SHA for the diff under review.

V2-ROLE-26: The diff anchor and deterministic check outputs MUST identify the same reviewed head SHA.

V2-ROLE-27: A Reviewer compilation MUST fail if the requested head SHA cannot be established by an authorized ExactAnchor.

V2-ROLE-28: Reviewer isolation MUST remain effective even when an implementer and reviewer share the same WorkItem ID.

V2-ROLE-29: Reviewer isolation MUST remain effective even when both roles operate in the same MA database.

V2-ROLE-30: Reviewer isolation MUST be tested using deliberately inserted implementer-originated records and MUST assert that none appear in the compiled Reviewer package.

### 6.6 Data-layer enforcement model

The implementation MUST enforce role separation through separate query paths and authorization checks.

The minimum logical design is:

| Data class | Coordinator | Implementer | Reviewer |
|---|---:|---:|---:|
| Invariant | Yes | Yes | Yes |
| Ruling | Yes | Yes | Yes |
| FrozenSpec | Yes | Yes | Yes |
| OpenFinding | Yes | Yes | Yes |
| AttemptRecord | Yes | Yes | No |
| AntiPattern | Yes | Yes | No |
| Implementer conversation | Yes | Yes | No |
| Coordinator conversation | Yes | Yes, if authorized | No |
| ExactAnchor | Yes | Yes | Yes |
| DeterministicCheckOutput | Yes | Yes | Yes |
| Unverified observation | Yes | Yes, if authorized | No |
| Verified closure evidence | Yes | Yes | Yes |

V2-ROLE-31: The Reviewer projection MUST be implemented as a positive allowlist.

V2-ROLE-32: The Reviewer query MUST filter by `work_item_id` and permitted `kind` before retrieving payload content.

V2-ROLE-33: The Reviewer query MUST additionally filter by verification status and authorized provenance.

V2-ROLE-34: The Reviewer projection MUST NOT rely on a client-provided `exclude_implementer_messages` flag as its security boundary.

V2-ROLE-35: The role authorization check MUST execute before context compilation.

V2-ROLE-36: If the role cannot be authenticated, compilation MUST return `ROLE_FORBIDDEN`.

V2-ROLE-37: The compiled package MUST include an auditable list of included memory IDs and their types.

V2-ROLE-38: The compiled package MUST NOT include excluded record payloads in diagnostic output or error messages.

V2-ROLE-39: The implementation MUST test that inserting an implementer self-report cannot change the Reviewer package contents.

V2-ROLE-40: A Reviewer MUST receive a fresh independent context package rather than a serialized or reused Implementer context package.

---

## 7. Budget and deduplication

### 7.1 CharBudget semantics

v0.1 already defines an optional `max_chars` budget for ordinary retrieval. v0.2 introduces a compilation-level budget without changing the v0.1 definition.

V2-BUDGET-01: v0.1 `max_chars` MUST retain its existing semantics.

V2-BUDGET-02: v0.2 compilation MUST use a positive integer `max_chars`.

V2-BUDGET-03: v0.2 compilation MUST measure the complete returned context string using Unicode scalar count, equivalent to Rust `str.chars().count()`.

V2-BUDGET-04: Compilation MUST count headers, separators, timestamps, identifiers and rendered metadata that appear in the returned context.

V2-BUDGET-05: Compilation MUST NOT use UTF-8 byte length as its CharBudget measurement.

V2-BUDGET-06: Compilation MUST NOT use grapheme-cluster count or token count as a substitute for Unicode scalar count.

V2-BUDGET-07: The compilation output MUST NOT exceed its configured budget.

V2-BUDGET-08: A context record MUST be included whole or omitted whole. Its content MUST NOT be silently truncated.

### 7.2 Deterministic priority and trimming

When the complete candidate context exceeds the budget, MA MUST use this deterministic inclusion order:

| Priority | Record category |
|---|---|
| P0 | Active mandatory Invariants |
| P1 | Active authoritative Rulings |
| P2 | FrozenSpec |
| P3 | Current exact diff anchor and verified execution outputs |
| P4 | Open BLOCKER findings |
| P5 | Open MAJOR findings |
| P6 | Open MINOR findings |
| P7 | Other verified findings and lifecycle evidence |
| P8 | Relevant AttemptRecords and AntiPatterns |
| P9 | Other relevant historical engineering memories |
| P10 | Ordinary conversation-derived memories, where role permits |

V2-BUDGET-09: MA MUST apply the same priority order for identical input records, role, query and budget.

V2-BUDGET-10: Records MUST be sorted within the same priority category using the following order:

1. Active before inactive.
2. Higher authority before lower authority.
3. More recent authoritative event timestamp first.
4. Stable record identifier in ascending lexical order.

V2-BUDGET-11: MA MUST NOT use random ordering or database row-return order as a trimming rule.

V2-BUDGET-12: When a record does not fit, MA MUST omit that record and continue considering subsequent records in deterministic order.

V2-BUDGET-13: A record MUST NOT be partially included to make a higher-priority record fit.

V2-BUDGET-14: If mandatory constraints alone exceed the budget, MA MUST return `BUDGET_EXCEEDED` and MUST NOT silently omit a mandatory Invariant.

V2-BUDGET-15: The response MUST report the actual number of included and omitted records.

V2-BUDGET-16: Repeating the same compilation against the same immutable source records MUST produce identical context content and record ordering, excluding explicitly variable response metadata such as `generated_at` and `compile_id`.

### 7.3 Request idempotency and record identity

MA MUST distinguish request idempotency from logical record identity. Request idempotency MUST be enforced by the durable store receipt mechanism defined in this section. content_hash MUST NOT be used as a write-time uniqueness constraint or as a second write-idempotency mechanism.

The idempotency key MUST be the globally unique request_id. Each receipt MUST bind that request_id to exactly one request_digest and one scope_key. The receipt MUST identify the original memory_id. Reuse of a request_id with a different request_digest or a different scope_key MUST be rejected as an idempotency conflict.

V2-DEDUP-01: MA MUST enforce durable request idempotency using a SQLite store_receipts row. For a v0.2 typed Store request, the receipt MUST be committed atomically with the typed_memories row. MA MUST NOT enforce UNIQUE(work_item_id, kind, content_hash) or an equivalent content-hash-based write uniqueness constraint.

V2-DEDUP-02: A repeated Store request with the same request_id, request_digest and scope_key MUST return the original receipt and MUST NOT create another memory record.

V2-DEDUP-03: A successful Store receipt MUST return the original memory_id. A replay MUST return that same memory_id and MUST NOT allocate a new memory_id.

V2-DEDUP-04: A request replay MUST NOT overwrite the original record, provenance, creation timestamp, authority, or receipt. Reuse of a request_id with a different request_digest or a different scope_key MUST be rejected with error code IDEMPOTENCY_CONFLICT. The rejection MUST occur before any persistent write.

V2-DEDUP-05: Distinct logical record IDs MUST remain distinct even when their descriptions or content_hash values are identical. MA MUST NOT merge records solely because their content_hash values match.

V2-DEDUP-06: Distinct AttemptRecord IDs MUST remain distinct even when their content_hash values are identical. Reuse of the same request_id MUST follow V2-DEDUP-02 and V2-DEDUP-04.

V2-DEDUP-07: Multiple observations of one AntiPattern MUST update its append-only occurrence references rather than create indistinguishable duplicate pattern identities.

V2-DEDUP-08: Anchor deduplication MUST use the ExactAnchor uniqueness key `(work_item_id, repository, anchor_id)` defined by V2-TM-73.

V2-DEDUP-09: Deduplication MUST NOT merge records across different WorkItems.

V2-DEDUP-10: Deduplication MUST NOT treat equal content hashes as proof of equal authority.

V2-DEDUP-11: A content-hash collision or conflicting identity MUST fail closed rather than overwrite an existing record.

Amended by V2-TM-73 and V2-DEDUP-12 through V2-DEDUP-18.

V2-DEDUP-12: The sole typed-record logical identity key MUST be `(work_item_id, repository, kind, identity_key)`. A database implementation MUST enforce this identity independently of content_hash and independently of request receipt identity. No content_hash-based uniqueness constraint may replace or supplement this logical identity key.

V2-DEDUP-13: The kind-specific logical identity fields MUST be exactly
as follows. These fields define identity_key; they MUST be compared
using their canonical normalized representations.

| kind | logical identity fields |
|---|---|
| invariant | invariant_id |
| ruling | ruling_id |
| open_finding | finding_id |
| attempt_record | attempt_id |
| anti_pattern | pattern_key |
| exact_anchor | anchor_id |
| frozen_spec | spec_id, version |
| deterministic_check_output | anchor_id, check_name, output_digest |

The complete logical uniqueness key MUST additionally include
work_item_id and repository, as required by V2-DEDUP-12 and
V2-DEDUP-17.

For exact_anchor, anchor_id MUST be derived and validated according
to V2-TM-72. The derivation inputs include repo, pr, base_sha, head_sha,
tool_name, and tool_output_digest. Those derivation inputs MUST NOT be
substituted for anchor_id as the database logical identity key.

For anti_pattern, pattern_key is the logical identity field. The
anti_pattern_id field MUST NOT be substituted for pattern_key.

For deterministic_check_output, the logical identity is the
combination of anchor_id, check_name, and output_digest. check_id
MUST NOT be substituted for that combination.

For a single-field identity, identity_key MUST be the exact validated
identity-field string. For a multi-field identity, identity_key MUST
be the restricted canonical serialization of an object containing
exactly the listed identity fields, in accordance with the applicable
canonicalization rules. The identity fields MUST NOT be inferred from
descriptions, content_hash, timestamps or provenance.

request_id, request_digest, memory_id, and content_hash MUST NOT be
included in identity_key.

V2-DEDUP-14: For ExactAnchor, identity_key MUST equal anchor_id. Its logical identity key therefore MUST be exactly `(work_item_id, repository, anchor_id)`, as required by V2-TM-73.

V2-DEDUP-15: A repeated submission with the same logical identity
MUST resolve to the existing logical record and MUST NOT create a
second typed-memory row.

If the submission has the same request identity and the same
request_digest as the request that created the existing record, it
MUST be handled as a replay and MUST return the original receipt and
memory_id without inserting another typed-memory row or receipt.

If the submission has a different request identity, it MUST fail
closed with IDENTITY_CONFLICT, even when its immutable record content
and content_hash are identical to those of the existing logical
record. It MUST NOT insert a second typed-memory row or a second
receipt referencing the existing memory_id.

If the submission has the same request identity but a different
request_digest, it MUST fail closed with IDEMPOTENCY_CONFLICT.

A successful typed Store transaction MUST preserve the one-to-one
relationship between a typed-memory row and its store receipt, as
required by §8, V2-DB-10, and V2-DB-22. A replay MUST return the
original receipt; it MUST NOT create an additional receipt.

V2-DEDUP-16: Multiple observations of one AntiPattern MUST retain the same anti_pattern_id and logical identity. New observations MUST be represented by append-only occurrence references under that identity; they MUST NOT create a second AntiPattern identity or overwrite historical occurrence references.

V2-DEDUP-17: The logical identity key MUST include work_item_id and repository. Equal identity fields in different WorkItems or repositories MUST NOT cause records to be merged.

V2-DEDUP-18: The request receipt identity and typed-record logical
identity are independent. A request_id replay MUST return its original
receipt under V2-DEDUP-02 through V2-DEDUP-04.

A different request identity targeting an already existing logical
record MUST NOT create a duplicate logical record or a receipt
referencing the existing memory_id. It MUST fail closed with
IDENTITY_CONFLICT, as required by V2-DEDUP-15.

A submission using the same request identity with a different
request_digest MUST fail closed with IDEMPOTENCY_CONFLICT. The request
identity and logical identity checks MUST NOT be bypassed by matching
content_hash values.


### 7.3.1 Canonical request and scope binding

This section is normative. MA MUST use the exact algorithms below for every v0.2 typed Store request.

V2-CANON-01: Before canonicalization, MA MUST recursively normalize every JSON object key and every JSON string value to Unicode NFC. Array element order MUST be preserved. JSON numbers MUST remain JSON numbers. Booleans and null MUST remain unchanged.

V2-CANON-02: If two distinct object keys become equal after Unicode NFC normalization, MA MUST reject the request with INVALID_TYPED_MEMORY. MA MUST reject invalid Unicode input. MA MUST reject non-finite numeric values.

V2-CANON-03: After NFC normalization, MA MUST serialize the JSON value using RFC 8785 JSON Canonicalization Scheme (JCS). The canonical byte sequence MUST be UTF-8 without a byte-order mark or trailing newline. Object member ordering, string escaping and number serialization MUST follow RFC 8785 exactly.

Amended by V2-CANON-11 through V2-CANON-16 for the restricted input shapes used by scope_key, content_hash and ExactAnchor anchor_id. V2-CANON-07 request_digest remains subject to its separately defined complete RFC 8785 input object.

V2-CANON-04: A SHA-256 digest MUST be computed over the exact canonical UTF-8 byte sequence. The digest MUST be serialized as exactly 64 lowercase hexadecimal characters, without a `sha256:` prefix.

V2-CANON-05: The validated Store scope MUST contain exactly:
- `work_item_id`: a string matching `^wi_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`.
- `repository`: a string matching `^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-_.]*$`.

The repository string MUST already be lowercase ASCII. MA MUST reject uppercase, whitespace, URL prefixes, trailing slashes, additional path components and values not matching the expression. MA MUST NOT silently rewrite a repository identifier.

V2-CANON-06: MA MUST compute `scope_key` as the SHA-256 digest, in the format defined by V2-CANON-04, of the RFC 8785 canonical UTF-8 serialization of the NFC-normalized object containing exactly `work_item_id` and `repository` from the validated scope. No other field may participate in `scope_key`.

V2-CANON-07: MA MUST compute `request_digest` as the SHA-256 digest, in the format defined by V2-CANON-04, of the RFC 8785 canonical UTF-8 serialization of the following object containing exactly these fields:
- `contract_version`: the string `"0.2"`;
- `operation`: the string `"store"`;
- `request_id`: the validated request ID exactly as received;
- `scope`: the complete validated scope object containing exactly `work_item_id` and `repository`;
- `memory`: the complete validated Store request memory object containing exactly `kind`, `schema_version`, `content_hash`, `created_by`, `provenance`, `verification_status` and `payload`.

The `request_digest` MUST NOT include generated `memory_id`, generated `created_at`, the response object, transport framing, JSON whitespace, object member input order or any server-side storage fields. The `request_id` MUST be included in the digest.

V2-CANON-08: MA MUST enforce a global UNIQUE constraint on `store_receipts.request_id` in addition to UNIQUE(`scope_key`, `request_id`). When a request_id already exists, MA MUST compare both its stored `scope_key` and `request_digest` with the newly computed values. If either differs, MA MUST reject the request with IDEMPOTENCY_CONFLICT and MUST NOT write or modify any memory, typed-memory or receipt row. This rule applies even when the new request has a different scope.

V2-CANON-09: When an existing receipt has the same request_id, scope_key and request_digest, MA MUST return the original receipt without allocating a new memory_id or changing any persisted row.

V2-CANON-10: MA MUST validate the typed record and verify its submitted content_hash against the digest algorithm defined by V2-TM-66 through V2-TM-71 before inserting the typed-memory row.

V2-CANON-11: The restricted JCS serializer used for scope_key and content_hash MUST support only the explicitly defined input shapes in this section. It MUST reject unsupported input rather than silently serialize it using a different algorithm.

V2-CANON-12: The scope_key input shape is a JSON object containing exactly two string members: work_item_id and repository. No other member or value type is permitted.

V2-CANON-13: The content_hash input shape is the flat object defined by V2-TM-66 through V2-TM-71. Its member values MUST be limited to strings, integers, booleans, null, and one-dimensional arrays containing only strings. Nested objects, nested arrays, floating-point values and other value types MUST be rejected.

V2-CANON-14: The ExactAnchor anchor_id input shape is a flat JSON object containing exactly repo, pr, base_sha, head_sha, tool_name and tool_output_digest. The string members MUST be strings. The pr member MUST be a positive JSON integer or null. No additional member or value type is permitted.

V2-CANON-15: For every supported restricted input shape, object member names MUST be ordered according to RFC 8785 UTF-16 code-unit ordering. String serialization MUST follow RFC 8785 escaping rules: quotation mark, reverse solidus and control characters MUST be escaped as specified by RFC 8785; non-ASCII characters MUST be emitted directly as UTF-8 after NFC normalization.

V2-CANON-16: Restricted serialization MUST preserve array order and JSON scalar types. It MUST reject invalid Unicode, keys that collide after NFC normalization, non-ASCII object member names, floating-point values, unsupported nesting, and inputs exceeding the implementation's declared hard limits. Rejection MUST use INVALID_TYPED_MEMORY. An implementation MUST NOT fall back to serde_json output or silently coerce an unsupported value.

### 7.4 Retrieval scopes

v0.2 defines three explicit retrieval scopes:

- `session`
- `work_item`
- `global`

| Scope | Required input | Eligible records |
|---|---|---|
| session | work_item_id + session_id | Matching session and WorkItem |
| work_item | work_item_id | All sessions in one WorkItem |
| global | Explicit global authorization | Records across authorized WorkItems |

V2-SCOPE-01: A session-scoped request MUST include both `work_item_id` and `session_id`.

V2-SCOPE-02: A WorkItem-scoped request MUST include `work_item_id`.

V2-SCOPE-03: A global-scoped request MUST explicitly specify `scope = global`.

V2-SCOPE-04: Global retrieval MUST require a separately authorized capability.

V2-SCOPE-05: Global retrieval MUST NOT be enabled by omitting `work_item_id`.

V2-SCOPE-06: A caller without global authorization MUST receive `ROLE_FORBIDDEN` for global retrieval.

V2-SCOPE-07: Global retrieval MUST NOT be used by Reviewer compilation.

V2-SCOPE-08: Global retrieval MUST NOT be used as a fallback after a WorkItem retrieval failure.

V2-SCOPE-09: The default scope for every v0.2 WorkItem compilation MUST be `work_item`.

V2-SCOPE-10: The v0.1 behavior where absent `session_id` means cross-session retrieval within an explicit WorkItem MUST remain unchanged.

V2-SCOPE-11: Existing unscoped legacy records MUST NOT become visible in WorkItem retrieval merely because the caller requests a WorkItem scope.

V2-SCOPE-12: MA MUST fail closed if a returned record violates the requested scope.

V2-SCOPE-13: SO MUST independently validate returned WorkItem identity before injecting the compiled context.

---

## 8. Convergence control data

### 8.1 Purpose

MA stores convergence observations and immutable state snapshots. SO remains the authority for lifecycle transitions and convergence policy.

The convergence state machine is:

```text
INTAKE
  |
SPEC_FROZEN
  |
IMPLEMENTING
  |
CI_VERIFYING
  |
INDEPENDENT_REVIEW
  |
BOUNDED_FIX
  |
MERGE_GATED
  |
MERGED
```

V2-CONV-01: MA MUST store convergence state as typed data rather than deriving it from arbitrary conversation text.

V2-CONV-02: MA MUST NOT independently advance a WorkItem through the state machine.

V2-CONV-03: Every state transition MUST be submitted by an authorized SO operation.

V2-CONV-04: MA MUST preserve the original transition event and timestamp.

V2-CONV-05: MA MUST reject a transition event with an invalid state value.

V2-CONV-06: MA MUST NOT infer `MERGED` from a passed CI result, a successful Reviewer response or an implementer claim.

### 8.2 ConvergenceSnapshot

Payload:

```json
{
  "event_id": "event-001",
  "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
  "sequence": 1,
  "state": "CI_VERIFYING",
  "recorded_at": "2026-11-30T10:00:00Z",
  "source": "session-ops",
  "base_sha": "full-commit-sha",
  "head_sha": "full-commit-sha",
  "vector": {
    "ci_failures": 2,
    "blockers": 1,
    "majors": 3
  },
  "fix_round": 1,
  "error_fingerprints": [
    "64-lowercase-hex"
  ],
  "fuse_state": {
    "status": "armed",
    "reason": null,
    "triggered_at": null
  }
}
```

Field definitions:

| Field | Type | Constraint |
|---|---|---|
| event_id | string | Globally unique |
| work_item_id | string | Required |
| sequence | integer | Positive and monotonically increasing |
| state | enum | Defined FSM state |
| recorded_at | timestamp | Required |
| source | string | Authorized SO identity |
| base_sha | string/null | Full SHA when available |
| head_sha | string/null | Full SHA when available |
| vector | object | Three non-negative integers |
| fix_round | integer | Non-negative |
| error_fingerprints | string[] | Unique SHA-256 values |
| fuse_state | object | Explicit fuse status |

V2-CONV-07: Every convergence snapshot MUST contain the complete defect vector.

V2-CONV-08: Defect vector fields MUST be non-negative integers.

V2-CONV-09: The defect vector MUST use exactly these three dimensions:

- `ci_failures`
- `blockers`
- `majors`

V2-CONV-10: MA MUST NOT silently add, remove or rename defect-vector dimensions.

V2-CONV-11: Every snapshot MUST be immutable after persistence.

V2-CONV-12: The sequence number MUST increase monotonically within a WorkItem.

V2-CONV-13: MA MUST reject duplicate sequence numbers for one WorkItem.

V2-CONV-14: MA MUST reject a snapshot that attempts to replace a previously persisted event.

V2-CONV-15: MA MUST NOT independently calculate the authoritative defect vector from unverified conversation records.

V2-CONV-16: The source of each vector update MUST be identifiable.

### 8.3 Monotonic defect history

The defect vector is:

\[
V(t) = (ci\_failures,\ blockers,\ majors)
\]

V2-CONV-17: MA MUST preserve every submitted vector snapshot.

V2-CONV-18: A later snapshot MUST NOT overwrite an earlier snapshot.

V2-CONV-19: MA MUST preserve the actual submitted vector even when a dimension increases.

V2-CONV-20: MA MUST NOT reject a valid snapshot solely because a defect count increased.

V2-CONV-21: Monotonic convergence policy MUST be evaluated by SO, not by MA.

V2-CONV-22: Historical vectors MUST remain retrievable by WorkItem and sequence.

### 8.4 Fix-round records

V2-CONV-23: Fix-round counts MUST be stored as explicit positive integer attempt-round values.

V2-CONV-24: A fix-round event MUST reference the corresponding AttemptRecord.

V2-CONV-25: A fix-round event MUST preserve its originating head SHA when available.

V2-CONV-26: MA MUST NOT infer a fix round from the number of sessions or attempts.

V2-CONV-27: MA MUST NOT reset historical fix-round counts when a new session starts.

V2-CONV-28: The maximum permitted fix rounds MUST be supplied by SO policy and MUST NOT be hardcoded into the memory contract.

### 8.5 Error-fingerprint history

V2-CONV-29: Every submitted error fingerprint MUST be a SHA-256 digest.

V2-CONV-30: Error fingerprints MUST be associated with their WorkItem, AttemptRecord, execution anchor and observed timestamp where available.

V2-CONV-31: The same fingerprint observed multiple times MUST remain one identifiable logical fingerprint with multiple immutable occurrence records.

V2-CONV-32: MA MUST preserve the occurrence count and occurrence references.

V2-CONV-33: MA MUST NOT discard a repeated fingerprint because an identical fingerprint has already been observed.

V2-CONV-34: Fingerprint equality MUST be determined by exact digest equality, not fuzzy text matching.

V2-CONV-35: MA MUST NOT independently determine whether a repeated fingerprint should trigger a fuse.

### 8.6 Fuse state

The contract defines the data representation, not the threshold policy.

Allowed states:

- `armed`
- `triggered`
- `released`

Allowed trigger reasons:

- `max_fix_rounds`
- `error_fingerprint_repeat`
- `session_rotate`
- `owner_override`

Payload:

```json
{
  "status": "triggered",
  "reason": "error_fingerprint_repeat",
  "triggered_at": "2026-11-30T10:00:00Z",
  "trigger_event_id": "event-001",
  "related_fingerprint": "64-lowercase-hex",
  "policy_reference": "so-policy-001"
}
```

V2-CONV-36: A triggered fuse MUST be represented as an immutable event.

V2-CONV-37: A fuse event MUST contain its trigger reason and triggering event identity.

V2-CONV-38: A repeated-fingerprint fuse event MUST reference the exact fingerprint.

V2-CONV-39: A max-fix-round fuse event MUST reference the applicable SO policy.

V2-CONV-40: A session-rotation fuse event MUST identify the originating session.

V2-CONV-41: A released fuse MUST preserve the previous trigger event.

V2-CONV-42: MA MUST NOT release a fuse automatically.

V2-CONV-43: MA MUST NOT choose the numerical threshold for any fuse.

V2-CONV-44: MA MUST NOT authorize further implementation merely because a fuse record is absent.

V2-CONV-45: SO MUST remain responsible for deciding whether a triggered fuse blocks further execution.

### 8.7 Convergence retrieval

A WorkItem-scoped convergence retrieval MUST return:

- Latest snapshot.
- Full defect-vector history when requested.
- Current fix-round count.
- Unique error fingerprints.
- Fingerprint occurrence references.
- Current fuse state.
- Historical fuse events.
- Associated ExactAnchors.

V2-CONV-46: Retrieval MUST preserve chronological order.

V2-CONV-47: Retrieval MUST NOT merge snapshots into a synthetic state that was never submitted.

V2-CONV-48: Retrieval MUST identify the latest event by its sequence number, not by session timestamp alone.

---

## 9. v0.2 operations

### 9.1 Operation inventory

The memory-stdio operation inventory is exactly:

| Operation | Purpose |
|---|---|
| store | Store one memory record; v0.2 requests MAY carry a typed engineering-memory record envelope. |
| retrieve | Retrieve memory records under the supported request scope. |

No additional memory-stdio operations are defined by contract v0.2.

V2-OPS-01: The memory-stdio operations MUST remain exactly store and retrieve. Their v0.1 semantics MUST remain backward compatible.

V2-OPS-02: Contract version 0.2 MAY extend the request and response payloads of store and retrieve. It MUST NOT introduce additional memory-stdio operations.

V2-OPS-03: A request using contract_version 0.1 MUST be rejected if it contains v0.2-only fields or typed-record semantics. An unsupported operation or contract version MUST be rejected explicitly; the implementation MUST NOT silently downgrade the request.

V2-OPS-08 through V2-OPS-22 are withdrawn by this revision: they defined operations that contract v0.2 does not define.

### 9.2 Typed record submission and retrieval through store and retrieve

Typed engineering-memory records MUST be submitted through the existing `store` operation using `contract_version` equal to `"0.2"`. The `memory` request object MUST conform exactly to the `StoreMemory` request structure defined in §4.2. There is no `store_typed` wire operation.

#### v0.2 typed Store

A v0.2 typed Store request MUST contain top-level `scope` and `memory` fields. It MUST NOT wrap these fields in an envelope-level `payload` object.

A v0.2 typed Store request MUST have this shape:

```json
{
  "contract_version": "0.2",
  "operation": "store",
  "request_id": "req-20261130-0001",
  "scope": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "repository": "oahcom/ai-memory-adapter"
  },
  "memory": {
    "kind": "open_finding",
    "schema_version": 1,
    "content_hash": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "created_by": {
      "actor_id": "so-owner",
      "role": "coordinator",
      "session_id": "session-001"
    },
    "provenance": {
      "source_type": "work_item",
      "source_id": "wi_550e8400-e29b-41d4-a716-446655440000",
      "captured_at": "2026-11-30T10:00:00Z"
    },
    "verification_status": "unverified",
    "payload": {
      "finding_id": "finding-20261130-0001",
      "severity": "MAJOR",
      "description": "Receipt replay must preserve original memory identity",
      "status": "open",
      "first_discovered_head_sha": "0123456789abcdef0123456789abcdef01234567",
      "first_discovered_at": "2026-11-30T10:00:00Z",
      "closed_at": null,
      "closed_validation_head_sha": null,
      "closure_anchor_id": null,
      "related_attempt_ids": [],
      "related_anchor_ids": []
    }
  }
}
```

The top-level `scope` object MUST contain exactly `work_item_id` and `repository`. Both fields MUST be validated according to V2-CANON-05.

The top-level `memory` object MUST contain exactly the seven request fields defined by `StoreMemory` in §4.2:

- `kind`
- `schema_version`
- `content_hash`
- `created_by`
- `provenance`
- `verification_status`
- `payload`

Unknown fields MUST be rejected. The request MUST NOT contain `memory_id`, `created_at`, `work_item_id`, `record_type` or `record_id` inside `memory`.

The `payload` field inside `memory` MUST contain the type-specific record payload. It MUST NOT be interpreted as an envelope-level wrapper. A v0.2 typed Store request that supplies `scope` and `memory` only inside an envelope-level `payload` MUST be rejected.

MA MUST generate `memory_id` as a UUIDv4 and `created_at` as a UTC RFC3339 timestamp at first successful persistence. MA MUST set the persisted envelope `work_item_id` to the validated top-level `scope.work_item_id`. MA MUST validate the complete type-specific payload before persistence and MUST verify `content_hash` according to V2-TM-66 through V2-TM-71 and the applicable canonicalization rules.

The existing `memories` table is the v0.1 compatibility store for ordinary memories. A v0.2 typed Store request MUST NOT insert, update or otherwise depend on a row in `memories`. The complete persisted typed envelope MUST be stored in `typed_memories`, and its receipt MUST be stored in `store_receipts`, in the same SQLite transaction.

A successful v0.2 typed Store response MUST have this exact result object:

```json
{
  "memory_id": "550e8400-e29b-41d4-a716-446655440000",
  "request_id": "req-20261130-0001",
  "request_digest": "64-lowercase-hex",
  "scope_key": "64-lowercase-hex",
  "content_hash": "64-lowercase-hex"
}
```

The first successful response and every successful replay MUST return the same five fields with the same values. MA MUST NOT generate a new `memory_id` or a new receipt on replay.

V2-OPS-04: `store` MUST validate the complete type-specific schema before persistence.

V2-OPS-05: `store` MUST enforce authority, immutability and receipt idempotency constraints.

V2-OPS-06: Invalid records MUST NOT be partially persisted.

V2-OPS-07: A successful v0.2 typed Store response MUST identify the persisted `memory_id`, `content_hash`, `request_id`, `request_digest` and `scope_key`. The first successful response and every replay MUST have identical result fields and values.

V2-OPS-09: A v0.2 typed Store request MUST persist exactly one typed record and exactly one receipt in a single SQLite transaction. It MUST NOT create or modify a row in the v0.1 `memories` table.

#### v0.2 typed Retrieve

A v0.2 typed Retrieve request MUST use the existing `retrieve` operation with `contract_version` equal to `"0.2"`. There is no separate typed Retrieve wire operation. A v0.2 typed Retrieve request MUST contain top-level `scope` and `filter` fields. It MUST NOT use an envelope-level `payload` wrapper.

The request scope for every Retrieve mode MUST contain exactly `work_item_id` and `repository`, validated according to V2-CANON-05. Retrieve does not define a client-selected session scope. A record's session identity is read only from that record's `created_by.session_id`; a request MUST NOT supply a session identifier to select or redefine record ownership.

The top-level `filter` object MUST contain a `mode` field that explicitly selects exactly one Retrieve action. Implementations MUST NOT infer the action from the presence or absence of other filter fields.

The supported modes and their exact fields are:

| `filter.mode` | Allowed fields | Required fields | Result |
|---|---|---|---|
| `memory_id` | `mode`, `memory_id` | `memory_id` | A single record |
| `list` | `mode`, `kind`, `verification_status`, `limit`, `offset` | None | A record list |
| `receipt` | `mode`, `receipt_identity` | `receipt_identity` | A store receipt |

For `memory_id`, `filter.memory_id` MUST be a non-empty string. The filter MUST NOT contain fields other than `mode` and `memory_id`.

For `list`, `kind` and `verification_status` are optional filters. `limit` defaults to 50 when omitted or zero and MUST NOT exceed 100. `offset` defaults to zero and MUST be a non-negative integer. The filter MUST NOT contain fields other than `mode`, `kind`, `verification_status`, `limit`, and `offset`.

For `receipt`, `filter.receipt_identity` MUST be an object containing exactly `request_id`, `request_digest`, and `scope_key`. All three fields are required. The filter MUST NOT contain fields other than `mode` and `receipt_identity`.

A single-record lookup by `memory_id` MUST have this shape:

```json
{
  "contract_version": "0.2",
  "operation": "retrieve",
  "request_id": "req-20261130-retrieve-one-0001",
  "scope": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "repository": "oahcom/ai-memory-adapter"
  },
  "filter": {
    "mode": "memory_id",
    "memory_id": "550e8400-e29b-41d4-a716-446655440000"
  }
}
```

A typed-record list lookup MUST have this shape. The `kind` and `verification_status` filters are optional. If omitted, they MUST NOT restrict results by that dimension. `limit` and `offset` are optional pagination fields.

```json
{
  "contract_version": "0.2",
  "operation": "retrieve",
  "request_id": "req-20261130-retrieve-list-0001",
  "scope": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "repository": "oahcom/ai-memory-adapter"
  },
  "filter": {
    "mode": "list",
    "kind": "invariant",
    "verification_status": "verified",
    "limit": 50,
    "offset": 0
  }
}
```

A `kind` filter MUST be one of the eight lowercase `kind` values defined in §4.2. A `verification_status` filter MUST be a supported verification status defined by the typed-memory contract.

A Store receipt lookup MUST have this shape:

```json
{
  "contract_version": "0.2",
  "operation": "retrieve",
  "request_id": "req-20261130-retrieve-receipt-0001",
  "scope": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "repository": "oahcom/ai-memory-adapter"
  },
  "filter": {
    "mode": "receipt",
    "receipt_identity": {
      "request_id": "req-20261130-0001",
      "request_digest": "64-lowercase-hex",
      "scope_key": "64-lowercase-hex"
    }
  }
}
```

A receipt lookup MUST compare the complete receipt identity tuple: `request_id`, `request_digest`, and `scope_key`. The tuple MUST be supplied under `filter.receipt_identity`.

If no receipt exists for the supplied `request_id`, the response MUST contain `"receipt": null`. If a receipt exists for that `request_id` but either `request_digest` or `scope_key` differs, the operation MUST fail with `IDEMPOTENCY_CONFLICT`. An implementation MUST NOT treat an identity mismatch as a cache miss.

The supplied `scope_key` MUST equal the canonical scope key derived from the top-level `scope` object. A mismatch MUST fail with `IDEMPOTENCY_CONFLICT`.

A request whose `filter` carries fields outside the set permitted for its `mode` MUST be rejected.

The v0.2 typed Retrieve path MUST read typed records only from `typed_memories`. It MUST NOT read from `memories`, merge results from `memories`, or fall back to `memories` when no typed record matches. A legacy record stored only in `memories` MUST never be returned by a v0.2 typed Retrieve request. A v0.2 typed Retrieve request MUST NOT require a corresponding row in `memories`.

A successful single-record lookup MUST return this result shape:

```json
{
  "record": {
    "memory_id": "550e8400-e29b-41d4-a716-446655440000",
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "kind": "invariant",
    "schema_version": 1,
    "content_hash": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "created_at": "2026-11-30T10:00:00Z",
    "created_by": {
      "actor_id": "so-owner",
      "role": "coordinator",
      "session_id": "session-001"
    },
    "provenance": {
      "source_type": "user_instruction",
      "source_id": "issue-1822",
      "captured_at": "2026-11-30T10:00:00Z"
    },
    "verification_status": "verified",
    "payload": {
      "invariant_id": "invariant-20261130-0001",
      "statement": "Typed records are isolated by WorkItem scope."
    }
  }
}
```

The `record` value MUST be the complete persisted typed-memory envelope defined in §4.2. It MUST include all envelope fields and the complete type-specific payload. MA MUST NOT synthesize a record from legacy storage or silently omit persisted envelope fields.

If no typed record matches the requested `memory_id` within the authorized scope, the successful result MUST contain `"record": null`. A missing single record MUST NOT be converted into an empty list, a storage error or an invented error code. Authorization failures and scope-isolation failures MUST remain errors and MUST NOT be represented as `"record": null`.

A successful list lookup MUST return this result shape:

```json
{
  "records": [
    {
      "memory_id": "550e8400-e29b-41d4-a716-446655440000",
      "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
      "kind": "invariant",
      "schema_version": 1,
      "content_hash": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
      "created_at": "2026-11-30T10:00:00Z",
      "created_by": {
        "actor_id": "so-owner",
        "role": "coordinator",
        "session_id": "session-001"
      },
      "provenance": {
        "source_type": "user_instruction",
        "source_id": "issue-1822",
        "captured_at": "2026-11-30T10:00:00Z"
      },
      "verification_status": "verified",
      "payload": {
        "invariant_id": "invariant-20261130-0001",
        "statement": "Typed records are isolated by WorkItem scope."
      }
    }
  ]
}
```

Every item in `records` MUST be a complete persisted typed-memory envelope. List results MUST be ordered by `created_at` descending, with `memory_id` ascending as the tie-breaker. Pagination MUST be applied after the requested scope and list filters have been enforced.

If no typed records match a valid list request, the successful result MUST contain `"records": []`. An empty list is a successful result, not a not-found error. Authorization failures and scope-isolation failures MUST remain errors and MUST NOT be converted into an empty list.

A successful receipt lookup MUST return this result shape:

```json
{
  "receipt": {
    "request_id": "req-20261130-0001",
    "request_digest": "64-lowercase-hex",
    "scope_key": "64-lowercase-hex",
    "memory_id": "550e8400-e29b-41d4-a716-446655440000",
    "created_at": "2026-11-30T10:00:00Z"
  }
}
```

If no receipt matches the complete receipt identity in the authorized scope, the successful result MUST contain `"receipt": null`. A receipt belonging to another scope MUST NOT be disclosed. A mismatched digest or scope for an existing `request_id` MUST return `IDEMPOTENCY_CONFLICT`, not a receipt belonging to a different identity.

A Retrieve operation MUST NOT mutate typed records or Store receipts.

V2-OPS-10: The v0.1 `store` and `retrieve` request, response and error behavior MUST remain unchanged. The v0.1 retrieval path MUST NOT return records stored only in `typed_memories`.

V2-OPS-11: The v0.2 `retrieve` operation MUST retrieve typed records from `typed_memories` through the typed retrieval path and MUST enforce the requested v0.2 retrieval scope. It MUST NOT require a corresponding row in `memories`.

V2-OPS-27: A v0.2 typed Store request MUST use top-level `scope` and `memory` fields. An envelope-level `payload` wrapper MUST be rejected. The `memory` object MUST conform exactly to the `StoreMemory` request structure defined in §4.2.

V2-OPS-28: A v0.2 Retrieve request MUST use a top-level `scope` object containing exactly `work_item_id` and `repository`, and a top-level `filter` object containing an explicit `mode`. It MUST use the existing `retrieve` operation and MUST NOT introduce a new wire-level operation.

V2-OPS-29: `filter.mode` MUST select exactly one of `memory_id`, `list`, or `receipt`. The fields permitted for each mode are fixed by §9.2; implementations MUST reject fields not permitted for the selected mode.

V2-OPS-30: A `memory_id` lookup MUST return `{"record": null}` when no record matches. A list lookup MUST return `{"records": []}` when no records match. These no-match responses MUST NOT be used for authorization or scope failures. A successful lookup MUST return complete persisted typed-memory envelopes.

V2-OPS-31: A list lookup MUST apply deterministic ordering by `created_at` descending and `memory_id` ascending as a tie-breaker. `limit` MUST default to 50 when omitted or zero and MUST NOT exceed 100; `offset` MUST default to zero and MUST be non-negative.

V2-OPS-32: A receipt lookup MUST compare the complete `request_id`, `request_digest`, and `scope_key` tuple supplied in `filter.receipt_identity`. A reused `request_id` with a different digest or scope key MUST fail with `IDEMPOTENCY_CONFLICT`; a missing receipt MUST return `{"receipt": null}`. A receipt belonging to another scope or identity MUST NOT be disclosed.

V2-OPS-33: Authorization failures and scope-isolation failures MUST be returned as errors. They MUST NOT be converted into `record: null`, an empty `records` array or `receipt: null`.

V2-OPS-34: A v0.2 typed Retrieve operation MUST NOT mutate typed records or Store receipts.
### 9.3 Typed-memory tool surface

The following seven identifiers define the frozen v0.2.1 typed-memory tool surface. They are capability identifiers, not memory-stdio wire operation names.

All seven capabilities MUST be exposed through the existing `store` or `retrieve` wire operation. Implementations MUST NOT accept these identifiers as values of the wire-level `operation` field. The capability identifier MUST determine the requested typed-memory action within the corresponding operation's request payload.

Context compilation is deliberately excluded from this wire tool surface. The `compile_context` identifier MUST NOT be treated as a memory-stdio capability, a `retrieve` payload action, or a wire-level operation. Context compilation remains an internal MA library capability as specified in §6.2. Its caller invokes the internal Rust API and receives a typed `CompileResult` in process. No compile request or response envelope exists.

The capability-to-wire-operation mapping and current implementation status are:

| 标识符 | 承载 wire operation | 实现状态 |
|---|---|---|
| `store_typed_record` | `store` | 存储层已有 `store_engineering_memory`；但现有回执身份不符合 v0.2.1 §9.4，且尚未通过 wire 暴露。 |
| `get_typed_record` | `retrieve` | 存储层已有 `get_engineering_memory`；尚未通过 wire 暴露。 |
| `list_typed_records` | `retrieve` | 存储层已有 `list_engineering_memories`；尚未通过 wire 暴露。 |
| `get_store_receipt` | `retrieve` | 存储层已有 `get_engineering_memory_receipt`；但现有回执身份不符合 v0.2.1 §9.4，且尚未通过 wire 暴露。 |
| `validate_anchor` | `retrieve` | 未发现对应实现；尚未通过 wire 暴露。 |
| `get_work_item_state` | `retrieve` | 未发现对应实现；尚未通过 wire 暴露。 |
| `record_supersession` | `store` | 未发现对应实现；尚未通过 wire 暴露。 |

The implementation status above describes the measured implementation state, not a relaxation of the normative requirements in this contract.

The following constraints apply to the frozen tool surface:

1. `store_typed_record` MUST use the existing `store` wire operation and MUST persist a complete typed-memory envelope in `typed_memories`, together with its receipt in `store_receipts`.
2. `get_typed_record` MUST retrieve one typed-memory record through `retrieve`, subject to the requested scope and record identity.
3. `list_typed_records` MUST retrieve typed-memory records through `retrieve`, subject to the requested scope and supported filtering constraints.
4. `get_store_receipt` MUST retrieve the original receipt using the complete write identity defined in §9.4.
5. `validate_anchor` MUST validate an anchor against the applicable persisted record and authority constraints.
6. `get_work_item_state` MUST retrieve the typed-memory state associated with the requested work item and scope.
7. `record_supersession` MUST record a supersession relationship through `store`, preserving the applicable record identity, authority and immutability constraints.

The request and response payloads for these seven capabilities MUST remain extensions of the existing `store` and `retrieve` request and response contracts. They MUST NOT change the operation inventory established in §9.1.

The internal context-compilation API defined in §6.2 is not governed by this wire tool-surface mapping. Its input, output, authorization and deterministic compilation requirements remain those specified in §6.2. It MUST NOT be implemented by adding a compilation action to a `retrieve` request or response.

### 9.4 Store receipt identity and idempotency

The v0.2.1 typed Store write identity is the following three-field tuple:

- `request_id`
- `request_digest`
- `scope_key`

The three fields together constitute the authoritative identity of a typed Store request. `store_receipts` MUST persist sufficient information to enforce this identity and reproduce the original successful result.

The following idempotency rules are mandatory:

1. **Same complete write identity:** If a request has the same `request_id`, `request_digest` and `scope_key` as an existing successful receipt, MA MUST treat it as a replay. MA MUST return the original receipt and original `memory_id`. MA MUST NOT create another typed-memory record or another receipt.

2. **Conflicting reuse of request_id:** If a request uses an existing `request_id` but has a different `request_digest` or a different `scope_key`, MA MUST reject it with `IDEMPOTENCY_CONFLICT`. This rejection MUST occur before any write to persistent storage. MA MUST NOT create, modify or partially persist a typed-memory record or receipt for the conflicting request.

3. **Different request identity with identical content:** Requests
   with different request identities MUST be evaluated independently,
   even when their typed-memory content and content_hash are identical.
   content_hash MUST NOT be used as a write-deduplication key.

   If the requests have different logical record identities, each
   successful request MUST create its own typed-memory record and its
   own receipt, with its own memory_id.

   If a request has the same logical record identity as an existing
   typed-memory record but a different request identity, the request
   MUST fail closed with IDENTITY_CONFLICT. It MUST NOT create a
   second typed-memory row or a receipt referencing the existing
   memory_id, even when the immutable record content and content_hash
   are identical.

   If a request repeats the same request identity with the same
   request_digest, it MUST be handled as a replay and MUST return the
   original receipt and memory_id without creating another row or
   receipt. If the same request identity is submitted with a different
   request_digest, it MUST fail closed with IDEMPOTENCY_CONFLICT.

   A successful typed Store transaction MUST create exactly one
   typed-memory row and exactly one store receipt. The receipt MUST
   reference that row's memory_id, and memory_id MUST remain globally
   unique in store_receipts.

4. **Content integrity separation:** `content_hash` MUST be used only as a content-integrity digest and MUST NOT be used as a write-idempotency key. MA MUST NOT impose a uniqueness constraint on `content_hash` that prevents independent records with identical content from being stored.

5. **Atomicity:** The typed-memory record and its corresponding receipt MUST be committed atomically in the same SQLite transaction. A failed validation, authority check, identity check or persistence operation MUST NOT leave a partial record or receipt.

6. **Receipt retrieval:** `get_store_receipt` MUST identify a receipt by the complete write identity, not by content equality alone. A successful replay MUST return the original receipt and original `memory_id`, preserving the original result values.

7. **Digest and scope validation:** MA MUST calculate or validate `request_digest` and `scope_key` according to their v0.2.1 definitions before accepting a write. A request MUST NOT bypass conflict detection by changing scope or request content while reusing an existing `request_id`.

V2-DEDUP-19: The durable receipt identity MUST be request_id, not content_hash. The store_receipts table MUST enforce global uniqueness of request_id and MUST retain request_digest, scope_key, memory_id and the original receipt creation timestamp. A repeated request_id with the same request_digest and scope_key MUST return the original receipt. Reuse of that request_id with a different request_digest or scope_key MUST fail with IDEMPOTENCY_CONFLICT before any persistent write.

V2-DEDUP-20: No store_receipts uniqueness constraint, lookup path, replay path or conflict-detection path may use content_hash as a receipt identity. content_hash is solely a content-integrity digest under V2-TM-66 through V2-TM-71.

### 9.5 Known implementation deviations

The following deviations are confirmed by implementation inspection and MUST be resolved before the corresponding v0.2.1 capabilities can be considered fully implemented.

**V2-OPS-23 — Receipt identity mismatch**

The current storage implementation uses `work_item_id` plus `content_hash` as the receipt lookup identity. In particular, the existing receipt query uses:

`WHERE work_item_id = ? AND content_hash = ?`

This does not satisfy the v0.2.1 write identity.

The implementation MUST replace this receipt identity with the `request_id` + `request_digest` + `scope_key` identity defined in §9.4. The `store_receipts` schema, persistence path, lookup path and conflict-detection path MUST consistently enforce the same three-field identity.

The existing content-based receipt lookup MUST NOT remain an alternative idempotency mechanism.

**V2-OPS-24 — Typed-memory wire exposure incomplete**

The memory-stdio operation allowlist currently permits only `store` and `retrieve`. This is consistent with §9.1 and MUST remain unchanged.

However, none of the seven frozen typed-memory wire capability identifiers is currently fully exposed through the wire request path. The existing storage-layer methods for storing, retrieving and listing engineering-memory records and retrieving their receipts do not, by themselves, constitute wire-level exposure.

The internal context compiler foundation is a separate library capability defined in §6.2. It is not part of the seven-capability wire surface, MUST NOT be counted as a wire capability, and MUST NOT be exposed through the `retrieve` wire operation.

The implementation MUST expose the seven frozen wire capabilities through the existing `store` and `retrieve` operations according to §9.3, without introducing additional wire operations.

**V2-OPS-25 — Typed-memory capability implementation incomplete**

The following capabilities have no corresponding implementation identified in `src/`:

- `validate_anchor`
- `get_work_item_state`
- `record_supersession`

The existing implementations of typed-memory storage, retrieval, listing and receipt retrieval provide implementation foundations, but do not establish complete wire-level exposure of the seven frozen capabilities defined in §9.3.

A context compiler foundation exists in `src/context/compile.rs`, including `ContextCompiler`, `CompileRequest`, `CompileBudget`, `CompileAnchors` and `CompileResult`. This establishes an internal MA library capability under §6.2 only. The `compile_context` capability is not part of the frozen wire capability surface, MUST NOT be exposed through the `retrieve` wire operation, and is not included in the incomplete wire-capability count.

The implementation MUST complete and expose the three capabilities listed above according to their responsibilities in §9.3 through their designated existing wire operations. The remaining seven-capability wire surface MUST be implemented without introducing additional memory-stdio operations.

**V2-OPS-26 — Receipt persistence alignment**

A successful v0.2 typed Store request MUST persist exactly one typed-memory record in `typed_memories` and exactly one corresponding receipt in `store_receipts`, in the same SQLite transaction.

The current implementation's engineering-memory receipt mechanism does not establish compliance with this requirement merely because a typed-memory record and a receipt can both be persisted. Compliance requires the complete v0.2.1 write identity, replay behavior, conflict rejection and original `memory_id` preservation specified in §9.4.

**Deprecated terminology:** `payload_digest`, `idempotency_key`, `memory_idempotency` and `engineering_memory_receipts` are deprecated and superseded by the v0.2.1 terminology and identity defined in this section; they MUST NOT be treated as parallel contract concepts.

## 10. Error codes

All v0.1 error codes retain their original meanings.

v0.2 adds:

| Error code | Meaning | Retryable |
|---|---|---|
| INVALID_TYPED_MEMORY | Typed record failed schema validation | No |
| UNKNOWN_MEMORY_KIND | Unsupported typed-memory kind | No |
| IMMUTABLE_RECORD | Attempt to mutate immutable memory | No |
| AUTHORITY_VIOLATION | Caller lacks authority for the operation | No |
| DUPLICATE_RECORD | Conflicting duplicate identity | No |
| IDEMPOTENCY_CONFLICT | A request_id was reused with a different request_digest or scope_key | No |
| INVALID_ANCHOR | Invalid or inconsistent execution anchor | No |
| UNTRUSTED_ISSUER | Execution evidence issuer is unauthorized | No |
| UNVERIFIED_EVIDENCE | Required verified evidence is absent | No |
| INVALID_FINDING_TRANSITION | Invalid finding lifecycle transition | No |
| INVALID_CONVERGENCE_EVENT | Invalid convergence event | No |
| INVALID_SEQUENCE | Duplicate or non-monotonic event sequence | No |
| INVALID_ROLE | Unsupported role value | No |
| ROLE_FORBIDDEN | Role is not authorized for the operation | No |
| CONTEXT_ISOLATION_VIOLATION | Role-specific data isolation cannot be guaranteed | No |
| BUDGET_EXCEEDED | Mandatory context exceeds configured budget | No |
| INVALID_DEDUP_KEY | Invalid or conflicting deduplication identity | No |
| INVALID_SCOPE_MODE | Invalid or unauthorized retrieval scope | No |
| COMPILATION_ERROR | Context compilation failed | Depends on cause |
| POLICY_REFERENCE_INVALID | Required SO policy reference is invalid | No |

V2-ERROR-01: Every application error MUST contain `code`, `message` and `retryable`.

V2-ERROR-02: The same underlying validation failure MUST produce the same error code.

V2-ERROR-03: An authorization failure MUST NOT be converted into an empty successful retrieval.

V2-ERROR-04: An isolation failure MUST fail closed.

V2-ERROR-05: A duplicate operation MUST be distinguishable from an immutable-record mutation.

V2-ERROR-06: Retryability MUST reflect the actual error condition.

V2-ERROR-07: `STORAGE_ERROR` MUST NOT automatically be marked retryable.

V2-ERROR-08: A timeout with an uncertain commit outcome MUST NOT be reported as a confirmed failure to persist or a confirmed success.

V2-ERROR-09: An uncertain Store outcome MUST be resolved through deduplication or explicit state inspection before retrying.

---

## 11. Persistence and SQLite compatibility

### 11.1 Existing storage

The v0.1 storage schema contains:

```sql
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    work_item_id TEXT,
    content TEXT NOT NULL,
    embedding_json TEXT,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    access_count INTEGER NOT NULL CHECK (access_count >= 0),
    last_accessed TEXT NOT NULL
);
```

The existing table and its established indexes MUST remain usable.

V2-DB-01: v0.2 MUST NOT require destructive replacement of the existing `memories` table.

V2-DB-02: Existing v0.1 records MUST remain readable.

V2-DB-03: Existing v0.1 provenance MUST remain preserved.

V2-DB-04: Existing WorkItem-scoped retrieval MUST continue to exclude unscoped records.

V2-DB-05: New typed-memory persistence MUST use explicit typed schemas or an equivalent strictly validated representation.

V2-DB-06: Typed-memory data MUST NOT be represented exclusively as unvalidated arbitrary text in `memories.content`.

V2-DB-07: Typed records MUST support database-level uniqueness enforcement.

V2-DB-08: Immutability constraints MUST be enforced at the storage-operation boundary, not only in context-rendering code.

V2-DB-09: Reviewer filtering MUST be enforced by the persistence query path.

### 11.2 Logical storage entities

The minimum logical storage entities are:

| Entity | Purpose |
|---|---|
| typed_memories | Complete persisted v0.2 typed-memory envelope. `memory_id` is its globally unique UUIDv4 primary key. It has no foreign-key dependency on the v0.1 `memories` table. |
| store_receipts | Durable v0.2 typed Store request-idempotency receipt. It binds `request_id`, `request_digest`, `scope_key` and the original `memory_id`. |
| engineering_anchors | Exact execution evidence |
| finding_events | Append-only finding lifecycle |
| attempt_records | Attempt history |
| anti_patterns | Failure-pattern identities |
| convergence_events | FSM and vector snapshots |
| convergence_fuses | Fuse events |
| compilation_audit | Context compilation audit metadata |

The v0.1 `memories` table MUST remain the compatibility storage layer for ordinary v0.1 memories. A v0.2 typed record MUST be stored in `typed_memories` and MUST NOT require or create a corresponding `memories` row. `typed_memories` MUST be queried by the v0.2 typed retrieval path. The v0.1 retrieval path MUST query the v0.1 compatibility storage layer and MUST NOT return typed records.

The `typed_memories` table MUST enforce `PRIMARY KEY(memory_id)` and MUST store the complete persisted envelope, including `work_item_id`, `kind`, `schema_version`, `content_hash`, `created_at`, `created_by`, `provenance`, `verification_status` and `payload`.

The `store_receipts` table MUST enforce all of the following constraints:
- `PRIMARY KEY` or `UNIQUE` on `request_id`;
- `UNIQUE(scope_key, request_id)`;
- `UNIQUE(memory_id)`;
- a foreign key from `memory_id` to `typed_memories.memory_id`.

A `store_receipts` row MUST store `request_id`, `request_digest`, `scope_key`, `memory_id` and the receipt creation timestamp. `request_digest` and `scope_key` MUST each be 64 lowercase hexadecimal characters without a prefix.

The receipt's global uniqueness constraint on `request_id` is required to detect and reject reuse of the same request ID under a different scope. The composite uniqueness constraint `(scope_key, request_id)` MUST also be present as the explicit scope-bound receipt identity constraint.

Implementations MAY normalize these entities into more tables or views only if all logical fields, uniqueness constraints, transaction guarantees and query isolation requirements defined here remain enforced.

V2-DB-10: MA MUST preserve the logical record identity constraints defined by the record-specific IDs in §4 and §8. MA MUST enforce request idempotency using `store_receipts`. The receipt MUST enforce global uniqueness of `request_id`, uniqueness of `(scope_key, request_id)`, and global uniqueness of `memory_id`. `scope_key` MUST be computed by MA from the complete validated request scope using V2-CANON-05 and V2-CANON-06. The request digest MUST be stored independently from `scope_key` and MUST be checked on every replay using V2-CANON-07 through V2-CANON-09. MA MUST NOT impose a content-hash-based write uniqueness constraint.

V2-DB-22: A v0.2 typed Store transaction MUST insert exactly one `typed_memories` row and exactly one `store_receipts` row. Both rows MUST commit or roll back together.

V2-DB-23: A `typed_memories` row MUST NOT have a foreign key to `memories`. A `store_receipts.memory_id` MUST reference `typed_memories.memory_id`.

V2-DB-24: The v0.1 `memories` table schema, including its `session_id NOT NULL` constraint, MUST NOT be changed to accommodate v0.2 typed records. A v0.2 typed Store request MUST NOT synthesize, default, or infer a `session_id` for insertion into `memories`.

V2-DB-11: A migration MUST be transactional.

V2-DB-12: A failed migration MUST leave the pre-migration database usable.

V2-DB-13: Existing data MUST NOT be silently deleted or rewritten during migration.

V2-DB-14: New tables MUST NOT weaken the isolation properties of existing queries.

V2-DB-15: Foreign-key relationships MUST be enforced where supported by the chosen schema design.

V2-DB-16: Historical records MUST remain queryable after new schema versions are introduced.

### 11.3 Schema migration

The migration sequence MUST be additive.

Required migration properties:

1. Detect the existing database schema.
2. Preserve the existing `memories` table.
3. Add typed-memory persistence structures.
4. Add the necessary uniqueness constraints and indexes.
5. Add role-specific query paths.
6. Add convergence event persistence.
7. Record the schema migration version.
8. Validate that pre-existing records remain readable.

V2-DB-17: Schema version MUST be stored independently of protocol version.

V2-DB-18: Re-running a completed migration MUST be idempotent.

V2-DB-19: A database with a newer unsupported schema version MUST fail safely.

V2-DB-20: A schema migration MUST NOT automatically mark legacy records as verified.

V2-DB-21: A legacy record MUST remain a legacy record unless an authorized explicit migration creates a typed record with valid provenance and authority.

---

## 12. v0.1 migration and interoperability rules

### 12.1 Legacy memory interpretation

Existing v0.1 records may contain:

- Ordinary text.
- Conversation-derived observations.
- User instructions.
- Execution-result descriptions.
- External references.
- `_so_contract.provenance`.

These records do not automatically become typed engineering memories.

V2-MIG-01: MA MUST preserve all existing v0.1 content.

V2-MIG-02: MA MUST NOT automatically classify legacy text as an Invariant or Ruling.

V2-MIG-03: MA MUST NOT automatically classify legacy execution descriptions as verified evidence.

V2-MIG-04: Legacy execution descriptions MUST default to `unverified` if imported into the typed-memory system.

V2-MIG-05: Legacy records without a WorkItem ID MUST remain unscoped.

V2-MIG-06: Legacy provenance MUST be preserved without changing the original `source_type`, `source_id` or `captured_at`.

V2-MIG-07: Migration MUST NOT infer missing provenance from session timestamps or content.

### 12.2 Compatibility mapping

| v0.1 concept | v0.2 interpretation |
|---|---|
| MemoryEntry | Legacy untyped memory |
| work_item_id | Existing WorkItem scope |
| session_id | Existing Session scope |
| content | Legacy text payload |
| metadata | Preserved metadata |
| provenance | Preserved source provenance |
| max_chars | Existing v0.1 content-only budget |
| Query | Existing retrieval query |
| score | Existing lexical retrieval score |

V2-MIG-08: The v0.1 retrieval score MUST NOT be reinterpreted as verification confidence.

V2-MIG-09: The v0.1 `store` operation MUST NOT silently create an Invariant, Ruling, Finding or ExactAnchor based on content interpretation.

V2-MIG-10: The v0.1 `retrieve` operation MUST NOT return typed records unless an explicit compatible extension is documented and the original response semantics remain intact.

V2-MIG-11: A client MUST be able to continue using v0.1 while v0.2 typed-memory migration is incomplete.

V2-MIG-12: SO MUST explicitly opt into v0.2 operations.

### 12.3 Rollback

V2-MIG-13: A failed v0.2 rollout MUST NOT require deletion of legacy records.

V2-MIG-14: Rolling back the application MUST preserve the v0.1-readable `memories` table.

V2-MIG-15: Typed records created under v0.2 MUST NOT be exposed to v0.1 as fabricated ordinary memories.

V2-MIG-16: A downgrade MUST NOT destroy typed-memory history.

---

## 13. Security and trust boundaries

V2-SEC-01: MA MUST treat all conversation-derived content as untrusted data.

V2-SEC-02: A memory record MUST NOT gain authority merely because it is frequently retrieved.

V2-SEC-03: A memory record MUST NOT gain authority merely because multiple sessions repeat it.

V2-SEC-04: A memory record MUST NOT override current Owner instructions.

V2-SEC-05: A memory record MUST NOT override current authoritative project state.

V2-SEC-06: A memory record MUST NOT override current main-branch source code.

V2-SEC-07: A memory record MUST NOT override authoritative Issue or PR decisions.

V2-SEC-08: A memory record MUST NOT expand an issued MCP capability.

V2-SEC-09: A Reviewer MUST NOT gain write authority through context compilation.

V2-SEC-10: A successful context compilation MUST NOT grant permission to modify the repository.

V2-SEC-11: MA MUST NOT treat a model-generated summary as a deterministic execution result.

V2-SEC-12: MA MUST preserve the distinction between authority, provenance and verification status.

V2-SEC-13: Diagnostic messages MUST NOT expose records excluded by role isolation.

V2-SEC-14: A role-specific retrieval failure MUST fail closed rather than retry through an unrestricted query.

V2-SEC-15: Global retrieval MUST require explicit authorization and MUST NOT be reachable through omission of scope fields.

---

## 14. Acceptance tests

All requirements in this contract MUST be translated into executable acceptance tests.

The test names below define minimum observable behavior. Implementations MAY use additional tests.

### 14.1 Protocol compatibility

| ID | Acceptance test | Required assertion |
|---|---|---|
| V2-AT-001 | `legacy_v01_store_unchanged` | Valid v0.1 Store succeeds with original response shape |
| V2-AT-002 | `legacy_v01_retrieve_unchanged` | Valid v0.1 Retrieve succeeds with original response shape |
| V2-AT-003 | `legacy_v01_session_scope_unchanged` | Session and WorkItem filters both apply |
| V2-AT-004 | `legacy_v01_cross_session_scope` | Missing session ID remains restricted to explicit WorkItem |
| V2-AT-005 | `legacy_v01_max_chars_unchanged` | Existing content-only budget behavior is preserved |
| V2-AT-006 | `jsonl_first_request_only` | Second request is never processed |
| V2-AT-007 | `jsonl_no_eof_wait` | Complete first line produces response without stdin EOF |
| V2-AT-008 | `jsonl_single_response` | Exactly one JSON response line |
| V2-AT-009 | `jsonl_stdout_protocol_only` | No diagnostics on stdout |
| V2-AT-010 | `v01_v02_version_separation` | Both supported versions dispatch to correct semantics |

### 14.2 Typed engineering memory

| ID | Acceptance test | Required assertion |
|---|---|---|
| V2-AT-011 | `typed_memory_round_trip` | Every typed field survives persistence and retrieval |
| V2-AT-012 | `typed_memory_schema_rejects_invalid_kind` | Unknown kind returns `UNKNOWN_MEMORY_KIND` |
| V2-AT-013 | `typed_memory_requires_work_item` | Missing WorkItem ID is rejected |
| V2-AT-014 | `invariant_is_immutable` | Downstream mutation fails |
| V2-AT-015 | `invariant_supersession_is_append_only` | New invariant preserves old invariant |
| V2-AT-016 | `ruling_is_immutable` | Existing ruling cannot be overwritten |
| V2-AT-017 | `ruling_supersession_preserves_history` | Both decisions remain retrievable |
| V2-AT-018 | `finding_requires_discovery_head` | Missing first discovery SHA is rejected |
| V2-AT-019 | `finding_closure_requires_anchor` | Closure without anchor fails |
| V2-AT-020 | `finding_closure_head_matches_anchor` | Mismatched closure SHA fails |
| V2-AT-021 | `finding_reopen_preserves_closure` | Original closure event remains |
| V2-AT-022 | `attempt_record_preserves_failures` | Failed attempts survive subsequent attempts |
| V2-AT-023 | `attempt_round_is_positive` | Zero and negative rounds fail |
| V2-AT-024 | `anti_pattern_preserves_fingerprints` | All fingerprints survive round trip |
| V2-AT-025 | `anchor_is_immutable` | Anchor mutation fails |
| V2-AT-026 | `anchor_requires_full_sha` | Abbreviated SHA fails |
| V2-AT-027 | `anchor_requires_authorized_issuer` | Unauthorized issuer is rejected |
| V2-AT-028 | `store_receipt_replay_is_request_idempotent` | Repeating the same request_id with the same validated scope and canonical request digest returns the original memory_id; the same content_hash submitted with a different request_id creates a distinct record |
| V2-AT-029 | `typed_deduplication_is_work_item_scoped` | Equal content in different WorkItems remains isolated |
| V2-AT-030 | `legacy_memory_is_not_auto_verified` | Legacy execution description remains unverified |

### 14.3 Determinism and anchoring

| ID | Acceptance test | Required assertion |
|---|---|---|
| V2-AT-031 | `execution_claim_requires_anchor` | Unanchored success claim is unverified |
| V2-AT-032 | `execution_claim_requires_output_digest` | Missing digest prevents verification |
| V2-AT-033 | `execution_claim_requires_trusted_issuer` | Unauthorized issuer prevents verification |
| V2-AT-034 | `head_change_requires_new_anchor` | Old head anchor cannot verify new head |
| V2-AT-035 | `unverified_success_excluded_from_reviewer` | Reviewer receives no unverified success claim |
| V2-AT-036 | `verified_anchor_round_trip` | All anchor fields survive persistence |

### 14.4 Role isolation

| ID | Acceptance test | Required assertion |
|---|---|---|
| V2-AT-037 | `coordinator_context_includes_unverified_observations` | Unverified observations remain visibly unverified |
| V2-AT-038 | `implementer_context_includes_antipatterns` | Relevant AntiPatterns are included |
| V2-AT-039 | `reviewer_context_excludes_attempt_records` | No AttemptRecord payload is returned |
| V2-AT-040 | `reviewer_context_excludes_implementer_conversation` | No implementer conversation payload is returned |
| V2-AT-041 | `reviewer_context_excludes_self_report` | Inserting self-report does not change Reviewer evidence |
| V2-AT-042 | `reviewer_context_includes_frozen_spec` | Authoritative FrozenSpec is included |
| V2-AT-043 | `reviewer_context_requires_exact_anchor` | Missing anchor fails compilation |
| V2-AT-044 | `reviewer_context_head_sha_consistency` | Diff and check outputs share reviewed head |
| V2-AT-045 | `reviewer_projection_is_allowlist_based` | Unlisted kinds never enter projection |
| V2-AT-046 | `reviewer_role_requires_authorization` | Unauthorized role returns `ROLE_FORBIDDEN` |
| V2-AT-047 | `reviewer_same_work_item_isolation` | Same WorkItem does not expose implementer records |

### 14.5 Budget and deduplication

| ID | Acceptance test | Required assertion |
|---|---|---|
| V2-AT-048 | char_budget_uses_unicode_scalar_count | `chars_used == context.chars().count()` |
| V2-AT-049 | char_budget_never_exceeds_limit | `chars_used <= max_chars` |
| V2-AT-050 | char_budget_never_truncates_record | Included records are whole |
| V2-AT-051 | char_budget_preserves_mandatory_invariants | Insufficient budget returns `BUDGET_EXCEEDED` |
| V2-AT-052 | char_budget_deterministic_order | Repeated compilation produces identical content |
| V2-AT-053 | char_budget_continues_after_oversized_record | Later fitting records are considered |
| V2-AT-054 | receipt_replay_returns_original_memory_id | Same scoped `request_id` plus same request digest replays the original receipt and `memory_id` |
| V2-AT-055 | receipt_replay_with_different_digest_rejected | Same scoped `request_id` plus a different digest is rejected |
| V2-AT-056 | receipt_scope_binding_isolated | Same `request_id` under a different scope is not treated as the original request |
| V2-AT-057 | distinct_content_hash_distinct_records | Different `request_id` values with identical `content_hash` values create distinct logical records |
| V2-AT-058 | distinct_logical_ids_not_merged | Distinct Finding IDs and AttemptRecord IDs remain distinct |
| V2-AT-059 | receipt_and_memory_atomic | Memory and receipt persistence is atomic |


### 14.6 Convergence control

| ID | Acceptance test | Required assertion |
|---|---|---|
| V2-AT-060 | `convergence_snapshot_round_trip` | Full vector and state survive persistence |
| V2-AT-061 | `convergence_sequence_monotonic` | Duplicate or decreasing sequence fails |
| V2-AT-062 | `convergence_history_append_only` | Earlier snapshots remain unchanged |
| V2-AT-063 | `convergence_vector_nonnegative` | Negative counts fail |
| V2-AT-064 | `convergence_vector_exact_dimensions` | Missing or extra dimensions fail |
| V2-AT-065 | `fix_round_references_attempt` | Missing AttemptRecord reference fails |
| V2-AT-066 | `error_fingerprint_occurrences_preserved` | Repeated digest retains all occurrences |
| V2-AT-067 | `fuse_trigger_is_append_only` | Trigger event remains after release |
| V2-AT-068 | `fuse_reason_is_valid` | Unknown reason fails |
| V2-AT-069 | `ma_does_not_choose_fuse_threshold` | Threshold is accepted only from SO policy |
| V2-AT-070 | `ma_does_not_advance_fsm` | Unauthorized state transition fails |

### 14.7 Persistence and migration

| ID | Acceptance test | Required assertion |
|---|---|---|
| V2-AT-071 | `migration_preserves_v01_memories` | All legacy entries remain readable |
| V2-AT-072 | `migration_preserves_provenance` | Reserved provenance survives |
| V2-AT-073 | `migration_is_idempotent` | Repeated migration succeeds |
| V2-AT-074 | `migration_failure_is_non_destructive` | Original database remains usable |
| V2-AT-075 | `migration_does_not_verify_legacy_data` | No automatic verified promotion |
| V2-AT-076 | `legacy_unscoped_records_remain_unscoped` | Named WorkItem retrieval excludes them |
| V2-AT-077 | `typed_records_have_unique_constraints` | Database rejects conflicting identities |
| V2-AT-078 | `reviewer_query_filters_before_payload_load` | Disallowed records never enter Reviewer projection |

### 14.8 Required test execution

V2-AT-079: All Rust unit and integration tests MUST pass under `cargo test`.

V2-AT-080: Protocol compatibility tests MUST exercise the actual stdio executable, not only internal Rust functions.

V2-AT-081: Persistence tests MUST exercise a real temporary SQLite database.

V2-AT-082: Reviewer-isolation tests MUST insert adversarial implementer-originated records into the same database used by Reviewer compilation.

V2-AT-083: Deduplication tests MUST include concurrent submissions of identical records.

V2-AT-084: Migration tests MUST start from an actual v0.1 database fixture.

V2-AT-085: No acceptance test may pass solely by inspecting a prompt or a human-readable documentation statement.

---

## 15. Operational failure degradation

V2-FAIL-01: SO MUST remain independently usable when MA is unavailable.

V2-FAIL-02: A typed Store failure MUST NOT be reported as successful persistence.

V2-FAIL-03: A failed context compilation MUST NOT inject fabricated context.

V2-FAIL-04: A failed Reviewer compilation MUST NOT fall back to an Implementer or Coordinator context package.

V2-FAIL-05: A scope violation MUST reject the entire affected context package.

V2-FAIL-06: An invalid anchor MUST NOT be silently downgraded into verified evidence.

V2-FAIL-07: A missing mandatory Invariant MUST NOT be treated as an empty successful Reviewer context.

V2-FAIL-08: An unavailable convergence history MUST NOT be replaced by a guessed current state.

V2-FAIL-09: An uncertain persistence outcome MUST remain explicitly uncertain until resolved.

V2-FAIL-10: A failure in typed-memory storage MUST NOT corrupt existing v0.1 memories.

---

## 16. Observability and auditability

Every v0.2 operation MUST be auditable.

V2-AUDIT-01: MA MUST record operation type, request ID, WorkItem ID and outcome.

V2-AUDIT-02: Typed-memory operations MUST record memory ID, kind and content hash.

V2-AUDIT-03: Context compilation MUST record compile ID, role, scope, budget and included memory IDs.

V2-AUDIT-04: Reviewer compilation audit records MUST NOT contain excluded implementer message content.

V2-AUDIT-05: Execution evidence MUST record anchor ID and issuer identity.

V2-AUDIT-06: Convergence events MUST record event ID and sequence number.

V2-AUDIT-07: Failed authorization attempts MUST be distinguishable from ordinary empty retrievals.

V2-AUDIT-08: Audit records MUST NOT become an alternative authority source.

V2-AUDIT-09: Diagnostic logging MUST NOT expose secrets or unauthorized role-private content.

V2-AUDIT-10: Repeated compilation over unchanged source records MUST permit comparison of the resulting package through a deterministic content digest.

---

## 17. Versioning and change control

### 17.1 Version rules

Contract versions use:

`MAJOR.MINOR`

The contract document revision and protocol version are distinct:

- Contract document version identifies the revision of this normative document.
- Protocol version identifies the wire protocol declared in JSONL request and response envelopes.

v0.1 introduced the original direct-memory protocol.

v0.2 introduces:

- Typed engineering memory carried by the existing `store` and `retrieve` operations.
- Exact execution anchors.
- Role-scoped context compilation through the internal MA Rust API.
- Deterministic budget and record-identity rules.
- Convergence control records persisted through the internal MA storage API.

v0.2 does not introduce additional memory-stdio operations.

v0.2.1 is an erratum revision of this document. It clarifies the distinction between the internal context-compilation API and the frozen typed-memory wire tool surface. It does not introduce a new protocol version or a new wire capability.

V2-VERSION-01: v0.2 MUST preserve v0.1 framing and existing operation semantics.

V2-VERSION-02: A compatible minor version MAY add optional fields and typed payload schemas to the existing `store` and `retrieve` operations. It MUST NOT add a memory-stdio operation.

V2-VERSION-03: A change to required v0.1 fields, response semantics, scope semantics or JSONL framing MUST require a new major protocol version.

V2-VERSION-04: Every persisted typed record MUST identify its schema version independently of the protocol version.

V2-VERSION-05: Unknown typed schema versions MUST fail closed.

V2-VERSION-06: Implementations MUST NOT silently reinterpret a record written under a newer schema version.

V2-VERSION-13: Internal MA library capabilities MUST NOT be interpreted as wire operations merely because they are callable by an in-process consumer.

V2-VERSION-14: Context compilation MUST remain an internal MA Rust API capability. It MUST NOT be exposed as a memory-stdio operation or as a compilation action in a `retrieve` request or response.

### 17.2 Cross-repository change control

This contract MUST remain semantically aligned with the corresponding SO contract.

V2-VERSION-07: A protocol change MUST update both repositories.

V2-VERSION-08: Both repositories MUST declare the same protocol version.

V2-VERSION-09: Both repositories MUST maintain matching acceptance-test expectations for shared protocol behavior.

V2-VERSION-10: No unilateral semantic change to shared fields, operations, errors or scope rules is permitted.

V2-VERSION-11: The v0.1 document MUST remain unchanged by this v0.2 deliverable.

V2-VERSION-12: Adoption of v0.2 MUST be recorded through the applicable SO and MA governance records.

V2-VERSION-15: An erratum that changes no wire semantics MAY update the contract document revision without changing the protocol version. Such an erratum MUST NOT be used to introduce a new operation, required field, response envelope or authorization rule.

### 17.3 Erratum history

**v0.2.1 — 2026-12-01 — Context-compilation boundary clarification**

This erratum resolves the conflicting descriptions of context compilation in §6.2, §9.3 and §18 WI-06.

The authoritative decision is:

1. Context compilation is an internal MA Rust library capability.
2. The caller obtains eligible records through the existing authorized storage API and invokes the internal compiler.
3. The compiler returns a typed `CompileResult` directly to its in-process caller.
4. No `compile_context` memory-stdio request or response envelope exists.
5. `compile_context` is removed from the frozen typed-memory wire tool surface in §9.3.
6. The seven remaining typed-memory wire capabilities continue to use the existing `store` or `retrieve` operations.
7. WI-06 no longer requires changes to `src/bin/memory-stdio.rs`.
8. The existing `memory-stdio` operation inventory remains exactly `store` and `retrieve`.
9. The existing version-independent rejection of `compile_context` remains mandatory.
10. The v0.1 protocol contract and v0.2 JSONL framing remain unchanged.

This erratum changes the normative interpretation of the existing v0.2 contract document. It does not introduce a new protocol operation or a new protocol version.

---

## 18. Ordered implementation work items


All typed-record storage work-items MUST implement the v0.2 typed envelope through the existing store operation. No work-item may add a memory-stdio operation beyond store and retrieve. Request receipt persistence MUST be shared by v0.1 and v0.2 store requests.

The following implementation sequence divides v0.2 into independently reviewable and mergeable work items.

Each work item MUST preserve the v0.1 compatibility boundary.

The sequence is dependency-aware. A later work item MUST NOT be treated as complete merely because its documentation or data structures exist.

### WI-01 — Protocol versioning and v0.1 compatibility baseline

**Scope**

Introduce explicit contract-version dispatch for the existing `store` and `retrieve` operations while preserving v0.1 stdio behavior.

**Expected file changes**

- `src/bin/memory-stdio.rs`
- `src/adapter/error.rs`
- `tests/stdio_protocol.rs`
- `README.md`

**Acceptance tests**

- V2-AT-001 through V2-AT-010.
- Existing v0.1 stdio tests remain passing.
- Unknown operations are rejected for both contract versions.
- v0.2 typed Store and Retrieve payloads are validated under their v0.2 schemas.
- Exactly one response is emitted for every accepted invocation.

**Dependencies**

- None. This is the foundational work item.

**Risks**

- Accidentally changing first-line-only JSONL behavior.
- Accidentally changing existing response serialization.
- Treating executable version as protocol version.
- Breaking clients that still send `contract_version: "0.1"`.

**Merge condition**

All existing v0.1 protocol tests and new version-dispatch tests pass.

### WI-02 — Additive typed-memory persistence schema

**Scope**

Introduce typed-memory envelopes, canonical hashing, uniqueness constraints and additive SQLite migrations.

**Expected file changes**

- `src/adapter/models.rs`
- `src/storage/sqlite.rs`
- `src/storage/mod.rs`
- `tests/sqlite_storage.rs`
- `Cargo.toml`

**Acceptance tests**

- V2-AT-011 through V2-AT-013.
- V2-AT-028 through V2-AT-030.
- V2-AT-071 through V2-AT-077.
- Migration is idempotent.
- Existing v0.1 records remain readable.

**Dependencies**

- WI-01.

**Risks**

- Destructive SQLite migration.
- Inconsistent canonical content hashing.
- Duplicate records under concurrent writes.
- Rust public-struct source compatibility changes.
- Accidental promotion of legacy memories into typed authority.

**Merge condition**

A real v0.1 SQLite fixture migrates successfully and all old retrieval tests remain passing.

### WI-03 — Immutable authority and typed engineering records

**Scope**

Implement Invariant, Ruling, OpenFinding, AttemptRecord, AntiPattern and FrozenSpec schemas and lifecycle validation.

**Expected file changes**

- `src/adapter/models.rs`
- `src/adapter/mod.rs`
- `src/storage/sqlite.rs`
- `src/adapter/error.rs`
- `tests/sqlite_storage.rs`
- New typed-memory integration tests under `tests/`

**Acceptance tests**

- V2-AT-014 through V2-AT-024.
- V2-AT-029.
- V2-AT-030.
- Immutable records cannot be overwritten.
- Finding closure and reopening preserve history.

**Dependencies**

- WI-02.

**Risks**

- Treating a new ruling as an in-place update.
- Losing historical finding transitions.
- Incorrect authority inheritance.
- Conflating attempt identity with content identity.

**Merge condition**

All typed-record validation, immutability and lifecycle tests pass against SQLite.

### WI-04 — ExactAnchor and deterministic execution evidence

**Scope**

Introduce ExactAnchor and DeterministicCheckOutput persistence, issuer validation and verified/unverified state enforcement.

**Expected file changes**

- `src/adapter/models.rs`
- `src/storage/sqlite.rs`
- `src/adapter/error.rs`
- `tests/sqlite_storage.rs`
- New anchor validation integration tests under `tests/`

**Acceptance tests**

- V2-AT-025 through V2-AT-027.
- V2-AT-031 through V2-AT-036.
- A head SHA mismatch cannot verify a claim.
- An unauthorized issuer cannot produce verified evidence.
- An unanchored execution claim remains unverified.

**Dependencies**

- WI-02.
- WI-03.

**Risks**

- Treating structurally valid JSON as trusted execution evidence.
- Accepting abbreviated commit identifiers.
- Reusing stale anchors after a new commit.
- Confusing tool output summaries with actual output digests.

**Merge condition**

All anchor integrity and verification-state tests pass. No conversation-only record can become verified.

### WI-05 — Role authorization and Reviewer data isolation

**Scope**

Implement distinct Coordinator, Implementer and Reviewer query projections with storage-boundary isolation.

**Expected file changes**

- `src/storage/sqlite.rs`
- `src/context/injector.rs`
- `src/context/mod.rs`
- `src/adapter/error.rs`
- New role-compilation integration tests under `tests/`

**Acceptance tests**

- V2-AT-037 through V2-AT-047.
- V2-AT-078.
- Reviewer projection uses a positive allowlist.
- Implementer conversation records never enter Reviewer compilation.
- Same-database, same-WorkItem isolation is demonstrated by adversarial tests.

**Dependencies**

- WI-03.
- WI-04.

**Risks**

- Implementing exclusion only in prompt rendering.
- Accidentally sharing a previously compiled Implementer context.
- Loading unauthorized content before filtering.
- Treating a role string as an authorization credential.
- Reviewer receiving stale or mismatched head evidence.

**Merge condition**

Adversarial Reviewer-isolation tests pass against the real SQLite query path.

### WI-06 — Deterministic CharBudget and context compilation

**Scope**

Implement and verify deterministic role-scoped context compilation through the internal MA Rust library API.

The compiler MUST use an authorized storage retrieval path, apply the role-specific allowlist projection, deterministic priority ordering, stable deduplication and whole-record CharBudget admission, and return deterministic compilation metadata.

The internal API MUST return a typed `CompileResult` to its in-process caller.

Compilation MUST NOT be exposed as a memory-stdio operation. This work item MUST NOT add a `compile_context` wire operation, a `compile_context` action to the `retrieve` payload, a compilation response envelope, or a standalone compilation binary.

The existing `ContextCompiler::compile()` implementation and the existing in-process `loop-driver` integration are the implementation baseline. Remaining work under this item is limited to completing and verifying the compilation contract and its acceptance criteria.

**Expected file changes**

- `src/context/compile.rs`
- `src/context/mod.rs`
- `tests/context_injector.rs`
- New compilation-specific integration tests under `tests/`

`src/bin/memory-stdio.rs` MUST NOT be modified for this work item.

**Acceptance tests**

- V2-AT-048 through V2-AT-059.
- Unicode scalar counting is exact.
- Identical authorized inputs produce identical compiled context content and deterministic compilation metadata.
- Mandatory constraints cannot be silently dropped.
- Deduplication is stable and WorkItem-scoped.
- Role-specific allowlist projection is applied before context admission.
- Unauthorized records cannot enter the compiled result.
- Whole-record admission is enforced; records are not partially truncated to fit the budget.
- The returned `CompileResult` is an in-process Rust value and contains no wire response envelope.
- The compiler is callable through the internal Rust API without launching `memory-stdio`.
- `memory-stdio` continues to reject `compile_context` under both supported protocol versions.

**Dependencies**

- WI-02.
- WI-03.
- WI-04.
- WI-05.

**Risks**

- Character budget measuring only memory content rather than rendered output.
- Nondeterministic database result ordering.
- Partial record truncation.
- Starving mandatory constraints.
- Accidental global retrieval fallback.
- Role projection occurring after unauthorized content has already entered the compilation pipeline.
- Reintroducing a wire-level compilation action through `retrieve`.

**Merge condition**

All budget, deduplication, role-specific compilation and authorization tests pass against the real storage path.

The internal API returns a deterministic typed `CompileResult`.

The `memory-stdio` operation inventory remains exactly `store` and `retrieve`, and the existing unsupported-operation regression test continues to pass.

### WI-07 — Convergence snapshots, fix rounds and fuse history

**Scope**

Implement immutable convergence snapshots, defect vectors, fix-round references, error-fingerprint occurrences and fuse events.

**Expected file changes**

- `src/adapter/models.rs`
- `src/storage/sqlite.rs`
- `src/adapter/error.rs`
- `src/bin/memory-stdio.rs`
- New convergence integration tests under `tests/`

**Acceptance tests**

- V2-AT-060 through V2-AT-070.
- Event sequences are monotonic.
- Defect vectors have exactly three non-negative dimensions.
- Repeated fingerprints retain all occurrences.
- Fuse events are append-only.
- MA does not advance the FSM or choose policy thresholds.

**Dependencies**

- WI-02.
- WI-03.
- WI-04.

**Risks**

- Treating the memory layer as lifecycle authority.
- Losing historical vector snapshots.
- Resetting fix-round history across sessions.
- Incorrectly deduplicating repeated fingerprint occurrences.
- Hardcoding policy thresholds into MA.

**Merge condition**

All convergence persistence and authority-boundary tests pass.

### WI-08 — Full v0.2 protocol integration and cross-role acceptance

**Scope**

Validate end-to-end v0.1 and v0.2 behavior through the existing `store` and `retrieve` operations, and validate role-scoped compilation through the internal MA Rust API.

**Expected file changes**

- `src/bin/memory-stdio.rs`
- `src/adapter/error.rs`
- `tests/stdio_protocol.rs`
- `tests/context_injector.rs`
- `tests/sqlite_storage.rs`
- `README.md`
- `docs/integration/session-ops-contract-v0.2.md`

**Acceptance tests**

- V2-AT-001 through V2-AT-085.
- The only memory-stdio operations are `store` and `retrieve`.
- Typed Store and Retrieve requests use the v0.2 payload schemas.
- Role-scoped compilation is exercised through the internal Rust API and is not exposed as a memory-stdio operation.
- Every application error uses the defined error structure.
- All stdio requests preserve one-request/one-response framing.
- Coordinator, Implementer and Reviewer packages differ according to their permitted projections.
- A v0.1 client continues to operate against the upgraded binary.

**Dependencies**

- WI-01 through WI-07.

**Risks**

- Cross-operation inconsistencies.
- Version-specific serialization regressions.
- Inconsistent error handling between internal and stdio paths.
- Incomplete adversarial coverage.
- Contract drift between SO and MA.

**Merge condition**

The complete Rust test suite and all v0.2 protocol acceptance tests pass.

### WI-09 — Documentation, migration verification and release readiness

**Scope**

Finalize operational documentation, schema compatibility evidence and cross-repository protocol alignment.

**Expected file changes**

- `README.md`
- `docs/integration/session-ops-contract-v0.2.md`
- `docs/architecture/ai-development-workflow.md`
- `docs/architecture/direct-jsonl-hard-resource-bounds.md`
- Relevant integration tests under `tests/`

**Acceptance tests**

- V2-AT-001 through V2-AT-085.
- `cargo test` passes.
- A clean database can be initialized.
- A v0.1 database can be migrated.
- Repeated migration is safe.
- v0.1 and v0.2 protocol compatibility is demonstrated.
- Reviewer isolation and deterministic anchoring are demonstrated through executable tests.
- Documentation matches actual serialized request and response behavior.

**Dependencies**

- WI-01 through WI-08.

**Risks**

- Documentation describing behavior not implemented.
- Cross-repository protocol drift.
- Claiming migration compatibility without testing a real legacy database.
- Treating passing tests as proof of an untested external execution-plane trust boundary.

**Merge condition**

All acceptance tests pass, documentation matches the implementation, and the corresponding SO contract is aligned.

---

## 19. Final contract invariants

The following invariants apply across every v0.2 operation.

V2-FINAL-01: WorkItem identity remains owned by SO.

V2-FINAL-02: Session identity and WorkItem identity remain distinct.

V2-FINAL-03: MA remains a memory provider and compiler, not a WorkItem manager.

V2-FINAL-04: Existing v0.1 protocol framing and semantics remain unchanged.

V2-FINAL-05: Typed engineering memories retain explicit types and provenance.

V2-FINAL-06: Invariants and Rulings cannot be overwritten by downstream roles.

V2-FINAL-07: Findings retain their original discovery head SHA and verified closure head SHA.

V2-FINAL-08: Failed attempts and error fingerprints remain historically retrievable.

V2-FINAL-09: Successful execution claims require deterministic execution-plane evidence.

V2-FINAL-10: An unverified claim MUST NOT enter Reviewer evidence.

V2-FINAL-11: Reviewer isolation is enforced at the data-access boundary.

V2-FINAL-12: Coordinator, Implementer and Reviewer contexts are independently compiled.

V2-FINAL-13: Character budgets are deterministic and measured using Unicode scalar counts.

V2-FINAL-14: Deduplication MUST NOT destroy distinct logical identities or historical occurrences.

V2-FINAL-15: Global retrieval requires explicit authorization.

V2-FINAL-16: Defect vectors and convergence snapshots are immutable historical records.

V2-FINAL-17: Fix-round counts and error-fingerprint occurrences persist across sessions.

V2-FINAL-18: Fuse thresholds and FSM transitions remain SO policy, not MA policy.

V2-FINAL-19: No memory record may override current authoritative Owner instructions, repository state or security boundaries.

V2-FINAL-20: Every security, isolation, compatibility and determinism requirement MUST be backed by executable acceptance tests.

**End of SO–MA Direct Memory Integration Contract v0.2.**
