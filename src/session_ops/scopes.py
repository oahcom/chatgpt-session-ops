"""Canonical OAuth scopes shared by the MCP challenge and deployment metadata."""

CHATGPT_SESSION_READ_SCOPE = "session_ops.chatgpt.session.read"
CHATGPT_SESSION_WRITE_SCOPE = "session_ops.chatgpt.session.write"

# Events reuse the same ChatGPT session authorization contract; they do not
# introduce a separate OAuth scope family.
EVENTS_READ_SCOPE = CHATGPT_SESSION_READ_SCOPE
EVENTS_WRITE_SCOPE = CHATGPT_SESSION_WRITE_SCOPE

SUPPORTED_SCOPES = (
    "session_ops.work_item.read",
    "session_ops.work_item.write",
    "session_ops.session.read",
    "session_ops.session.write",
    "session_ops.context.read",
    "session_ops.access.manage",
    EVENTS_READ_SCOPE,
    EVENTS_WRITE_SCOPE,
)

MCP_BEARER_CHALLENGE_SCOPE = " ".join(SUPPORTED_SCOPES)
