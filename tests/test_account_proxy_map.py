import json
from concurrent.futures import ThreadPoolExecutor

import pytest

import scripts.chatgpt_send as m


@pytest.fixture(autouse=True)
def clean_proxy_state(monkeypatch):
    monkeypatch.delenv("CHATGPT_PROXY", raising=False)
    monkeypatch.delenv("CHATGPT_ACCOUNT_PROXY_MAP", raising=False)
    m._invalidate_proxy_cache()
    yield
    m._invalidate_proxy_cache()


def test_account_proxy_map_selects_account(monkeypatch):
    monkeypatch.setenv("CHATGPT_PROXY", "http://global.example:8080")
    monkeypatch.setenv(
        "CHATGPT_ACCOUNT_PROXY_MAP",
        json.dumps({
            "acct1": "http://acct1.example:8081",
            "acct2": "http://acct2.example:8082",
        }),
    )

    info = m.resolve_proxy_info(refresh=True, account="acct1")

    assert info["url"] == "http://acct1.example:8081"
    assert info["source"] == "env:CHATGPT_ACCOUNT_PROXY_MAP"
    assert info["_multi_proxy"] is False


def test_account_proxy_map_falls_back_to_global(monkeypatch):
    monkeypatch.setenv("CHATGPT_PROXY", "http://global.example:8080")
    monkeypatch.setenv(
        "CHATGPT_ACCOUNT_PROXY_MAP",
        json.dumps({"acct1": "http://acct1.example:8081"}),
    )

    info = m.resolve_proxy_info(refresh=True, account="acct2")

    assert info["url"] == "http://global.example:8080"


@pytest.mark.parametrize(
    "raw",
    ["{bad", "[]"],
)
def test_invalid_account_proxy_map_json_exits_three(monkeypatch, raw):
    monkeypatch.setenv("CHATGPT_ACCOUNT_PROXY_MAP", raw)

    with pytest.raises(SystemExit) as exc:
        m.resolve_proxy_info(refresh=True, account="acct1")

    assert exc.value.code == 3


@pytest.mark.parametrize(
    "mapping",
    [
        {"acct1": ""},
        {"acct1": "   "},
        {"acct1": "acct1.example:8080"},
        {"acct1": None},
        {"acct1": 123},
        {"acct1": "http://valid.example:8080", "acct2": ""},
    ],
)
def test_invalid_account_proxy_map_fails_closed(monkeypatch, mapping, capsys):
    monkeypatch.setenv(
        "CHATGPT_ACCOUNT_PROXY_MAP",
        json.dumps(mapping),
    )

    with pytest.raises(SystemExit) as exc:
        m.resolve_proxy_info(refresh=True, account="acct1")

    assert exc.value.code == 3
    assert "valid.example" not in capsys.readouterr().err


def test_require_proxy_uses_account_map(monkeypatch):
    monkeypatch.setenv("CHATGPT_PROXY", "http://global.example:8080")
    monkeypatch.setenv(
        "CHATGPT_ACCOUNT_PROXY_MAP",
        json.dumps({"acct1": "http://acct1.example:8081"}),
    )

    proxy = m.require_proxy(refresh=True, account="acct1")

    assert proxy == "http://acct1.example:8081"


def test_repair_proxy_without_account(monkeypatch):
    calls = []

    def resolve_proxy_info(refresh=False, account=None):
        calls.append(account)
        return {"url": "http://global.example:8080"}

    monkeypatch.setattr(m, "resolve_proxy_info", resolve_proxy_info)
    monkeypatch.setattr(
        m, "build_opener_for", lambda *args: ("opener", args[0])
    )

    api = object.__new__(m.ChatGPTAPI)
    api.proxy = ""

    result = api.repair_proxy()

    assert calls == [None]
    assert result == "http://global.example:8080"
    assert api.proxy == "http://global.example:8080"


def test_repair_proxy_keeps_account(monkeypatch):
    global_proxy = "http://global.example:8080"
    account_proxy = "http://acct1.example:8081"

    monkeypatch.setenv("CHATGPT_PROXY", global_proxy)
    monkeypatch.setenv(
        "CHATGPT_ACCOUNT_PROXY_MAP",
        json.dumps({"acct1": account_proxy}),
    )

    real_resolve_proxy_info = m.resolve_proxy_info
    calls = []

    def recording_resolve_proxy_info(refresh=False, account=None):
        calls.append(account)
        return real_resolve_proxy_info(
            refresh=refresh,
            account=account,
        )

    monkeypatch.setattr(
        m, "resolve_proxy_info", recording_resolve_proxy_info
    )
    monkeypatch.setattr(
        m, "build_opener_for", lambda *args: ("opener", args[0])
    )

    api = object.__new__(m.ChatGPTAPI)
    api.account = "acct1"
    api.proxy = ""

    result = api.repair_proxy()

    assert calls == ["acct1"]
    assert result == account_proxy
    assert api.proxy == account_proxy


def test_concurrent_account_proxy_isolation(monkeypatch):
    accounts = {
        f"acct{i}": f"http://127.0.0.1:{8100 + i}"
        for i in range(1, 11)
    }
    monkeypatch.setenv(
        "CHATGPT_ACCOUNT_PROXY_MAP",
        json.dumps(accounts),
    )

    def resolve(account):
        return m.resolve_proxy_info(
            refresh=False,
            account=account,
        )["url"]

    with ThreadPoolExecutor(max_workers=10) as executor:
        results = list(executor.map(resolve, accounts))

    assert results == list(accounts.values())
    assert len(set(results)) == 10
