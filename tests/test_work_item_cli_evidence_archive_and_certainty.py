"""Archive security and send-certainty tests split from test_work_item_cli_evidence."""

from __future__ import annotations

import concurrent.futures
import json
import os
import stat
import threading
import uuid
from datetime import datetime as RealDateTime
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import chatgpt_send as sender
from tests.test_work_item_cli_evidence import _mapping, _runtime


def _init_nologin_api(monkeypatch, *, auth_base, base, runtime=None, session_runtime=None):
    monkeypatch.setattr(sender, "AUTH_BASE", auth_base)
    monkeypatch.setattr(sender, "BASE", base)
    monkeypatch.delenv("CHATGPT_AUTH_DIR", raising=False)
    monkeypatch.setattr(sender, "resolve_proxy_info", lambda **_kwargs: {"source": "test"})
    monkeypatch.setattr(sender, "require_proxy", lambda **_kwargs: "http://127.0.0.1:7897")
    monkeypatch.setattr(sender, "build_opener_for", lambda *_args: object())
    if runtime is None:
        monkeypatch.delenv("CHATGPT_RUNTIME_DIR", raising=False)
    else:
        monkeypatch.setenv("CHATGPT_RUNTIME_DIR", runtime)
    if session_runtime is None:
        monkeypatch.delenv("CHATGPT_SESSION_OPS_RUNTIME_DIR", raising=False)
    else:
        monkeypatch.setenv("CHATGPT_SESSION_OPS_RUNTIME_DIR", session_runtime)
    return sender.ChatGPTAPI(account="nologin")


def test_auth_base_separation_precedes_runtime_environment(monkeypatch, tmp_path):
    auth_base = tmp_path / "auth-vault"
    base = tmp_path / "adapter-runtime"
    api = _init_nologin_api(
        monkeypatch,
        auth_base=str(auth_base),
        base=str(base),
        runtime=str(tmp_path / "polluting-runtime"),
        session_runtime=str(tmp_path / "polluting-session-runtime"),
    )
    assert Path(api.base_dir) == base / "accounts" / "nologin"


def test_chatgpt_runtime_dir_precedes_session_runtime_dir(monkeypatch, tmp_path):
    runtime = tmp_path / "primary-runtime"
    api = _init_nologin_api(
        monkeypatch,
        auth_base=None,
        base=str(tmp_path / "base"),
        runtime=f"  {runtime}  ",
        session_runtime=str(tmp_path / "fallback-runtime"),
    )
    assert Path(api.base_dir) == runtime / "accounts" / "nologin"


def test_blank_chatgpt_runtime_dir_falls_back_to_session_runtime_dir(monkeypatch, tmp_path):
    runtime = tmp_path / "session-runtime"
    api = _init_nologin_api(
        monkeypatch,
        auth_base=None,
        base=str(tmp_path / "base"),
        runtime="   ",
        session_runtime=str(runtime),
    )
    assert Path(api.base_dir) == runtime / "accounts" / "nologin"


def test_blank_runtime_environment_values_fall_back_to_default(monkeypatch, tmp_path):
    base = tmp_path / "base"
    api = _init_nologin_api(
        monkeypatch,
        auth_base=None,
        base=str(base),
        runtime="   ",
        session_runtime="  \t ",
    )
    assert Path(api.base_dir) == base / "accounts" / "nologin"


def test_save_reply_concurrent_writers_never_overwrite_evidence(tmp_path, monkeypatch):
    class FixedDateTime(RealDateTime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 29, 12, 34, 56, tzinfo=tz)

    monkeypatch.setattr(sender, "datetime", FixedDateTime)
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    conv_id = str(uuid.uuid4())
    count = 16
    barrier = threading.Barrier(count)

    def save(index):
        barrier.wait(timeout=5)
        return api.save_reply(conv_id, "prompt.txt", "unique reply %d" % index)

    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
        paths = list(pool.map(save, range(count)))

    assert len(set(paths)) == count
    contents = {Path(path).read_text(encoding="utf-8") for path in paths}
    assert contents == {
        "# reply for %s (prompt prompt.txt)\n\nunique reply %d\n" % (sender.id8(conv_id), index)
        for index in range(count)
    }
    assert all(stat.S_IMODE(Path(path).stat().st_mode) == 0o600 for path in paths)


