# ADR-001: Durable WorkItem Orchestration and Evidence-Gated Acceptance

- **Status:** Proposed design baseline; conceptual direction accepted by independent review, contract remains `ACCEPT_WITH_CHANGES`.
- **Implementation status:** AUTHORIZED FOR CODE / TEST / INDEPENDENT REVIEW / PR WORK ONLY; PRODUCTION BLOCKED.
- **Owner:** Session Ops (SO).
- **Canonical decision record:** [SO #166](https://github.com/oahcom/chatgpt-session-ops/issues/166).
- **Related contracts:** [SO #183](https://github.com/oahcom/chatgpt-session-ops/issues/183), [Brain #458](https://github.com/oahcom/AiMemoryBrainArchitecture/issues/458).

This ADR consolidates the durable orchestration contract. Owner authorization permits source/schema implementation, tests, independent review, and PR work within the scope recorded below. It does not authorize production schema migration, production data mutation, public tool activation, service restart, deployment, or live ChatGPT sends.

### Owner disposition (2026-11-29)

The Owner disposition delegated in the working session selects the architecture already adopted by #183:

- SO MCP is the only workflow/control plane.
- ChatGPTDirectClient runs in-process with a bounded executor.
- WorkItem authority, Job state, idempotency, and evidence/finalization receipts share one SO SQLite database.
- No Sender Gateway, separate Sender JobStore, Sender worker, Collector, Redis, or second delivery service is introduced.
- A result receipt is an SO-internal evidence/checkpoint record, not a separately authenticated Sender issuer. The same process signing and verifying its own receipt would not establish an independent trust boundary; the v1 contract therefore does not require Ed25519 Sender signatures.

This resolves the ADR's former Sender topology / signed-receipt ambiguity. The normative contract remains ACCEPT_WITH_CHANGES until the remaining Assignment, provisioning, role/capability, cancellation, migration, and production-gate requirements below are independently reviewed.

### Owner implementation authorization (2026-11-29)

Owner decision recorded on PR #209 (comment `7255345116`) authorizes implementation work, tests, independent review, and PR delivery for the original end-to-end convergence scope, including:

- WorkItem submit worker and the Attempt-correlated execution/evidence path;
- WorkItemSpec, Assignment ID/generation and role/capability enforcement;
- distinct Worker and Reviewer lifecycle and exact-head review evidence;
- Owner Acceptance and cancellation transactions;
- SessionLink provisioning, landing, unlink and lifecycle fencing;
- ChatGPT Work Events return/wake-up path and original-conversation auto-resume behavior.

This authorization supersedes earlier `NOT AUTHORIZED` wording **for code and PR implementation only**. It does not waive independent review, acceptance tests, or the production gates. New source/schema/migration code may be developed and tested against disposable/local databases; no production database migration or data mutation is authorized. Public submit and Events consumers must remain fail-closed/unavailable in production until real Work OAuth/subscription/handshake and original-conversation auto-resume are independently demonstrated, along with observability, release provenance, and rollback acceptance. No deployment, service restart, credential/secret change, or live ChatGPT send is authorized by this decision.

## 1. Context and non-negotiable boundaries

The goal is a recoverable engineering workflow that can repeatedly decompose goals, dispatch bounded work, implement, independently review, repair, and accept changes. It is not an Issue-closing bot.

The control flow is:

`Orchestrator → Engineering Knowledge → WorkItem/Spec → Assignment → Attempt/Job → Evidence → Acceptance → next iteration`

The following boundaries are normative:

1. **SO is the only MCP-facing workflow/control plane.** SO owns WorkItems, Assignments, Attempts, Evidence, Acceptance, authorization, dispatch, and lifecycle transitions.
2. **Adapter is an independent project and optional context provider.** SO invokes Adapter Core through the local process contract. There is no Adapter MCP, second network hop, or Adapter-owned workflow authority. Adapter is not a Brain component or the implementation carrier for Brain's logical Agent Adapter boundary.
3. **Brain is a governance/reference architecture.** It does not override SO's actual consumer requirements.
4. **Memory is context, never authority.** Memory cannot establish identity, role, assignment, execution, test success, review, acceptance, or permission.
5. **Owner/Coordinator co-location is intentional.** One stable Orchestrator Session may hold Owner and Coordinator assignments across many WorkItems. Worker and Reviewer remain separate execution contexts.
6. **No second workflow service is introduced in v1.** Durable SO state plus Sender Job receipts and GitHub references must be sufficient to reconstruct progress after restart.

### Engineering Knowledge and proactive goal discovery

The Orchestrator continuously maintains a versioned, reviewable Engineering Knowledge artifact in the SO orchestration repository; v1 does not add a separate Knowledge service or mutable Knowledge database. The artifact contains:

- verified architecture map, cross-repository boundaries, invariants and explicit non-goals;
- claims tagged `verified`, `inferred`, or `unknown`, each with source references (repository commit + path/line, Issue/PR/CI, or dated production observation), last-verified time and evidence digest;
- decisions/ADRs with rationale and supersession links;
- unresolved questions, missing evidence, risk register and candidate architecture goals;
- current repository/branch/PR/CI state and dependency relationships.

The artifact is a derived, versioned knowledge index, not a replacement for source code, GitHub or production as the factual authority. The Orchestrator revalidates stale claims before dispatch and never upgrades a Worker assertion to `verified` without independent evidence. No separate Goal entity is introduced in v1: a validated candidate goal becomes a canonical GitHub Issue; multiple bounded WorkItems may implement that Issue. Unvalidated candidates remain in the artifact. After an Acceptance, the Orchestrator updates the artifact in a new commit; the next WorkItemSpec records the exact knowledge revision and source evidence used.

## 2. WorkItem identity and specification

A WorkItem is one bounded execution slice, not a mirror of a GitHub Issue.

- New WorkItems declare `workflow_version=1` and `kind=development` or `kind=operational`.
- A development WorkItem has exactly one immutable primary Issue reference: canonical `repository_full_name + issue_number`; the URL is derived. V1 allows the three canonical repositories: `oahcom/chatgpt-session-ops`, `oahcom/ai-memory-adapter`, and `oahcom/AiMemoryBrainArchitecture`.
- An operational WorkItem may omit a primary Issue. One Issue may own many bounded WorkItems. PRs, commits, CI runs, reviews, and decisions are typed evidence, not additional primary Issues.
- The primary Issue binding is immutable after the first Assignment or Attempt. Before activation it may be amended by an authorized Owner with an audit event; after activation, create a replacement WorkItem and preserve history.
- WorkItem creation is idempotent on a stable request ID scoped by authenticated tenant/principal and a canonical request digest. Same key + same payload returns the same WorkItem and initial Spec; same key + changed payload conflicts.

Each WorkItem has an immutable, versioned WorkItemSpec containing objective, in-scope boundaries, explicit non-goals, acceptance criteria, priority, hard dependencies, schema version, source-Issue provenance, and the Engineering Knowledge artifact commit/digest and claims used to derive the slice.

Dependencies form a validated DAG. Reject self-edges, duplicates, cross-tenant references, and cycles transactionally. A hard dependency is satisfied only by an Acceptance for the dependency's current Spec version, never by a status flag or Worker self-report. Material source/spec changes create a new Spec version and invalidate applicability of work/evidence based on the old version.

The source-Issue digest covers the exact normalized fields used for derivation (at minimum title, body, state, and relevant labels); observation time and `updated_at` are stored separately. Revalidate before dispatch, material re-specification, Acceptance, and closure. Unrelated metadata changes must not silently invalidate a Spec.

## 3. Assignment, roles, and Session reuse

Assignment is an immutable authorization identity with append-only transition history. It binds tenant/principal, WorkItem, Spec version, role, Session reference, prompt/template version, stable prompt/context policy and capability-profile digests, generation, base SHA (Worker) or exact target head SHA (Reviewer), and role-specific code provenance. It does not own per-submission rendered Prompt, transcript, or payload digests; those belong to each Attempt.

Roles are owner, coordinator, worker, reviewer, and observer. A role label is not an authorization grant.

### Role matrix and reuse

- **Owner:** the authenticated SO principal holding the current Owner capability. May create/re-specify WorkItems, reserve/revoke Assignments, authorize dispatch, inspect scoped evidence, accept, cancel, and manage grants. Owner authority is checked again immediately before each transaction commits.
- **Coordinator:** may plan and prepare bounded WorkItems and coordinate task flow only through explicitly delegated, allowlisted capabilities. No implicit Owner privilege, no grant administration, no Acceptance/cancellation, and no Session context or ID enumeration unless the exact capability explicitly permits it. Delegation is not transitive unless the Owner grant explicitly says so.
- **Worker:** a separate execution Session bound to one WorkItem for its lifetime and never rebound to another WorkItem. One Worker Assignment and Session remain active across ordinary Reviewer rejections and repair iterations. Each deliberate Worker prompt submission is a new Attempt under that same Assignment. Worker may read only its exact WorkItem Spec and own Session context, submit Attempts, and append implementation evidence; it cannot review, accept, cancel, or mutate Assignment authority.
- **Reviewer:** a fresh Session is used for exactly one review decision tuple: (WorkItem, Worker Assignment ID/generation, Spec version, head SHA). It is never reused for another WorkItem, head, or later review. Its only allowed pre-review transcript is the verified bootstrap exchange from its own provisioning Attempt; unrelated history disqualifies it. Reviewer may read only the exact review packet and append review evidence; it cannot dispatch Worker work, push, merge, accept, cancel, or manage grants.
- **Observer:** read-only, redacted WorkItem metadata and status only. No Session IDs, SessionLink IDs, prompt/transcript contents, account identifiers, private Evidence payloads, or mutation capabilities.

| Capability | Owner | Coordinator | Worker | Reviewer | Observer |
|---|---|---|---|---|---|
| Read WorkItem metadata | scoped | delegated | assigned only | review tuple only | redacted |
| Read Session ID/context | exact Owner scope | explicit capability only | own active Assignment only | own review Session only | never |
| Create/revoke Assignment | yes | explicit delegation only | no | no | no |
| Dispatch Attempt | yes | explicit delegation only | own Assignment only | no | no |
| Append implementation/review Evidence | yes | coordination evidence only | own output | own decision | no |
| Acceptance/cancellation | Owner only | no | no | no | no |
| Manage grants | Owner only | no | no | no | no |

Owner/Coordinator co-location is intentional: one stable Orchestrator Session may hold both roles across many WorkItems, but Coordinator actions still require an explicit capability. Owner/Coordinator assignments do not create SessionLinks. Worker and Reviewer remain separate execution contexts.

- **Worker reuse:** ordinary repair retains the same Worker Assignment/Session. A new Worker Assignment generation is created only when the Worker Session itself is replaced, after old Attempts are terminal/reconciled and the old Assignment is superseded. Never create concurrent active Worker Assignments.
- **Reviewer reuse:** every new exact head requires a fresh Reviewer Session/Assignment bound to (Worker Assignment ID, Spec version, head SHA). The previous Reviewer Assignment is terminal and never reused.
- **No legacy adoption by implication:** existing v0.1 SessionLinks are migration-only unassigned_legacy records. They cannot be silently promoted into v2 Worker/Reviewer Assignments. A v2 Assignment requires a fresh, verified session.create provisioning Attempt and T4 Landing. Any future legacy adoption requires a separate Owner-authorized, audited protocol and ADR amendment.
- No Session may hold Owner/Coordinator and Worker/Reviewer roles for the same WorkItem. Worker cannot review its own Assignment; Reviewer cannot accept; Owner cannot be Worker or Reviewer for the same slice. Different ChatGPT accounts are not required; Session and prompt/context separation is required. Session separation establishes agent-context independence, not independent human assurance.

A WorkItem has at most one current Worker Assignment generation and at most one active Reviewer Assignment for a given Worker Assignment/head. Worker base SHA and Reviewer target head SHA are immutable. New commits are appended as Evidence; they do not mutate an Assignment's base SHA. Evidence tied to a prior head remains historical and cannot satisfy review or Acceptance for a new head.

### Authorization is separate from role

The Orchestrator/Owner is the only v1 actor with write-capable SO control-plane access and privileged GitHub mutation capabilities. Worker and Reviewer Sessions receive task/context packets and return implementation/review evidence; they do not receive the Owner SO credential or unrestricted SO write access. If the host cannot enforce per-Session connector ACLs, privileged SO/GitHub operations are mediated by the Orchestrator using restricted credentials. Prompts and role labels are not security boundaries.

An OwnerSessionRef is principal-bound, revocable, and generation-fenced. Revoking its grant/reference prevents future actions; historical Owner decisions remain immutable. The current SO MCP does not expose a verified caller ChatGPT conversation ID, so a caller-supplied SessionRef cannot itself authenticate the current conversation. Owner authority is therefore the authenticated SO principal plus a current explicit capability, not a caller-supplied conversation identifier.

## 4. Attempt, DirectClient Job, and durable evidence receipt

An Attempt is immutable SO intent for one deliberate remote side-effecting operation. It is not a second mutable execution state machine.

- Attempt ID is unique tenant-wide on (tenant_id, attempt_id). principal_id is an immutable ownership attribute, not part of Attempt identity. This explicitly supersedes older principal-scoped Attempt-ID wording in #166/#208. A same-Tenant different-principal reuse is a conflict and must not disclose the original Job or result.
- Idempotency key is a separate identity. V1 scope is (tenant_id, principal_id, idempotency_key), bound to a canonical request digest. Same key + same digest returns the same Job; changed digest conflicts. Same Attempt ID with a different key conflicts.
- Attempt records immutable WorkItem, Spec version, authenticated principal/tenant, operation, target role/Assignment ID and generation (preallocated as a reservation projection for provisioning), per-submission rendered Prompt/transcript/context/request digests, encrypted payload reference, creation time, and one stable UUIDv4 idempotency key.
- There is exactly one SO DirectClient Job per Attempt. Attempt, Job, idempotency record, and SO submit receipt live in the same SO SQLite database. No separate Sender database, Sender service, cross-database enqueue, or Sender outbox exists in this architecture.
- Job is the sole execution lifecycle authority (queued/running/succeeded/failed plus side-effect certainty and failure-stage fields). Attempt is immutable identity. Receipt is the SO-side durable evidence/checkpoint/finalization projection; it does not duplicate Job execution status.
- The bounded in-process DirectClient executor is the only v1 remote execution mechanism. The durable queued Job row is the dispatch queue. Executor submission is an in-memory wake-up only; if it is lost after the database commit, startup recovery reschedules the same queued Job.
- Claim is cross-process atomic: BEGIN IMMEDIATE, validate Attempt/Job/WorkItem/owner/Assignment/session/account/prompt bindings, then conditional UPDATE queued→running. Exactly one changed row owns execution; losers do not POST.
- All consequential HTTP requests occur outside SQLite transactions. The durable checkpoint is committed before the request is transmitted.

### Receipt state and side-effect certainty

Attempt certainty is independent of Job status:

- NOT_SUBMITTED: evidence proves the consequential remote POST did not occur.
- SUBMITTED: the remote side effect was accepted/observed, even if later parsing or harvesting failed.
- UNKNOWN: the system cannot prove either outcome.

Receipt state is a local durable checkpoint/evidence projection:

| Receipt state | Meaning | Recovery rule |
|---|---|---|
| PREPARED | Attempt/Job are durable; no POST_STARTED checkpoint exists | Safe to claim/resume; the POST callback must atomically change state before transmission |
| POST_STARTED | The remote POST may have begun | If no verified result evidence exists after crash, transition to UNKNOWN; never automatically POST again |
| EVIDENCE_DURABLE | Complete result/archive evidence has been validated and persisted | Finalization-only recovery; never POST again |
| FINALIZED | Atomic local landing/finalization completed | Return the original result on idempotent replay |
| OUTCOME_UNKNOWN | Remote side effect cannot be safely classified | Quarantine and hold reservation; no resend |
| REJECTED | Local validation rejected evidence after a known result | Preserve evidence and conflict details; no resend |

A local failure after a CLI has returned verified SUBMITTED evidence must never downgrade POST_STARTED to NOT_SUBMITTED. Evidence persistence/finalization failures become UNKNOWN or FINALIZATION_PENDING according to whether verified evidence is already durable. EVIDENCE_DURABLE can only retry local finalization.

Retryability is derived from side-effect certainty and failure stage, not from a generic error-code allowlist. A timeout after CLI execution/request transmission may have started is UNKNOWN and non-retryable unless structured evidence positively proves the consequential POST did not occur. A dependency error is NOT_SUBMITTED only when its stage proves it occurred before transmission. Read-only GET/list operations may use a separate bounded retry policy.

A proven NOT_SUBMITTED Attempt is terminal once its remote execution has been attempted and classified. After the cause is corrected and the Assignment/account reservation is revalidated, deliberate new execution uses a new Attempt ID, Job, and idempotency key. The only same-Attempt/same-key replay is recovery of the already-created queued Job or a lost local response; it must return the original Job and must not create a second POST. SUBMITTED and UNKNOWN are never resent or automatically retried.

### Remote operation shapes and account fence

- session.create is one consequential remote POST to /backend-api/conversation containing both conversation creation and the fixed bootstrap prompt (ping). SSE parsing, optional GET verification, harvest/archive, and SO Landing follow that POST. One provisioning Attempt may cause at most one remote POST for its entire lifetime.
- HTTP 200 without one unique verified conversation ID is SUBMITTED (the POST was accepted) while Session identity resolution remains UNKNOWN; it is never a safe retry or account-rotation signal. If account echo is missing/mismatched but a candidate ID exists, preserve the ID and quarantine the orphan.
- session.send is one prompt submission against an existing confirmed v2 Assignment Session. It never creates or replaces a SessionLink.
- session.read is read-only and does not create an Attempt. Its result is reconciliation evidence only when tied to a verifiable Job receipt or authoritative upstream snapshot/high-water/digest; one page or absence from one page does not prove no side effect.
- Account eligibility is checked at admission, Job claim, and again in the durable POST_STARTED callback immediately before the consequential POST. If the pinned account is no longer eligible, return NOT_SUBMITTED without rotation. Cooldown cannot override auth_unavailable, reauth_required, or operator_disabled.

### Receipt trust boundary

The v1 receipt is an SO-internal trusted execution/evidence record, not a cryptographically authenticated external Sender receipt. It is created only by the trusted DirectClient/SO code path and is bound to the immutable Attempt, Job, tenant/principal, WorkItem/Spec, Assignment reservation, request digest, actual account, remote IDs, reply digest, archive reference/digest, and side-effect certainty.

Its trust root is the SO process boundary, the protected SO SQLite file, OS filesystem permissions, immutable/append-only constraints, exact digest verification against archive bytes, and transactionally enforced state transitions. MCP callers, Workers, Reviewers, Memory, and Events cannot create or sign receipts. A process with authority to modify the SO database or execute arbitrary code inside the SO process is inside this trust boundary; this local receipt does not claim independent issuer authenticity.

No Ed25519 Sender signature, Sender key registry, or Sender issuer is required in v1. A future out-of-process executor or independent receipt signer requires a separate ADR defining actual key isolation, issuer identity, pinning, rotation, revocation, and compromise recovery.

## 5. Assignment reservation and crash recovery

Before a remote provisioning side effect, SO preallocates an Assignment ID and monotonic generation in a Reservation projection, and reserves the role slot using compare-and-swap in the same SO SQLite transaction as the Attempt and Job. The reservation is not an Assignment row and is not an authorization/session binding. The immutable Assignment row does not exist until a trusted T4 Landing transaction succeeds.

The canonical reservation projection is unique on (tenant_id, work_item_id, role) and records: revision, generation, reserved Assignment ID, active Assignment ID (nullable until Landing), provisioning Attempt ID, active Attempt ID, and reservation state. It is rebuildable from immutable events and protected by unique constraints and CAS.

Enforce at most one active/provisioning Attempt per Assignment. UNKNOWN holds the reservation. Only positive NOT_SUBMITTED evidence may release it. A queued PREPARED Job may resume under the same Attempt; once POST_STARTED has been committed, a restart without verified evidence becomes UNKNOWN and blocks reassignment.

On SO restart, reconcile the reservation projection against immutable Assignment/Attempt records, Job state, receipt state, and local evidence. Explicitly distinguish: reservation with no Job; queued Job; running Job with PREPARED receipt; POST_STARTED; EVIDENCE_DURABLE; FINALIZED; NOT_SUBMITTED; UNKNOWN; Landing committed. Startup must not create a new Attempt or Job merely because a projection is stale.

Every Job, receipt, reconciliation, Landing, SessionLink, and Evidence boundary validates the same authenticated (tenant_id, principal_id, attempt_id) tuple and exact WorkItem/Spec/Assignment generation. A delayed result from a superseded generation may be retained as historical evidence but cannot mutate current state, release a newer reservation, or create a current SessionLink.

A v2 Worker/Reviewer Session is provisioned only through session.create plus its one-POST ping bootstrap. Existing v0.1 links remain unassigned_legacy and are never silently adopted. After successful Landing, one immutable Assignment generation is materialized. Ordinary Worker repair reuses that Assignment/Session; each new head requires a fresh Reviewer Session/Assignment. Replacing the Worker Session requires all prior Attempts terminal/reconciled and the old Assignment superseded before reserving the next generation.

## 6. Trusted landing and SessionLink

SessionLink is identity/lifecycle only; it is not Assignment, permission, or review evidence. Execution Sessions have at most one active WorkItem link. Owner/Coordinator assignments do not consume SessionLink cardinality.

Only a session.create provisioning Attempt may create a SessionLink. session.send references the existing Assignment/SessionLink and never creates or replaces it. One immutable Attempt may create at most one SessionLink identity for its entire lifetime, even after unlink. Identical replay returns the original result; changed payload conflicts. A deliberate relink requires a new Attempt and Assignment generation or an explicit audited Owner recovery generation.

After the DirectClient has returned verified session.create evidence, SO atomically consumes the exact principal/tenant/WorkItem revision/Spec/Assignment-generation/Attempt/Job/reservation/Session/account/evidence-bound local receipt, creates the immutable Assignment, creates one SessionLink, and appends audit/transition records. If any check fails, none of those rows commit; the remote Session is quarantined as unassigned_legacy for reconciliation.

### Landing evidence and trust

The Landing receipt is not a bearer grant and is not an external Sender signature. It is an SO-internal record created only by the trusted DirectClient execution path. It binds at minimum:

- protocol/evidence version, tenant_id, principal_id, WorkItem ID/revision, Spec version;
- reserved Assignment ID/generation, reservation revision, Attempt ID, Job ID, operation;
- request/prompt digest, actual account, remote conversation ID, bootstrap user/assistant message IDs;
- HTTP status, side-effect certainty, failure stage, reply completeness, reply digest;
- archive relative reference, archive digest, archive size, creation time, and finalization result.

SO independently validates the exact conversation ID, authenticated owner account, complete bootstrap exchange, message parentage/order, reply digest, archive bytes, file type/owner/mode/link count, and exact Attempt/Job/reservation binding before Landing. A digest is not a substitute for checking the actual archive bytes. A valid identical receipt replay returns the original Landing result; a different receipt/evidence payload for the same Attempt is quarantined as a conflict.

The SO process and protected SQLite database are the v1 trust boundary. SQLite constraints/triggers prevent mutation of immutable Attempt identity and receipt history; state transitions are committed transactionally. Filesystem permissions protect the DB and evidence archive. This does not defend against an attacker who can arbitrarily execute code in the SO process or modify the DB as its OS owner; that actor is already inside the trust boundary. A future independent execution/signing service requires a new ADR.

V0.1 link/unlink/context handlers cannot consume or expose v2 Attempt/Assignment records. Legacy/manual links are unassigned_legacy: they cannot satisfy Worker/Reviewer execution, review, or Acceptance. Generic WorkItem read never grants access to all linked Session contexts or IDs.

## 7. Evidence and Acceptance

Evidence is append-only and idempotent. Each Evidence record binds tenant/principal, source Attempt/Assignment/Spec, evidence kind, canonical content digest, and exact source references. Identical replay returns the same Evidence ID; conflicting payload or cross-WorkItem/Assignment substitution fails.

Required evidence includes:
- remote send/harvest receipt, remote message IDs, archive and reply digests;
- commit repository + full SHA and PR exact head SHA;
- test command/result and CI run ID/URL bound to the tested SHA;
- Reviewer Assignment, Worker Assignment, Spec version, reviewed head SHA, prompt digest, findings, and decision;
- authenticated Owner decision and current authorization reference.

### Acceptance and cancellation

Acceptance is a separate Owner decision, not a status update. One SO SQLite transaction CAS-checks WorkItem revision, Spec version, active Worker/Reviewer generations, exact accepted head SHA, required Evidence, hard dependency Acceptances, current Owner authority, and absence of unresolved Attempts; it appends immutable Acceptance, projects completed, terminalizes the exact Assignment lifecycle, and releases its SessionLink atomically. CI green, Worker self-report, Memory retrieval, callback receipt, or Issue closure alone is never Acceptance.

Cancellation is a separate immutable Owner-authorized transaction and never aliases Acceptance or generic finish/update:
- Request carries stable request ID, canonical argument digest, reason, WorkItem revision, and authenticated Owner capability.
- One SO transaction CAS-checks WorkItem revision and Owner capability, rejects any unresolved POST_STARTED/UNKNOWN Attempt, and rejects cancellation after Acceptance. SUBMITTED work must be reconciled and explicitly dispositioned before cancellation.
- The transaction appends a Cancellation record, terminalizes eligible Assignment/reservation state, and releases only the exact safe SessionLinks. It cannot delete historical Attempts, Evidence, or links.
- Acceptance and cancellation race on the same WorkItem revision; exactly one CAS commits. The loser re-reads and returns conflict/current terminal state. Identical request replay returns the original Cancellation ID; changed digest conflicts.
- Reversing an Acceptance is not cancellation. It requires a new explicit Owner decision and an append-only superseding record; historical Acceptance remains immutable.
- For workflow_version=1, work_item.finish(completed/cancelled) and generic work_item.update(status=terminal) are forbidden. Only Acceptance creates completed; only the cancellation transaction creates cancelled.

### GitHub Issue closure

GitHub Issue closure is a separate idempotent external action after Acceptance. Persist a durable closure intent with canonical Issue reference, expected Issue snapshot digest, Acceptance/WorkItem IDs, idempotency key, and any explicit Owner override/reason. If GitHub closes but SO loses the response, re-query and reconcile actual GitHub state; do not create another Acceptance. If the source Issue materially changed, revalidate and require a fresh Owner decision. Close only when every non-cancelled WorkItem slice is accepted or an explicit Owner override exists.

### Transaction boundaries and crash recovery (T1–T9)

All WorkItem/Spec/Assignment/Reservation/Attempt/Job/receipt/Evidence/Acceptance rows share the SO database. There is no second Sender database and no transaction spans SQLite and remote HTTP. DirectClient executor scheduling is a wake-up only; the durable Job row is the queue.

- **T1 — WorkItem creation:** one SO transaction authenticates the Owner principal, validates kind and canonical primary-Issue binding, creates WorkItem + immutable Spec v1 + owner/audit record, validates the dependency DAG, then commits. No remote Session is created.
- **T2 — Reservation + Attempt + Job + receipt:** one SO transaction validates current Spec and account eligibility, allocates the reserved Assignment ID/generation, reserves the role slot with CAS, stores immutable Attempt ID + stable idempotency key + encrypted exact payload reference/digest/context manifest, inserts the sole queued Job and PREPARED receipt, appends audit/transition records, then commits. No remote side effect may precede this commit.
- **T3 — DirectClient claim:** outside no remote call yet; the in-process bounded executor claims the Job using BEGIN IMMEDIATE and conditional queued→running update. It revalidates Attempt, owner, WorkItem/Spec, Assignment reservation, SessionLink (for send), account and prompt digest. Exactly one process may claim. If executor wake-up is lost, startup recovery reschedules the same queued Job.
- **T4 — Session provisioning/Landing:** commit POST_STARTED in a short SO transaction immediately before the one session.create POST. The POST and bootstrap happen outside SQLite transactions. Parse and verify one unique conversation ID, account echo, bootstrap user/assistant message IDs, complete reply, and archive. Then one SO transaction validates the current reservation and consumes the exact local receipt, materializing Assignment + SessionLink + Evidence atomically. If the POST may have happened but evidence is incomplete, record UNKNOWN and quarantine; never POST again.
- **T5 — Worker/Reviewer submit and harvest:** one SO transaction verifies the existing Assignment/Spec/SessionLink and absence of another active Attempt for that Assignment, then stores the new Attempt + Job + PREPARED receipt. Commit POST_STARTED immediately before the one session.send POST. HTTP 200 alone is remote acceptance, not verified reply evidence. Timeout after possible transmission becomes UNKNOWN. Verified evidence is persisted before finalization.
- **T6 — Evidence and review:** append verified Worker output/commit/test/CI evidence against exact Assignment, Spec and head SHA. Only then provision a fresh Reviewer Assignment/Session for that exact review tuple. Reviewer output is append-only Evidence; the Orchestrator verifies read-only scope and exact head binding.
- **T7 — Acceptance:** one SO transaction rechecks current Spec, Worker/Reviewer generations, exact accepted/reviewed head SHA, required test/CI and Reviewer Evidence, hard dependencies, Owner capability and absence of unresolved Attempts; inserts immutable Acceptance, projects WorkItem completed, terminalizes the exact Assignment lifecycle and releases its SessionLink atomically.
- **T8 — GitHub closure:** a separate idempotent GitHub operation after Acceptance. Re-read the Issue and all bound WorkItems; close only when every non-cancelled slice is accepted or an explicit Owner override exists. Persist closure intent and reconcile actual GitHub state after lost responses; never roll back Acceptance.
- **T9 — Cancellation/retirement/unlink:** one SO transaction requires Owner authority and a reason, rejects unlink while an active Assignment or unresolved Attempt depends on the Session, appends Cancellation/retirement/audit events, terminalizes the exact Assignment/reservation and closes only its safe SessionLink atomically. No partial state.

Recovery invariants: crash before T2 commit leaves no Attempt/Job/remote side effect; crash after T2 resumes the same queued Job; crash after Job claim but before POST_STARTED is safe to return to PREPARED only when no POST callback committed; crash after POST_STARTED never resends and becomes UNKNOWN absent positive evidence; crash after verified reply but before evidence persistence becomes UNKNOWN; crash after EVIDENCE_DURABLE repeats only local finalization; T4 Landing replay is idempotent and can create at most one Assignment/SessionLink; T7 Acceptance and completed projection commit together or neither; crash after T8 re-reads GitHub before retry.

All mutating SO operations require durable receipts keyed by tenant, authenticated principal, tool, stable request ID, and canonical argument digest. A caller timeout after execution begins is indeterminate, not proof of failure. Same key + same digest returns the original result; changed digest conflicts. Authorization, grant, role, and Assignment generation are revalidated immediately before commit.

## 8. Compatibility and migration

- Existing WorkItems with no verified type/Issue become migration-only `workflow_version=0 / legacy_unclassified`; do not relabel them all as operational. Preserve status, owner, grants, timestamps, SessionLinks, and landing history. Do not synthesize Assignments, Attempts, Evidence, or Acceptance.
- New WorkItems must be development or operational. `legacy_unclassified` cannot be newly created.
- Historical v0 rows already marked completed remain historical projections; migration does not fabricate Acceptance and those rows cannot authorize GitHub closure.
- V0.1 tools may retain non-terminal operational behavior only for workflow-version 0 rows. They reject v2 WorkItems/Attempts/Assignments. V0.1 link/unlink/context cannot mutate or access v2 lifecycle.
- `work_item.update(status=completed)` is forbidden for every version. Only the Acceptance transaction creates a new completed transition. Cancellation is a separate Owner-authorized durable record; generic write cannot cancel or auto-unlink all sessions.
- Public MCP schemas are versioned; do not silently mutate frozen v0.1 contracts.

## 9. Adapter and Events

Adapter Retrieve is optional context assistance. The deployed SO code currently calls only `MemoryAdapterClient.retrieve()`; the client has a `store()` method but no SO call site uses it. Therefore the v1 SO↔Adapter contract is Retrieve-only until a concrete SO consumer requirement justifies another operation. SO first authorizes the requested Session ID against the exact active Assignment ID/generation and WorkItem; it then requests Adapter data filtered by exact WorkItem ID and Session ID and independently verifies every returned entry has that same pair. Adapter is a context store, not an authority: missing, mismatched or mixed-scope entries fail closed and are never exposed. Assignment ID/generation remain SO-owned and need not be Adapter storage keys; if Adapter provenance carries them, SO validates them but never treats them as authoritative. Adapter cannot create/assign WorkItems, create Attempts, establish SessionLinks, grant authority, approve Evidence, or close Issues. Adapter MCP is out of scope.

Events are optional wake-up/notification only. They are never workflow state, dispatch authority, or Acceptance evidence. The Orchestrator may use durable polling and reconciliation; Events are not a prerequisite for core correctness.

## 10. Required negative, concurrency, and crash tests

1. Lost-response WorkItem create replay returns one WorkItem; changed payload conflicts.
2. Concurrent role provisioning reserves one Assignment generation and one active Attempt; reservation alone never creates an Assignment row.
3. Same tenant-wide Attempt ID under a different principal is rejected without disclosing the original Job/result; same principal + same key/payload returns one Job; changed payload conflicts.
4. Ordinary Reviewer rejection and Worker repair retain the same Worker Assignment/Session while creating a new Worker Attempt; a fresh Reviewer Assignment/Session is required for every exact new head; only Worker Session replacement creates a new Worker Assignment generation.
5. Sender result receipts with missing/invalid signature, wrong key version, wrong tenant/principal/Attempt/Job binding, expired/revoked key, or replayed receipt are rejected; identical valid receipt replay is idempotent and conflicting receipt content is quarantined.
6. Account reservation and pre-POST recheck exclude cooldown/auth_unavailable/reauth_required/operator_disabled accounts; explicit ineligible account requests never rotate silently; acct5 remains excluded.
7. Crash after Sender Job commit but before SO acknowledgement recovers the same Job and authenticated receipt.
8. HTTP 200 without unique ConvRef, timeout after POST, and lost response produce SUBMITTED/UNKNOWN and zero additional POSTs.
9. A retryable timeout with matching remote prompt/reply is never resent.
10. T4 duplicate/stale/cross-principal/cross-Assignment landing and delayed old-generation callbacks are rejected.
11. Legacy link/context/unlink/list and generic read/write grants cannot cross principal, enumerate another Assignment's Session IDs, or mutate v2 lifecycle.
12. OwnerSessionRef revocation invalidates later calls; fabricated session/role/principal is denied.
13. Worker cannot merge/close; Reviewer cannot push/merge/close; Owner actions require current grants; Coordinator has no implicit Owner privilege.
14. Evidence and Acceptance identical replay return existing IDs; conflicting replay fails.
15. GitHub close succeeds but SO crashes: reconciliation records actual closure without duplicate Acceptance.
16. Inject crash after every point in the one-POST create → parse → GET/reconcile → harvest/archive → T4 landing flow; POST count per Attempt is at most one.
17. Startup reconstructs all reservation/Job/UNKNOWN/NOT_SUBMITTED/landing states without Session memory.
18. Run two complete WorkItem cycles, including Reviewer rejection, Worker repair under the same Worker Assignment, fresh Reviewer Session for the new head, Owner Acceptance, restart, and recovery.

## 11. Production gates and current disposition

**Owner architecture decision:** the in-process DirectClient + single SO SQLite topology and SO-internal evidence receipt model are selected. The obsolete independent Sender DB/enqueue and Ed25519 Sender issuer model are superseded by Sections 4–7 above.

**Contract status:** ACCEPT_WITH_CHANGES. The entity model and transaction topology are now aligned with #183, but the remaining P1 contracts (WorkItemSpec canonicalization, complete role/capability enforcement, Assignment provisioning, cancellation, legacy migration/adoption prohibition, and the full negative/concurrency/crash matrix) require independent review before the ADR can become ACCEPTED.

**Production status:** BLOCKED. **Implementation status:** AUTHORIZED for source/schema development, tests, independent review, and PR work covering v2 WorkItemSpec/Assignment/roles/Acceptance/cancellation, the submit worker, SessionLink lifecycle, and Events return path. This is not production authorization. Public submit/Events activation must remain feature-disabled until the P0/P1 release gates below are independently demonstrated. PR #236 is the fail-closed Attempt/Job/receipt/evidence foundation; subsequent implementation PRs must build on it without bypassing its no-resend and evidence gates.

**P0 gates still open:**
- #172 authoritative release/rollback provenance and reproducible deployment lineage;
- #179 production Sender/runtime failures and session-read availability;
- #183 Attempt-correlated send → verified Landing → SessionLink end-to-end;
- #208 historical duplicate landing/Attempt reconciliation before any migration;
- #196 immutable Owner Acceptance and cancellation lifecycle;
- #201/#202 exact Assignment-scoped context and principal-bound Landing;
- #180/#198 account reauthentication/health eligibility and revoked-account exclusion;
- #200 429 cooldown propagation across all operation paths;
- #188 production filesystem/database isolation.

**Closed and not carried as open gates:** #177, #199, #205, #207, #197, #195, #204, #164, #165, #181, #36.

**P1 gates still open:**
- #185 authoritative read/reconciliation and coherent timeout budgets;
- full negative/concurrency/crash matrix, including actual process-kill/restart at each POST/Landing/Acceptance boundary;
- host-enforced connector ACL tests and verified OwnerSessionRef revocation;
- two complete WorkItem cycles, including Reviewer rejection, Worker repair under the same Worker Assignment, fresh Reviewer Session for the new head, Owner Acceptance, restart, and recovery.

No public submit or Events activation, production schema migration/data mutation, service restart, deployment, credential/secret change, or live ChatGPT send is authorized by this ADR. Local/disposable schema implementation and migration tests are within the Owner code/PR authorization.
