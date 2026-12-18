# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

class _LocalCmds:
    def check_send_log(self, args):
        rest, prompt_arg, positional = args[1:], None, []
        i = 0
        while i < len(rest):
            a = rest[i]
            if a == "--prompt":
                if i + 1 >= len(rest):
                    print(json.dumps({"result": "error",
                                      "error": "--prompt 需要一个提示词文件路径"},
                                     ensure_ascii=False))
                    return 2
                prompt_arg = rest[i + 1]
                i += 2
            elif a.startswith("--prompt="):
                prompt_arg = a.split("=", 1)[1]
                i += 1
            else:
                positional.append(a)
                i += 1
        if len(positional) != 1:
            print(json.dumps({"result": "error",
                              "error": "--check-send-log 需要且只需要一个日志文件（收到 %d 个）"
                                       % len(positional)},
                             ensure_ascii=False))
            return 2
        try:
            verdict = judge_send_log(positional[0], prompt_arg)
        except OSError as e:
            print(json.dumps({"result": "error", "error": str(e)}, ensure_ascii=False))
            return 2
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
        # 0 = 已送达/仍在飞（不许重投），1 = NOT_SENT（可重投），3 = 已发但截断。
        return {"SENT": 0, "IN_FLIGHT": 0, "NOT_SENT": 1, "TRUNCATED": 3}[verdict["verdict"]]
    # ---- 交付正文托管（纯本地，不触网；A1/A2/A4）----
    def extract(self, args):
        rest, begin, end, fence, out, positional = args[1:], None, None, None, None, []
        i = 0
        while i < len(rest):
            a = rest[i]
            if a == "--between":
                if i + 2 >= len(rest):
                    print(json.dumps({"result": "error", "error": "--between 需要两个标记行"},
                                     ensure_ascii=False))
                    return 2
                begin, end = rest[i + 1], rest[i + 2]
                i += 3
                continue
            if a == "--fence":
                if i + 1 >= len(rest):
                    print(json.dumps({"result": "error", "error": "--fence 需要一个序号"},
                                     ensure_ascii=False))
                    return 2
                fence = rest[i + 1]
                i += 2
                continue
            if a == "--out":
                if i + 1 >= len(rest):
                    print(json.dumps({"result": "error", "error": "--out 需要一个路径"},
                                     ensure_ascii=False))
                    return 2
                out = rest[i + 1]
                i += 2
                continue
            positional.append(a)
            i += 1
        if len(positional) != 1:
            print(json.dumps({"result": "error",
                              "error": "--extract 需要且只需要一个源文件（收到 %d 个）" % len(positional)},
                             ensure_ascii=False))
            return 2
        try:
            print(json.dumps(extract_deliverable(positional[0], begin=begin, end=end,
                                                 fence=fence, out=out),
                             ensure_ascii=False, indent=2))
            return 0
        except CustodyError as e:
            print(json.dumps({"result": "error", "error": str(e)}, ensure_ascii=False))
            return 2
        except OSError as e:
            print(json.dumps({"result": "error", "error": "io: %s" % e}, ensure_ascii=False))
            return 2
    def verify_copy(self, args):
        if len(args) != 3:
            print(json.dumps({"result": "error", "error": "--verify-copy 需要两个文件路径"},
                             ensure_ascii=False))
            return 2
        try:
            res = verify_copy(args[1], args[2])
        except CustodyError as e:
            print(json.dumps({"result": "error", "error": str(e)}, ensure_ascii=False))
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2))
        # 不一致即禁止回灌（A4）：退 2 而不是 1，这是「参数/前置不成立」不是业务失败
        return 0 if res["equal"] else 2
    # ---- 调度口径校验（纯本地；B1/B10/B11）----
    def check_name(self, args):
        if len(args) < 2:
            print(json.dumps({"result": "error", "error": "--check-name 需要 automation 名称"},
                             ensure_ascii=False))
            return 2
        name, rest = args[1], args[2:]
        argv = None
        if "--argv" in rest:
            i = rest.index("--argv")
            if i + 1 >= len(rest):
                print(json.dumps({"result": "error", "error": "--argv 需要命令串"},
                                 ensure_ascii=False))
                return 2
            argv = shlex.split(rest[i + 1])
        try:
            print(json.dumps(check_automation_name(name, argv), ensure_ascii=False, indent=2))
            return 0
        except ScheduleError as e:
            print(json.dumps({"result": "error", "error": str(e)}, ensure_ascii=False))
            return 2
    def check_schedule(self, args):
        if len(args) < 2:
            print(json.dumps({"result": "error", "error": "--check-schedule 需要 rrule"},
                             ensure_ascii=False))
            return 2
        try:
            print(json.dumps(check_schedule(args[1]), ensure_ascii=False, indent=2))
            return 0
        except ScheduleError as e:
            print(json.dumps({"result": "error", "error": str(e)}, ensure_ascii=False))
            return 2
    def check_oneshot(self, args):
        if len(args) < 2:
            print(json.dumps({"result": "error", "error": "--check-oneshot 需要 scheduledAt"},
                             ensure_ascii=False))
            return 2
        try:
            print(json.dumps(check_oneshot(args[1]), ensure_ascii=False, indent=2))
            return 0
        except ScheduleError as e:
            print(json.dumps({"result": "error", "error": str(e)}, ensure_ascii=False))
            return 2
    # ---- 出口代理（API / 浏览器 / 自启动共用同一个出口）----

    def proxy_url(self, args):
        # 给 shell 用：只输出 URL（解析不到就空行 + exit 1），便于 git 等外部动作对齐出口
        url = resolve_proxy()
        print(url)
        return 0 if url else 1
    def proxy_show(self, args):
        info = resolve_proxy_info(refresh=True)
        print(json.dumps({"proxy": info["url"] or None,
                          "source": info["source"] or None,
                          "allow_direct": allow_direct(),
                          "bypass": list(PROXY_BYPASS_HOSTS),
                          "config_file": PROXY_FILE,
                          "candidates": list(PROXY_AUTODETECT_PORTS)},
                         ensure_ascii=False, indent=2))
        return 0 if info["url"] else 1
    def proxy_set(self, args):
        try:
            url = normalize_proxy(args[1])
        except ValueError as e:
            print(json.dumps({"result": "error", "detail": str(e)}, ensure_ascii=False))
            return 2
        save_proxy_config(url)
        print(json.dumps({"result": "ok", "proxy": url, "config_file": PROXY_FILE,
                          "next": "用 --proxy-check 验证出口；浏览器需重启才会换代理"},
                         ensure_ascii=False))
        return 0
    def proxy_clear(self, args):
        save_proxy_config("")
        print(json.dumps({"result": "ok", "proxy": None, "config_file": PROXY_FILE},
                         ensure_ascii=False))
        return 0
    def proxy_check(self, args):
        info = resolve_proxy_info(refresh=True)
        res = check_egress(info["url"])
        res["source"] = info["source"] or None
        # A26：量到 IP 不等于能用；必须再验一次目标站
        res["site"] = probe_site(info["url"])
        self._probe_proxy_browser(args, info, res)
        return self._finalize_proxy_check(args, res)

    def _probe_proxy_browser(self, args, info, res):
        if "--browser" in args[1:] and info["url"]:
            # 浏览器侧出口：单独开一次性标签页量，避免污染正在续聊的 /uc/<id>
            br = AnonBrowser()
            try:
                res["browser_ip"] = br.egress_ip()
            except Exception as e:
                res["browser_ip"] = None
                res["browser_error"] = str(e)
            # A23：WebRTC 走 UDP，--proxy-server 管不住；必须单独验
            try:
                res["webrtc"] = br.webrtc_probe(proxy_ip=res.get("proxy_ip"))
            except Exception as e:
                res["webrtc"] = {"status": "unverified", "error": str(e), "ips": []}
            if res.get("browser_ip") and res.get("proxy_ip"):
                res["browser_match"] = res["browser_ip"] == res["proxy_ip"]

    def _finalize_proxy_check(self, args, res):
        site = res.get("site") or {}
        ok = bool(res.get("proxy_ip")) and not res.get("same") and bool(site.get("ok"))
        if not site.get("ok"):
            msg = ("目标站不可用（%s）：%s"
                   % (site.get("verdict"), site.get("note") or ""))[:240]
            prev = res.get("verdict") or ""
            res["verdict"] = (prev + "；" + msg) if prev and prev != "代理生效" else msg
        return self._finish_proxy_reasons(args, res, ok)

    def _finish_proxy_reasons(self, args, res, ok):
        reasons = []
        if res.get("verdict") and res["verdict"] != "代理生效":
            reasons.append(res["verdict"])
        if "--browser" in args[1:] and res.get("browser_ip") is None:
            ok = False      # 要求验浏览器却没验成，不能算通过
            reasons.append("要求验浏览器但未取到 browser_ip")
        if res.get("browser_match") is False:
            ok = False
            reasons.append("浏览器出口与 API 不一致：浏览器没走代理，重启浏览器并带 --proxy")
        wt = (res.get("webrtc") or {}).get("status")
        if wt == "leaked":
            ok = False
            reasons.append((res["webrtc"].get("error") or "WebRTC 泄漏"))
        elif wt in ("unverified", "public_unknown"):
            ok = False
            reasons.append("WebRTC 出口未验证（%s）：不能声称全链路走代理" % wt)
        res["full_chain_verified"] = bool(ok)
        if reasons:
            res["verdict"] = "；".join(reasons)[:400]
        print(json.dumps(res, ensure_ascii=False, indent=2))
        # 出口不满足 → 3（未满足联网条件），不是业务失败（A24 语义）
        return 0 if ok else 3
    # ---- 轮转管理（纯本地状态，不触网）----
    def rotation_status(self, args):
        print(json.dumps(rotation_summary(), ensure_ascii=False, indent=2))
        return 0
    # ---- 注册表只读审计（DECISION-145 Q3）----
    def registry_audit(self, args):
        res = registry_audit()
        if "--json" in args[1:]:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(format_registry_audit(res))
        # 只读命令：可读性不一致不算脚本失败，但仍用非零码提示需要人工看
        return 0 if res["consistency"] == "CONSISTENT" else 4
    def rotation_toggle(self, args):
        name = args[1]
        if name != "nologin" and not _is_account_identity(name):
            print("usage: %s acctN|nologin" % args[0], flush=True)
            return 2
        enable = args[0] == "--rotation-enable"

        def mutate(s):
            disabled = set(_as_seq(s.get("operator_disabled")))
            if enable:
                disabled.discard(name)
                s["unavailable"].pop(name, None)
                s["failures"][name] = 0
            else:
                disabled.add(name)
            s["operator_disabled"] = sorted(disabled, key=_account_sort_key)

        mutate_rotation(mutate)
        print(json.dumps(rotation_summary(), ensure_ascii=False, indent=2))
        return 0
    def rotation_reset(self, args):
        def reset(s):
            s["cursor"] = 0
            s["fallback_uses"] = 0
            s["created"] = {a: 0 for a in s["order"]}
            s["failures"] = {a: 0 for a in s["order"]}
            s.pop("last", None)

        mutate_rotation(reset)
        print(json.dumps(rotation_summary(), ensure_ascii=False, indent=2))
        return 0
    def owner(self, args):
        payload, exit_code = conversation_owner_cli_result(args[1])
        print(json.dumps(payload, ensure_ascii=False))
        return exit_code
    # ---- 匿名会话 id 对照表 ----
    def anon_list(self, args):
        data = load_anon_sessions()
        live_ids = set()
        try:
            live_ids = {t.get("id") for t in AnonBrowser().probe_tabs()}
        except Exception:
            pass
        rows = []
        for cid, s in sorted((data.get("sessions") or {}).items(),
                             key=lambda kv: kv[1].get("updated") or "", reverse=True):
            if live_ids:
                alive = s.get("tab") in live_ids
                status = "live" if alive else "archived"
            else:
                alive = None
                status = "unknown（CDP 未就绪，无法确认标签页）" if s.get("status") == "live" else (s.get("status") or "archived")
            rows.append({
                "conv_id": cid,
                "status": status,
                "tab_alive": alive,
                "device": s.get("device"),
                "device_known": bool(load_device_cookie(s.get("device") or "")),
                "prompt": s.get("prompt"),
                "reply_excerpt": s.get("reply_excerpt"),
                "created": s.get("created"),
                "updated": s.get("updated"),
            })
        print(json.dumps({"count": len(rows), "sessions": rows,
                          "note": ("live=标签页仍在，可直接续聊；archived=只能用 --anon-read 读全文；"
                                   "device_known=false 说明没有该设备的本地快照，读取会 404"),
                          }, ensure_ascii=False, indent=2))
        return 0
    def anon_devices(self, args):
        print(json.dumps(device_summary(), ensure_ascii=False, indent=2))
        return 0
    # ---- 会话日志检索（纯本地，不触网）----
    def _parse_log_args(self, args):
        conv = None
        limit = 20
        as_json = "--json" in args
        term = None
        only_pending = "--pending" in args
        only_unassigned = "--unassigned" in args
        only_unresolved = "--unresolved" in args
        if only_pending and only_unassigned:
            print("ERROR: --pending 与 --unassigned 不能同时指定（要两者用 --unresolved）",
                  flush=True)
            return None
        i = 1
        while i < len(args):
            a = args[i]
            if a == "--conv" and i + 1 < len(args):
                conv = args[i + 1]
                i += 2
                continue
            if a == "--limit" and i + 1 < len(args):
                limit = _as_int(args[i + 1], 20) or 20
                i += 2
                continue
            if a in ("--json", "--pending", "--unassigned", "--unresolved"):
                i += 1
                continue
            if term is None:
                term = a
            i += 1
        return (conv, limit, as_json, term, only_pending, only_unassigned, only_unresolved)

    class _LogCmds:
        @staticmethod
        def _bucket_of(fp):
            parent = os.path.dirname(os.path.abspath(fp))
            for label, d in (("conversations", log_dir()),
                             ("pending", log_pending_dir()),
                             ("unassigned", log_unassigned_dir())):
                if parent == os.path.abspath(d):
                    return label
            return "other"

        @staticmethod
        def _turns_in(fp):
            """单文件的 begin/end 合并（与 iter_turns 同语义，但只读一个文件）。"""
            merged, order = {}, []
            rows = _read_jsonl(fp)
            if rows is None:
                print("WARN: 会话日志读不出来（%s）——本文件跳过" % fp,
                      file=sys.stderr, flush=True)
                return []
            for rec in rows:
                tid = str(rec.get("turn_id") or "")
                key = tid or ("__n%d" % len(order))
                if key not in merged:
                    merged[key] = {}
                    order.append(key)
                slot = merged[key]
                phase = rec.get("phase") or "turn"
                if phase == "begin":
                    # 同 iter_turns：begin 不覆盖回复侧
                    slot.update({k: v for k, v in rec.items()
                                 if k not in ("reply", "reply_chars", "reply_sha256",
                                              "reply_state", "reply_file", "status", "error")})
                elif phase == "end":
                    slot.update({k: v for k, v in rec.items()
                                 if k not in ("prompt", "prompt_chars", "prompt_sha256")})
                else:
                    slot.update(rec)
                    slot["reply_state"] = _reply_state_of(
                        rec.get("status"), rec.get("reply"), None)
                slot.setdefault("reply_state", "unrecorded")
                slot.setdefault("status", None)
                slot.setdefault("error", "")
            slot.setdefault("status", None)      # 只有 begin 时也必须显式 None，不能缺字段
            slot.setdefault("error", "")
            return [merged[k] for k in order]

        @staticmethod
        def _resolve_filter(only_pending, only_unassigned, only_unresolved):
            if only_pending:
                return ("pending",), "pending"
            if only_unassigned:
                return ("unassigned",), "unassigned"
            if only_unresolved:
                return ("pending", "unassigned"), "unresolved"
            return None, "all"      # 默认：全部三桶（行为与之前一致）

        @classmethod
        def log_list(cls, only_pending, only_unassigned, only_unresolved):
            want, filter_label = cls._resolve_filter(
                only_pending, only_unassigned, only_unresolved)
            rows, incomplete, files = [], [], {}
            for fp in _all_log_files():
                bucket = cls._bucket_of(fp)
                if want is not None and bucket not in want:
                    continue
                files[bucket] = files.get(bucket, 0) + 1
                recs = cls._turns_in(fp)
                if not recs:
                    continue
                states = sorted({r.get("reply_state") or "unrecorded" for r in recs})
                row = {
                    "bucket": bucket,
                    "conv_id": next((r.get("conv_id") for r in recs if r.get("conv_id")), ""),
                    "file": os.path.basename(fp),
                    "turns": len(recs),
                    "last_ts": recs[-1].get("ts"),
                    "first_ts": recs[0].get("ts"),
                    "accounts": sorted({r.get("account") or "-" for r in recs}),
                    "last_prompt_file": recs[-1].get("prompt_file"),
                    "reply_states": states,
                }
                rows.append(row)
                if states != ["captured"]:
                    incomplete.append(row["conv_id"] or row["file"])
            print(json.dumps({
                "root": log_root().replace("\\", "/"),
                "dirs": {"conversations": log_dir().replace("\\", "/"),
                         "pending": log_pending_dir().replace("\\", "/"),
                         "unassigned": log_unassigned_dir().replace("\\", "/")},
                "files": files,
                "count": len(rows),
                "logs": rows,
                "incomplete": incomplete,
                "filter": filter_label,
                "note": ("pending=新会话尚未确认 conv_id 的暂存轮次；"
                         "unassigned=身份不可用且无法归属（按原始标识分文件，不合并）；"
                         "incomplete=存在非 captured 回复状态的记录（含只有 begin 的未完成轮）"),
            }, ensure_ascii=False, indent=2))
            return 0

        @classmethod
        def log_show(cls, term, as_json):
            if not term:
                print("usage: --log-show <conv_id> [--json]", flush=True)
                return 1
            recs = list(iter_turns(term))
            if not recs:      # 也接受 pending/unassigned 的文件基名
                for d in (log_pending_dir(), log_unassigned_dir()):
                    cand = os.path.join(d, term + ".jsonl")
                    if os.path.exists(cand):
                        recs = cls._turns_in(cand)
                        break
            if as_json:
                print(json.dumps({"conv_id": term, "turns": len(recs), "records": recs},
                                 ensure_ascii=False, indent=2))
                return 0
            if not recs:
                print("没有该会话的日志：%s（%s）" % (term, log_root()), flush=True)
                return 1
            for r in reversed(recs):
                state = r.get("reply_state") or "unrecorded"
                print("[%s] %s | %s | status=%s | reply_state=%s"
                      % (r.get("ts"), r.get("account") or "-",
                         r.get("prompt_file"), r.get("status"), state))
                print("--- prompt (%d chars) ---" % (r.get("prompt_chars") or 0))
                print(r.get("prompt") or "")
                print("--- reply (%d chars) ---" % (r.get("reply_chars") or 0))
                print(r.get("reply") or "")
                if r.get("error"):
                    print("--- error ---")
                    print(r["error"])
                if state == "unrecorded":
                    print("--- 注意 ---")
                    print("本轮只有 begin：回复未被留存（发送可能已发生），不得当成功")
                print()
            return 0

    def _cmd_log_search(self, term, conv, limit, as_json):
        if not term:
            print("usage: --log-search <关键词> [--conv <id>] [--limit N] [--json]", flush=True)
            return 1
        hits = search_logs(term, conv, limit)
        if as_json:
            print(json.dumps({"term": term, "conv_id": conv, "count": len(hits),
                              "hits": hits}, ensure_ascii=False, indent=2))
            return 0
        if not hits:
            print("未命中：%r（目录 %s）" % (term, log_root()), flush=True)
            return 1
        for r in hits:
            low = (term or "").lower()
            in_prompt = low in (r.get("prompt") or "").lower()
            where = "prompt" if in_prompt else "reply"
            text = r.get("prompt") if in_prompt else r.get("reply")
            state = r.get("reply_state") or "unrecorded"
            print("%s  %s  %s  [%s]%s"
                  % (r.get("ts"), (r.get("conv_id") or "-")[:8],
                     r.get("prompt_file") or "-", where,
                     "" if state == "captured" else "  reply_state=%s" % state))
            print("    " + _log_excerpt(text, term))
        return 0

    def log_cmd(self, args):
        parsed = self._parse_log_args(args)
        if parsed is None:
            return 2
        conv, limit, as_json, term, only_pending, only_unassigned, only_unresolved = parsed
        if args[0] == "--log-list":
            return self._LogCmds.log_list(only_pending, only_unassigned, only_unresolved)
        if args[0] == "--log-show":
            return self._LogCmds.log_show(term, as_json)
        return self._cmd_log_search(term, conv, limit, as_json)

    def anon_relink(self, args):
        cid = cli_id(args[1])
        if cid is None:
            return 2
        try:
            did = safe_id(args[2], "device")
        except ValueError as e:
            print("ERROR: %s" % e, flush=True)
            return 2
        if not load_device_cookie(did):
            print(json.dumps({"conv_id": cid, "device": did, "result": "error",
                              "detail": "本地没有该设备快照，无法建立归属"}, ensure_ascii=False))
            return 1
        record_anon_session(cid, device=did)
        print(json.dumps({"conv_id": cid, "device": did, "relinked": True}, ensure_ascii=False))
        return 0
    def anon_restore(self, args):
        try:
            did = safe_id(args[1], "device")
        except ValueError as e:
            print("ERROR: %s" % e, flush=True)
            return 2
        try:
            n = AnonBrowser().restore_identity(did)
        except Exception as e:
            print(json.dumps({"device": did, "result": "error", "detail": str(e)}, ensure_ascii=False))
            return 1
        print(json.dumps({"device": did, "restored_cookies": n,
                          "note": ("已把留存身份回灌当前浏览器；刷新页面后生效。"
                                   "注意别在仍存活的 /uc/ 标签页上刷新——那会毁掉该会话的可写通道")},
                         ensure_ascii=False))
        return 0 if n else 1
    def anon_read(self, args):
        cid = cli_id(args[1])
        if cid is None:
            return 2
        api = ChatGPTAPI(account="nologin")
        try:
            status, last, transcript = read_anon(api, cid)
        except Exception as e:
            print(json.dumps({"conv_id": cid, "result": "error", "detail": str(e)},
                             ensure_ascii=False))
            return 1
        out = {"conv_id": cid, "status": status,
               "device": api._device_id() or None,
               "turns": len(transcript), "last_reply": last,
               "transcript": [{"role": r, "text": t} for r, t in transcript],
               "saved": "anon-sessions/" + os.path.basename(anon_archive_path(cid))
               if transcript else None}
        if status in (403, 404):
            out["hint"] = ("会话与设备身份绑定：已按登记设备与所有本地快照依次尝试仍读不到。"
                           "用 --anon-devices 看留存了哪些设备，确认目标设备快照是否还在；"
                           "快照丢失则无法再读回这条会话")
        elif status == 429:
            out["hint"] = "限速（通道问题，不代表会话丢失），等几分钟重试"
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if status == 200 else 1
    def anon_send(self, args, thinking_flag):
        cid = cli_id(args[1])
        if cid is None:
            return 2
        api = ChatGPTAPI(account="nologin")
        try:
            status, _p, conv = send_prompt(api, cid, args[2],
                                              thinking=True if thinking_flag else None)
        except Exception as e:
            print(json.dumps({"conv_id": cid, "result": "error", "detail": str(e)},
                             ensure_ascii=False))
            return 1
        out = {"conv_id": conv, "status": status}
        if getattr(conv, "mismatch", False):
            # F-13：落点不一致必须把**两个** id 都报出来，只报一个等于没报
            out["landing_mismatch"] = True
            out["target_conv_id"] = getattr(conv, "target_conv_id", cid)
            out["actual_conv_id"] = getattr(conv, "actual_conv_id", "")
            out["reason"] = getattr(conv, "reason", "")
            out["quarantine_path"] = _p
            # F-17：id 歧义时把候选 id 列表也报出来
            if getattr(conv, "candidate_ids", None):
                out["candidate_conv_ids"] = list(conv.candidate_ids)
        print(json.dumps(out, ensure_ascii=False))
        return _send_exit_code(status, conv)
    # ---- 会话清单 ----
    def list_all(self, args):
        allowed_flags = {"--apply", "--include-nologin"}
        supplied_flags = set(args[1:])

        if (
            len(supplied_flags) != len(args[1:])
            or not supplied_flags.issubset(allowed_flags)
        ):
            print(
                "usage: --list-all [--apply] [--include-nologin]",
                flush=True,
            )
            return 2

        apply_changes = "--apply" in supplied_flags
        include_nologin = "--include-nologin" in supplied_flags

        configured_accounts = list(_rotation_primary())
        if include_nologin:
            configured_accounts.append("nologin")
        combined, errors, quota, enumeration_results = self._enum_accounts(configured_accounts)
        registry_snapshot, registry_read_failed = self._read_registry(errors)
        reconciliation = self._reconcile_list_all(
            enumeration_results, registry_snapshot, registry_read_failed,
            configured_accounts, apply_changes, errors)
        return self._format_list_all(combined, quota, errors, reconciliation, apply_changes)

    def _enum_accounts(self, configured_accounts):
        combined = []
        errors = []
        quota = {}
        enumeration_results = {}
        stopped_by_rate_limit = False

        for name in configured_accounts:
            if stopped_by_rate_limit:
                enumeration_results[name] = {
                    "status": None,
                    "error": (
                        "not attempted after an earlier account "
                        "returned HTTP 429"
                    ),
                    "items": [],
                    "state": "not_attempted",
                }
                continue

            try:
                api = ChatGPTAPI(account=name)
            except (OSError, json.JSONDecodeError) as e:
                if name == "nologin":
                    raise

                message = "credentials unavailable (%s)" % e
                errors.append("%s: %s" % (name, message))
                enumeration_results[name] = {
                    "status": None,
                    "error": message,
                    "items": [],
                    "state": "failed",
                }
                continue

            try:
                items, status, error = api.list_conversations()
            except (OSError, json.JSONDecodeError) as e:
                message = "enumeration failed (%s)" % e
                errors.append("%s: %s" % (name, message))
                enumeration_results[name] = {
                    "status": None,
                    "error": message,
                    "items": [],
                    "state": "failed",
                }
                continue

            error = error or ""
            successful = status == 200 and not error
            safe_items = items if isinstance(items, list) else []

            combined.extend(safe_items)
            quota[name] = api.quota

            enumeration_results[name] = {
                "status": status,
                "error": error,
                "items": safe_items,
                "state": "complete" if successful else "failed",
            }

            if not successful:
                errors.append(
                    "%s: HTTP %s %s" % (name, status, error)
                )
                if status == 429:
                    stopped_by_rate_limit = True
        return combined, errors, quota, enumeration_results

    def _read_registry(self, errors):
        registry_snapshot = None
        registry_read_failed = False

        try:
            with _file_lock(
                CONV_MAP_FILE,
                timeout=LOCK_TIMEOUT_SEC,
                strict=True,
            ):
                registry_snapshot = _read_conv_map_for_migration()
        except (OSError, ValueError, LockTimeout) as e:
            registry_read_failed = True
            errors.append(
                "registry: unable to read registry (%s)" % e
            )

        if not registry_read_failed and not isinstance(
            registry_snapshot, dict
        ):
            registry_read_failed = True
            errors.append("registry: invalid registry structure")
        return registry_snapshot, registry_read_failed

    def _reconcile_list_all(self, enumeration_results, registry_snapshot,
                            registry_read_failed, configured_accounts, apply_changes, errors):
        reconciliation = reconcile_conversation_ownership(
            enumeration_results,
            registry_snapshot if not registry_read_failed else {},
            configured_accounts,
        )

        if registry_read_failed:
            reconciliation["complete"] = False
            reconciliation["eligible_registrations"] = []

        if (
            apply_changes
            and reconciliation["complete"]
            and not registry_read_failed
        ):
            registrations = list(
                reconciliation["eligible_registrations"]
            )

            try:
                reconciliation["registered"] = (
                    register_conversations_batch(registrations)
                )
                # DECISION-151：显式给出「本次真正新增数」。
                # registered 含「已存在且归属一致」的候选，不能当幂等性判据。
                reconciliation["added_count"] = getattr(
                    register_conversations_batch, "last_added_count", None
                )

            except (
                OSError,
                TypeError,
                ValueError,
                RuntimeError,
                LockTimeout,
            ) as e:
                errors.append(
                    "registry: batch registration failed (%s)" % e
                )
                reconciliation["registered"] = []
                reconciliation["added_count"] = 0
        return reconciliation

    def _format_list_all(self, combined, quota, errors, reconciliation, apply_changes):
        by_account = {}
        for conversation in combined:
            if (
                isinstance(conversation, dict)
                and isinstance(conversation.get("account"), str)
            ):
                by_account.setdefault(
                    conversation["account"], []
                ).append(conversation)

        summary = {
            key: len(value)
            for key, value in by_account.items()
        }

        output = {
            "conversations": combined,
            "by_account": by_account,
            "summary": summary,
            "quota": quota,
            "errors": errors,
            "enumeration": reconciliation["enumeration"],
            "reconciliation": {
                "complete": reconciliation["complete"],
                "apply_requested": apply_changes,
                "registered": reconciliation["registered"],
                "eligible_registrations": (
                    reconciliation["eligible_registrations"]
                ),
                "registered_not_observed": (
                    reconciliation["registered_not_observed"]
                ),
                "observed_not_registered": (
                    reconciliation["observed_not_registered"]
                ),
                "duplicates": reconciliation["duplicates"],
                "registry_conflicts": (
                    reconciliation["registry_conflicts"]
                ),
                "malformed_registry_records": (
                    reconciliation["malformed_registry_records"]
                ),
                "invalid_ids": reconciliation["invalid_ids"],
            },
        }

        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 1 if errors else 0


