"""Theme A regressions: operator-disabled accounts and proxy pinning."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

import pytest

import scripts.chatgpt_send as cli
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.direct_client_pkg.common import SessionOpsError


def _write_fake_creds(root: str, accounts: list[str]) -> None:
    for acct in accounts:
        d = os.path.join(root, "accounts", acct)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "cookies.json"), "w", encoding="utf-8") as fh:
            json.dump([{"name": "__Secure-next-auth.session-token", "value": "tok", "domain": ".chatgpt.com"}], fh)
        with open(os.path.join(d, "access_token.txt"), "w", encoding="utf-8") as fh:
            fh.write("eyJhbGciOiJub25lIn0.test.sig")


def test_env_disabled_accounts_excluded_from_rotation_and_proxy_pool(monkeypatch, tmp_path):
    _write_fake_creds(str(tmp_path), [f"acct{i}" for i in range(1, 13)])
    rot_file = tmp_path / "account-rotation.json"
    rot_file.write_text(json.dumps({"order": [f"acct{i}" for i in range(1, 13)], "cursor": 0}), encoding="utf-8")

    monkeypatch.setattr(cli, "AUTH_BASE", str(tmp_path))
    monkeypatch.setattr(cli, "BASE", str(tmp_path))
    monkeypatch.setattr(cli, "ROTATION_FILE", str(rot_file))
    monkeypatch.setattr(cli, "ROTATION_PRIMARY", None)
    monkeypatch.setenv("SO_MCP_DISABLED_ACCOUNTS", "acct2,acct9,acct10,acct12")
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7916")
    monkeypatch.setattr(cli, "_tcp_alive", lambda host, port: True)
    cli._proxy_cooldown_reset()
    cli._invalidate_proxy_cache()

    primary = cli._rotation_primary()
    for revoked in ("acct2", "acct9", "acct10", "acct12"):
        assert revoked not in primary
    for healthy in ("acct5", "acct7", "acct8", "acct11"):
        assert healthy in primary

    st = cli.load_rotation()
    assert {"acct2", "acct9", "acct10", "acct12"}.issubset(set(st["operator_disabled"]))
    plan = cli.rotation_plan(st)
    for revoked in ("acct2", "acct9", "acct10", "acct12"):
        assert revoked not in plan

    # On-disk account-rotation.json must remain unmutated for clean rollback.
    on_disk = json.loads(rot_file.read_text(encoding="utf-8"))
    assert "operator_disabled" not in on_disk

    # Revoked accounts must not receive pooled proxies; healthy accounts keep fixed ports.
    for revoked in ("acct2", "acct9", "acct10", "acct12"):
        assert cli.resolve_proxy_info(account=revoked)["source"] != "env:CHATGPT_PROXY_PORT_POOL"
    assert cli.resolve_proxy_info(account="acct5")["url"] == "http://127.0.0.1:7905"
    assert cli.resolve_proxy_info(account="acct7")["url"] == "http://127.0.0.1:7907"
    assert cli.resolve_proxy_info(account="acct8")["url"] == "http://127.0.0.1:7908"
    assert cli.resolve_proxy_info(account="acct11")["url"] == "http://127.0.0.1:7911"

    # Disabled account ports (7902/7909/7910/7912) become available as reserve slots.
    cli._proxy_mark_cooldown("http://127.0.0.1:7905", reason="test")
    failover = cli.resolve_proxy_info(account="acct5")
    assert failover["source"] == "env:CHATGPT_PROXY_PORT_POOL"
    assert failover["url"] in {
        "http://127.0.0.1:7902",
        "http://127.0.0.1:7909",
        "http://127.0.0.1:7910",
        "http://127.0.0.1:7912",
        "http://127.0.0.1:7913",
        "http://127.0.0.1:7914",
        "http://127.0.0.1:7915",
        "http://127.0.0.1:7916",
    }


def test_env_disabled_accounts_fail_closed_on_malformed_entry(monkeypatch):
    monkeypatch.setenv("SO_MCP_DISABLED_ACCOUNTS", "acct2,invalid_acct")
    with pytest.raises(ValueError, match="invalid account identity") as exc_info:
        cli._env_disabled_accounts()
    assert "invalid_acct" not in str(exc_info.value)


def test_resolve_proxy_info_fails_closed_on_malformed_disabled_accounts(monkeypatch, tmp_path):
    _write_fake_creds(str(tmp_path), ["acct2", "acct5"])
    rot_file = tmp_path / "account-rotation.json"
    rot_file.write_text(json.dumps({"order": ["acct2", "acct5"], "cursor": 0}), encoding="utf-8")
    monkeypatch.setattr(cli, "AUTH_BASE", str(tmp_path))
    monkeypatch.setattr(cli, "BASE", str(tmp_path))
    monkeypatch.setattr(cli, "ROTATION_FILE", str(rot_file))
    monkeypatch.setattr(cli, "ROTATION_PRIMARY", None)
    monkeypatch.setenv("SO_MCP_DISABLED_ACCOUNTS", "acct2,secret_bad_token")
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7916")
    cli._invalidate_proxy_cache()
    with pytest.raises(ValueError, match="invalid account identity") as exc_info:
        cli.resolve_proxy_info(account="acct5")
    assert "secret_bad_token" not in str(exc_info.value)


def test_env_disabled_account_rejected_by_validate_and_send(monkeypatch, tmp_path):
    _write_fake_creds(str(tmp_path), ["acct5", "acct7", "acct10"])
    accounts_dir = tmp_path / "accounts"
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o700)
    client = ChatGPTDirectClient(
        tmp_path / "session-ops.sqlite3",
        repository_root=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        accounts_dir=accounts_dir,
        runtime_dir=runtime_dir,
    )
    client._jitter_fn = lambda lo, hi: lo
    try:
        with patch.dict(os.environ, {"SO_MCP_DISABLED_ACCOUNTS": "acct2,acct9,acct10,acct12"}):
            with patch.object(client._cli, "discover_configured_accounts", return_value=["acct5", "acct7", "acct10"]):
                active = client._active_accounts()
                assert "acct7" in active
                assert "acct10" not in active
                with pytest.raises(SessionOpsError) as ctx:
                    client._validate_create_account("acct10")
                assert ctx.value.code == "RESOURCE_EXHAUSTED"
                assert "operator-disabled" in str(ctx.value)
    finally:
        client.stop()


class TestDisabledAccountsFailClosed(unittest.TestCase):
    """unittest-discoverable regressions executed by CI's unittest discovery."""

    def test_malformed_disabled_accounts_env_aliases_fail_closed_without_echo(self):
        for env_key in ("SO_MCP_DISABLED_ACCOUNTS", "CHATGPT_DISABLED_ACCOUNTS"):
            with self.subTest(env_key=env_key), tempfile.TemporaryDirectory() as tmpdir:
                _write_fake_creds(tmpdir, ["acct2", "acct5"])
                rot_file = os.path.join(tmpdir, "account-rotation.json")
                with open(rot_file, "w", encoding="utf-8") as fh:
                    json.dump({"order": ["acct2", "acct5"], "cursor": 0}, fh)
                env_override = {
                    "SO_MCP_DISABLED_ACCOUNTS": "",
                    "CHATGPT_DISABLED_ACCOUNTS": "",
                    env_key: "acct2,secret_bad_token",
                    "CHATGPT_PROXY_PORT_POOL": "http://127.0.0.1:7901-7916",
                    "CHATGPT_ACCOUNT_PROXY_MAP": "",
                    "CHATGPT_PROXY": "http://127.0.0.1:7890",
                }
                with patch.dict(os.environ, env_override, clear=False), \
                        patch.object(cli, "AUTH_BASE", tmpdir), \
                        patch.object(cli, "BASE", tmpdir), \
                        patch.object(cli, "ROTATION_FILE", rot_file), \
                        patch.object(cli, "ROTATION_PRIMARY", None):
                    cli._invalidate_proxy_cache()
                    with self.assertRaisesRegex(ValueError, "invalid account identity") as cm1:
                        cli._env_disabled_accounts()
                    self.assertNotIn("secret_bad_token", str(cm1.exception))
                    with self.assertRaisesRegex(ValueError, "invalid account identity") as cm2:
                        cli.resolve_proxy_info(account="acct5")
                    self.assertNotIn("secret_bad_token", str(cm2.exception))
                    # No-pool global fallback path must also fail closed.
                    with patch.dict(os.environ, {"CHATGPT_PROXY_PORT_POOL": ""}, clear=False):
                        cli._invalidate_proxy_cache()
                        with self.assertRaisesRegex(ValueError, "invalid account identity") as cm3:
                            cli.resolve_proxy_info(account="acct5")
                        self.assertNotIn("secret_bad_token", str(cm3.exception))
                    # Account proxy map path must also fail closed.
                    with patch.dict(
                        os.environ,
                        {
                            "CHATGPT_PROXY_PORT_POOL": "",
                            "CHATGPT_ACCOUNT_PROXY_MAP": json.dumps({"acct5": "http://127.0.0.1:7905"}),
                        },
                        clear=False,
                    ):
                        cli._invalidate_proxy_cache()
                        with self.assertRaisesRegex(ValueError, "invalid account identity") as cm4:
                            cli.resolve_proxy_info(account="acct5")
                        self.assertNotIn("secret_bad_token", str(cm4.exception))
