from unittest.mock import patch

from scripts import chatgpt_send


def test_anonymous_http_413_is_terminal_after_primary_429s():
    primary = ("acct1", "acct2", "acct3", "acct4", "acct5", "acct6")
    attempted = []
    result = {}

    def attempt_create(_state, account, _prompt, _attempts, _thinking):
        attempted.append(account)
        return (413 if account == "nologin" else 429), None

    with (
        patch.object(chatgpt_send, "ROTATION_PRIMARY", primary),
        patch.object(chatgpt_send, "load_rotation", return_value={"cursor": 0, "unavailable": {}}),
        patch.object(chatgpt_send, "purge_expired", return_value=False),
        patch.object(chatgpt_send, "is_unavailable", return_value=False),
        patch.object(chatgpt_send, "rotation_plan", return_value=list(primary)),
        patch.object(chatgpt_send, "_attempt_create", side_effect=attempt_create),
        patch.object(chatgpt_send, "anon_fallback_block_reason", return_value=None),
    ):
        exit_code = chatgpt_send.create_chat_rotating(
            "prompt.txt", thinking=False, result_out=result
        )

    assert attempted == [*primary, "nologin"]
    assert exit_code == 1
    assert result["terminal_cause"] == "HTTP_413"
    assert result["account"] == "nologin"