def test_save_reply_directory_replacement_cannot_redirect_archive_write(tmp_path, monkeypatch):
    replies_dir = tmp_path / "replies"
    replies_dir.mkdir(mode=0o700)
    moved_dir = tmp_path / "replies-original"
    attacker_dir = tmp_path / "attacker"
    attacker_dir.mkdir(mode=0o700)
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    original_create = sender._atomic_create_exclusive_at

    def replace_path_after_open(directory_fd, filename, content):
        replies_dir.rename(moved_dir)
        replies_dir.symlink_to(attacker_dir, target_is_directory=True)
        return original_create(directory_fd, filename, content)

    monkeypatch.setattr(sender, "_atomic_create_exclusive_at", replace_path_after_open)
    with pytest.raises(OSError, match="directory changed during creation"):
        api.save_reply(str(uuid.uuid4()), "prompt.txt", "must stay in original directory")

    archived = list(moved_dir.glob("reply-*.md"))
    assert len(archived) == 1
    assert archived[0].read_text(encoding="utf-8").endswith("must stay in original directory\n")
    assert list(attacker_dir.iterdir()) == []


def test_legacy_direct_work_item_cli_is_disabled_before_any_send(tmp_path, monkeypatch, capsys):
    work_item_id = "wi_" + str(uuid.uuid4())
    monkeypatch.setattr(
        sender.sys,
        "argv",
        [
            "chatgpt_send.py",
            "--work-item", work_item_id,
            "--principal", "principal-test",
            "--tenant", "tenant-test",
            "--db", str(tmp_path / "must-not-be-created.sqlite3"),
            "--new", str(tmp_path / "prompt.txt"),
        ],
    )

    result = sender.main()

    output = json.loads(capsys.readouterr().out)
    assert result == 2
    assert output["code"] == "WORK_ITEM_SUBMIT_DISABLED"
    assert not (tmp_path / "must-not-be-created.sqlite3").exists()


def test_execute_work_item_submit_rejects_non_child_assistant_message(tmp_path, monkeypatch):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    body = json.loads(
        _mapping(
            expected["user_message_id"],
            expected["assistant_message_id"],
            expected["prompt"],
            expected["reply"],
            expected["conversation_id"],
        )
    )
    body["mapping"]["assistant-node"]["parent"] = str(uuid.uuid4())
    args[0].req = lambda _method, _url, **_kwargs: (200, json.dumps(body))

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_execute_work_item_submit_rejects_symlinked_reply_archive(tmp_path, monkeypatch):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    archive_path = expected["archive_path"]
    archive_path.unlink()
    target = tmp_path / "external-reply.txt"
    target.write_text("external content", encoding="utf-8")
    target.chmod(0o600)
    archive_path.symlink_to(target)

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)

    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_mapping_get_transport_reset_is_outcome_unknown(tmp_path, monkeypatch):
    args, _observed, _expected = _runtime(tmp_path, monkeypatch)

    def reset(*_args, **_kwargs):
        raise ConnectionResetError("mapping GET reset")

    args[0].req = reset
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_non_string_assistant_message_id_is_rejected(tmp_path, monkeypatch):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    args[0].req = lambda *_args, **_kwargs: (
        200,
        _mapping(expected["user_message_id"], 123, expected["prompt"], expected["reply"], expected["conversation_id"]),
    )
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_fifo_reply_archive_is_rejected_without_blocking(tmp_path, monkeypatch):
    args, _observed, expected = _runtime(tmp_path, monkeypatch)
    archive_path = expected["archive_path"]
    archive_path.unlink()
    os.mkfifo(archive_path, 0o600)
    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(*args, before_post=lambda _message_id: None)
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert exc.value.outcome_unknown is True


