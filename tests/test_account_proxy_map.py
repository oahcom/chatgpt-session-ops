import json
from concurrent.futures import ThreadPoolExecutor

import pytest

import scripts.chatgpt_send as m


@pytest.fixture(autouse=True)
def clean_proxy_state(monkeypatch):
    monkeypatch.delenv("CHATGPT_PROXY", raising=False)
    monkeypatch.delenv("CHATGPT_ACCOUNT_PROXY_MAP", raising=False)
    monkeypatch.delenv("CHATGPT_PROXY_PORT_POOL", raising=False)
    m._proxy_cooldown_reset()
    m._invalidate_proxy_cache()
    yield
    m._proxy_cooldown_reset()
    m._invalidate_proxy_cache()


def _pool_accounts(monkeypatch, accounts, disabled=(), unavailable=()):
    monkeypatch.setattr(m, "_rotation_primary", lambda: list(accounts))
    monkeypatch.setattr(m, "load_rotation", lambda: {
        "operator_disabled": list(disabled),
        "unavailable": {
            a: {"epoch": m.time.time(), "ttl": 3600}
            for a in unavailable
        },
    })


def test_pool_assigns_distinct_ports_in_account_order(monkeypatch):
    _pool_accounts(monkeypatch, ["acct3", "acct1", "acct2"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7903")
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: True)
    got = [m.resolve_proxy_info(account=a)["url"]
           for a in ("acct1", "acct2", "acct3")]
    assert got == ["http://127.0.0.1:7901", "http://127.0.0.1:7902",
                   "http://127.0.0.1:7903"]


def test_pool_skips_disabled_and_unavailable_accounts(monkeypatch):
    _pool_accounts(monkeypatch, ["acct1", "acct2", "acct3", "acct4"],
                   disabled=["acct1"], unavailable=["acct2"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7902")
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: True)
    assert m.resolve_proxy_info(account="acct3")["url"].endswith(":7901")
    assert m.resolve_proxy_info(account="acct4")["url"].endswith(":7902")
    assert m.resolve_proxy_info(account="acct1")["source"] != "env:CHATGPT_PROXY_PORT_POOL"


def test_pool_compresses_accounts_over_usable_ports(monkeypatch):
    _pool_accounts(monkeypatch, ["acct1", "acct2", "acct3", "acct4"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7904")
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: port in (7901, 7903))
    got = [m.resolve_proxy_info(account=a)["url"]
           for a in ("acct1", "acct2", "acct3", "acct4")]
    assert got == ["http://127.0.0.1:7901", "http://127.0.0.1:7903",
                   "http://127.0.0.1:7903", "http://127.0.0.1:7901"]


def test_pool_all_down_falls_back_to_global(monkeypatch):
    _pool_accounts(monkeypatch, ["acct1"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7902")
    monkeypatch.setenv("CHATGPT_PROXY", "http://global.example:8080")
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: False)
    assert m.resolve_proxy_info(account="acct1")["url"] == "http://global.example:8080"


def test_explicit_map_overrides_pool(monkeypatch):
    _pool_accounts(monkeypatch, ["acct1"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7902")
    monkeypatch.setenv("CHATGPT_ACCOUNT_PROXY_MAP",
                       json.dumps({"acct1": "socks5h://127.0.0.1:9001"}))
    monkeypatch.setattr(m, "_tcp_alive", lambda *args: pytest.fail("pool probe called"))
    assert m.resolve_proxy_info(account="acct1")["url"] == "socks5h://127.0.0.1:9001"


@pytest.mark.parametrize("account,map_key", [
    ("default", "acct1"),
    ("acct1", "default"),
])
def test_account_map_alias_precedes_pool_without_probe(monkeypatch, account, map_key):
    monkeypatch.setenv("CHATGPT_ACCOUNT_PROXY_MAP",
                       json.dumps({map_key: "http://mapped.example:8080"}))
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7901")
    monkeypatch.setattr(m, "_tcp_alive",
                        lambda *a: pytest.fail("pool probe called"))
    info = m.resolve_proxy_info(account=account)
    assert info["url"] == "http://mapped.example:8080"
    assert info["source"] == "env:CHATGPT_ACCOUNT_PROXY_MAP"


def test_invalid_pool_fails_closed_without_echoing_config(monkeypatch, capsys):
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://user:secret@host:99999-1")
    with pytest.raises(SystemExit) as exc:
        m.resolve_proxy_info(account="acct1")
    assert exc.value.code == 3
    assert "secret" not in capsys.readouterr().err


@pytest.mark.parametrize("pool", [
    "http://user@host:8000-8001",
    "http://host name:8000-8001",
    "http://[::::]:8000-8001",
])
def test_invalid_pool_host_fails_closed(monkeypatch, pool):
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", pool)
    with pytest.raises(SystemExit) as exc:
        m.resolve_proxy_info(account="acct1")
    assert exc.value.code == 3


def test_pool_probe_cache_ttl_and_refresh(monkeypatch):
    _pool_accounts(monkeypatch, ["acct1"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7901")
    calls = []
    monkeypatch.setattr(m, "_tcp_alive", lambda *args: calls.append(args) or True)
    m.resolve_proxy_info(account="acct1")
    m.resolve_proxy_info(account="acct1")
    assert len(calls) == 1
    m.resolve_proxy_info(refresh=True, account="acct1")
    assert len(calls) == 2
    m._invalidate_proxy_cache()
    m.resolve_proxy_info(account="acct1")
    assert len(calls) == 3


def test_pool_probe_checks_ttl_with_fresh_clock_inside_port_lock(monkeypatch):
    key = ("http", "127.0.0.1", 7901)
    m._POOL_PROBE_CACHE[key] = (2.0, True)
    ticks = iter((0.0, 3.0, 3.1))
    monkeypatch.setattr(m._proxy_time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(m, "_proxy_cooldown_remaining", lambda *a: 0)
    calls = []
    monkeypatch.setattr(m, "_tcp_alive",
                        lambda h, p: calls.append((h, p)) or True)
    assert m._usable_pool_ports("http", "127.0.0.1", [7901]) == [
        "http://127.0.0.1:7901"
    ]
    assert calls == [("127.0.0.1", 7901)]


def test_pool_probe_does_not_cache_result_after_invalidation(monkeypatch):
    key = ("http", "127.0.0.1", 7901)
    def probe(host, port):
        m._invalidate_proxy_cache()
        return True
    monkeypatch.setattr(m, "_tcp_alive", probe)
    assert m._usable_pool_ports("http", "127.0.0.1", [7901]) == [
        "http://127.0.0.1:7901"
    ]
    assert key not in m._POOL_PROBE_CACHE


def test_concurrent_pool_resolution_shares_probe_cache(monkeypatch):
    _pool_accounts(monkeypatch, [f"acct{i}" for i in range(1, 11)])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7910")
    calls = []
    monkeypatch.setattr(m, "_tcp_alive", lambda h, p: calls.append(p) or True)
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(
            lambda i: m.resolve_proxy_info(account=f"acct{i}")["url"],
            range(1, 11),
        ))
    assert len(set(results)) == 10
    assert len(calls) == 10


def test_repair_proxy_keeps_account_and_avoids_cooled_pool_port(monkeypatch):
    _pool_accounts(monkeypatch, ["acct1", "acct2"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7902")
    monkeypatch.setattr(m, "_tcp_alive", lambda h, p: True)
    monkeypatch.setattr(m, "build_opener_for", lambda *a: ("opener", a[0]))
    api = object.__new__(m.ChatGPTAPI)
    api.account = "acct1"
    api.proxy = "http://127.0.0.1:7901"
    result = api.repair_proxy()
    assert api.account == "acct1"
    assert result == "http://127.0.0.1:7902"


def test_pool_ipv6_and_default_alias(monkeypatch):
    _pool_accounts(monkeypatch, ["acct1"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://[::1]:7901-7901")
    seen = []
    monkeypatch.setattr(m, "_tcp_alive", lambda h, p: seen.append((h, p)) or True)
    assert m.resolve_proxy_info(account="default")["url"] == "http://[::1]:7901"
    assert seen == [("::1", 7901)]


def test_pool_none_account_validates_then_uses_global(monkeypatch):
    monkeypatch.setenv("CHATGPT_PROXY", "http://global.example:8080")
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "bad")
    with pytest.raises(SystemExit) as exc:
        m.resolve_proxy_info(account=None)
    assert exc.value.code == 3
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7901")
    assert m.resolve_proxy_info(account=None)["url"] == "http://global.example:8080"


@pytest.mark.parametrize("pool", [
    "http://127.0.0.1:7910-7901", "http://127.0.0.1:0-1",
    "http://127.0.0.1:65535-65536", "http://127.0.0.1:7000-7300",
])
def test_pool_rejects_invalid_port_ranges(monkeypatch, pool):
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", pool)
    with pytest.raises(SystemExit) as exc:
        m.resolve_proxy_info(account=None)
    assert exc.value.code == 3


def test_pool_rotation_failure_falls_back_global(monkeypatch):
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7901")
    monkeypatch.setenv("CHATGPT_PROXY", "http://global.example:8080")
    monkeypatch.setattr(m, "load_rotation", lambda: (_ for _ in ()).throw(RuntimeError()))
    assert m.resolve_proxy_info(account="acct1")["url"] == "http://global.example:8080"


def test_repair_proxy_all_pool_ports_cooled_uses_global(monkeypatch):
    _pool_accounts(monkeypatch, ["acct1"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7902")
    monkeypatch.setenv("CHATGPT_PROXY", "http://global.example:8080")
    monkeypatch.setattr(m, "_tcp_alive", lambda *a: True)
    monkeypatch.setattr(m, "build_opener_for", lambda *a: ("opener", a[0]))
    for port in (7901, 7902):
        m._proxy_mark_cooldown("http://127.0.0.1:%d" % port)
    api = object.__new__(m.ChatGPTAPI)
    api.account, api.proxy = "acct1", "http://127.0.0.1:7901"
    assert api.repair_proxy() == "http://global.example:8080"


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


@pytest.mark.parametrize("mode", ["unavailable", "disabled"])
def test_pool_fixed_acct_mapping_no_drift_when_acct2_inactive(monkeypatch, mode):
    all_accounts = [f"acct{i}" for i in range(1, 13)]
    kwargs = {"unavailable": ["acct2"]} if mode == "unavailable" else {"disabled": ["acct2"]}
    _pool_accounts(monkeypatch, all_accounts, **kwargs)
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7916")
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: True)

    assert m.resolve_proxy_info(account="acct1")["url"] == "http://127.0.0.1:7901"
    acct2_info = m.resolve_proxy_info(account="acct2")
    if mode == "disabled":
        assert acct2_info["source"] != "env:CHATGPT_PROXY_PORT_POOL"
    else:
        # Temporarily unavailable (429-cooled) accounts stay pinned to their
        # dedicated port so in-flight harvest/read calls do not collapse onto
        # the shared global proxy.
        assert acct2_info["source"] == "env:CHATGPT_PROXY_PORT_POOL"
        assert acct2_info["url"] == "http://127.0.0.1:7902"
    for i in range(3, 13):
        info = m.resolve_proxy_info(account=f"acct{i}")
        assert info["source"] == "env:CHATGPT_PROXY_PORT_POOL"
        assert info["url"] == f"http://127.0.0.1:{7900 + i}"


def test_pool_failover_prefers_reserve_slots_before_other_accounts(monkeypatch):
    all_accounts = [f"acct{i}" for i in range(1, 13)]
    _pool_accounts(monkeypatch, all_accounts)
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7916")
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: True)

    m._proxy_mark_cooldown("http://127.0.0.1:7910", reason="test cooldown")
    reserve_urls = {f"http://127.0.0.1:{p}" for p in range(7913, 7917)}

    acct10_info = m.resolve_proxy_info(account="acct10")
    acct11_info = m.resolve_proxy_info(account="acct11")
    assert acct10_info["source"] == "env:CHATGPT_PROXY_PORT_POOL"
    assert acct10_info["url"] in reserve_urls
    assert acct10_info["url"] != "http://127.0.0.1:7911"
    assert acct11_info["url"] == "http://127.0.0.1:7911"

    # Second cooled account should also land in reserve slots without colliding with acct10.
    m._proxy_mark_cooldown("http://127.0.0.1:7911", reason="test cooldown 2")
    acct11_failover = m.resolve_proxy_info(account="acct11")
    assert acct11_failover["url"] in reserve_urls
    assert acct11_failover["url"] != acct10_info["url"]


def test_pool_failover_prefers_reserve_slots_on_tcp_down(monkeypatch):
    all_accounts = [f"acct{i}" for i in range(1, 13)]
    _pool_accounts(monkeypatch, all_accounts)
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7916")
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: port != 7910)

    reserve_urls = {f"http://127.0.0.1:{p}" for p in range(7913, 7917)}
    acct10_info = m.resolve_proxy_info(account="acct10")
    assert acct10_info["source"] == "env:CHATGPT_PROXY_PORT_POOL"
    assert acct10_info["url"] in reserve_urls
    assert m.resolve_proxy_info(account="acct11")["url"] == "http://127.0.0.1:7911"


def test_pool_failover_reuses_other_ports_when_all_reserves_cooled(monkeypatch):
    all_accounts = [f"acct{i}" for i in range(1, 13)]
    _pool_accounts(monkeypatch, all_accounts)
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7916")
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: True)

    for port in (7910, 7913, 7914, 7915, 7916):
        m._proxy_mark_cooldown(f"http://127.0.0.1:{port}", reason="test cooldown")

    acct10_info = m.resolve_proxy_info(account="acct10")
    acct11_info = m.resolve_proxy_info(account="acct11")
    assert acct10_info["source"] == "env:CHATGPT_PROXY_PORT_POOL"
    assert acct10_info["url"] == "http://127.0.0.1:7911"
    assert acct11_info["url"] == "http://127.0.0.1:7911"


def test_pool_failover_reuses_other_ports_when_all_reserves_tcp_down(monkeypatch):
    all_accounts = [f"acct{i}" for i in range(1, 13)]
    _pool_accounts(monkeypatch, all_accounts)
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7916")
    down_ports = {7910, 7913, 7914, 7915, 7916}
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: port not in down_ports)

    acct10_info = m.resolve_proxy_info(account="acct10")
    assert acct10_info["source"] == "env:CHATGPT_PROXY_PORT_POOL"
    assert acct10_info["url"] == "http://127.0.0.1:7911"


def test_pool_non_acctn_account_remains_compatible(monkeypatch):
    _pool_accounts(monkeypatch, ["acct1", "nologin"])
    monkeypatch.setenv("CHATGPT_PROXY_PORT_POOL", "http://127.0.0.1:7901-7903")
    monkeypatch.setattr(m, "_tcp_alive", lambda host, port: True)

    assert m.resolve_proxy_info(account="acct1")["url"] == "http://127.0.0.1:7901"
    info = m.resolve_proxy_info(account="nologin")
    assert info["source"] == "env:CHATGPT_PROXY_PORT_POOL"
    assert info["url"] == "http://127.0.0.1:7902"
