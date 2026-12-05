"""chatgpt_send.py — 统一发送/收割器（API 直连 + PoW，P0 通道）。

用法：
    python chatgpt_send.py <conv_id> <prompt_file>          # 投递到既有会话
    python chatgpt_send.py [--timeout SECONDS] <conv_id> <prompt_file>  # 显式覆盖客户端超时（否则按 --thinking 分档）
    python chatgpt_send.py --new <prompt_file>              # 开全新会话（默认按身份轮转均分）
    python chatgpt_send.py --tail <conv_id>                 # 只收割末条 assistant 回复
    python chatgpt_send.py --account acct2 --tail <conv_id> # 显式选择账号
    python chatgpt_send.py --account acct1 --list       # 查询单账号会话
    python chatgpt_send.py --list-all                  # 聚合本机已配置账号可见会话
    python chatgpt_send.py --rotation                  # 查看轮转状态（游标/计数/不可用身份）
    python chatgpt_send.py --rotation-reset            # 重置游标与计数（不清不可用标记）
    python chatgpt_send.py --rotation-enable  nologin  # 清除不可用标记，下次重新尝试该身份
    python chatgpt_send.py --rotation-disable nologin  # 手动把身份移出轮转
    python chatgpt_send.py --owner <conv_id>           # 查会话归属账号
    python chatgpt_send.py --log-list                  # 会话日志：有留存记录的会话一览
    python chatgpt_send.py --log-show <conv_id>        # 会话日志：读某会话的全部交互（全文）
    python chatgpt_send.py --log-search <词> [--conv <id>] [--limit N] [--json]  # 会话日志：检索
    python chatgpt_send.py --anon-list                 # 匿名会话 id 对照表（留存记录）
    python chatgpt_send.py --anon-read <conv_id>       # 按 id 读取匿名会话全文（API，标签页丢了也能读）
    python chatgpt_send.py --anon-send <conv_id> <prompt_file>  # 按 id 启用匿名通道续聊
    python chatgpt_send.py --anon-devices              # 本地留存了哪些设备身份（oai-did）
    python chatgpt_send.py --anon-relink <conv_id> <device>     # 手工修正会话->设备归属
    python chatgpt_send.py --anon-restore <device>     # 把留存设备身份回灌当前浏览器
    python chatgpt_send.py --proxy-show                # 当前出口代理来自哪里
    python chatgpt_send.py --proxy-set <url>           # 写入 proxy.json（http/https/socks5/socks5h）
    python chatgpt_send.py --proxy-check [--browser]   # 量出口 IP：API 侧 + 浏览器侧是否一致
    python chatgpt_send.py --extract <src> --between <起> <止> [--out <p>]  # 取唯一交付块（字节级）
    python chatgpt_send.py --extract <src> --fence <n> [--out <p>]         # 取第 n 个围栏块
    python chatgpt_send.py --verify-copy <a> <b>       # 回灌前比对两份文件是否字节一致
    python chatgpt_send.py --check-name "<名称>" [--argv "<命令串>"]  # B10/B11 命名与权限
    python chatgpt_send.py --check-schedule "FREQ=HOURLY;INTERVAL=1"  # B1 排程口径
    python chatgpt_send.py --check-oneshot 2026-11-19T16:00:00+08:00  # B4/B5 一次性窗口
    python chatgpt_send.py --check-send-log <log> [--prompt <pfile>]  # 投递日志：SENT/TRUNCATED/IN_FLIGHT/NOT_SENT

交付正文托管（A1/A2/A4 的机器判定，纯本地不触网）：
    定位器必须显式给：--between 两行标记（strip 后整行相等，各恰好 1 处）或 --fence 第 n 块。
    脚本不猜「最长块」、不做 Unicode 规范化、不转 CRLF；只允许裁掉首尾空行。
    输出 JSON 带 src_sha256 / sha256 / offset_start / offset_end，正文另存为独立文件。
    标记不唯一、顺序反、块为空、文件缺失 → exit 2，禁止投递。
    回灌前跑 --verify-copy：两份不一致 → exit 2（A4），禁止用摘要替代原文。

调度口径校验（B1/B10/B11 的机器判定，纯本地）：
    --check-name 把名称按空白分词（全角空格等价）：只读恰好 2 段且以「（只读）」结尾，
    写入恰好 3 段；动作词必须与词表整段相等（不做包含/前缀匹配）；只读名称的 argv
    必须全部落在白名单内。任一条不成立 → exit 2。
    --check-schedule 只接受 FREQ=HOURLY 且 INTERVAL=1；天维度、INTERVAL≠1 一律 exit 2。
    这两个开关就是 automation 创建/巡检前的闸口，别再用正则自己判。

出口代理（统一）：
    API、匿名浏览器、自启动浏览器共用同一个出口，解析顺序
    CHATGPT_PROXY > proxy.json > 系统 https_proxy/http_proxy > 本机端口探测(7890/7897/10809/1080/8888)。
    解析不到就拒绝联网（fail-closed），只有 CHATGPT_ALLOW_DIRECT=1 才放行直连。
    127.0.0.1/localhost 永不过代理：CDP 与本地闸口(CHATGPT_BASE) 必须直连。

匿名通道（nologin）可用性（实测 2026-11-19）：
    能建会话、能多轮对话（同一标签页内连续发送，session id 不变）、能按 id 经 API 读全文。
    限制：匿名会话只在**创建它的标签页**内可写，新开标签页访问 /uc/<id> 会被重定向到首页；
          不进任何会话历史（会话列表恒 0 条），只与设备身份 oai-did 绑定；
          服务端可能回收，故 skill 侧用 anon-sessions.json 留存 id 对照表。
    设备身份：每次投递都把浏览器 cookie jar（含 HttpOnly）按 oai-did 存到
          accounts/nologin/devices/<did>.{txt,json}；读旧会话时按登记设备取回身份，
          对不上就依次试其他留存设备并自动修正归属（--anon-devices 可查）。

建会话身份优先级（--new 默认行为）：
    第一优先：动态发现有效 acctN 并均分轮转（游标按当前账号集合推进）。
    兜底：仅当全部登录态都 429（本次命中或处于 429 冷却）时，才启用 nologin 匿名通道。
    不兜底的情形：401（认证失效，应重新提取凭据）、403（PoW/风控，短冷却后自愈）。
    为什么匿名只做兜底：匿名会话不入任何会话列表（list 恒为空），与设备身份(oai-did)绑定，
    换设备即 404 conversation_inaccessible，随时可能被服务端回收——不能承担需要留存的任务。
    失败分级：401 封 6h；403 补 cookie + 重跑 PoW 重试一次，仍失败冷却 15min；
    429 冷却 180s；匿名浏览器通道不可用冷却 30min。成功后把 conv_id -> 账号
    登记到 conv-accounts.json，后续投递/收割未显式指定 --account 时按记录路由。
    环境变量：CHATGPT_ANON_FALLBACK=0 彻底禁用匿名兜底。

--list-all 输出：
    conversations  扁平列表（每条标注 account）
    by_account     按账号分组，便于归档
    summary        各账号会话计数
    quota          各账号最近一次响应的限速观测头（只读）
    errors         不可用账号 / 接口错误

账号凭据放在 CHATGPT_AUTH_DIR（未设置时使用 BASE）下：统一布局优先使用 accounts/acctN/{cookies.json,access_token.txt}；仅当 accounts/acct1 不存在时，acct1 兼容根目录旧布局。
--list-all 只聚合各身份获准查看的会话；429 时停止扫描。

前置：统一布局下 acct1/default 与其他账号一样位于 accounts/acctN/；仅旧版无 accounts/acct1 目录时回退 CHATGPT_AUTH_DIR 根目录。其余 acctN 按自然数编号自动发现：
    cookies.json      由 extract_auth.py 从 Edge CDP 提取
    access_token.txt  同上（accessToken）
    pow_solver.py     PoW 解算器
    nologin           匿名态：不加载认证文件，走浏览器通道（AnonBrowser）
                      —— 建/发必须过 Cloudflare Turnstile，纯 API POST 恒 403；
                      故 UI 建会话（https://chatgpt.com/uc/<id>）+ API GET 收割。

协议要点（血泪条款，勿删）：
    - POST /backend-api/conversation 必须带 conversation_id，否则静默落入新会话；
      --new 模式故意不带，用于开 Owner 新会话。
    - 403 "Unusual activity" = PoW 缺失，不是风控；必须带
      OpenAI-Sentinel-Chat-Requirements-Token + OpenAI-Sentinel-Proof-Token。
    - 失败先定性（classify_failure）：代理/网络问题修代理（repair_proxy），上游限速按返回体
      resets_in/retry_after/Retry-After 的真实时限退避（_retry_after，缺省才默认），风控补 cookie+PoW。
      可用 conv-api/<id8>.json 缓存 tail 兜底 parent_message_id。
    - POST 200 即消息已提交；SSE 流只用于收割，需读到 EOF（勿提前关连接）。
    - HTTP 413 Payload Too Large → 本次发送终止；不轮换账号、不自动重试；检查实际请求体及服务端错误响应。

投递超时（--timeout，优先级：命令行 > CHATGPT_SEND_TIMEOUT > --thinking 分档）：
    作用于发送/收割这条 HTTP 读写路径的 socket 超时，不改变 --thinking 选择模型的语义。
    **只有显式配置（--timeout 或 CHATGPT_SEND_TIMEOUT）才覆盖分档**；两者都没有时按
    --thinking 分档（非思考 420s / 思考 1800s）。CLI 不再无条件写 600——那会把
    思考模式的 1800s 分档在唯一可被操作者触达的路径上打死（DEF-ops-04）。
    超时一律打印可机读标记，便于事后 grep 统计：
      TIMEOUT_PARTIAL after Ns, M bytes buffered, saved to <path>   # 已收内容落盘（<auth>/timeouts/）
      TIMEOUT_EMPTY after Ns                                       # 零字节
    IncompleteRead（流被截断）同路：PARTIAL after Ns, M bytes buffered, saved to <path>，同样落盘。

送达凭证（截断与完整必须分得开）：
    完整响应      → `SEND <pfile> -> 200 respLen=<n> in <s>s`，exit 0（格式与旧版一致）
    截断/超时     → `SEND_TRUNCATED pfile=<pfile> st=<st> bytes=<n>`，exit 3
    截断路径仍走既有链路（GET 补全文 + 归档，不丢字节），但**绝不打 `SEND ... -> 200`**：
    那行是唯一送达凭证，被截断响应冒充就等于门禁假绿（DEF-ops-01）。

投递日志判定（NOT_SENT 的机读版）：
    `--check-send-log <log> [--prompt <prompt_file>]` 按 CB-B8 判一次投递是否「没发出去」。
    三合取（无 SEND + <200 字节 + mtime>5 分钟）之前必须**先看进程死活**：在飞投递的静默期
    （tail GET + 最长 3600s 退避）同时满足三条，按三合取判死就会重复投递（DEF-ops-02）。
    verdict：SENT / TRUNCATED / IN_FLIGHT / NOT_SENT；exit 0/3/0/1。

Python 3.11+, standard library only."""

# Shared-namespace compatibility facade.
# Implementation functions retain this module's globals dictionary.

import os
import sys


def _load_chatgpt_send_implementation():
    _script_dir = os.path.dirname(os.path.abspath(__file__))
    _package_dir = os.path.join(_script_dir, "chatgpt_send_pkg")
    _init_path = os.path.join(_package_dir, "__init__.py")

    _package_namespace = {
        "__file__": _init_path,
        "__name__": "_chatgpt_send_pkg_bootstrap",
    }
    with open(_init_path, "r", encoding="utf-8") as _init_file:
        _init_source = _init_file.read()
    exec(compile(_init_source, _init_path, "exec"), _package_namespace)

    for _name in _package_namespace["MODULE_ORDER"]:
        _module_path = os.path.join(_package_dir, f"{_name}.py")
        with open(_module_path, "r", encoding="utf-8") as _module_file:
            _module_source = _module_file.read()
        exec(compile(_module_source, _module_path, "exec"), globals())


_load_chatgpt_send_implementation()
del _load_chatgpt_send_implementation


if __name__ == "__main__":
    sys.exit(main())