def test_work_item_reply_archive_fails_closed_without_secure_dirfd_support(tmp_path, monkeypatch):
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    api._require_secure_reply_archive = True
    monkeypatch.setattr(sender.os, "supports_dir_fd", set())

    with pytest.raises(OSError, match="requires dir_fd/O_NOFOLLOW"):
        api.save_reply(str(uuid.uuid4()), "prompt.txt", "reply")
    assert not (tmp_path / "replies").exists()


def test_execute_work_item_submit_does_not_post_without_secure_dirfd_support(
    tmp_path, monkeypatch
):
    args, observed, _expected = _runtime(tmp_path, monkeypatch)
    post_started = []
    monkeypatch.setattr(sender.os, "supports_dir_fd", set())

    with pytest.raises(sender.WorkItemSubmitEvidenceError) as exc:
        sender.execute_work_item_submit(
            *args, before_post=lambda _message_id: post_started.append(True)
        )

    assert exc.value.code == "NOT_SUBMITTED"
    assert exc.value.outcome_unknown is False
    assert post_started == []
    assert observed == {}


def test_reply_archive_reopen_uses_nonblocking_and_rejects_fifo(tmp_path, monkeypatch):
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    original_create = sender._atomic_create_exclusive_at
    original_open = os.open
    archive_names = set()

    def replace_with_fifo(directory_fd, filename, text):
        identity = original_create(directory_fd, filename, text)
        archive_names.add(filename)
        os.unlink(filename, dir_fd=directory_fd)
        os.mkfifo(filename, dir_fd=directory_fd)
        return identity

    def assert_nonblocking_open(path, flags, *args, **kwargs):
        if path in archive_names and kwargs.get("dir_fd") is not None:
            assert flags & os.O_NONBLOCK
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(sender, "_atomic_create_exclusive_at", replace_with_fifo)
    monkeypatch.setattr(sender.os, "open", assert_nonblocking_open)
    monkeypatch.setattr(
        sender.os, "supports_dir_fd", set(os.supports_dir_fd) | {assert_nonblocking_open}
    )
    with pytest.raises(OSError, match="unexpected type"):
        api.save_reply(str(uuid.uuid4()), "prompt.txt", "reply")


def test_reply_archive_regular_file_replacement_is_rejected_by_inode(tmp_path, monkeypatch):
    api = object.__new__(sender.ChatGPTAPI)
    api.base_dir = str(tmp_path)
    original_create = sender._atomic_create_exclusive_at

    def replace_with_regular_file(directory_fd, filename, text):
        # Keep the original inode pinned so the replacement cannot reuse it.
        identity = original_create(directory_fd, filename, text)
        replacement_name = filename + ".replacement"
        replacement_fd = os.open(
            replacement_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=directory_fd,
        )
        with os.fdopen(replacement_fd, "w", encoding="utf-8") as replacement:
            replacement.write("attacker-controlled replacement")
        original_identity = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
        replacement_identity = os.stat(replacement_name, dir_fd=directory_fd, follow_symlinks=False)
        assert (original_identity.st_dev, original_identity.st_ino) != (
            replacement_identity.st_dev, replacement_identity.st_ino
        )
        os.unlink(filename, dir_fd=directory_fd)
        os.rename(
            replacement_name, filename, src_dir_fd=directory_fd, dst_dir_fd=directory_fd
        )
        return identity

    monkeypatch.setattr(sender, "_atomic_create_exclusive_at", replace_with_regular_file)
    with pytest.raises(OSError, match="identity"):
        api.save_reply(str(uuid.uuid4()), "prompt.txt", "trusted reply")


def test_exclusive_archive_fstat_failure_closes_fd_without_unlinking_replacement(tmp_path, monkeypatch):
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    name = "reply-fstat-failure.md"
    original_open = os.open
    original_fstat = os.fstat
    original_unlink = os.unlink
    created_fds = []

    def replace_then_fail(fd):
        if not created_fds:
            created_fds.append(fd)
            original_unlink(name, dir_fd=directory_fd)
            replacement_fd = original_open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd
            )
            os.close(replacement_fd)
            raise OSError("simulated fstat failure")
        return original_fstat(fd)

    monkeypatch.setattr(sender.os, "fstat", replace_then_fail)
    with pytest.raises(OSError, match="simulated fstat failure"):
        sender._atomic_create_exclusive_at(directory_fd, name, "payload")
    monkeypatch.setattr(sender.os, "fstat", original_fstat)

    with pytest.raises(OSError):
        original_fstat(created_fds[0])
    replacement = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    assert stat.S_ISREG(replacement.st_mode)
    assert replacement.st_size == 0
    original_unlink(name, dir_fd=directory_fd)
    os.close(directory_fd)


