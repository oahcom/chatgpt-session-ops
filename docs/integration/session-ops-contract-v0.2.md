<!-- SO-MA-VENDOR-PROVENANCE
status: declared-divergence
upstream_repository: oahcom/ai-memory-adapter
upstream_branch: main
upstream_reviewed_head_sha: 9aaa28e7d1b6fce911bf20a92d9ec3480068f504
upstream_contract_path: docs/integration/session-ops-contract-v0.2.md
upstream_contract_blob_sha: 9988824e1897d629f9ef8dbb6af2fde4ebead565
upstream_contract_bytes: 144377
vendored_body_sha256: b603c80a13a8df7087a966d8b283dd4f307e0e502e2b97715d0989098399a03c
vendored_body_bytes: 87165
vendored_body_lines: 2455
source_revision: unrecorded
divergence: retained SO-specific copy; not byte-equivalent to pinned MA contract
-->
# SO–MA Direct Memory Integration Contract

Version: 0.2.0  
Protocol version: 0.2  
Status: PROPOSED — INCREMENTAL DEVELOPMENT CONTRACT  
Owner: Session Ops (protocol consumer)  
Counterparty: Memory Adapter (protocol provider)  
Effective: 2026-11-30  
Supersedes: None (v0.1 remains supported)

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

SO owns WorkItem identity, lifecycle, session association, role assignment, authorization, Frozen Spec authority, state transitions, fix-round policy, selection of information submitted to MA, MCP capability issuance, dispatch and session rotation.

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

The v0.2 envelope is:

```json
{
  "contract_version": "0.2",
  "request_id": "req_100",
  "operation": "compile_context",
  "payload": {}
}
```

The fields retain the v0.1 definitions:

| Field | Type | Constraint |
|---|---|---|
| contract_version | string | Exactly `0.2` |
| request_id | string | Non-empty; unique per invocation |
| operation | string | Registered operation |
| payload | object | Required JSON object |

V2-TRANSPORT-15: All v0.1 envelope validation requirements MUST continue to apply.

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

v0.2 introduces the following first-class engineering-memory types:

1. `Invariant`
2. `Ruling`
3. `OpenFinding`
4. `AttemptRecord`
5. `AntiPattern`
6. `ExactAnchor`
7. `FrozenSpec`
8. `DeterministicCheckOutput`

Each record MUST be independently addressable, typed, validated and associated with an explicit WorkItem.

The existing `memories` table remains the compatibility storage layer for ordinary v0.1 memories. Typed engineering records MUST NOT depend on parsing arbitrary prose to recover their semantic type.

### 4.2 Common typed-memory envelope

Every typed record MUST have the following logical envelope:

