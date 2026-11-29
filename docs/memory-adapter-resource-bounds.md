# Memory Adapter client resource bounds

The SO Python client and Rust memory-stdio implementation share these v0.1
transport safety ceilings. All text limits are UTF-8 bytes, not character counts.

| Resource | Limit |
| --- | ---: |
| Request frame, including LF | 65,536 bytes |
| Response frame, including LF | 65,536 bytes |
| Stored content | 8,192 UTF-8 bytes |
| Retrieval query | 8,192 UTF-8 bytes |
| Top-level metadata properties | 128 |
| Retrieved entries | 50 |
| Session context entries | 6 |
| Session context aggregate content | 49,152 UTF-8 bytes |
| Request ID | 128 UTF-8 bytes |
| JSON nesting depth | 64 levels |

The complete request-frame limit bounds metadata together with all other request
fields; there is no separate serialized metadata-envelope byte cap. The client
validates JSON trees and incrementally encodes within the request-frame budget
before spawning. It requires exactly one LF-terminated response frame, validates
work-item and requested session scope, and rejects malformed/non-finite scores,
timestamps, provenance, and content before constructing typed results.

On POSIX, nonblocking selectors apply one monotonic deadline to request writes,
child execution, and EOF on both output streams. Timeout, pipe I/O failure,
output overflow, or a background member remaining after a successful response
causes process-group cleanup and direct-child reaping with bounded cleanup.
The deadline is measured from invocation start, but synchronous process creation
cannot itself be interrupted; bounded termination/reap grace is cleanup, not
additional request-processing time.

On Windows, the child starts suspended and is assigned to a kill-on-close Job
Object before it is resumed. Bounded reader/writer workers share the same
deadline; the Job contains descendants and is closed on every exit path. Windows
containment remains unverified until the Windows CI job completes successfully.

The adapter applies matching limits and filters oversized historical SQLite
content in SQL before decoding it; old rows are retained, not truncated or
deleted. The implementation reuses the frozen v0.1 error-code set and does not
add a new protocol error code or protocol-version change. max_chars remains an
independent character-count budget for retrieval output.

The resource ceilings are candidate budgets pending owner/reviewer ratification;
do not merge or deploy before that decision.
