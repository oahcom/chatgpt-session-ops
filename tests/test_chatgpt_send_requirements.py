import os
from unittest.mock import patch

from scripts import chatgpt_send


class FakeRequirementsAPI:
    account = "acct1"
    is_anon = False

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.last_status = 0
        self.last_body = ""
        self.calls = 0

    def requirements(self):
        self.calls += 1
        self.last_status = self.statuses.pop(0)
        self.last_body = "upstream response"
        return None, None

    def classify_failure(self, status, body):
        return chatgpt_send.ChatGPTAPI.classify_failure(status, body)

    def _retry_after(self, default, body):
        return 0


def test_requirements_401_is_classified_as_account_auth_failure():
    assert chatgpt_send.ChatGPTAPI.classify_failure(401, "") == "auth"


def test_send_prompt_does_not_wait_or_retry_requirements_401():
    api = FakeRequirementsAPI([401])
    with patch.object(chatgpt_send, "load_prompt_text", return_value="ping"), \
         patch.object(chatgpt_send.time, "sleep") as sleep, \
         patch.dict(os.environ, {"CHATGPT_THINKING": "0"}):
        result = chatgpt_send._send_prompt_impl(
            api, None, "unused-prompt", new_chat=True
        )

    assert result == (401, None, None)
    assert api.calls == 1
    sleep.assert_not_called()


def test_second_requirements_failure_preserves_final_401_status():
    api = FakeRequirementsAPI([500, 401])
    with patch.object(chatgpt_send, "load_prompt_text", return_value="ping"), \
         patch.object(chatgpt_send.time, "sleep"), \
         patch.dict(os.environ, {"CHATGPT_THINKING": "0"}):
        result = chatgpt_send._send_prompt_impl(
            api, None, "unused-prompt", new_chat=True
        )

    assert result == (401, None, None)
    assert api.calls == 2
