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

The client serializes the complete request and rejects frames larger than 65,536
bytes before spawning. Metadata is limited to 128 top-level properties; there is
no separate serialized metadata-envelope byte cap. The complete request-frame
limit bounds metadata together with all other request fields. The client drains
child stdout/stderr with hard caps and terminates/reaps the process group on
timeout or output overflow.
Returned content is validated before constructing typed results. The adapter
applies matching limits and filters oversized historical SQLite content in SQL
before decoding it; old rows are retained, not truncated or deleted.

The implementation reuses existing frozen v0.1 error codes
(`INVALID_REQUEST`, `INVALID_CONTENT`, `SERIALIZATION_ERROR`) and does not add a
new protocol error code. `max_chars` remains an independent character-count
budget for retrieval output.

The Python client's existing 10-second per-call deadline covers request writing,
child execution, and completion of both output streams. The paired resource
profile was ratified by the delegated repository owner on 2026-11-29 for the
v0.1 direct JSONL implementation. Metadata has no separate 8,192-byte envelope
cap: its serialized bytes are bounded by the enclosing 65,536-byte request
frame, alongside the 128-property ceiling. This decision adds no v0.1 error
code and makes no protocol-version change; existing `INVALID_REQUEST`,
`INVALID_CONTENT`, and `SERIALIZATION_ERROR` codes are reused. `max_chars`
remains an independent character-count budget for retrieval output.
