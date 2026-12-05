# ADR-001: Durable WorkItem Orchestration and Evidence-Gated Acceptance

- **Status:** Proposed design baseline; architecture direction accepted by Owner, normative v1 contract remains `ACCEPT_WITH_CHANGES`.
- **Contract status:** `ACCEPT_WITH_CHANGES`.
- **Implementation status:** Partially implemented on `main`; remaining v1 orchestration capabilities are authorized for code, tests, independent review, and PR work only.
- **Production status:** `BLOCKED`.
- **Owner:** Session Ops (SO).
- **Canonical decision record:** [SO #166](https://github.com/oahcom/chatgpt-session-ops/issues/166).
- **Related contracts:** [SO #183](https://github.com/oahcom/chatgpt-session-ops/issues/183), [Brain #458](https://github.com/oahcom/AiMemoryBrainArchitecture/issues/458), [MA session-ops contract v0.2](https://github.com/oahcom/ai-memory-adapter/blob/main/docs/integration/session-ops-contract-v0.2.md).

This ADR defines the durable orchestration architecture selected for SO and distinguishes three things that must not be conflated:

1. Behavior implemented and observable on the current `main` branch.
2. The intended v1 orchestration contract, which remains subject to independent review and implementation.
3. Production capabilities that remain blocked until the applicable release gates are satisfied.

A passing implementation test suite does not establish that every normative requirement in this ADR is implemented. Contract acceptance is determined by semantic alignment with the actual SO implementation and the applicable MA contract, not by CI status alone.

The current implementation baseline is PR #279, squash commit `c282af2`. Its merged WorkItem state, MCP tools, Events, and SessionLink behavior are authoritative for the existing v0 operational surface.

### Implementation Calibration Note (2026-12-05)

Subsequent merges on `main` (verified at `f49123b2`) have progressed beyond the historical `c282af2` snapshot described in sections below without altering the ADR's production release gates:

- **Implemented on `main` (ADR-001 production status remains `BLOCKED` pending `vm-43-ubuntu` verification):** Tables `work_item_specs`, `work_item_spec_dependencies`, `session_assignments`, `work_item_acceptances`, and `work_item_research_gates` (`src/session_ops/authority.py`), along with MCP tools `work_item.spec.create`, `work_item.spec.get`, `work_item.accept`, `session.rotation.get`, and `work_item.pr.bind` (additionally gated on `SO_MCP_EVENTS_DB` / `events_store`).
- **`Dark-Launched (Opt-in)`:** `work_item.submit` (gated off by default via `SO_MCP_WORK_ITEM_SUBMIT_ENABLED=False`) and SO-to-MA v0.2 flat + Capability injection (`vm-43-ubuntu` currently runs default `0.1` without capability enforcement).
- **Production release gates:** Autonomous submit, public activation, and production schema/data transitions remain governed by the existing ADR gates below.

### Owner disposition (2026-11-29)

The Owner disposition selects the architecture adopted by #183:

- SO MCP is the only workflow/control plane.
- ChatGPTDirectClient runs in-process with a bounded executor.
- WorkItem authority, Job state, idempotency, and evidence/finalization receipts belong to SO.
- No separate execution service, second workflow database, Redis, or independent delivery service is introduced.
- Durable SO state and SO-internal execution/evidence receipts are the trust basis.
- Process isolation, protected database files, filesystem permissions, and transactionally enforced state transitions define the local trust boundary.
- A receipt produced and verified inside the same SO trust boundary is not represented as an independently authenticated external issuer.

This disposition removes the former independent Sender topology and signed-Sender-receipt requirement. No Sender database, Sender service, Sender JobStore, Sender worker, Sender key registry, or Sender issuer is part of this architecture.

The normative contract remains `ACCEPT_WITH_CHANGES`. Owner authorization to implement does not constitute independent contract approval or production authorization.

### Owner implementation authorization (2026-11-29)

The Owner decision recorded on PR #209 (comment `7255345116`) authorizes implementation work, tests, independent review, and PR delivery for the convergence scope, including:

- WorkItem submit execution and Attempt-correlated execution/evidence;
- WorkItemSpec and Assignment identity/generation;
- role and capability enforcement;
- distinct Worker and Reviewer lifecycle;
- exact-head review evidence;
- Owner Acceptance and cancellation transactions;
- SessionLink provisioning, landing, unlink, and lifecycle fencing;
- ChatGPT Work Events return/wake-up behavior;
- original-conversation resume behavior.

This authorization applies to source, schema, local/disposable database migration, tests, and PR work only. It does not authorize production schema migration, production data mutation, public tool activation, service restart, deployment, credential or secret changes, or live ChatGPT sends.

Public submit and Events consumers remain fail-closed or unavailable in production until real Work OAuth/subscription/handshake, original-conversation auto-resume, observability, release provenance, and rollback acceptance have been independently demonstrated.

## 1. Context and non-negotiable boundaries

The goal is a recoverable engineering workflow that can repeatedly decompose goals, dispatch bounded work, implement, independently review, repair, and accept changes. It is not an Issue-closing bot.

The intended v1 control flow is:

`Orchestrator → Engineering Knowledge → WorkItem/Spec → Assignment → Attempt/Job → Evidence → Acceptance → next iteration`

The following boundaries are normative:

1. **SO is the only MCP-facing workflow/control plane.** SO owns WorkItem lifecycle, authorization, dispatch, execution coordination, Assignment, Attempt, Evidence, Acceptance, and cancellation.
2. **Memory Adapter (MA) is an independent context provider.** SO invokes the MA local process contract. MA owns memory persistence, retrieval, and context compilation. MA does not own SO WorkItem lifecycle or authorization.
3. **Brain is a governance/reference architecture.** It does not override SO's actual consumer requirements or the deployed SO tool surface.
4. **Memory is context, never authority.** Memory cannot establish identity, role, Assignment, execution, test success, review, Acceptance, or permission.
5. **Owner/Coordinator co-location is intentional.** One stable Orchestrator Session may hold Owner and Coordinator assignments across many WorkItems. Worker and Reviewer remain separate execution contexts.
6. **No second workflow service is introduced.** Durable SO state, internal receipts, and GitHub references must be sufficient to reconstruct progress after restart.
7. **Events are notifications, not authority.** Event delivery cannot authorize dispatch, establish a state transition, prove Acceptance, or substitute for database reconciliation.
8. **Current implementation facts are not upgraded into future contract guarantees.** A capability explicitly marked `v1 planned / fail-closed` is not available merely because this ADR specifies its intended behavior.

### Engineering Knowledge and proactive goal discovery

The Orchestrator maintains a versioned, reviewable Engineering Knowledge artifact in the SO orchestration repository. V1 does not introduce a separate Knowledge service or mutable Knowledge database.

The artifact contains:

- verified architecture maps, cross-repository boundaries, invariants, and explicit non-goals;
- claims tagged `verified`, `inferred`, or `unknown`, with source references (repository commit and path/line, Issue/PR/CI, or dated production observation), last-verified time, and evidence digest;
- decisions and ADRs with rationale and supersession links;
- unresolved questions, missing evidence, risk register, and candidate architecture goals;
- current repository, branch, PR, CI, and dependency state.

The artifact is a derived, versioned knowledge index, not a replacement for source code, GitHub, or production as the factual authority.

The Orchestrator revalidates stale claims before dispatch and never upgrades a Worker assertion to `verified` without independent evidence.

No separate Goal entity is introduced in v1. A validated candidate goal becomes a canonical GitHub Issue; multiple bounded WorkItems may implement that Issue. Unvalidated candidates remain in the artifact.

After an Acceptance, the Orchestrator updates the artifact in a new commit. The next WorkItemSpec records the exact knowledge revision and source evidence used.

This Engineering Knowledge lifecycle is `v1 planned / fail-closed` where it requires WorkItemSpec, Assignment, and Acceptance facilities not yet implemented on `main`.

## 2. WorkItem identity and specification

A WorkItem is one bounded execution slice, not a mirror of a GitHub Issue.

### 2.1 Current implementation

The current `main` implementation defines:

- `WorkItemStatus` values `active`, `paused`, `completed`, and `cancelled`;
- a `work_items` table with exactly four columns: `work_item_id`, `status`, `created_at`, and `updated_at`;
- a `create_work_item()` operation that accepts no business payload;
- `session_links` with a partial unique index named `ux_session_links_one_active_work_item_per_session`.

The current WorkItem row does not contain:

- `revision`;
- `spec`;
- `kind`;
- `workflow_version`;
- primary Issue identity;
- dependency edges;
- a request digest or caller-provided creation idempotency key.

Consequently, the current `create_work_item()` API cannot express a same-key/same-payload comparison or a same-key/changed-payload conflict. It generates a new WorkItem ID and creates an `active` row.

The current implementation therefore does not establish the v1 WorkItem identity and specification guarantees described below.

### 2.2 V1 WorkItem contract

The following requirements are `v1 planned / fail-closed` until implemented and independently reviewed.

A new v1 WorkItem declares:

- `workflow_version=1`;
- `kind=development` or `kind=operational`.

A development WorkItem has exactly one immutable primary Issue reference, represented by canonical `repository_full_name + issue_number`; the URL is derived. V1 allows these canonical repositories:

- `oahcom/chatgpt-session-ops`;
- `oahcom/ai-memory-adapter`;
- `oahcom/AiMemoryBrainArchitecture`.

An operational WorkItem may omit a primary Issue.

One Issue may own many bounded WorkItems. PRs, commits, CI runs, reviews, and decisions are typed evidence, not additional primary Issues.

The primary Issue binding is immutable after the first Assignment or Attempt. Before activation it may be amended by an authorized Owner with an audit record. After activation, a material change requires a replacement WorkItem with preserved history.

### 2.3 Creation idempotency

V1 WorkItem creation uses a stable request ID scoped by authenticated tenant/principal and bound to a canonical request digest.

The required behavior is:

- same authenticated scope, same key, and same canonical digest: return the original WorkItem and initial Spec;
- same authenticated scope and same key but changed digest: reject with conflict;
- different authenticated principal: do not disclose another principal's WorkItem or creation result.

This is `v1 planned / fail-closed`.

The current `create_work_item()` implementation has no request payload, request key, or canonical digest. It cannot satisfy these rules. No ADR statement may imply that current WorkItem creation already provides payload-aware idempotency.

### 2.4 Immutable WorkItemSpec

Each v1 WorkItem has an immutable, versioned WorkItemSpec containing:

- objective;
- in-scope boundaries;
- explicit non-goals;
- acceptance criteria;
- priority;
- hard dependencies;
- schema version;
- source-Issue provenance;
- Engineering Knowledge artifact commit/digest and claims used to derive the slice.

This is `v1 planned / fail-closed`.

Dependencies form a validated DAG. The implementation must reject self-edges, duplicates, cross-tenant references, and cycles transactionally.

A hard dependency is satisfied only by an Acceptance for the dependency's current Spec version, never by a status flag or Worker self-report.

Material source/spec changes create a new Spec version and invalidate applicability of work and evidence based on the old Spec.

The source-Issue digest covers the exact normalized fields used for derivation, at minimum title, body, state, and relevant labels. Observation time and `updated_at` are stored separately.

Revalidation is required before dispatch, material re-specification, Acceptance, and closure. Unrelated metadata changes must not silently invalidate a Spec.

## 3. Assignment, roles, and Session reuse

Assignment is a v1 immutable authorization identity with append-only transition history.

It binds:

- tenant and principal;
- WorkItem and Spec version;
- role;
- Session reference;
- prompt/template version;
- stable prompt/context policy and capability-profile digests;
- generation;
- Worker base SHA or Reviewer exact target head SHA;
- role-specific code provenance.

Assignment does not own per-submission rendered Prompt, transcript, or payload digests; those belong to each Attempt.

The complete Assignment entity, generation model, and role/capability enforcement are `v1 planned / fail-closed`. The current `main` WorkItem implementation does not establish these Assignment guarantees.

### 3.1 Roles

The v1 roles are:

- owner;
- coordinator;
- worker;
- reviewer;
- observer.

A role label is not an authorization grant.

**Owner:** The authenticated SO principal holding the current Owner capability. May create or re-specify WorkItems, reserve or revoke Assignments, authorize dispatch, inspect scoped evidence, accept, cancel, and manage grants. Owner authority is checked again immediately before each transaction commits.

**Coordinator:** May plan and prepare bounded WorkItems and coordinate task flow only through explicitly delegated, allowlisted capabilities. No implicit Owner privilege, no grant administration, no Acceptance or cancellation, and no Session context or ID enumeration unless the exact capability explicitly permits it. Delegation is not transitive unless the Owner grant explicitly says so.

**Worker:** A separate execution Session bound to one WorkItem for its lifetime and never rebound to another WorkItem. One Worker Assignment and Session remain active across ordinary Reviewer rejections and repair iterations. Each deliberate Worker prompt submission is a new Attempt under that same Assignment. Worker may read only its exact WorkItem Spec and own Session context, submit Attempts, and append implementation evidence. It cannot review, accept, cancel, or mutate Assignment authority.

**Reviewer:** A fresh Session is used for exactly one review decision tuple:

`(WorkItem, Worker Assignment ID/generation, Spec version, head SHA)`

It is never reused for another WorkItem, head, or later review. Its only allowed pre-review transcript is the verified bootstrap exchange from its own provisioning Attempt; unrelated history disqualifies it. Reviewer may read only the exact review packet and append review evidence. It cannot dispatch Worker work, push, merge, accept, cancel, or manage grants.

**Observer:** Read-only, redacted WorkItem metadata and status only. No Session IDs, SessionLink IDs, prompt/transcript contents, account identifiers, private Evidence payloads, or mutation capabilities.

### 3.2 Role matrix and reuse

| Capability | Owner | Coordinator | Worker | Reviewer | Observer |
|---|---|---|---|---|---|
| Read WorkItem metadata | scoped | delegated | assigned only | review tuple only | redacted |
| Read Session ID/context | exact Owner scope | explicit capability only | own active Assignment only | own review Session only | never |
| Create/revoke Assignment | yes | explicit delegation only | no | no | no |
| Dispatch Attempt | yes | explicit delegation only | own Assignment only | no | no |
| Append implementation/review Evidence | yes | coordination evidence only | own output | own decision | no |
| Acceptance/cancellation | Owner only | no | no | no | no |
| Manage grants | Owner only | no | no | no | no |

Owner/Coordinator co-location is intentional: one stable Orchestrator Session may hold both roles across many WorkItems, but Coordinator actions still require explicit capability.

Owner/Coordinator assignments do not create SessionLinks. Worker and Reviewer remain separate execution contexts.

**Worker reuse:** Ordinary repair retains the same Worker Assignment and Session. A new Worker Assignment generation is created only when the Worker Session itself is replaced, after old Attempts are terminal or reconciled and the old Assignment is superseded. Concurrent active Worker Assignments are forbidden.

**Reviewer reuse:** Every new exact head requires a fresh Reviewer Session and Assignment bound to the Worker Assignment ID, Spec version, and head SHA. The previous Reviewer Assignment is terminal and never reused.

**No legacy adoption by implication:** Existing v0.1 SessionLinks are migration-only unassigned legacy links. They cannot be silently promoted into v1 Worker or Reviewer Assignments. A v1 Assignment requires a fresh, verified `session.create` provisioning Attempt and T4 Landing. Any future legacy adoption requires a separate Owner-authorized, audited protocol and ADR amendment.

No Session may hold Owner/Coordinator and Worker/Reviewer roles for the same WorkItem. Worker cannot review its own Assignment; Reviewer cannot accept; Owner cannot be Worker or Reviewer for the same slice.

Different ChatGPT accounts are not required; Session and prompt/context separation is required. Session separation establishes agent-context independence, not independent human assurance.

A WorkItem has at most one current Worker Assignment generation and at most one active Reviewer Assignment for a given Worker Assignment/head.

Worker base SHA and Reviewer target head SHA are immutable. New commits are appended as Evidence; they do not mutate an Assignment's base SHA. Evidence tied to a prior head remains historical and cannot satisfy review or Acceptance for a new head.

These lifecycle rules are `v1 planned / fail-closed`.

### 3.3 Authorization is separate from role

The Orchestrator/Owner is the only v1 actor with write-capable SO control-plane access and privileged GitHub mutation capabilities.

Worker and Reviewer Sessions receive task/context packets and return implementation/review evidence; they do not receive the Owner SO credential or unrestricted SO write access.

If the host cannot enforce per-Session connector ACLs, privileged SO/GitHub operations are mediated by the Orchestrator using restricted credentials. Prompts and role labels are not security boundaries.

An OwnerSessionRef is principal-bound, revocable, and generation-fenced. Revoking its grant/reference prevents future actions; historical Owner decisions remain immutable.

The current SO MCP does not expose a verified caller ChatGPT conversation ID. A caller-supplied SessionRef cannot itself authenticate the current conversation. Owner authority is therefore the authenticated SO principal plus a current explicit capability, not a caller-supplied conversation identifier.

The complete capability and revocation enforcement is `v1 planned / fail-closed` pending host-enforced authorization tests.

## 4. Attempt, DirectClient Job, and durable evidence receipt

An Attempt is immutable SO intent for one deliberate remote side-effecting operation. It is not a second mutable execution state machine.

### 4.1 Attempt identity and idempotency

V1 defines three distinct identity layers:

1. **WorkItem creation identity:** authenticated tenant/principal, stable creation request ID, and canonical WorkItem request digest.
2. **Attempt identity:** tenant-wide `(tenant_id, attempt_id)`, with `principal_id` as an immutable ownership attribute.
3. **Attempt idempotency identity:** `(tenant_id, principal_id, idempotency_key)`, bound to a canonical request digest.

These identities are not interchangeable.

Attempt ID is unique tenant-wide. Reuse of the same Attempt ID by a different principal is a conflict and must not disclose the original Job or result.

The idempotency key is separate from Attempt ID:

- same tenant, principal, key, and digest returns the same Job;
- same tenant, principal, and key with a changed digest conflicts;
- same Attempt ID with a different key conflicts.

Attempt records bind immutable WorkItem, Spec version, authenticated principal/tenant, operation, target role/Assignment ID and generation, per-submission rendered Prompt/transcript/context/request digests, encrypted payload reference, creation time, and one stable UUIDv4 idempotency key.

The Attempt identity and idempotency guarantees are `v1 planned / fail-closed` unless explicitly implemented by the relevant deployed execution path.

### 4.2 Current Job execution model

The bounded in-process DirectClient executor is the selected v1 remote execution mechanism.

The durable queued Job row is the dispatch queue. Executor submission is an in-memory wake-up only. If the wake-up is lost after database commit, startup recovery reschedules the same queued Job.

There is exactly one SO DirectClient Job per Attempt.

Attempt, Job, idempotency record, and SO submit receipt belong in the same SO SQLite database. There is no separate execution database, cross-database enqueue, or independent execution outbox.

Claim is cross-process atomic:

1. Begin an immediate SQLite transaction.
2. Validate Attempt, Job, WorkItem, Owner, Assignment, Session, account, and prompt bindings.
3. Execute a conditional `queued → running` update.
4. Exactly one changed row owns execution; losers do not POST.

All consequential HTTP requests occur outside SQLite transactions. The durable checkpoint is committed before the request is transmitted.

The complete v1 Attempt/Job execution and recovery lifecycle remains subject to the implementation gates in §11.

### 4.3 Receipt state and side-effect certainty

Attempt certainty is independent of Job status:

- `NOT_SUBMITTED`: evidence proves the consequential remote POST did not occur.
- `SUBMITTED`: the remote side effect was accepted or observed, even if later parsing or harvesting failed.
- `UNKNOWN`: the system cannot prove either outcome.

The receipt is an SO-internal durable checkpoint/evidence projection.

| Receipt state | Meaning | Recovery rule |
|---|---|---|
| PREPARED | Attempt/Job are durable; no POST_STARTED checkpoint exists | Safe to claim/resume; POST callback must atomically change state before transmission |
| POST_STARTED | Remote POST may have begun | If no verified result evidence exists after crash, transition to UNKNOWN; never automatically POST again |
| EVIDENCE_DURABLE | Complete result/archive evidence has been validated and persisted | Finalization-only recovery; never POST again |
| FINALIZED | Atomic local landing/finalization completed | Return original result on idempotent replay |
| OUTCOME_UNKNOWN | Remote side effect cannot be safely classified | Quarantine and hold reservation; no resend |
| REJECTED | Local validation rejected evidence after a known result | Preserve evidence and conflict details; no resend |

A local failure after verified SUBMITTED evidence must never downgrade POST_STARTED to NOT_SUBMITTED.

Evidence persistence/finalization failures become UNKNOWN or FINALIZATION_PENDING according to whether verified evidence is already durable.

EVIDENCE_DURABLE can retry only local finalization.

Retryability is derived from side-effect certainty and failure stage, not from a generic error-code allowlist.

A timeout after CLI execution or request transmission may have started is UNKNOWN and non-retryable unless structured evidence positively proves that the consequential POST did not occur.

A dependency error is NOT_SUBMITTED only when its stage proves it occurred before transmission.

Read-only GET/list operations may use a separate bounded retry policy.

A proven NOT_SUBMITTED Attempt is terminal once remote execution has been attempted and classified. After the cause is corrected and the Assignment/account reservation is revalidated, deliberate new execution uses a new Attempt ID, Job, and idempotency key.

The only same-Attempt/same-key replay is recovery of the already-created queued Job or a lost local response. It must return the original Job and must not create a second POST.

SUBMITTED and UNKNOWN are never resent or automatically retried.

### 4.4 Remote operation shapes and account fence

`session.create` is one consequential remote POST to `/backend-api/conversation` containing both conversation creation and the fixed bootstrap prompt (ping).

SSE parsing, optional GET verification, harvest/archive, and SO Landing follow that POST.

One provisioning Attempt may cause at most one remote POST for its entire lifetime.

HTTP 200 without one unique verified conversation ID is SUBMITTED because the POST was accepted, while Session identity resolution remains UNKNOWN. It is never a safe retry or account-rotation signal.

If account echo is missing or mismatched but a candidate ID exists, preserve the ID and quarantine the orphan.

`session.send` is one prompt submission against an existing confirmed v1 Assignment Session. It never creates or replaces a SessionLink.

`session.read` is read-only and does not create an Attempt. Its result is reconciliation evidence only when tied to a verifiable Job receipt or authoritative upstream snapshot/high-water/digest. One page or absence from one page does not prove that no side effect occurred.

Account eligibility is checked at admission, Job claim, and again in the durable POST_STARTED callback immediately before the consequential POST.

If the pinned account is no longer eligible, return NOT_SUBMITTED without rotation.

Cooldown cannot override `auth_unavailable`, `reauth_required`, or `operator_disabled`.

These execution shapes are `v1 planned / fail-closed` wherever the corresponding execution path is not yet implemented.

### 4.5 Receipt trust boundary

The v1 receipt is an SO-internal trusted execution/evidence record, not a cryptographically authenticated external receipt.

It is created only by the trusted DirectClient/SO code path and is bound to:

- immutable Attempt and Job identity;
- tenant and principal;
- WorkItem and Spec;
- Assignment reservation;
- request digest;
- actual account;
- remote IDs;
- reply digest;
- archive reference and digest;
- side-effect certainty.

Its trust root is the SO process boundary, the protected SO SQLite file, OS filesystem permissions, immutable/append-only constraints, exact digest verification against archive bytes, and transactionally enforced state transitions.

MCP callers, Workers, Reviewers, Memory, and Events cannot create or independently attest such receipts.

A process with authority to modify the SO database or execute arbitrary code inside the SO process is inside this trust boundary. This local receipt does not claim independent issuer authenticity.

No external Sender signature, Sender key registry, or Sender issuer is required.

A future out-of-process executor or independent receipt signer requires a separate ADR defining actual key isolation, issuer identity, pinning, rotation, revocation, and compromise recovery.

## 5. Assignment reservation and crash recovery

Before a remote provisioning side effect, SO v1 preallocates an Assignment ID and monotonic generation in a reservation projection and reserves the role slot using compare-and-swap in the same SO SQLite transaction as the Attempt and Job.

The reservation is not an Assignment row and is not an authorization/session binding. The immutable Assignment row does not exist until a trusted T4 Landing transaction succeeds.

The intended canonical reservation projection is unique on:

`(tenant_id, work_item_id, role)`

It records:

- revision;
- generation;
- reserved Assignment ID;
- active Assignment ID, nullable until Landing;
- provisioning Attempt ID;
- active Attempt ID;
- reservation state.

It is rebuildable from immutable records and protected by unique constraints and compare-and-swap.

This reservation projection is `v1 planned / fail-closed`; it must not be represented as a table or capability already present on `main`.

Enforce at most one active/provisioning Attempt per Assignment.

UNKNOWN holds the reservation. Only positive NOT_SUBMITTED evidence may release it.

A queued PREPARED Job may resume under the same Attempt. Once POST_STARTED has been committed, a restart without verified evidence becomes UNKNOWN and blocks reassignment.

On SO restart, reconcile the reservation projection against immutable Assignment/Attempt records, Job state, receipt state, and local evidence.

Explicitly distinguish:

- reservation with no Job;
- queued Job;
- running Job with PREPARED receipt;
- POST_STARTED;
- EVIDENCE_DURABLE;
- FINALIZED;
- NOT_SUBMITTED;
- UNKNOWN;
- Landing committed.

Startup must not create a new Attempt or Job merely because a projection is stale.

Every Job, receipt, reconciliation, Landing, SessionLink, and Evidence boundary validates the same authenticated `(tenant_id, principal_id, attempt_id)` tuple and exact WorkItem/Spec/Assignment generation.

A delayed result from a superseded generation may be retained as historical evidence but cannot mutate current state, release a newer reservation, or create a current SessionLink.

A v1 Worker/Reviewer Session is provisioned only through `session.create` plus its one-POST ping bootstrap.

Existing v0.1 links remain unassigned legacy links and are never silently adopted.

After successful Landing, one immutable Assignment generation is materialized.

Ordinary Worker repair reuses that Assignment/Session; each new head requires a fresh Reviewer Session/Assignment.

Replacing the Worker Session requires all prior Attempts to be terminal or reconciled and the old Assignment superseded before reserving the next generation.

## 6. Trusted landing and SessionLink

SessionLink is identity/lifecycle only. It is not Assignment, permission, or review evidence.

The current implementation enforces at most one active WorkItem link per Session through `ux_session_links_one_active_work_item_per_session`.

This is a SessionLink cardinality constraint, not proof that Assignment, provisioning, or evidence-gated Landing is implemented.

Only a v1 `session.create` provisioning Attempt may create a v1 Assignment-bound SessionLink.

`session.send` references the existing Assignment/SessionLink and never creates or replaces it.

One immutable Attempt may create at most one SessionLink identity for its entire lifetime, even after unlink.

Identical replay returns the original result; changed payload conflicts.

A deliberate relink requires a new Attempt and Assignment generation or an explicit audited Owner recovery generation.

These v1 provisioning rules are `v1 planned / fail-closed`.

### 6.1 Landing transaction

After the DirectClient has returned verified `session.create` evidence, SO atomically:

1. consumes the exact principal/tenant/WorkItem revision/Spec/Assignment-generation/Attempt/Job/reservation/Session/account/evidence-bound local receipt;
2. creates the immutable Assignment;
3. creates one SessionLink;
4. appends audit and transition records.

If any check fails, none of those rows commit. The remote Session is quarantined as an unassigned legacy Session for reconciliation.

### 6.2 Landing evidence and trust

The Landing receipt is not a bearer grant and is not an external signature. It is an SO-internal record created only by the trusted DirectClient execution path.

It binds at minimum:

- protocol/evidence version, tenant_id, principal_id, WorkItem ID/revision, Spec version;
- reserved Assignment ID/generation, reservation revision, Attempt ID, Job ID, operation;
- request/prompt digest, actual account, remote conversation ID, bootstrap user/assistant message IDs;
- HTTP status, side-effect certainty, failure stage, reply completeness, reply digest;
- archive relative reference, archive digest, archive size, creation time, and finalization result.

SO independently validates the exact conversation ID, authenticated owner account, complete bootstrap exchange, message parentage/order, reply digest, archive bytes, file type/owner/mode/link count, and exact Attempt/Job/reservation binding before Landing.

A digest is not a substitute for checking the actual archive bytes.

A valid identical receipt replay returns the original Landing result. A different receipt/evidence payload for the same Attempt is quarantined as a conflict.

The SO process and protected SQLite database are the v1 trust boundary.

SQLite constraints/triggers prevent mutation of immutable Attempt identity and receipt history; state transitions are committed transactionally. Filesystem permissions protect the database and evidence archive.

This does not defend against an attacker who can arbitrarily execute code in the SO process or modify the database as its OS owner. That actor is already inside the trust boundary.

A future independent execution/signing service requires a new ADR.

### 6.3 Legacy isolation

V0.1 link/unlink/context handlers cannot consume or expose v1 Attempt/Assignment records.

Legacy/manual links are unassigned legacy links. They cannot satisfy Worker/Reviewer execution, review, or Acceptance.

Generic WorkItem read never grants access to all linked Session contexts or IDs.

## 7. Evidence and Acceptance

Evidence is append-only and idempotent.

Each v1 Evidence record binds tenant/principal, source Attempt/Assignment/Spec, evidence kind, canonical content digest, and exact source references.

Identical replay returns the same Evidence ID. Conflicting payload or cross-WorkItem/Assignment substitution fails.

Required evidence includes:

- remote send/harvest receipt, remote message IDs, archive and reply digests;
- commit repository and full SHA, PR exact head SHA;
- test command/result and CI run ID/URL bound to the tested SHA;
- Reviewer Assignment, Worker Assignment, Spec version, reviewed head SHA, prompt digest, findings, and decision;
- authenticated Owner decision and current authorization reference.

The complete Evidence entity and Acceptance workflow are `v1 planned / fail-closed`.

### 7.1 WorkItem status state machine

The current `work_items.status` values and transition matrix are authoritative for the existing SO WorkItem lifecycle.

The complete matrix is:

| Current status | `active` | `paused` | `completed` | `cancelled` |
|---|---|---|---|---|
| `active` | no-op only | allowed | allowed | allowed |
| `paused` | allowed | no-op only | allowed | allowed |
| `completed` | forbidden | forbidden | forbidden | forbidden |
| `cancelled` | forbidden | forbidden | forbidden | forbidden |

This matrix is exactly the current `ALLOWED_TRANSITIONS` relation:

- `active → paused`, `active → completed`, `active → cancelled`;
- `paused → active`, `paused → completed`, `paused → cancelled`;
- `completed` has no outgoing transition;
- `cancelled` has no outgoing transition.

A same-status request is not a new transition. It may be treated as an idempotent read/no-op by a caller, but it must not create a new lifecycle event or imply that a terminal WorkItem was reopened.

The current MCP `work_item.update` mutable status enumeration is only `active|paused`. It cannot set `completed` or `cancelled`.

`work_item.finish` is the existing and unique terminal-state tool. It is the only current tool that produces `completed` or `cancelled`. Its terminal status, Session unlink, and completion event are atomic.

Therefore, for the existing v0 WorkItem lifecycle:

- `work_item.update` may change non-terminal status only;
- `work_item.finish` is the sole terminal transition path;
- no generic status update may bypass `work_item.finish`;
- terminal WorkItems cannot be reopened.

### 7.2 V1 Acceptance and cancellation

V1 Acceptance and cancellation are separate Owner-authorized decision transactions.

They must project their outcome onto the same `work_items.status` state machine and may not introduce a second terminal status or bypass the transition matrix.

**Acceptance** is a separate Owner decision, not a status update.

One SO SQLite transaction must compare-and-swap check:

- WorkItem revision and Spec version;
- active Worker/Reviewer generations;
- exact accepted head SHA;
- required Evidence;
- hard dependency Acceptances;
- current Owner authority;
- absence of unresolved Attempts.

It then appends immutable Acceptance, projects `completed`, terminalizes the exact Assignment lifecycle, and releases its SessionLink atomically.

CI green, Worker self-report, Memory retrieval, callback receipt, or Issue closure alone is never Acceptance.

**Cancellation** is a separate immutable Owner-authorized transaction and never aliases Acceptance:

- The request carries a stable request ID, canonical argument digest, reason, WorkItem revision, and authenticated Owner capability.
- One SO transaction compare-and-swap checks WorkItem revision and Owner capability.
- It rejects any unresolved POST_STARTED/UNKNOWN Attempt.
- It rejects cancellation after Acceptance.
- SUBMITTED work must be reconciled and explicitly dispositioned before cancellation.
- The transaction appends a Cancellation record, terminalizes eligible Assignment/reservation state, and releases only the exact safe SessionLinks.
- It cannot delete historical Attempts, Evidence, or links.
- Acceptance and cancellation race on the same WorkItem revision; exactly one compare-and-swap commits.
- The loser re-reads and returns conflict/current terminal state.
- Identical request replay returns the original Cancellation ID; changed digest conflicts.
- Reversing an Acceptance is not cancellation. It requires a new explicit Owner decision and an append-only superseding record; historical Acceptance remains immutable.

These v1 Acceptance/cancellation records and checks are `v1 planned / fail-closed`.

### 7.3 Coexistence with work_item.finish

The current `work_item.finish` and the planned v1 Acceptance/cancellation transactions must not compete as independent authorities for the same WorkItem.

The migration rule is:

1. Existing v0 WorkItems continue to use `work_item.finish` for terminal transitions.
2. Existing v0 rows have no v1 Spec or Acceptance record requirement. Their terminal result must not be retroactively described as an evidence-gated Acceptance.
3. V1 WorkItems use the v1 Acceptance transaction to produce `completed` and the v1 cancellation transaction to produce `cancelled`.
4. For a v1 WorkItem, generic `work_item.finish` is forbidden. It must reject the request without changing status, links, or events.
5. For a v1 WorkItem, `work_item.update` remains restricted to `active|paused`; it cannot produce either terminal status.
6. Both the v0 finish path and the v1 decision paths must use the same underlying `work_items.status` transition relation. They cannot write terminal states through an alternate projection.
7. A v1 Acceptance transaction and v1 cancellation transaction race on the same current WorkItem revision. Only one may commit.
8. A v1 terminal transaction must atomically commit its terminal decision, status projection, exact safe unlink, and corresponding WorkItem terminal event. If any part fails, none of the transaction commits.

The v1 WorkItem discriminator and Acceptance/cancellation enforcement are `v1 planned / fail-closed`. Until implemented, the current `work_item.finish` behavior remains authoritative for all existing WorkItems.

This rule resolves the apparent conflict between the current v0 `work_item.finish` behavior and the future v1 prohibition: the prohibition applies to v1 WorkItems only, while the existing v0 finish path remains valid for the existing v0 lifecycle.

### 7.4 GitHub Issue closure

GitHub Issue closure is a separate idempotent external action after v1 Acceptance.

Persist a durable closure intent with canonical Issue reference, expected Issue snapshot digest, Acceptance/WorkItem IDs, idempotency key, and any explicit Owner override/reason.

If GitHub closes but SO loses the response, re-query and reconcile actual GitHub state. Do not create another Acceptance.

If the source Issue materially changed, revalidate and require a fresh Owner decision.

Close only when every non-cancelled WorkItem slice is accepted or an explicit Owner override exists.

This closure intent and evidence-gated closure workflow are `v1 planned / fail-closed`.

### 7.5 Transaction boundaries and crash recovery (T1–T9)

All v1 WorkItem/Spec/Assignment/Reservation/Attempt/Job/receipt/Evidence/Acceptance records share the SO database.

There is no second execution database and no transaction spans SQLite and remote HTTP.

DirectClient executor scheduling is a wake-up only; the durable Job row is the queue.

- **T1 — WorkItem creation:** One SO transaction authenticates the Owner principal, validates kind and canonical primary-Issue binding, creates WorkItem plus immutable Spec v1 and owner/audit record, validates the dependency DAG, then commits. No remote Session is created.
- **T2 — Reservation + Attempt + Job + receipt:** One SO transaction validates current Spec and account eligibility, allocates the reserved Assignment ID/generation, reserves the role slot with compare-and-swap, stores immutable Attempt ID, stable idempotency key, encrypted exact payload reference/digest/context manifest, inserts the sole queued Job and PREPARED receipt, appends audit/transition records, then commits. No remote side effect may precede this commit.
- **T3 — DirectClient claim:** The in-process bounded executor claims the Job using `BEGIN IMMEDIATE` and conditional `queued → running` update. It revalidates Attempt, Owner, WorkItem/Spec, Assignment reservation, SessionLink for send, account, and prompt digest. Exactly one process may claim. If executor wake-up is lost, startup recovery reschedules the same queued Job.
- **T4 — Session provisioning/Landing:** Commit POST_STARTED in a short SO transaction immediately before the one `session.create` POST. The POST and bootstrap happen outside SQLite transactions. Parse and verify one unique conversation ID, account echo, bootstrap user/assistant message IDs, complete reply, and archive. Then one SO transaction validates the current reservation and consumes the exact local receipt, materializing Assignment and SessionLink atomically. If the POST may have happened but evidence is incomplete, record UNKNOWN and quarantine; never POST again.
- **T5 — Worker/Reviewer submit and harvest:** One SO transaction verifies the existing Assignment/Spec/SessionLink and absence of another active Attempt for that Assignment, then stores the new Attempt, Job, and PREPARED receipt. Commit POST_STARTED immediately before the one `session.send` POST. HTTP 200 alone is remote acceptance, not verified reply evidence. Timeout after possible transmission becomes UNKNOWN. Verified evidence is persisted before finalization.
- **T6 — Evidence and review:** Append verified Worker output, commit, test, and CI Evidence against exact Assignment, Spec, and head SHA. Only then provision a fresh Reviewer Assignment/Session for that exact review tuple. Reviewer output is append-only Evidence; the Orchestrator verifies read-only scope and exact head binding.
- **T7 — Acceptance:** One SO transaction rechecks current Spec, Worker/Reviewer generations, exact accepted/reviewed head SHA, required test/CI and Reviewer Evidence, hard dependencies, Owner capability, and absence of unresolved Attempts. It inserts immutable Acceptance, projects WorkItem completed, terminalizes the exact Assignment lifecycle, and releases its SessionLink atomically.
- **T8 — GitHub closure:** A separate idempotent GitHub operation after Acceptance. Re-read the Issue and all bound WorkItems; close only when every non-cancelled slice is accepted or an explicit Owner override exists. Persist closure intent and reconcile actual GitHub state after lost responses; never roll back Acceptance.
- **T9 — Cancellation/retirement/unlink:** One SO transaction requires Owner authority and a reason, rejects unlink while an active Assignment or unresolved Attempt depends on the Session, appends Cancellation/retirement/audit records, terminalizes the exact Assignment/reservation, and closes only its safe SessionLink atomically. No partial state.

The T1–T9 lifecycle is `v1 planned / fail-closed` except for behavior explicitly identified as implemented in the current WorkItem, SessionLink, MCP, and Events sections.

### 7.6 Recovery invariants

- Crash before T2 commit leaves no Attempt, Job, or remote side effect.
- Crash after T2 resumes the same queued Job.
- Crash after Job claim but before POST_STARTED is safe to return to PREPARED only when no POST callback committed.
- Crash after POST_STARTED never resends and becomes UNKNOWN absent positive evidence.
- Crash after verified reply but before evidence persistence becomes UNKNOWN.
- Crash after EVIDENCE_DURABLE repeats only local finalization.
- T4 Landing replay is idempotent and can create at most one Assignment/SessionLink.
- T7 Acceptance and completed projection commit together or neither.
- Crash after T8 re-reads GitHub before retry.

All mutating SO operations require durable receipts keyed by tenant, authenticated principal, tool, stable request ID, and canonical argument digest.

A caller timeout after execution begins is indeterminate, not proof of failure.

Same key plus same digest returns the original result; changed digest conflicts.

Authorization, grant, role, and Assignment generation are revalidated immediately before commit.

These v1 recovery guarantees are `v1 planned / fail-closed` until their implementing transactions and process-kill/restart tests are merged.

## 8. Compatibility and migration

Existing WorkItems with no verified type or Issue are migration-only `workflow_version=0 / legacy_unclassified`. Do not relabel them all as operational.

Preserve status, owner, grants, timestamps, SessionLinks, and landing history.

Do not synthesize Assignments, Attempts, Evidence, or Acceptance during migration.

New v1 WorkItems must be development or operational. `legacy_unclassified` cannot be newly created.

Historical v0 rows already marked `completed` remain historical projections. Migration does not fabricate Acceptance, and those rows cannot authorize GitHub closure.

V0.1 tools may retain non-terminal operational behavior only for workflow-version 0 rows. They reject v1 WorkItems, Attempts, and Assignments.

V0.1 link/unlink/context cannot mutate or access v1 lifecycle.

`work_item.update(status=completed)` is forbidden for every version. The current implementation already restricts the mutable status enumeration to `active|paused`.

For existing v0 rows, `work_item.finish` remains the terminal transition mechanism.

For v1 rows, only the Acceptance transaction creates a new `completed` transition and only the cancellation transaction creates a new `cancelled` transition.

Generic write cannot cancel or automatically unlink all Sessions.

Public MCP schemas are versioned. Do not silently mutate frozen v0.1 contracts.

Migration, version discrimination, and v1 lifecycle enforcement remain `v1 planned / fail-closed`.

## 9. Adapter and Events

### 9.1 SO ↔ MA interface boundary

SO and MA have separate authority and contract-version responsibilities.

The deployed SO client currently speaks MA contract v0.1. Its request envelope uses `contract_version = CONTRACT_VERSION`, and its implemented operations are `store` and `retrieve`.

The deployed SO MCP server calls `MemoryAdapterClient.retrieve()` for session context and `MemoryAdapterClient.store()` after a successful `work_item.finish` terminal-state commit. The `store()` call is bounded, best-effort persistence of deterministic WorkItem-finish evidence; it is not part of the terminal-state authorization or commit.

MA v0.2 defines five operations:

- `store` — v0.1;
- `retrieve` — v0.1;
- `store_engineering_memory` — v0.2;
- `retrieve_engineering_memory` — v0.2;
- `compile_context` — v0.2.

MA v0.2 requires a v0.2 request to use an operation defined for v0.2. An unknown or unavailable operation returns `INVALID_OPERATION`.

A v0.2 client cannot assume that sending a v0.2 operation name inside a v0.1 envelope is supported. Likewise, the v0.1 client must not silently upgrade its contract version or reinterpret v0.1 operations as v0.2.

#### Operation ownership and rejection boundary

| Operation | Contract version | Ownership | Who may reject | SO behavior on rejection |
|---|---|---|---|---|
| `store` | v0.1 | MA owns memory persistence; SO supplies scoped content | SO client validation or MA v0.1 protocol validation | Called only after `work_item.finish` successfully commits a terminal WorkItem transition; stores bounded, deterministic finish evidence on a best-effort basis; MA failure does not change the committed WorkItem state |
| `retrieve` | v0.1 | MA owns retrieval; SO owns WorkItem/Session authorization and result consumption | SO rejects unauthorized scope or invalid returned scope; MA rejects invalid request | Current deployed context path may use retrieval; failure means no Memory context is added, not failure of the primary workflow |
| `store_engineering_memory` | v0.2 | MA owns typed engineering-memory persistence; SO owns authorization and source provenance | MA v0.2 schema, operation, scope, and persistence validation; SO rejects unauthorized source/scope | `v1 planned / fail-closed`; do not call through the v0.1 client; skip optional memory persistence without blocking execution |
| `retrieve_engineering_memory` | v0.2 | MA owns typed engineering-memory retrieval; SO owns WorkItem and caller authorization | MA v0.2 operation/schema/scope validation; SO independently validates every returned entry | `v1 planned / fail-closed`; no v0.1 fallback pretending to provide typed engineering memory; continue without this optional context |
| `compile_context` | v0.2 | MA owns role-filtered retrieval, deterministic ordering, and budgeted context compilation; SO owns caller/Assignment authorization and consumption | MA rejects invalid operation, scope, role, or compilation request; SO rejects unauthorized requests or unverified/mixed-scope results | `v1 planned / fail-closed`; omit compiled context and continue only where the task can safely proceed without it; otherwise refuse the dependent operation |

#### Version and migration rules

1. The current SO MA client remains pinned to contract v0.1.
2. V0.1 `store` and `retrieve` behavior remains frozen. No silent v0.2 operation or envelope upgrade is permitted.
3. V0.2 operations may be consumed only after SO implements an explicit v0.2 client path, validates the v0.2 response contract, and independently reviews the migration.
4. A v0.2 operation failure does not trigger a silent retry under v0.1 with changed semantics.
5. `INVALID_OPERATION` means the requested operation is unavailable under the negotiated contract. SO records the failure and applies the optional-context degradation rule; it does not invent a substitute operation.
6. `INVALID_SCOPE` means the requested scope cannot be safely served. SO rejects the returned context and does not broaden the query, remove filters, or retry with a less restrictive scope.
7. Schema mismatch, malformed response, unknown operation, and mixed-scope entries are rejected. They are not treated as empty-but-valid engineering context.
8. MA failure cannot change WorkItem status, Assignment state, Attempt certainty, Evidence validity, or Acceptance outcome.

#### Reviewer isolation ownership

Reviewer hard isolation belongs to MA's v0.2 `compile_context` service-side contract and is mandatory there.

MA is responsible for:

- server-side role filtering;
- deterministic ordering;
- budgeted compilation;
- refusing compilation when the requested isolation cannot be confirmed.

SO remains responsible for:

- authenticating the principal and authorizing the exact WorkItem/Assignment/review tuple;
- supplying the exact scope and role request;
- validating response shape and provenance;
- rejecting mixed-scope or unverified results;
- refusing to use untrusted Memory output as authority.

SO must not claim that client-side filtering substitutes for MA's mandatory service-side Reviewer isolation.

If MA cannot confirm Reviewer isolation, MA must refuse compilation. SO must treat that refusal as a hard failure for the dependent review-context operation. SO may continue unrelated orchestration, but it must not dispatch a Reviewer with an unverified or broadened context packet.

This boundary is mandatory for v0.2 adoption and is `v1 planned / fail-closed` on the SO side.

### 9.2 Current SO Memory behavior

> 修订 2026-12-01：更正 v0.1 Memory Adapter 的当前调用事实。SO 除使用 `retrieve` 提供 session context 外，还会在 `work_item.finish` 成功提交终态后调用 `store`，以 best-effort 方式持久化有界、确定性的完成证据。该持久化不参与终态授权或提交；MA 失败不改变已提交的 WorkItem 状态，SO 与 MA 之间也不存在跨进程原子性。本修订不改变 v0.1 协议、v0.2 部署状态或生产门禁。

The current SO↔MA integration uses both v0.1 `retrieve` and v0.1 `store`, with distinct purposes and failure boundaries.

SO calls `MemoryAdapterClient.retrieve()` for session context. It calls `MemoryAdapterClient.store()` only after `self.store.finish_work_item(...)` has successfully committed a terminal WorkItem transition. The finish path constructs bounded, deterministic evidence from the WorkItem ID, terminal status, and update timestamp; the corresponding `source_id` is `work-item-finish:<work_item_id>:<status>:<updated_at>`. Request IDs and retry counts do not participate in the evidence identity, so replay of the same committed finish evidence uses identical inputs.

The MA receipt records persistence only. It is not an authorization credential and does not establish or alter the WorkItem terminal decision. A store failure produces a degraded persistence receipt and does not reverse the successful WorkItem finish. SO and MA do not share a cross-process atomic transaction.

Before consuming retrieved data, SO authorizes the requested Session ID against the exact active Assignment ID/generation and WorkItem. It requests Adapter data filtered by exact WorkItem ID and Session ID and independently verifies every returned entry has that same pair.

Missing, mismatched, or mixed-scope entries fail closed and are never exposed.

Assignment ID/generation remain SO-owned and need not be MA storage keys. If MA provenance carries them, SO validates them but never treats them as authoritative.

MA cannot create/assign WorkItems, create Attempts, establish SessionLinks, grant authority, approve Evidence, or close Issues.

Adapter MCP is out of scope.

### 9.3 Events catalog and semantics

The current SO Events catalog contains exactly five event names:

| Event name | Terminal condition | Meaning |
|---|---|---|
| `chatgpt.job.completed` | Job `succeeded` | A ChatGPT execution Job succeeded |
| `chatgpt.job.failed` | Job `failed` | A ChatGPT execution Job failed |
| `chatgpt.job.cancelled` | Job `cancelled` | A ChatGPT execution Job was cancelled |
| `chatgpt.work_item.completed` | WorkItem `completed` | A WorkItem independently reached its completed terminal state |
| `chatgpt.work_item.cancelled` | WorkItem `cancelled` | A WorkItem independently reached its cancelled terminal state |

The two event families have different authority and meaning.

**`chatgpt.job.*` events** describe Job terminal state, not WorkItem completion.

Their payload includes:

- `job_id`;
- `status`;
- `terminal_version`;
- `summary`;
- `completed_at`;
- optional `error_code`;
- optional `outcome_unknown`.

`terminal_version` is a positive integer used to identify the Job terminal version.

`outcome_unknown` communicates uncertainty about the consequential remote side effect. It does not authorize retry or establish that no side effect occurred.

`error_code` is diagnostic. It does not itself determine retryability; side-effect certainty and failure stage govern that decision.

**`chatgpt.work_item.*` events** describe an independently terminal WorkItem. They are not Job events and cannot be inferred merely from a Job terminal notification.

Their payload includes:

- `work_item_id`;
- `status`;
- `summary`;
- `completed_at`;
- optional `source_conversation_ids`, a unique array of source conversation IDs.

A WorkItem terminal event is emitted only for a committed WorkItem terminal transition.

The existence or delivery of either event family is never workflow state, never dispatch authority, and never Acceptance evidence.

### 9.4 Event identity and durable outbox

The current event delivery implementation uses one `event_outbox` channel.

The `event_key` is unique. The `trg_event_outbox_event_key_required` trigger requires an event key.

Event identity is distinct from WorkItem creation identity and Attempt idempotency identity:

| Identity | Scope | Purpose |
|---|---|---|
| WorkItem creation request ID | tenant/principal | Deduplicate creation requests against a canonical request digest |
| Attempt ID | tenant-wide | Identify one immutable execution intent |
| Attempt idempotency key | tenant/principal | Deduplicate execution requests against a canonical request digest |
| Event `event_key` | event outbox | Deduplicate one logical event across enqueue and delivery retries |

The first three identity guarantees are not all implemented by the current WorkItem creation path. In particular, `create_work_item()` has no payload or creation idempotency key.

Event `event_key` uniqueness is an implemented outbox constraint.

The event delivery implementation also records `generation` on `event_deliveries`.

The event outbox is a notification delivery mechanism. It does not replace the WorkItem status row or the transaction that produces a terminal decision.

### 9.5 Delivery guarantees

Events are delivered through webhook only.

The delivery destination is the Work chat that created the subscription. A subscription does not authorize delivery into an unrelated Work chat or arbitrary conversation.

The current delivery parameters are:

- `EVENT_SCHEMA_VERSION = 5`;
- `MAX_DELIVERY_ATTEMPTS = 5`;
- `DELIVERY_LEASE_SECONDS = 30`;
- default TTL: 7 days;
- maximum TTL: 90 days.

Delivery is at least once, not exactly once.

A delivery lease expires after 30 seconds. An expired lease may be reclaimed and the same logical event may be delivered again.

Consumers must therefore deduplicate by event identity and must reconcile against authoritative SO state before taking action.

The dispatcher must not interpret a successful webhook delivery as proof that a downstream action completed.

The event subscription secret is validated using the `whsec_` prefix and base64-decoded secret length of 24–64 bytes.

If a subscription is revoked or webhook delivery returns HTTP 410, the corresponding delivery is marked failed and `last_status=410` is recorded. It is not treated as a successful notification.

After five unsuccessful delivery attempts, the delivery is failed. This exhausts the notification delivery attempt budget; it does not reverse the underlying WorkItem or Job state and does not authorize a second execution.

### 9.6 Events failure degradation

Event delivery is not on the critical path for WorkItem correctness.

The following rules apply:

1. A failure to enqueue an event must not fabricate a terminal WorkItem or Job state.
2. A failed webhook attempt must not roll back a committed terminal WorkItem or Job state.
3. Lease expiry may cause redelivery of the same logical event, not creation of a new WorkItem, Attempt, Job, or terminal decision.
4. A duplicate delivery must be treated as the same event when its event identity matches.
5. A failed delivery after five attempts remains a delivery failure. The authoritative SO status is unchanged.
6. HTTP 410 or subscription revocation marks delivery failed and records the failure. SO does not silently redirect the event to another Work chat.
7. Recovery uses durable SO state and reconciliation. Re-enabling or replacing a subscription is an explicit subscription lifecycle action, not evidence that the old event was delivered.
8. Events may wake the Orchestrator for polling/reconciliation. Polling and direct reads remain sufficient for correctness when webhook delivery is unavailable.

### 9.7 Events are not Acceptance evidence

Neither a Job event nor a WorkItem event proves:

- that a particular Worker was authorized;
- that a particular Reviewer independently reviewed an exact head;
- that tests or CI succeeded for the accepted SHA;
- that all hard dependencies were accepted;
- that an Owner authorized Acceptance;
- that an Acceptance transaction committed.

The only Acceptance authority is the v1 Owner-authorized transaction defined in §7.2.

A consumer must query authoritative SO state and validate the exact WorkItem, Assignment, Attempt, Evidence, and Acceptance records before acting.

## 10. Required negative, concurrency, and crash tests

The following matrix preserves the required coverage. Items referring to v1-only entities are explicitly marked `v1 planned / fail-closed`; they are not claims that the current `main` implementation already supports those tests.

1. **WorkItem creation replay and conflict.**  
   Current implementation check: repeated `create_work_item()` calls create distinct IDs because no caller key or payload exists.  
   V1 required test: lost-response replay with the same tenant/principal, creation key, and digest returns one WorkItem; changed digest conflicts.  
   Status: `v1 planned / fail-closed`.

2. **Concurrent role provisioning.**  
   V1 required test: concurrent provisioning reserves one Assignment generation and one active Attempt; reservation alone never creates an Assignment row.  
   Status: `v1 planned / fail-closed`.

3. **Attempt identity and idempotency.**  
   V1 required test: same tenant-wide Attempt ID under a different principal is rejected without disclosing the original Job/result; same principal and same key/digest returns one Job; changed digest conflicts.  
   Status: `v1 planned / fail-closed`.

4. **Worker reuse and Reviewer isolation.**  
   V1 required test: ordinary Reviewer rejection and Worker repair retain the same Worker Assignment/Session while creating a new Worker Attempt; a fresh Reviewer Assignment/Session is required for every exact new head; only Worker Session replacement creates a new Worker Assignment generation.  
   Status: `v1 planned / fail-closed`.

5. **SO-internal receipt validation and replay.**  
   V1 required test: reject a receipt with missing required binding fields, malformed digest, wrong tenant/principal/Attempt/Job binding, wrong WorkItem/Spec/Assignment generation, mismatched account, invalid archive reference, invalid archive bytes, wrong file owner/mode/link count, or inconsistent side-effect certainty. Verify that an identical valid receipt replay is idempotent and conflicting receipt content for the same Attempt is quarantined. Verify that a caller, Worker, Reviewer, Memory result, or webhook cannot manufacture a trusted receipt.  
   Status: `v1 planned / fail-closed`.

6. **Account reservation and pre-POST fence.**  
   V1 required test: account reservation and pre-POST recheck exclude cooldown, `auth_unavailable`, `reauth_required`, and `operator_disabled` accounts; explicit ineligible account requests never rotate silently; acct5 remains excluded.  
   Status: `v1 planned / fail-closed`.

7. **Crash after durable Job commit.**  
   V1 required test: crash after Attempt/Job/receipt commit but before executor acknowledgement recovers the same queued Job and SO-internal receipt; it does not create another Job or Attempt.  
   Status: `v1 planned / fail-closed`.

8. **POST certainty and no-resend behavior.**  
   V1 required test: HTTP 200 without unique ConvRef, timeout after POST, and lost response produce SUBMITTED or UNKNOWN as appropriate and zero additional POSTs.  
   Status: `v1 planned / fail-closed`.

9. **Matching remote prompt/reply after timeout.**  
   V1 required test: a retryable pre-transmission timeout with matching remote prompt/reply evidence is reconciled rather than resent. A timeout after possible transmission remains UNKNOWN unless positive evidence proves NOT_SUBMITTED.  
   Status: `v1 planned / fail-closed`.

10. **T4 Landing replay and stale callback.**  
    V1 required test: duplicate, stale, cross-principal, cross-Assignment Landing and delayed old-generation callbacks are rejected. No stale callback may release a newer reservation or create a current SessionLink.  
    Status: `v1 planned / fail-closed`.

11. **Legacy and principal isolation.**  
    Current implementation check: exercise existing SessionLink active uniqueness and existing MCP link/list/context scope validation.  
    V1 required test: legacy link/context/unlink/list and generic read/write grants cannot cross principal, enumerate another Assignment's Session IDs, or mutate v1 lifecycle.  
    Status: current SessionLink uniqueness implemented; complete v1 Assignment isolation `v1 planned / fail-closed`.

12. **OwnerSessionRef revocation.**  
    V1 required test: revoking OwnerSessionRef invalidates later calls; fabricated Session, role, or principal is denied.  
    Status: `v1 planned / fail-closed`.

13. **Role-specific mutation denial.**  
    V1 required test: Worker cannot merge/close; Reviewer cannot push/merge/close; Owner actions require current grants; Coordinator has no implicit Owner privilege.  
    Status: `v1 planned / fail-closed`.

14. **Evidence and Acceptance idempotency.**  
    V1 required test: identical Evidence and Acceptance replay returns existing IDs; conflicting replay fails; cross-WorkItem or cross-Assignment substitution fails.  
    Status: `v1 planned / fail-closed`.

15. **GitHub closure after lost response.**  
    V1 required test: GitHub close succeeds but SO crashes before acknowledgement; reconciliation records actual closure without duplicate Acceptance.  
    Status: `v1 planned / fail-closed`.

16. **One-POST provisioning crash matrix.**  
    V1 required test: inject crash after every point in the one-POST `session.create → parse → GET/reconcile → harvest/archive → T4 Landing` flow. POST count per Attempt is at most one.  
    Status: `v1 planned / fail-closed`.

17. **Startup reconstruction.**  
    V1 required test: startup reconstructs reservation, Job, UNKNOWN, NOT_SUBMITTED, and Landing states without relying on Session memory and without creating replacement Attempts.  
    Status: `v1 planned / fail-closed`.

18. **Two complete WorkItem cycles.**  
    V1 required test: run two complete WorkItem cycles, including Reviewer rejection, Worker repair under the same Worker Assignment, fresh Reviewer Session for the new head, Owner Acceptance, restart, and recovery.  
    Status: `v1 planned / fail-closed`.

### 10.1 Current implementation regression checks

The following checks apply directly to the current `main` implementation and must remain green independently of the future v1 tests:

- WorkItem status enumeration remains exactly `active`, `paused`, `completed`, and `cancelled`.
- `ALLOWED_TRANSITIONS` remains exactly the matrix in §7.1.
- `work_item.update` cannot set `completed` or `cancelled`.
- `work_item.finish` remains the only current MCP terminal transition tool.
- `work_item.finish` commits terminal status, Session unlink, and completion event atomically.
- A Session cannot have two active WorkItem links because `ux_session_links_one_active_work_item_per_session` enforces the partial uniqueness rule.
- The Events catalog contains exactly the five names in §9.3.
- Event delivery remains webhook-only and scoped to the Work chat that created the subscription.
- `event_key` remains unique and required by the outbox trigger.
- Event delivery retains its five-attempt limit, 30-second lease, and 7–90-day TTL bounds.
- A revoked subscription or HTTP 410 marks delivery failed and records `last_status=410`.
- `work_item.submit` remains disabled by default and is not exposed as an enabled public submission capability unless its explicit feature flag is enabled.
- The current MA client remains pinned to v0.1; deployed SO call sites use `retrieve()` for session context and `store()` only for best-effort WorkItem-finish evidence after a successful terminal-state commit.

## 11. Production gates and current disposition

### 11.1 Status tuple

The status of this ADR is represented by the following three independent values:

| Dimension | Status | Meaning |
|---|---|---|
| Contract status | `ACCEPT_WITH_CHANGES` | Architecture direction is selected, but v1 contract requirements still require independent review and closure of open gates |
| Implementation status | `PARTIALLY_IMPLEMENTED` | Current `main` implements the v0 WorkItem/MCP/SessionLink/Events surface and parts of the selected execution architecture; v1 Spec, Assignment, Acceptance, and related lifecycle guarantees remain incomplete |
| Production status | `BLOCKED` | No production migration, public submit/Events activation, deployment, service restart, credential change, or live ChatGPT send is authorized |

These values must not be collapsed into a single approval statement.

Owner authorization means code/PR work is permitted. It does not mean the contract is ACCEPTED, implementation is complete, or production is authorized.

### 11.2 What is implemented on main

The following current behavior is authoritative:

- WorkItem statuses and transition matrix in §7.1;
- four-column `work_items` table and payload-free `create_work_item()`;
- SessionLink active uniqueness;
- registered WorkItem, Session, Job, and Event MCP tools;
- `work_item.update` mutable status restriction to `active|paused`;
- `work_item.finish` as the unique current terminal-state tool;
- the five-event catalog and webhook-only delivery;
- single-channel event outbox, unique `event_key`, required-event-key trigger, delivery generation, retry/lease/TTL bounds, and 410 handling;
- `work_item.submit` default-disabled and fail-closed behavior;
- SO MA client contract v0.1 with deployed `retrieve` for session context and deployed `store` for bounded, best-effort WorkItem-finish evidence after a successful `work_item.finish` terminal-state commit.

These implemented facts are not evidence that v1 WorkItemSpec, Assignment, role/capability, evidence-gated Acceptance, or v0.2 MA consumption has shipped.

### 11.3 What remains v1 planned / fail-closed

The following remain future contract and implementation work:

- payload-aware WorkItem creation idempotency;
- WorkItemSpec and dependency DAG;
- WorkItem revision and workflow-version discrimination;
- Assignment and reservation lifecycle;
- complete role/capability enforcement;
- Attempt-correlated execution/evidence and recovery;
- evidence-gated Owner Acceptance;
- Owner-authorized cancellation and v1 terminal transaction fencing;
- v1-specific prohibition of `work_item.finish`;
- exact Assignment-scoped context and principal-bound Landing;
- MA v0.2 client and typed engineering-memory operations;
- MA v0.2 `compile_context` integration and Reviewer isolation verification;
- full original-conversation Events resume behavior;
- full negative/concurrency/crash matrix;
- GitHub Issue closure intent and reconciliation.

Until each relevant implementation and test is merged, the current v0 behavior remains authoritative. Future requirements in this ADR must fail closed rather than silently degrade into a weaker authorization, context, evidence, or lifecycle contract.

### 11.4 P0 gates still open

The following Issues remain open gates and are not closed by PR #279:

- #172 authoritative release/rollback provenance and reproducible deployment lineage;
- #179 production runtime failures and session-read availability;
- #183 Attempt-correlated send → verified Landing → SessionLink end-to-end;
- #208 historical duplicate Landing/Attempt reconciliation before any migration;
- #196 immutable Owner Acceptance and cancellation lifecycle;
- #201/#202 exact Assignment-scoped context and principal-bound Landing;
- #180/#198 account reauthentication/health eligibility and revoked-account exclusion;
- #200 429 cooldown propagation across all operation paths;
- #188 production filesystem/database isolation.

### 11.5 Closed and not carried as open gates

The following Issues are carried as closed in the existing project disposition:

- #177;
- #199;
- #205;
- #207;
- #197;
- #195;
- #204;
- #164;
- #165;
- #181;
- #36.

No additional Issue is declared closed by this ADR solely because the current CI checks pass.

### 11.6 P1 gates still open

- #185 authoritative read/reconciliation and coherent timeout budgets;
- full negative/concurrency/crash matrix, including actual process-kill/restart at each POST/Landing/Acceptance boundary;
- host-enforced connector ACL tests and verified OwnerSessionRef revocation;
- two complete WorkItem cycles, including Reviewer rejection, Worker repair under the same Worker Assignment, fresh Reviewer Session for the new head, Owner Acceptance, restart, and recovery;
- independent review and acceptance of the MA v0.2 consumer boundary and Reviewer hard-isolation integration;
- contract review of the distinction between the implemented v0 `work_item.finish` path and the planned v1 Acceptance/cancellation paths.

### 11.7 Production prohibition

No public submit or Events activation, production schema migration/data mutation, service restart, deployment, credential/secret change, or live ChatGPT send is authorized by this ADR.

Local/disposable schema implementation and migration tests are within the Owner code/PR authorization.

Public `work_item.submit` remains disabled by default. Events consumers must not be activated as a substitute for verified polling/reconciliation or original-conversation resume.

Production readiness requires independent evidence for all applicable P0/P1 gates, explicit Owner production authorization, reproducible release provenance, and accepted rollback procedures.

Until those conditions are met, production status remains `BLOCKED`.
