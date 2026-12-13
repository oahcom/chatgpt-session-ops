"""Shared constants and mapping helpers for outcome-unknown hardening tests."""

from __future__ import annotations

import json
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import chatgpt_send
from scripts.chatgpt_send import WorkItemSubmitEvidenceError
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.direct_client_pkg.common import SessionOpsError
from tests.test_so_mcp_p2_speed import ClientTestCase


CONV_ID = "00000000-0000-4000-8000-000000000099"
USER_MESSAGE_ID = str(uuid.uuid4())
ASSISTANT_MESSAGE_ID = "00000000-0000-4000-8000-000000000098"
PROMPT = "the exact submitted prompt"
SUBMITTED_AT = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _mapping_body():
    return json.dumps({
        "mapping": {
            "user-node": {
                "message": {
                    "id": USER_MESSAGE_ID,
                    "author": {"role": "user"},
                    "content": {"parts": [PROMPT]},
                }
            },
            "assistant-node": {
                "message": {
                    "id": ASSISTANT_MESSAGE_ID,
                    "author": {"role": "assistant"},
                    "status": "finished_successfully",
                    "end_turn": True,
                    "recipient": "all",
                    "content": {"parts": ["verified reply"]},
                }
            },
        }
    })
