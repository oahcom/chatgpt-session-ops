from contextlib import nullcontext
from types import SimpleNamespace

from scripts import chatgpt_send


def test_locked_send_prompt_forwards_return_after_submitted(monkeypatch):
    sentinel = object()
    received = {}

    def original_send_prompt(
        api,
        conv_id,
        prompt_file,
        new_chat=False,
        thinking=None,
        *,
        before_post=None,
        on_submitted=None,
        return_after_submitted=False,
    ):
        received["return_after_submitted"] = return_after_submitted
        return sentinel

    monkeypatch.setattr(chatgpt_send, "send_prompt", original_send_prompt)
    monkeypatch.setattr(
        chatgpt_send, "account_submit_lock", lambda account: nullcontext()
    )

    chatgpt_send._install_submit_lock_wrappers()

    result = chatgpt_send.send_prompt(
        SimpleNamespace(account="test-account"),
        "conversation-id",
        "prompt.txt",
        return_after_submitted=True,
    )

    assert result is sentinel
    assert received["return_after_submitted"] is True
