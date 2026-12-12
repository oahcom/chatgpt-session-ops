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


def test_send_anon_records_orphan_session_when_browser_send_fails_after_cid():
    recorded = []

    class _FakeBrowser:
        def __init__(self):
            self.last_cid = None
            self.last_tab = None

        def identity(self):
            return "dev11111"

        def cookie_jar(self):
            return [{"name": "oai-did", "value": "dev22222"}]

        def send(self, _text, _conv_id=None):
            self.last_cid = "deadbeef1234"
            self.last_tab = "tab99999"
            raise RuntimeError("wait timeout")

    class _FakeAPI:
        def __init__(self):
            self.anon = _FakeBrowser()
            self.cookie = ""

        def _device_id(self):
            return "fallback"

    api = _FakeAPI()
    with (
        patch.object(chatgpt_send, "save_device_cookie", return_value="dev22222"),
        patch.object(
            chatgpt_send,
            "record_anon_session",
            side_effect=lambda cid, **kw: recorded.append((cid, kw)),
        ),
    ):
        try:
            chatgpt_send.send_anon(api, None, "prompt.txt", "hello")
        except RuntimeError as exc:
            assert "wait timeout" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")

    assert recorded == [
        ("deadbeef1234", {"tab": "tab99999", "prompt": "prompt.txt", "device": "dev22222"})
    ]


def test_read_anon_switches_device_and_marks_incomplete_archive(tmp_path):
    written = {}
    recorded = []
    conv_id = "12345678-1234-1234-1234-1234567890ab"
    archive_file = tmp_path / "archive.md"

    class _FakeAPI:
        def __init__(self):
            self.cookie = ""

        def req(self, _method, _url, timeout=90):
            if self.cookie == "ck_old":
                return 404, ""
            return 200, "{}"

        def harvest_transcript_checked(self, _body):
            return [("user", "hi"), ("assistant", "partial")], False

        def _device_id(self):
            return "dev_fallback"

    api = _FakeAPI()
    snaps = {"aaaaaaaa": "ck_old", "bbbbbbbb": "ck_good"}
    with (
        patch.object(chatgpt_send, "anon_session", return_value={"device": "aaaaaaaa"}),
        patch.object(chatgpt_send, "load_device_cookie", side_effect=lambda d: snaps.get(d, "")),
        patch.object(chatgpt_send, "anon_archive_path", return_value=str(archive_file)),
        patch.object(
            chatgpt_send,
            "_atomic_write",
            side_effect=lambda p, content: written.setdefault(p, content),
        ),
        patch.object(
            chatgpt_send,
            "record_anon_session",
            side_effect=lambda cid, **kw: recorded.append((cid, kw)),
        ),
    ):
        st, last, transcript = chatgpt_send.read_anon(
            api, conv_id, save=True, devices=["aaaaaaaa", "bbbbbbbb"]
        )

    assert st == 200
    assert last == "partial"
    assert transcript == [("user", "hi"), ("assistant", "partial")]
    assert "留存不完整" in written[str(archive_file)]
    assert recorded == [(conv_id, {"reply": "partial", "device": "bbbbbbbb"})]
