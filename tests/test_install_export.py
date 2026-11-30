import base64
import json
import os
import stat
import subprocess
import sys
import time
from unittest import mock
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_EXPORT = REPO_ROOT / "scripts" / "install_export.py"


def _export_file(path: Path, token_suffix: str = "first") -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": "test-user", "exp": 2_000_000_000}).encode()
    ).decode().rstrip("=")
    token = "header." + payload + "." + token_suffix
    path.write_text(
        json.dumps(
            {
                "token": token,
                "cookies": [
                    {"name": "session", "value": "dummy-secret", "domain": ".chatgpt.com"}
                ],
            }
        ),
        encoding="utf-8",
    )
    return token


def _run_install(export_path: Path, account: str, accounts_dir: Path):
    env = os.environ.copy()
    # CHATGPT_AUTH_DIR is the credential root; account slots live under
    # CHATGPT_AUTH_DIR/accounts/acctN. Pass the parent of accounts_dir.
    env["CHATGPT_AUTH_DIR"] = str(accounts_dir.parent)
    env["CHATGPT_AUTH_GID"] = str(os.getegid())
    return subprocess.run(
        [sys.executable, str(INSTALL_EXPORT), str(export_path), account],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_service_vault_provisioning_uses_group_read_only_modes_and_private_backups(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir(mode=0o710)
    auth_dir = vault / "accounts"
    export_path = tmp_path / "export.json"
    _export_file(export_path)

    first = _run_install(export_path, "acct7", auth_dir)
    assert first.returncode == 0, first.stderr
    account_dir = auth_dir / "acct7"
    cookies = account_dir / "cookies.json"
    token = account_dir / "access_token.txt"

    assert stat.S_IMODE(auth_dir.stat().st_mode) == 0o750
    assert stat.S_IMODE(account_dir.stat().st_mode) == 0o750
    assert stat.S_IMODE(cookies.stat().st_mode) == 0o640
    assert stat.S_IMODE(token.stat().st_mode) == 0o640
    assert auth_dir.stat().st_gid == os.getegid()
    assert account_dir.stat().st_gid == os.getegid()
    assert cookies.stat().st_gid == os.getegid()
    assert token.stat().st_gid == os.getegid()
    assert stat.S_IMODE(vault.stat().st_mode) == 0o710

    _export_file(export_path, "second")
    second = _run_install(export_path, "acct7", auth_dir)
    assert second.returncode == 0, second.stderr

    backups = list(account_dir.glob("cred-backup-*"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o700
    assert stat.S_IMODE((backups[0] / "cookies.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((backups[0] / "access_token.txt").stat().st_mode) == 0o600


def test_service_vault_provisioning_refuses_symlink_credential_target(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir(mode=0o710)
    auth_dir = vault / "accounts"
    account_dir = auth_dir / "acct7"
    account_dir.mkdir(parents=True, mode=0o750)
    external = tmp_path / "external-secret.txt"
    external.write_text("must-not-change", encoding="utf-8")
    (account_dir / "cookies.json").symlink_to(external)

    export_path = tmp_path / "export.json"
    _export_file(export_path)
    result = _run_install(export_path, "acct7", auth_dir)

    assert result.returncode == 2
    assert "single-link regular file" in result.stdout
    assert external.read_text(encoding="utf-8") == "must-not-change"


def test_write_credential_rejects_hardlink_without_truncating_shared_inode(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("install_export", INSTALL_EXPORT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target = tmp_path / "credential.txt"
    alias = tmp_path / "credential-alias.txt"
    original = b"original-secret-bytes\x00with-binary-tail"
    target.write_bytes(original)
    os.link(target, alias)

    try:
        module.write_credential(str(target), "replacement", 0o600, os.getegid(), "")
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("hard-linked credential target was accepted")

    assert alias.read_bytes() == original
    assert target.read_bytes() == original


def test_write_credential_rejects_fifo_without_blocking(tmp_path):
    if not hasattr(os, "mkfifo") or not hasattr(os, "O_NONBLOCK"):
        import pytest
        pytest.skip("FIFO nodes are unavailable on this platform")
    import importlib.util

    spec = importlib.util.spec_from_file_location("install_export", INSTALL_EXPORT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fifo = tmp_path / "credential.fifo"
    os.mkfifo(fifo, 0o600)
    started = time.monotonic()
    try:
        module.write_credential(str(fifo), "must-not-write", 0o600, os.getegid(), "")
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("FIFO credential target was accepted")
    assert time.monotonic() - started < 1.0
    assert stat.S_ISFIFO(fifo.lstat().st_mode)


def test_write_credential_fails_closed_without_o_nonblock(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("install_export", INSTALL_EXPORT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target = tmp_path / "credential.json"
    with mock.patch.object(module.os, "O_NONBLOCK", None), mock.patch.object(
        module.os, "open"
    ) as open_file:
        try:
            module.write_credential(str(target), "secret", 0o600, os.getegid(), "")
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("credential write did not fail closed without O_NONBLOCK")
    open_file.assert_not_called()
    assert not target.exists()
