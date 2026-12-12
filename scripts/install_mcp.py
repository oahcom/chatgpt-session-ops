#!/usr/bin/env python3
"""install_mcp.py — 给任意账号一键安装 远程MCP(RMC) / ChatGPT MCP(SO MCP) 连接器。

用法:
    python install_mcp.py <acctN>              # 装两个（RMC + SO MCP）
    python install_mcp.py <acctN> --rmc        # 只装远程 MCP
    python install_mcp.py <acctN> --so-mcp     # 只装 ChatGPT MCP

前置:
    Keycloak 口令: 环境变量 RMC_KC_PASS 优先；未设置则读脚本同目录 .kc-pass 文件（口令不写源码、不进参数）。
    Keycloak 用户名: 环境变量 RMC_KC_USER 优先，其次 .kc-user 文件，默认 owner。
    （注意 RMC 用 realm rmc、SO MCP 用 realm so-mcp；两侧同名账号可通用。）
    代理走 chatgpt_send.py 的统一出口（proxy.json / CHATGPT_PROXY）；
    Keycloak 表单登录固定直连（mcp.oachom0831.xyz 不走代理，2026-11-27 实测代理 TLS 会断）。

每个连接器的流程（references/mcp-oauth-connector-contract.md 实测契约）:
    1. 已装检查：list_accessible 里已有同 base_url 且 ACTIVE + actions>0 的 link → 跳过
    2. oauth_config 发现 → 创建（UI 同款 payload）
    3. 回读校验 supported_auth[0].type == "OAUTH"（200 本身不算数）；
       不符即删半成品并失败（fail-closed）
    4. links/oauth → Keycloak 表单登录(owner) → 回调落库（同一进程内连续完成，code 有时效）
    5. list_accessible 三项校验：link 存在 + auth_status=="ACTIVE" + actions 非空

任一步失败即停并打印原始响应；退出码 0=全部完成，2=失败。
"""
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chatgpt_send as cs  # noqa: E402

CB = "https://chatgpt.com/connector_platform_oauth_redirect"
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ALLOWED_HOSTS = {"chatgpt.com", "mcp.oachom0831.xyz"}
KEYCLOAK_HOST = "mcp.oachom0831.xyz"
TARGETS = {
    "--rmc": ("RMC", "https://mcp.oachom0831.xyz/mcp"),
    "--so-mcp": ("SO MCP", "https://mcp.oachom0831.xyz/so-mcp"),
}
_FORM_RE = re.compile(r'<form[^>]*action=["\']([^"\']+)["\'][^>]*>(.*?)</form>', re.S | re.I)
_API = "/backend-api/aip/connectors/"