_LOCAL_CMDS = _LocalCmds()
_CLI_LOCAL_CMD_ROUTES = {
    "--check-send-log": (None, "check_send_log"), "--extract": (None, "extract"),
    "--verify-copy": (None, "verify_copy"), "--check-name": (None, "check_name"),
    "--check-schedule": (None, "check_schedule"), "--check-oneshot": (None, "check_oneshot"),
    "--proxy-url": (None, "proxy_url"), "--proxy": (None, "proxy_show"),
    "--proxy-show": (None, "proxy_show"), "--proxy-set": (2, "proxy_set"),
    "--proxy-clear": (None, "proxy_clear"), "--proxy-check": (None, "proxy_check"),
    "--rotation": (None, "rotation_status"), "--rotation-status": (None, "rotation_status"),
    "--registry-audit": (None, "registry_audit"), "--rotation-enable": (2, "rotation_toggle"),
    "--rotation-disable": (2, "rotation_toggle"), "--rotation-reset": (None, "rotation_reset"),
    "--owner": (2, "owner"), "--anon-list": (None, "anon_list"),
    "--anon-devices": (None, "anon_devices"), "--log-search": (None, "log_cmd"),
    "--log-list": (None, "log_cmd"), "--log-show": (None, "log_cmd"),
    "--anon-relink": (3, "anon_relink"), "--anon-restore": (2, "anon_restore"),
    "--anon-read": (2, "anon_read"), "--list-all": (None, "list_all"),
}


def _dispatch_cli_local_commands(args, thinking_flag, account, explicit_account):
    if not args:
        return None
    cmd = args[0]
    if cmd == "--anon-send":
        return _LOCAL_CMDS.anon_send(args, thinking_flag) if len(args) == 3 else None
    route = _CLI_LOCAL_CMD_ROUTES.get(cmd)
    if route is None:
        return None
    expected_len, method_name = route
    if expected_len is not None and len(args) != expected_len:
        return None
    return getattr(_LOCAL_CMDS, method_name)(args)
