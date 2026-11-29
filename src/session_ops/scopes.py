"""Canonical OAuth scopes shared by the MCP challenge and deployment metadata."""

CHATGPT_SESSION_READ_SCOPE = "session_ops.chatgpt.session.read"
CHATGPT_SESSION_WRITE_SCOPE = "session_ops.chatgpt.session.write"

# MCP Events use the same authenticated ChatGPT-session capability contract.
EVENTS_READ_SCOPE = CHATGPT_SESSION_READ_SCOPE
EVENTS_WRITE_SCOPE = CHATGPT_SESSION_WRITE_SCOPE
WORK_ITEM_DELEGATE_SCOPE = "session_ops.work_item.delegate"

SUPPORTED_SCOPES = (
    "session_ops.work_item.read",
    "session_ops.work_item.write",
    "session_ops.session.read",
    "session_ops.session.write",
    "session_ops.context.read",
    "session_ops.access.manage",
    EVENTS_READ_SCOPE,
    EVENTS_WRITE_SCOPE,
    WORK_ITEM_DELEGATE_SCOPE,
)

MCP_BEARER_CHALLENGE_SCOPE = " ".join(SUPPORTED_SCOPES)
