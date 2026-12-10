# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

import sqlite3

def _persist_cli_submit_cooldown(store, account, cooldown_seconds):
    """Persist explicit CLI 429 cooldown in the shared submit-only namespace."""
    if store is None or not account:
        return False
    try:
        deadline = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            time.gmtime(time.time() + max(5.0, min(float(cooldown_seconds), 3600.0))),
        )
        conn = (
            store._connect()
            if callable(getattr(store, "_connect", None))
            else sqlite3.connect(os.fspath(store))
        )
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS chatgpt_submit_account_cooldowns (
                    account TEXT PRIMARY KEY,
                    cooldown_until TEXT,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                INSERT INTO chatgpt_submit_account_cooldowns(
                    account, cooldown_until, updated_at
                ) VALUES(?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET
                    cooldown_until=CASE
                        WHEN chatgpt_submit_account_cooldowns.cooldown_until IS NULL
                          OR chatgpt_submit_account_cooldowns.cooldown_until < excluded.cooldown_until
                        THEN excluded.cooldown_until
                        ELSE chatgpt_submit_account_cooldowns.cooldown_until
                    END,
                    updated_at=excluded.updated_at
            """, (account, deadline, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:
        print(
            "CRITICAL: explicit CLI HTTP 429 submit cooldown persistence failed: %s" % type(exc).__name__,
            file=sys.stderr, flush=True,
        )
        return False


def main():
    """CLI 入口：投递超时是**进程级**配置，跑完必须还原。

    为什么要还原：同进程内的库调用（以及测试）不该被一次 CLI 调用留下的 600s 影响——
    A16 的分档（非思考 420 / 思考 1800）在库调用路径上必须原样成立。
    """
    prev_timeout, prev_source = SEND_TIMEOUT, SEND_TIMEOUT_SOURCE
    try:
        return _main_impl()
    finally:
        globals()["SEND_TIMEOUT"] = prev_timeout
        globals()["SEND_TIMEOUT_SOURCE"] = prev_source
def _main_impl():
    global SEND_TIMEOUT, SEND_TIMEOUT_SOURCE   # CLI 解析结果（用完由 main 还原）
    args = sys.argv[1:]
    thinking_flag = "--thinking" in args
    if thinking_flag:
        args = [a for a in args if a != "--thinking"]

    # D10：可信 WorkItem 发送参数。只摘出明确支持的旗标；
    # 其他未知旗标保留在 args 中，由原有参数数量/命令校验拒绝。
    work_item_options = {}
    work_item_flags = {
        "--work-item": "work_item_id",
        "--principal": "principal_id",
        "--tenant": "tenant_id",
        "--db": "database_path",
    }
    parsed_args = []
    i = 0
    while i < len(args):
        flag = args[i]
        if flag not in work_item_flags:
            parsed_args.append(flag)
            i += 1
            continue
        key = work_item_flags[flag]
        if key in work_item_options or i + 1 >= len(args):
            print(
                json.dumps(
                    {"result": "error", "error": "invalid or duplicate %s" % flag},
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 2
        value = args[i + 1]
        if not value or value.startswith("--"):
            print(
                json.dumps(
                    {"result": "error", "error": "%s requires a value" % flag},
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 2
        work_item_options[key] = value
        i += 2
    args = parsed_args

    # ---- 投递超时：命令行 > 环境变量 > --thinking 分档 ----
    # 位置不固定（`--timeout 600` 可以在任何地方），必须先摘出，否则会被
    # `<conv_id> <prompt_file>` 的 `len(args) != 2` 位置校验当成第三个位置参数干掉。
    try:
        timeout_raw, args = _extract_timeout_flag(args)
    except ValueError as e:
        print("ERROR: %s" % e, flush=True)
        return 2
    if timeout_raw is not None:
        cli_timeout = _parse_timeout(timeout_raw)
        if cli_timeout is None:
            print("ERROR: --timeout 需要正整数秒（收到 %r）" % (timeout_raw,), flush=True)
            return 2
        SEND_TIMEOUT, SEND_TIMEOUT_SOURCE = cli_timeout, "cli"
    elif SEND_TIMEOUT is not None:
        # 环境变量是显式配置：只补来源标签，值早就在 import 时解析好了。
        SEND_TIMEOUT_SOURCE = "env"
    else:
        # **没有显式配置就保持 None**，让 _send_prompt_impl 按 --thinking 分档
        # （非思考 420s / 思考 1800s）。旧版在这里无条件写 DEFAULT_SEND_TIMEOUT=600，
        # 等于把 1800s 分档在唯一可被操作者触达的 CLI 路径上打死（DEF-ops-04）：
        # `--thinking` 拿到的是 600s，日志里只看得到 source=default。
        SEND_TIMEOUT_SOURCE = ""

    work_item_id = work_item_options.get("work_item_id")
    if work_item_id is None and any(
        key in work_item_options
        for key in ("principal_id", "tenant_id", "database_path")
    ):
        print(
            json.dumps(
                {
                    "result": "error",
                    "error": "--principal, --tenant and --db require --work-item",
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 2

    account, explicit_account = "default", False
    if args and args[0] in ("--help", "-h"):
        print(__doc__)
        return 0
    if work_item_id is not None:
        print(
            json.dumps(
                {
                    "result": "error",
                    "code": "WORK_ITEM_SUBMIT_DISABLED",
                    "error": (
                        "direct CLI WorkItem sends are disabled; use the in-process "
                        "SO MCP submit path after verified evidence and atomic finalization are enabled"
                    ),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 2
    # --account 先摘出来：否则 `--account acct1 --owner/--anon-xxx` 会被当成位置参数
    if len(args) >= 2 and args[0] == "--account":
        account, explicit_account = args[1], True
        args = args[2:]
        if not args:
            print(__doc__)
            return 1
    # ---- 投递日志判定（纯本地，不触网；CB-B8 的机读版）----
    _local_rc = _dispatch_cli_local_commands(args, thinking_flag, account, explicit_account)
    if _local_rc is not None:
        return _local_rc
    if not args:
        print(__doc__)
        return 1

    def build(name):
        try:
            return ChatGPTAPI(account=name)
        except (ValueError, OSError, json.JSONDecodeError) as e:
            print("FAIL: account auth unavailable: %s" % e, flush=True)
            return None


    # D10a/D10b: local CLI operator authority is not IdP authentication.
    # Establish the B-side worktree identity before importing src.session_ops.
    work_item_store = None
    work_item_principal = None

    if work_item_id is not None:
        try:
            trusted_root = require_trusted_worktree_root()
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "result": "error",
                        "error": "untrusted WorkItem execution environment: %s"
                        % exc,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 2

        # require_trusted_worktree_root() has inserted this exact root at
        # sys.path[0]. No import from the script directory or current
        # working directory is used as a trust decision.
        from src.session_ops.authority import (
            DenyAllPrincipalDirectory,
            Principal,
            SecureWorkItemStore,
            validate_work_item_id,
        )

        principal_id = (
            work_item_options.get("principal_id")
            or os.environ.get("SO_MCP_PRINCIPAL")
        )
        tenant_id = (
            work_item_options.get("tenant_id")
            or os.environ.get("SO_MCP_TENANT")
        )
        database_path = (
            work_item_options.get("database_path")
            or os.environ.get("SO_MCP_DB")
        )

        if not principal_id or not tenant_id or not database_path:
            print(
                json.dumps(
                    {
                        "result": "error",
                        "error": (
                            "--work-item requires --principal/ SO_MCP_PRINCIPAL, "
                            "--tenant/ SO_MCP_TENANT and --db/ SO_MCP_DB"
                        ),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 2

        if database_path == ":memory:":
            print(
                json.dumps(
                    {
                        "result": "error",
                        "error": "--db must name a persistent database file",
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 2

        try:
            validate_work_item_id(work_item_id)
            work_item_principal = Principal(tenant_id, principal_id)
            work_item_store = SecureWorkItemStore(
                database_path,
                principal_directory=DenyAllPrincipalDirectory(),
            )
            work_item_store.initialize()

            # Verify write authority before creating an API client or sending.
            conn = work_item_store._connect()
            try:
                work_item_store._require(
                    conn,
                    work_item_principal,
                    work_item_id,
                    "write",
                )
            finally:
                conn.close()

        except Exception as exc:
            print(
                json.dumps(
                    {
                        "result": "error",
                        "error": "WorkItem preflight failed: %s" % exc,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 2

    def send_work_item(api, target_conv_id, prompt_file, new_chat=False):
        """可信发送入口；保留既有会话归属登记，并单独报告 link 结果。"""
        try:
            result, link, link_error = send_prompt_for_work_item(
                api,
                work_item_store,
                work_item_principal,
                work_item_id,
                target_conv_id,
                prompt_file,
                new_chat=new_chat,
                thinking=True if thinking_flag else None,
            )
        except Exception as e:
            print(
                json.dumps(
                    {
                        "result": "error",
                        "status": None,
                        "work_item_id": work_item_id,
                        "link": None,
                        "link_error": str(e),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 1

        status, path, conv = (tuple(result) + (None, None, None))[:3]

        # 保留既有 record_conv 行为：
        # --new 使用实际创建的会话 ID；续聊使用原目标 ID。
        if status == 200:
            if new_chat and conv:
                record_conv(str(conv), account, prompt_file)
            elif not new_chat:
                record_conv(target_conv_id, account, prompt_file)

        link_value = None
        if link is not None:
            link_value = {
                "link_id": link.link_id,
                "session_id": link.session_id,
            }

        if link_error is None and status == 200 and link is None:
            link_error = (
                "trusted landing was not confirmed; no link was created"
            )

        output = {
            "result": "ok" if status == 200 and link is not None else "error",
            "status": status,
            "work_item_id": work_item_id,
            "link": link_value,
            "link_error": str(link_error) if link_error is not None else None,
        }
        if getattr(conv, "mismatch", False):
            # 保留原 mismatch 分支的所有诊断字段。
            output.update({
                "landing_mismatch": True,
                "target_conv_id": getattr(
                    conv, "target_conv_id", target_conv_id or ""
                ),
                "actual_conv_id": getattr(conv, "actual_conv_id", ""),
                "reason": getattr(conv, "reason", ""),
                "quarantine_path": path,
                "candidate_conv_ids": list(
                    getattr(conv, "candidate_ids", []) or []
                ),
            })
        elif getattr(conv, "candidate_ids", None):
            output["candidate_conv_ids"] = list(conv.candidate_ids)

        if link_error is not None and status == 200:
            output["message"] = (
                "The message was sent and archived, but linking failed; "
                "manual linking is required."
            )

        print(json.dumps(output, ensure_ascii=False), flush=True)
        if getattr(conv, "send_truncated", False):
            # 截断优先于 link：SEND_TRUNCATED 没有送达凭证，exit 0 会让门禁假绿。
            return 3
        return 0 if status == 200 and link is not None else 1

    # ---- 开新会话 ----
    if args[0] == "--new":
        if len(args) != 2:
            print("usage: [--account acctN|nologin|auto] [--thinking] --new <prompt_file>", flush=True)
            return 2
        if work_item_id is not None and (
            not explicit_account or account in ("auto", "nologin")
        ):
            print(
                json.dumps(
                    {
                        "result": "error",
                        "error": (
                            "--work-item --new requires an explicit logged-in "
                            "--account acctN; automatic rotation and "
                            "anonymous fallback cannot issue trusted landing evidence"
                        ),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 2
        if explicit_account and account != "auto":
            api = build(account)
            if api is None:
                return 2
            if account == "nologin":
                print("nologin：走匿名浏览器通道（需 CDP 端口 %s 的未登录浏览器）"
                      % os.environ.get("CHATGPT_ANON_CDP_PORT", "9333"), flush=True)
            try:
                if work_item_id is not None:
                    return send_work_item(
                        api, None, args[1], new_chat=True
                    )
                try:
                    from scripts.baseline_prefix import maybe_prefixed_prompt_file
                except ImportError:
                    from baseline_prefix import maybe_prefixed_prompt_file
                with maybe_prefixed_prompt_file(args[1], validator=validate_prompt_text) as eff_prompt_file:
                    status, _path, conv = send_prompt(api, None, eff_prompt_file, new_chat=True,
                                                      thinking=True if thinking_flag else None)

            except ThinkingModelUnavailable as e:
                # 显式指定账号意味着用户明确选择身份。
                # 该账号思考模型不可用时直接失败，不自动切换账号。
                print(
                    json.dumps(
                        {
                            "result": "error",
                            "reason_code": e.reason_code,
                            "account": e.account,
                            "detail": e.detail,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                return 1

            except Exception as e:
                print(json.dumps({"result": "error", "detail": str(e)}, ensure_ascii=False))
                return 1
            if status == 200 and conv:
                record_conv(conv, account, args[1])
                print("NEW_CONV %s account=%s" % (conv, account), flush=True)
            if status == 429 and (account == "default" or _is_account_identity(account)):
                # 显式账户是 strict pin：记录冷却后返回，不得悄悄切换身份。
                rotation_account = normalize_account_identity(account)
                print("WARN: %s 返回 429；已记录冷却，显式账户不会自动切换" % rotation_account,
                      flush=True)
                cli_database = os.environ.get("SO_MCP_DB")
                cooldown_store = work_item_store or (
                    cli_database if cli_database and cli_database != ":memory:" else None
                )
                if cooldown_store is not None:
                    if not _persist_cli_submit_cooldown(
                        cooldown_store, rotation_account, COOLDOWN_429
                    ):
                        # Durable submit state failed: retain the legacy
                        # rotation quarantine as the fail-closed fallback.
                        def mark(s):
                            mark_unavailable(s, rotation_account, "HTTP 429 submit cooldown persistence failed", COOLDOWN_429)
                        updated = mutate_rotation(mark)
                        if not (isinstance(updated, dict) and (updated.get("unavailable") or {}).get(rotation_account)):
                            print("WARN: %s fallback quarantine failed" % rotation_account, flush=True)
                else:
                    # Without a configured direct-client DB, preserve the
                    # standalone CLI's existing fail-closed rotation record.
                    def mark(s):
                        mark_unavailable(s, rotation_account, "HTTP 429 限速冷却", COOLDOWN_429)
                    updated = mutate_rotation(mark)
                    if not (isinstance(updated, dict) and (updated.get("unavailable") or {}).get(rotation_account)):
                        print("WARN: %s quarantine failed" % rotation_account, flush=True)
                return 1
            return _send_exit_code(status, conv)
        # 默认：动态发现有效 acctN 均分轮转；WorkItem 调用禁用匿名兜底
        try:
            from scripts.baseline_prefix import maybe_prefixed_prompt_file
        except ImportError:
            from baseline_prefix import maybe_prefixed_prompt_file
        try:
            with maybe_prefixed_prompt_file(args[1], validator=validate_prompt_text) as eff_prompt_file:
                if eff_prompt_file != args[1]:
                    return create_chat_rotating(
                        eff_prompt_file,
                        thinking=True if thinking_flag else None,
                        record_prompt_file=args[1],
                    )
                return create_chat_rotating(args[1], thinking=True if thinking_flag else None)
        except Exception as e:
            print(json.dumps({"result": "error", "detail": str(e)}, ensure_ascii=False))
            return 1

    # ---- 既有会话：未显式指定身份时按登记归属路由 ----
    # 先做参数校验，别在缺参数时索引越界（曾导致 `--tail` 空参数直接 IndexError）
    if args[0] == "--list" and len(args) != 1:
        print("usage: [--account acctN|nologin] --list", flush=True)
        return 2
    if args[0] == "--tail" and len(args) != 2:
        print("usage: [--account acctN|nologin] --tail <conv_id>", flush=True)
        return 2
    raw_id = args[1] if args[0] == "--tail" else (args[0] if not args[0].startswith("--") else "")
    conv_id = cli_id(raw_id) if raw_id else ""
    if raw_id and conv_id is None:
        return 2
    if conv_id:
        resolution = resolve_conversation_account(
            conv_id,
            account if explicit_account else None,
        )
        ownership_status = resolution["status"]

        if ownership_status == "invalid":
            if explicit_account and not validate_account_identity(account):
                print("ERROR: invalid account identity", flush=True)
            else:
                print("ERROR: invalid conversation id", flush=True)
            return 2

        if ownership_status == "conflict":
            # A known registered owner must never be overridden by an
            # explicitly selected, different account. Contradictory registry
            # records are refused by the same fail-closed path.
            print(
                "ERROR: explicit account conflicts with registered conversation owner; refusing to route",
                flush=True,
            )
            return 2

        if ownership_status == "unknown":
            if not explicit_account:
                print(
                    "ERROR: conversation ownership is unknown; specify --account explicitly",
                    flush=True,
                )
                return 2
            account = resolution["account"]

        elif ownership_status == "known":
            account = resolution["account"]

    # D10c: reject caller-supplied landing evidence before credentials,
    # account state, or any other external action is touched.
    # Keep this as a narrow denylist: main() also serves legacy non-send
    # commands whose flag semantics must not be changed by a global whitelist.
    forbidden_evidence_flags = {
        "--evidence",
        "--match",
        "--confirmed",
    }
    forbidden_evidence_prefixes = (
        "--evidence-",
        "--match-",
        "--confirmed-",
    )
    supplied_forbidden = []
    for arg in args:
        flag = arg.split("=", 1)[0]
        if (
            flag in forbidden_evidence_flags
            or flag.startswith(forbidden_evidence_prefixes)
        ):
            supplied_forbidden.append(flag)
    if supplied_forbidden:
        print(
            "usage: --work-item <work-item-id> [options]",
            flush=True,
        )
        print(
            json.dumps(
                {
                    "result": "error",
                    "error": "caller-supplied evidence flags are forbidden",
                    "flags": sorted(set(supplied_forbidden)),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 2

    api = build(account)
    if api is None:
        return 2
    if args[0] == "--list":
        items, status, error = api.list_conversations()
        print(json.dumps({"account": account, "conversations": items, "status": status, "error": error, "quota": api.quota}, ensure_ascii=False, indent=2))
        return 0 if status == 200 and not error else 1
    if args[0] == "--tail":
        tail, raw = api.live_tail(conv_id, tries=2)
        print("tail:", tail)
        if raw:
            print(api.harvest_mapping(raw)[-4000:])
        if not raw:
            print("FAIL: 未取到会话内容（限速或会话不可访问）", flush=True)
            return 1
        return 0
    if len(args) != 2:
        print("usage: [--account acctN|nologin] <conv_id> <prompt_file>", flush=True)
        return 2
    if work_item_id is not None:
        if account == "nologin":
            print(
                json.dumps(
                    {
                        "result": "error",
                        "error": "--work-item does not support anonymous sends",
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 2
        return send_work_item(api, conv_id, args[1], new_chat=False)
    try:
        status, _path, conv = send_prompt(api, conv_id, args[1],
                                          thinking=True if thinking_flag else None)
    except Exception as e:
        print(json.dumps({"conv_id": conv_id, "result": "error", "detail": str(e)}, ensure_ascii=False))
        return 1
    if status == 200:
        record_conv(conv_id, account, args[1])
    elif status == 429:
        # 既有会话不能换身份：会话归属固定（换账号 404，匿名更读不到）。
        # 这里只报「怎么解」——换账号/匿名只对 --new 有效，别让人以为能重投。
        print("FAIL: 429 限速，但会话 %s 归属 %s —— 换账号或匿名都读不到这条会话。"
              "按返回体时限退避后重试，或用 --new 开新会话（429 会自动换账号/走匿名）"
              % (conv_id[:8], account), flush=True)
    elif getattr(conv, "mismatch", False):
        # F-13：落点不一致 → 业务失败，且必须把两个 id 都带出来（目标 vs 实际落点）
        print(json.dumps({
            "result": "error",
            "status": status,
            "landing_mismatch": True,
            "target_conv_id": getattr(conv, "target_conv_id", conv_id),
            "actual_conv_id": getattr(conv, "actual_conv_id", ""),
            "reason": getattr(conv, "reason", ""),
            "quarantine_path": _path,
            # F-17：id 歧义时把候选 id 列表也报出来
            "candidate_conv_ids": list(getattr(conv, "candidate_ids", []) or []),
        }, ensure_ascii=False), flush=True)
    return _send_exit_code(status, conv)
def _install_submit_lock_wrappers():
    """给真实 CLI 入口加锁；保留原函数体和原有返回/异常语义。"""

    original_attempt_create = _attempt_create
    original_mark_success = _mark_success
    original_send_prompt = send_prompt
    original_create_chat_rotating = create_chat_rotating

    def locked_attempt_create(
        st, name, prompt_file, attempts, thinking=None, work_item_context=None
    ):
        with account_submit_lock(name):
            return original_attempt_create(
                st,
                name,
                prompt_file,
                attempts,
                thinking=thinking,
                work_item_context=work_item_context,
            )

    def locked_mark_success(st, name, conv, prompt_file, attempts):
        # create_chat_rotating 正常路径已经持有 rotation_state_lock；
        # 此处单独加锁也保证其他直接调用者不会无锁推进 cursor。
        with rotation_state_lock():
            return original_mark_success(st, name, conv, prompt_file, attempts)

    def locked_send_prompt(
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
        account = getattr(api, "account", None)
        if not account:
            raise RuntimeError(
                "send_prompt requires an explicit API account for account locking"
            )
        with account_submit_lock(account):
            return original_send_prompt(
                api,
                conv_id,
                prompt_file,
                new_chat,
                thinking,
                before_post=before_post,
                on_submitted=on_submitted,
                return_after_submitted=return_after_submitted,
            )

    def locked_create_chat_rotating(
        prompt_file,
        thinking=None,
        result_out=None,
        *,
        work_item_context=None,
        account=None,
        primary_pool=None,
        record_prompt_file=None,
    ):
        # 不得将全局轮转锁覆盖到账号尝试及网络 I/O。
        # _attempt_create 按实际账号加锁；_mark_success 和
        # mutate_rotation 分别在短临界区内原子更新轮转状态。
        return original_create_chat_rotating(
            prompt_file,
            thinking,
            result_out,
            work_item_context=work_item_context,
            account=account,
            primary_pool=primary_pool,
            record_prompt_file=record_prompt_file,
        )

    globals()["_attempt_create"] = locked_attempt_create
    globals()["_mark_success"] = locked_mark_success
    globals()["send_prompt"] = locked_send_prompt
    globals()["create_chat_rotating"] = locked_create_chat_rotating
_install_submit_lock_wrappers()