@pytest.mark.parametrize("status", [200, 201, 204])
def test_chatgpt_send_success_http_status_sets_submitted(status):
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.req = lambda *_args, **_kwargs: (status, "ok")
    returned_status, _ = api.send("conversation-id", "prompt", "parent-id", "req", "proof")
    assert returned_status == status
    assert api.last_send_certainty == "SUBMITTED"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 422])
def test_chatgpt_send_explicit_rejection_http_status_sets_not_submitted(status):
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.req = lambda *_args, **_kwargs: (status, "rejected")
    returned_status, _ = api.send("conversation-id", "prompt", "parent-id", "req", "proof")
    assert returned_status == status
    assert api.last_send_certainty == "NOT_SUBMITTED"


@pytest.mark.parametrize("status", [429, 500, 418, 0])
def test_chatgpt_send_other_http_status_remains_unknown(status):
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    api.req = lambda *_args, **_kwargs: (status, "uncertain")
    returned_status, _ = api.send("conversation-id", "prompt", "parent-id", "req", "proof")
    assert returned_status == status
    assert api.last_send_certainty == "UNKNOWN"


def test_chatgpt_send_network_or_response_parse_exception_remains_unknown():
    for failure in (OSError("socket reset"), ValueError("response parse failed")):
        api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)

        def fail_request(*_args, _failure=failure, **_kwargs):
            raise _failure

        api.req = fail_request
        with pytest.raises(type(failure)):
            api.send("conversation-id", "prompt", "parent-id", "req", "proof")
        assert api.last_send_certainty == "UNKNOWN"


def test_post_started_callback_failure_never_calls_conversation_post():
    calls = []

    class FakeAPI:
        is_anon = False
        account = "acct1"

        def requirements(self):
            return "requirements", "proof"

        def send(self, *_args, **_kwargs):
            calls.append("POST")
            return 200, "{}"

    api = FakeAPI()

    def fail_checkpoint():
        calls.append("callback")
        raise RuntimeError("receipt checkpoint failed")

    with pytest.raises(RuntimeError, match="receipt checkpoint failed"):
        sender._send_prompt_impl(
            api, None, "prompt.md", new_chat=True, thinking=False,
            text="prompt", _before_post_callback=fail_checkpoint,
        )
    assert calls == ["callback"]
    assert api.last_send_certainty == "NOT_SUBMITTED"
    assert api.last_send_stage == "conversation_post"


def test_post_started_callback_success_sets_unknown_before_send():
    observed = []

    class FakeAPI:
        is_anon = False
        account = "acct1"

        def requirements(self):
            return "requirements", "proof"

        def send(self, *_args, **_kwargs):
            observed.append(self.last_send_certainty)
            self.last_send_certainty = "NOT_SUBMITTED"
            return 403, "permission denied"

    api = FakeAPI()
    result = sender._send_prompt_impl(
        api, None, "prompt.md", new_chat=True, thinking=False,
        text="prompt", _before_post_callback=lambda: observed.append("POST_STARTED"),
    )
    assert observed == ["POST_STARTED", "UNKNOWN"]
    assert result[0] == 403
    assert api.last_send_certainty == "NOT_SUBMITTED"


def test_chatgpt_send_sets_unknown_before_invoking_request():
    api = sender.ChatGPTAPI.__new__(sender.ChatGPTAPI)
    observed = []

    def inspect_request(*_args, **_kwargs):
        observed.append(api.last_send_certainty)
        return 500, "server error"

    api.req = inspect_request
    api.send("conversation-id", "prompt", "parent-id", "req", "proof")
    assert observed == ["UNKNOWN"]
    assert api.last_send_certainty == "UNKNOWN"