```json
{
  "memory_id": "uuid",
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

The example illustrates the common structure. Individual record types impose additional required fields.

V2-TM-01: Every typed record MUST contain the common envelope.

V2-TM-02: `memory_id` MUST be unique globally.

V2-TM-03: `content_hash` MUST be calculated from the canonical serialized record payload, excluding `memory_id`, `created_at` and storage-specific fields.

V2-TM-04: The canonicalization algorithm MUST be RFC 8785 JSON Canonicalization Scheme applied to a JSON value normalized to Unicode NFC before hashing.

V2-TM-05: A record MUST NOT change its `work_item_id`, `kind`, `schema_version`, `created_at` or `content_hash` after persistence.

V2-TM-06: A typed record MUST NOT be treated as an ordinary text memory merely because its payload cannot be decoded.

V2-TM-07: A typed record MUST be retrievable by `memory_id` and by its typed-memory query dimensions.

V2-TM-08: Typed records MUST be persisted transactionally. A successful Store response MUST mean the complete record and its deduplication identity have been committed.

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

Operation:

`compile_context`

Request:

```json
{
  "contract_version": "0.2",
  "request_id": "req-compile-001",
  "operation": "compile_context",
  "payload": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "session_id": "session-003",
    "role": "reviewer",
    "query": "Review the implementation against the frozen specification.",
    "budget": {
      "max_chars": 12000
    },
    "scope": "work_item",
    "exact_anchor_ids": [
      "anchor-001"
    ]
  }
}
```

Field definitions:

| Field | Type | Constraint |
|---|---|---|
| work_item_id | string | Required valid WorkItem ID |
| session_id | string | Required non-empty session ID |
| role | enum | `coordinator`, `implementer`, `reviewer` |
| query | string | Required non-empty string |
| budget.max_chars | integer | Positive |
| scope | enum | `session`, `work_item` |
| exact_anchor_ids | string[] | Optional; unique IDs |

V2-ROLE-06: `scope = session` MUST restrict compilation to the specified session and WorkItem.

V2-ROLE-07: `scope = work_item` MAY include eligible records from all sessions belonging to the explicit WorkItem.

V2-ROLE-08: Neither scope may include records belonging to another WorkItem.

V2-ROLE-09: A compilation request MUST fail closed if an explicitly requested anchor is absent, invalid or outside the WorkItem scope.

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

### 6.7 Compilation response

```json
{
  "contract_version": "0.2",
  "request_id": "req-compile-001",
  "ok": true,
  "result": {
    "compile_id": "compile-001",
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "role": "reviewer",
    "context": "Compiled reviewer context.",
    "max_chars": 12000,
    "chars_used": 8450,
    "entries_included": 8,
    "entries_omitted": 2,
    "included_memory_ids": [
      "memory-001",
      "memory-002"
    ],
    "included_kinds": [
      "frozen_spec",
      "exact_anchor",
      "deterministic_check_output",
      "invariant"
    ],
    "anchor_ids": [
      "anchor-001"
    ],
    "generated_at": "2026-11-30T10:00:00Z"
  }
}
```

V2-ROLE-41: `chars_used` MUST equal the Unicode scalar count of the returned `context` string.

V2-ROLE-42: `chars_used` MUST NOT exceed `max_chars`.

V2-ROLE-43: Every included memory ID MUST correspond to a record actually included in the output.

V2-ROLE-44: `included_kinds` MUST contain only kinds present in the output.

V2-ROLE-45: The response MUST preserve the requested role and WorkItem identity.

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

### 7.3 Deduplication keys

Deduplication MUST be based on stable semantic identity rather than textual similarity alone.

General content key:

`(work_item_id, kind, content_hash)`

V2-DEDUP-01: MA MUST enforce the general content key as a uniqueness constraint for immutable typed records where duplicate content has no separate logical identity.

V2-DEDUP-02: Repeated Store requests with the same key MUST NOT create duplicate typed records.

V2-DEDUP-03: A duplicate Store operation MUST return the existing memory identity or a deterministic duplicate result.

V2-DEDUP-04: A duplicate submission MUST NOT overwrite the original provenance, creation timestamp or authority.

V2-DEDUP-05: Distinct finding IDs MUST remain distinct even when their descriptions are identical.

V2-DEDUP-06: Distinct AttemptRecord IDs MUST remain distinct even when their content hashes are identical.

V2-DEDUP-07: Multiple observations of one AntiPattern MUST update its append-only occurrence references rather than create indistinguishable duplicate pattern identities.

V2-DEDUP-08: Anchor deduplication MUST use the ExactAnchor uniqueness key defined in §4.8.

V2-DEDUP-09: Deduplication MUST NOT merge records across different WorkItems.

V2-DEDUP-10: Deduplication MUST NOT treat equal content hashes as proof of equal authority.

V2-DEDUP-11: A content-hash collision or conflicting identity MUST fail closed rather than overwrite an existing record.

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

SO stores and owns convergence observations and immutable state snapshots. SO remains the authority for lifecycle transitions and convergence policy. MA provides persistence and retrieval of submitted convergence data.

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

The following operations are additive:

| Operation | Purpose |
|---|---|
| `store_typed` | Persist one typed engineering-memory record |
| `retrieve_typed` | Retrieve typed records under an explicit scope |
| `compile_context` | Compile a role-scoped context package |
| `record_convergence` | Persist an immutable convergence event |
| `retrieve_convergence` | Retrieve convergence snapshots and history |

The original operations remain:

- `store`
- `retrieve`

V2-OPS-01: The two original v0.1 operations MUST remain available.

V2-OPS-02: New operations MUST require `contract_version = "0.2"`.

V2-OPS-03: An implementation MUST reject v0.1 requests that attempt to invoke v0.2-only operations.

### 9.2 store_typed

Request:

```json
{
  "contract_version": "0.2",
  "request_id": "req-store-001",
  "operation": "store_typed",
  "payload": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "session_id": "session-001",
    "record": {
      "kind": "open_finding",
      "schema_version": 1,
      "payload": {}
    }
  }
}
```

V2-OPS-04: `store_typed` MUST validate the complete type-specific schema before persistence.

V2-OPS-05: `store_typed` MUST enforce authority, immutability and deduplication constraints.

V2-OPS-06: Invalid records MUST NOT be partially persisted.

V2-OPS-07: A successful response MUST identify the persisted `memory_id` and `content_hash`.

### 9.3 retrieve_typed

Request:

```json
{
  "contract_version": "0.2",
  "request_id": "req-retrieve-001",
  "operation": "retrieve_typed",
  "payload": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "session_id": null,
    "scope": "work_item",
    "kinds": [
      "invariant",
      "ruling",
      "open_finding"
    ],
    "verification_status": [
      "verified",
      "unverified"
    ],
    "limit": 50
  }
}
```

V2-OPS-08: `retrieve_typed` MUST require an explicit scope.

V2-OPS-09: Every returned record MUST satisfy the requested WorkItem and role authorization constraints.

V2-OPS-10: Retrieval MUST preserve record types and provenance.

V2-OPS-11: A zero-match result MUST return success with an empty array.

### 9.4 compile_context

`compile_context` MUST implement §6 and §7.

V2-OPS-12: Compilation MUST execute against one consistent database snapshot.

V2-OPS-13: Records committed after the compilation snapshot MUST NOT be inserted nondeterministically into an already-running compilation.

V2-OPS-14: A failed compilation MUST NOT return a partially trusted Reviewer package.

V2-OPS-15: A successful compilation MUST identify its WorkItem, role, included record IDs and exact character usage.

### 9.5 record_convergence

Request:

```json
{
  "contract_version": "0.2",
  "request_id": "req-conv-001",
  "operation": "record_convergence",
  "payload": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "event": {}
  }
}
```

V2-OPS-16: `record_convergence` MUST accept only authorized SO-issued events.

V2-OPS-17: The operation MUST validate event identity, sequence and field constraints.

V2-OPS-18: The operation MUST be append-only.

V2-OPS-19: A successful response MUST return the committed `event_id` and sequence number.

### 9.6 retrieve_convergence

Request:

```json
{
  "contract_version": "0.2",
  "request_id": "req-conv-002",
  "operation": "retrieve_convergence",
  "payload": {
    "work_item_id": "wi_550e8400-e29b-41d4-a716-446655440000",
    "include_history": true
  }
}
```

V2-OPS-20: `retrieve_convergence` MUST require an explicit WorkItem ID.

V2-OPS-21: The operation MUST return only records belonging to the requested WorkItem.

V2-OPS-22: Historical event ordering MUST use the persisted sequence number.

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
| typed_memories | Typed engineering-memory envelope |
| engineering_anchors | Exact execution evidence |
| finding_events | Append-only finding lifecycle |
| attempt_records | Attempt history |
| anti_patterns | Failure-pattern identities |
| convergence_events | FSM and vector snapshots |
| convergence_fuses | Fuse events |
| compilation_audit | Context compilation audit metadata |

Implementations MAY normalize these entities into more tables or views.

V2-DB-10: An implementation MUST preserve the logical uniqueness keys specified in §4, §7 and §8.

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
| V2-AT-028 | `typed_deduplication_is_idempotent` | Identical semantic record does not duplicate |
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
| V2-AT-048 | `char_budget_uses_unicode_scalar_count` | `chars_used == context.chars().count()` |
| V2-AT-049 | `char_budget_never_exceeds_limit` | `chars_used <= max_chars` |
| V2-AT-050 | `char_budget_never_truncates_record` | Included records are whole |
| V2-AT-051 | `char_budget_preserves_mandatory_invariants` | Insufficient budget returns `BUDGET_EXCEEDED` |
| V2-AT-052 | `char_budget_deterministic_order` | Repeated compilation produces identical content |
| V2-AT-053 | `char_budget_continues_after_oversized_record` | Later fitting records are considered |
| V2-AT-054 | `dedup_content_hash` | Identical key produces one logical record |
| V2-AT-055 | `dedup_distinct_finding_identity` | Different finding IDs remain distinct |
| V2-AT-056 | `dedup_distinct_attempt_identity` | Different attempts remain distinct |
| V2-AT-057 | `dedup_anchor_identity` | Identical anchor identity is not duplicated |
| V2-AT-058 | `global_scope_requires_capability` | Unauthorized global retrieval fails |
| V2-AT-059 | `global_scope_not_used_as_fallback` | WorkItem failure never triggers global retrieval |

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

v0.1 introduced the original direct-memory protocol.

v0.2 introduces:

- Typed engineering memory.
- Exact execution anchors.
- Role-scoped context compilation.
- Deterministic budget and deduplication rules.
- Convergence control records.
- Additive protocol operations.

V2-VERSION-01: v0.2 MUST preserve v0.1 framing and existing operation semantics.

V2-VERSION-02: Additive optional fields and operations MAY be introduced through a compatible minor version increment.

V2-VERSION-03: A change to required v0.1 fields, response semantics, scope semantics or JSONL framing MUST require a new major protocol version.

V2-VERSION-04: Every persisted typed record MUST identify its schema version independently of the protocol version.

V2-VERSION-05: Unknown typed schema versions MUST fail closed.

V2-VERSION-06: Implementations MUST NOT silently reinterpret a record written under a newer schema version.

### 17.2 Cross-repository change control

This contract MUST remain semantically aligned with the corresponding MA contract.

The SO-side contract file is `docs/integration/session-ops-contract-v0.2.md` in `oahcom/chatgpt-session-ops`.

The corresponding MA-side contract file is `docs/integration/session-ops-contract-v0.2.md` in `oahcom/ai-memory-adapter`.

V2-VERSION-07: A protocol change MUST update both repositories through equivalent pull requests, with each repository's contract updated to preserve semantic alignment.

V2-VERSION-08: Both repositories MUST declare the same protocol version.

V2-VERSION-09: Both repositories MUST maintain matching acceptance-test expectations for shared protocol behavior, including cross-repository compatibility tests.

V2-VERSION-10: No unilateral semantic change to shared fields, operations, errors or scope rules is permitted. Any such change MUST be proposed and reviewed through corresponding pull requests in both repositories.

V2-VERSION-11: The v0.1 document MUST remain unchanged by this v0.2 deliverable.

V2-VERSION-12: Adoption of v0.2 MUST be recorded through the applicable SO and MA governance records: SO issue #2 and MA issue #23.

---

## 18. Ordered implementation work items

The following implementation sequence divides v0.2 into independently reviewable and mergeable work items.

Each work item MUST preserve the v0.1 compatibility boundary.

The sequence is dependency-aware. A later work item MUST NOT be treated as complete merely because its documentation or data structures exist.

### WI-01 — Protocol versioning and v0.1 compatibility baseline

**Scope**

Introduce v0.2 request dispatch while preserving v0.1 stdio behavior.

**Expected file changes**

- `src/bin/memory-stdio.rs`
- `src/adapter/error.rs`
- `tests/stdio_protocol.rs`
- `README.md`

**Acceptance tests**

- V2-AT-001 through V2-AT-010.
- Existing v0.1 stdio tests remain passing.
- v0.2-only operations reject v0.1 requests.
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

Implement deterministic priority ordering, whole-record admission, deduplication and compilation response metadata.

**Expected file changes**

- `src/context/injector.rs`
- `src/context/mod.rs`
- `src/adapter/models.rs`
- `src/bin/memory-stdio.rs`
- `tests/context_injector.rs`
- New compilation integration tests under `tests/`

**Acceptance tests**

- V2-AT-048 through V2-AT-059.
- Unicode scalar counting is exact.
- Identical inputs produce identical context content.
- Mandatory constraints cannot be silently dropped.
- Deduplication is stable and WorkItem-scoped.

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

**Merge condition**

All budget, deduplication and role-specific compilation tests pass.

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

Expose all v0.2 operations through stdio and validate complete end-to-end behavior.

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
- Every operation uses the declared request and response envelope.
- Every application error uses the defined error structure.
- All operations preserve one-request/one-response framing.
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

All acceptance tests pass, documentation matches the implementation, and the corresponding MA contract is aligned.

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
