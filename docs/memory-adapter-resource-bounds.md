# Memory Adapter client resource bounds

The SO Python client and Rust `memory-stdio` implementation share these v0.1
transport safety ceilings. All text limits are UTF-8 bytes, not character counts.

| Resource | Limit |
| --- | ---: |
| Request frame, including LF | 65,536 bytes |
| Response frame, including LF | 65,536 bytes |
| Stored content | 8,192 UTF-8 bytes |
| Retrieval query | 8,192 UTF-8 bytes |
| Top-level metadata properties | 128 |
| Metadata bytes | Bounded by the enclosing 65,536-byte request frame; no separate envelope cap |
| Retrieved entries | 50 |
| Session context entries | 6 |
| Session context aggregate content | 49,152 UTF-8 bytes |
| Request ID | 128 UTF-8 bytes |
| JSON nesting depth | 64 levels |

Provenance timestamps use one strict UTC RFC3339 lexical form: uppercase T, uppercase Z or +00:00, years 0001–9999, seconds 00–59, and at
most nine fractional-second digits.

The JSON depth convention counts the root object/array as level 1: depth 64 is
accepted and depth 65 is rejected, consistently for requests and responses. The
client incrementally encodes and validates the complete request before spawning.
Metadata is limited to 128 top-level properties; there is no separate
serialized metadata-envelope byte cap. Caller metadata may not contain the
reserved top-level _so_contract key. Nonblank text checks use the same Unicode
White_Space set as Rust str::trim (U+001C–U+001F are not whitespace). The complete request-frame limit bounds
metadata together with all other request fields. The response must be exactly
one LF-terminated JSON frame. Returned entries are validated before typed
materialization, including WorkItem/session scope, content bytes, timestamps,
provenance shape, and finite scores.

The POSIX client uses nonblocking pipes and one monotonic deadline for request
writes, child execution, and EOF on both output streams. It observes direct-child
exit with `waitid(WNOWAIT)`, terminates the private process group while the
leader PID/PGID is still reserved, and only then reaps the leader. POSIX systems
without `waitid(WNOWAIT)` fail closed rather than signaling a potentially
reused process-group ID. The runner also requires the default SIGCHLD
disposition and exclusive ownership of its child wait status. If an external
reaper consumes that status first, the client fails closed without signaling
the numeric process-group ID; applications must not run a competing
`waitpid(-1)` reaper for adapter children. If the identity check fails for another OS error, the client kills/reaps only the direct child and reports a transport failure rather than signaling an unverified process group. Interrupted waitid calls are retried with a strict 16-attempt/50-ms ceiling; on exhaustion, the still-unreaped session leader keeps the private PGID pinned, so the runner kills the group before reaping it.

On Windows, adapter subprocess execution currently fails closed with
ADAPTER_UNAVAILABLE before process creation. Python's public subprocess.Popen
interface does not retain the primary-thread handle needed to assign a
suspended child to a Job Object before it resumes, and synchronous pipe worker
threads do not provide a reliable bounded cancellation contract. Windows
support must not be re-enabled until a direct process launcher retains the
full PROCESS_INFORMATION, uses Job Object containment and cancellable
overlapped pipe I/O, and passes real descendant-lifecycle tests on
windows-latest. The Windows CI job currently verifies only the fail-closed
policy.

The deadline is measured from invocation start and covers all post-spawn
request/response work. Synchronous OS process creation itself cannot be
preempted while `Popen` is blocked. A bounded termination/reap allowance is
cleanup, not additional request-processing time.

The client bounds child stdout/stderr and terminates/reaps the process tree on
timeout, output overflow, pipe failure, or successful one-shot completion.
The adapter applies matching limits and filters oversized historical SQLite
content in SQL before decoding it; old rows are retained, not truncated or
deleted.

The implementation reuses existing frozen v0.1 error codes
(`INVALID_REQUEST`, `INVALID_CONTENT`, `SERIALIZATION_ERROR`) and does not add a
new protocol error code or protocol-version change. `max_chars` remains an
independent character-count budget for retrieval output.

The paired resource profile was ratified by the delegated repository owner on
2026-11-29 for the v0.1 direct JSONL implementation. Metadata has no separate
8,192-byte envelope cap: its serialized bytes are bounded by the enclosing
65,536-byte request frame, alongside the 128-property ceiling. This decision
adds no v0.1 error code and makes no protocol-version change.