def _side_file(name):
    try:
        with open(os.path.join(_SCRIPT_DIR, name), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def kc_user():
    return (
        os.environ.get("RMC_KC_USER")
        or _side_file(".kc-user")
        or "owner"
    )


def die(msg):
    print("ERROR: " + msg, flush=True)
    sys.exit(2)


def proxy_url():
    return os.environ.get("CHATGPT_PROXY") or getattr(cs, "PROXY", None) or "http://127.0.0.1:7000"


def hidden_fields(frag):
    out = {}
    for m in re.findall(r"<input[^>]*>", frag, re.I):
        n = re.search(r'name=["\']([^"\']+)', m)
        if n:
            v = re.search(r'value=["\']([^"\']*)', m)
            out[n.group(1)] = html.unescape(v.group(1)) if v else ""
    return out


def checked_url(url, expected_host=None):
    """Accept HTTPS URLs only on an exact, explicitly allowed hostname."""
    if not isinstance(url, str) or not url:
        raise ValueError("OAuth URL is empty or not a string")
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or host not in ALLOWED_HOSTS:
        raise ValueError("OAuth URL host/scheme rejected: %s://%s" % (parsed.scheme, host or "<empty>"))
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("OAuth URL has an invalid port") from exc
    if port not in (None, 443):
        raise ValueError("OAuth URL port is not allowed: %s" % port)
    if expected_host and host != expected_host:
        raise ValueError("OAuth URL must use host %s, got %s" % (expected_host, host))
    if parsed.username or parsed.password:
        raise ValueError("OAuth URL userinfo is forbidden")
    return url


def auth_error(text):
    value = (text or "").casefold()
    for needle, label in (
        ("invalid_scope", "invalid_scope"),
        ("invalid_client", "invalid_client"),
        ("unauthorized_client", "unauthorized_client"),
        ("account is not fully set up", "Account is not fully set up"),
        ("callback error", "callback error"),
        ("error=access_denied", "access_denied"),
    ):
        if needle in value:
            return label
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fail(msg, name, tag, cid=""):
    print(msg, flush=True)
    return name, "FAIL@" + tag, cid


def _conn_url(cid):
    return cs.API_BASE + _API + urllib.parse.quote(cid, safe="")


def _record_link(api, hdr, healthy, link):
    cid = link.get("connector_id")
    if not isinstance(cid, str) or not cid:
        return
    try:
        st, out = api.req("GET", _conn_url(cid), None, hdr)
    except Exception:
        return
    if st != 200:
        return
    d = json.loads(out)
    u = d.get("base_url") or ""
    cand = (cid, d.get("name"), link.get("auth_status"), len(link.get("actions") or []))
    if healthy.get(u) is None or (cand[2] == "ACTIVE" and cand[3] > 0):
        healthy[u] = cand


def _read_auth(api, hdr, cid):
    st, out = api.req("GET", _conn_url(cid), None, hdr)
    if st != 200:
        return st, out, {}, []
    try:
        data = json.loads(out)
        return st, out, data, [a.get("type") for a in (data.get("supported_auth") or [])]
    except (TypeError, ValueError, AttributeError):
        return st, out, {}, []


def _verify_conn(api, hdr, name, url, cid, conflict):
    st, body, data, auths = _read_auth(api, hdr, cid)
    if st != 200:
        lbl, tag = ("409 existing", "conflict_readback") if conflict else ("created", "create_readback")
        return None, _fail("%s connector read-back failed -> %s %s" % (lbl, st, body[:300]), name, tag, cid)
    bu = data.get("base_url")
    ok = bu == url and bool(auths) and auths[0] == "OAUTH"
    if conflict:
        if not ok:
            return None, _fail("409 existing connector mismatch: base_url=%r supported_auth=%s; refusing to claim" % (bu, auths), name, "conflict_mismatch", cid)
        print("409 existing connector verified: cid=%s base_url exact, OAUTH" % cid, flush=True)
        return cid, None
    print("created cid=%s readback_base_url=%s supported_auth=%s" % (cid, bu, auths), flush=True)
    if not ok:
        print("回读校验失败: base_url 或 supported_auth[0].type 不匹配，删除半成品", flush=True)
        api.req("DELETE", _conn_url(cid), None, hdr)
        return None, (name, "FAIL@auth_type", cid)
    return cid, None


def _ensure_conn(api, hdr, post, name, url):
    st, out = post(_API + "mcp/oauth_config", {"mcp_url": url})
    if st != 200:
        return None, _fail("oauth_config -> %s %s" % (st, out[:300]), name, "oauth_config")
    st, out = post(_API + "mcp", {"name": name, "description": "", "mcp_url": url, "logo_url": None, "auth_request": {"supported_auth": [json.loads(out)["oauth_config"]]}})
    if st == 409:
        cid = (json.loads(out).get("detail") or {}).get("existing_connector_id")
        if not cid:
            return None, _fail("create -> 409 but existing_connector_id missing: %s" % out[:300], name, "create_conflict")
        return _verify_conn(api, hdr, name, url, cid, True)
    if st != 200:
        return None, _fail("create -> %s %s" % (st, out[:300]), name, "create")
    parsed = json.loads(out)
    cid = (parsed.get("connector") or parsed).get("id")
    if not isinstance(cid, str) or not cid:
        return None, _fail("create response missing connector id", name, "create_id")
    return _verify_conn(api, hdr, name, url, cid, False)


def _open_retry(op, rq, cur_url):
    err = None
    for d in (None, 0.5, 1.0):
        if d is not None:
            time.sleep(d)
        try:
            with op.open(rq, timeout=90) as r:
                hdrs, st, raw, loc = r.getheaders(), r.status, r.read(), r.url
        except urllib.error.HTTPError as e:
            hdrs, st, raw, loc = e.headers.items(), e.code, e.read(), e.url
        except urllib.error.URLError as e:
            err = e
            continue
        return st, raw.decode("utf-8", "replace"), loc, [v for k, v in hdrs if k.lower() == "location"]
    return 0, "URLError: %s" % err.reason, cur_url, None


def _fetch(ops, u, m="GET", d=None):
    op_d, op_p, ua = ops
    up, u = urllib.parse, checked_url(u)
    for _ in range(10):
        op = op_p if up.urlparse(u).hostname.lower().rstrip(".") == "chatgpt.com" else op_d
        st_, page_, loc, redirs = _open_retry(op, urllib.request.Request(u, data=d, method=m, headers={"User-Agent": ua}), u)
        if not redirs or st_ not in (301, 302, 303, 307, 308):
            return st_, page_, loc
        nxt = up.urljoin(u, redirs[0])
        try:
            u = checked_url(nxt)
        except ValueError as exc:
            return 0, "redirect rejected: %s" % exc, nxt
        if st_ in (301, 302, 303):
            m, d = "GET", None
    return 0, "redirect loop", u


def _post_form(ops, cur, raw_act, fields, name, cid, act_lbl, err_lbl):
    up = urllib.parse
    try:
        action = checked_url(up.urljoin(cur, html.unescape(raw_act)), expected_host=KEYCLOAK_HOST)
    except ValueError as exc:
        return None, None, _fail("%s: %s" % (act_lbl, exc), name, "form_action", cid)
    _, page, cur = _fetch(ops, action, "POST", up.urlencode(fields).encode())
    diag = auth_error(page + "\n" + cur)
    if diag:
        return None, None, _fail("%s: %s" % (err_lbl, diag), name, diag, cid)
    return page, cur, None


def _followups(ops, page, cur, name, cid):
    for _ in range(3):
        m2 = _FORM_RE.search(page)
        if not m2 or "kc-form-login" in m2.group(0):
            break
        f2 = hidden_fields(m2.group(2))
        for b in re.findall(r'<input[^>]*type=["\']submit["\'][^>]*>', m2.group(2), re.I):
            n = re.search(r'name=["\']([^"\']+)', b)
            if n:
                f2.setdefault(n.group(1), "yes")
        page, cur, err = _post_form(ops, cur, m2.group(1), f2, name, cid, "Keycloak follow-up form action rejected", "Keycloak follow-up error")
        if err:
            return None, None, err
    return page, cur, None


def _kc_login(ops, rurl, name, cid, kc_u, kc_p):
    st, page, cur = _fetch(ops, rurl)
    diag = auth_error(page + "\n" + cur)
    if diag:
        return None, None, _fail("Keycloak/OAuth error: %s" % diag, name, diag, cid)
    if st == 0 and page.startswith("redirect rejected:"):
        return None, None, _fail("OAuth redirect rejected: %s" % page, name, "redirect_host", cid)
    m = _FORM_RE.search(page)
    if not m:
        return None, None, _fail("Keycloak 表单未找到 (HTTP %s) final_url=%s 页面开头: %s" % (st, cur[:160], re.sub(r'\s+', ' ', page)[:400]), name, "kc_form", cid)
    f = hidden_fields(m.group(2))
    f["username"], f["password"] = kc_u, kc_p
    page, cur, err = _post_form(ops, cur, m.group(1), f, name, cid, "Keycloak form action rejected", "Keycloak login error")
    return (None, None, err) if err else _followups(ops, page, cur, name, cid)


def _run_oauth(post, name, cid, kc_u, kc_p):
    st, out = post(_API + "links/oauth", {"connector_id": cid, "name": "Primary", "callback_url": CB})
    if st != 200:
        return None, _fail("links/oauth -> %s %s" % (st, out[:300]), name, "links_oauth", cid)
    rurl = json.loads(out)["redirect_url"]
    print("redirect_url: %s" % rurl[:160], flush=True)
    try:
        checked_url(rurl)
    except ValueError as exc:
        return None, _fail("OAuth redirect URL rejected: %s" % exc, name, "redirect_host", cid)
    cj, ur, px = http.cookiejar.CookieJar(), urllib.request, proxy_url()
    ops = (ur.build_opener(_NoRedirect, ur.HTTPCookieProcessor(cj)),
           ur.build_opener(_NoRedirect, ur.ProxyHandler({"http": px, "https": px}), ur.HTTPCookieProcessor(cj)),
           getattr(cs, "UA", "Mozilla/5.0"))
    page, cur, err = _kc_login(ops, rurl, name, cid, kc_u, kc_p)
    if err:
        return None, err
    if not urllib.parse.parse_qs(urllib.parse.urlparse(cur).query).get("code"):
        d = auth_error(page + "\n" + cur)
        return None, _fail("OAuth 回跳未拿到 code%s，最终 URL: %s" % (" (%s)" % d if d else "", cur[:120]), name, "kc_login", cid)
    return cur, None


def _verify_link(post, name, cid, cur):
    st, out = post(_API + "links/oauth/callback", {"full_redirect_url": cur})
    print("callback -> %s" % st, flush=True)
    if st != 200:
        d = auth_error(out)
        return _fail("callback -> %s %s%s" % (st, "(%s) " % d if d else "", out[:300]), name, "callback" + ("_" + d if d else ""), cid)
    st, out = post(_API + "links/list_accessible", {"principals": []})
    ok = next((len(l.get("actions") or []) for l in (json.loads(out).get("links", []) if st == 200 else ())
               if l.get("connector_id") == cid and l.get("auth_status") == "ACTIVE" and (l.get("actions") or [])), None)
    if ok:
        print("OK 通了: cid=%s auth_status=ACTIVE actions=%d" % (cid, ok), flush=True)
        return name, "OK(%d tools)" % ok, cid
    return _fail("校验未过: link 非 ACTIVE 或 actions 为空", name, "verify", cid)


def _parse_cli():
    if len(sys.argv) < 2 or not sys.argv[1].startswith("acct"):
        die("usage: python install_mcp.py <acctN> [--rmc] [--so-mcp]")
    return sys.argv[1], [a for a in sys.argv[2:] if a in TARGETS] or list(TARGETS)


def _install_one(api, hdr, post, name, url, kc_u, kc_p):
    cid, err = _ensure_conn(api, hdr, post, name, url)
    if err:
        return err
    cur, err = _run_oauth(post, name, cid, kc_u, kc_p)
    return err if err else _verify_link(post, name, cid, cur)


def main():
    acct, flags = _parse_cli()
    api = cs.ChatGPTAPI(account=acct)
    api.warm_cookies()
    tok, proof = api.requirements()
    hdr = {}
    if tok:
        hdr["OpenAI-Sentinel-Chat-Requirements-Token"] = tok
    if proof:
        hdr["OpenAI-Sentinel-Proof-Token"] = proof

    def post(path, obj):
        return api.req("POST", cs.API_BASE + path, obj, hdr)

    # ---- 0. 现状盘点（已装检查 + 输出对照）----
    st, out = post("/backend-api/aip/connectors/links/list_accessible", {"principals": []})
    if st != 200:
        die("list_accessible -> %s %s" % (st, out[:200]))
    links = json.loads(out).get("links", [])
    healthy = {}
    for l in links:
        _record_link(api, hdr, healthy, l)

    results = []
    for flag in flags:
        try:
            label, url = TARGETS[flag]
            name = "%s %s" % (label, acct)
            print("\n=== [%s] %s -> %s ===" % (acct, name, url), flush=True)
            hit = healthy.get(url)
            if hit and hit[2] == "ACTIVE" and hit[3] > 0:
                print("SKIP 已装且健康: cid=%s name=%s actions=%d" % (hit[0], hit[1], hit[3]), flush=True)
                results.append((name, "SKIP", hit[0]))
                continue

            # Credentials are needed only when an OAuth login is actually required.
            # Healthy existing links must be skippable without Keycloak secrets.
            kc_pass = os.environ.get("RMC_KC_PASS") or _side_file(".kc-pass")
            if not kc_pass:
                print("Keycloak 口令未找到；该目标需要新授权，跳过安装", flush=True)
                results.append((name, "FAIL@credentials", ""))
                continue
            kc_user_name = kc_user()
            print("Keycloak 用户: %s" % kc_user_name, flush=True)

            results.append(_install_one(api, hdr, post, name, url, kc_user_name, kc_pass))

        except Exception as exc:
            print("目标处理发生未预期异常: %s" % exc, flush=True)
            results.append((name, "FAIL@unexpected", ""))

    print("\n==== %s 汇总 ====" % acct)
    for n, r, cid in results:
        print("  %-12s %-18s %s" % (n, r, cid))
    sys.exit(0 if all(r.startswith(("OK", "SKIP")) for _, r, _ in results) else 2)


if __name__ == "__main__":
    main()
