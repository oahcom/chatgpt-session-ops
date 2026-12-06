# BASELINE_PROMPT — oahcom/chatgpt-session-ops

- Repository: `oahcom/chatgpt-session-ops`
- Default Branch: `main` (CI runs on all pushed branches and PRs)
- Stack: Python 3.11+ stdlib (`scripts/`, `src/`, `tools/`, `tests/`, `deploy/`) + optional CDP helper
- Baseline Date: `2026-12-05`
- Authority Sources: `README.md`, `SKILL.md`, `.github/workflows/ci.yml`, `integration/cross_repo_contract/check_ma_contract_freshness.py`

## 1. 定位与边界

本仓库是 ChatGPT 会话操控与生命周期管理层（`so-mcp` / `chatgpt_send.py`），负责 API 直连投递、PoW 解算、SSE 收割、多账号轮转、413 满员续接与匿名通道留存。

- 严格保持轻量会话传输与生命周期通道定位：严禁引入业务控制面 SQLite 表或本地业务熔断开关。
- 核心纪律（`SKILL.md`）：提示词正文必须由上游调用方或 ChatGPT 会话自产，操控层仅做 I/O、路由与生命周期管理，不自撰、不改写、不替换任务正文。
- 通道优先级：P0 API 直连（`scripts/chatgpt_send.py`） > P1 CDP 浏览器（`scripts/continue_full.py`） > P2 Playwright（仅存量兼容，不扩展）。

## 2. 分支与发布规则

- 在独立特性/修复分支开发并通过 PR 合入 `main`；禁止在生产机 `vm-43-ubuntu` 上原地修改生产代码。
- 生产部署统一经 GitHub 合入 `main` 后，由运维按服务分别执行：`so-mcp` 仅使用 `sudo -n /usr/local/sbin/svc-deploy so-mcp`，`so-sender` 仅使用 `sudo -n /usr/local/sbin/svc-deploy so-sender`。禁止直接修改 `so-mcp-worker`，或在 `/srv/chatgpt-session-ops` 下原地编辑代码。
- `ci.yml` 中 `MA_PINNED_SHA` 锚定 `oahcom/ai-memory-adapter` 的已审查基线提交；任何依赖 MA 侧变更的 PR 必须在同一 PR 中同步更新 `MA_PINNED_SHA` 并通过新鲜度校验。

## 3. 审查与验收红线

- Python 3.11+ 兼容，核心路径仅依赖标准库（`extract_auth.py` / `continue_full.py` 的 `cdp` 仅作可选外部目录依赖，CI 使用 import shim 验证）。
- 必过校验：`python integration/cross_repo_contract/check_ma_contract_freshness.py`、`.github/workflows/ci.yml` 中的 `unit tests` 与 `cross-repository contract (pinned MA)`，以及 workflow 守卫防篡改检查。
- 认证与凭据安全：`cookies.json` 与 `access_token.txt` 落盘权限 `0600`，`nologin` 匿名通道落盘前必须剔除 `*-session-token`/`authjs`/`next-auth`/`access_token` 登录态凭据。
- 容错契约：401 封禁 6h 且不降级匿名兜底；403 补 cookie + 重算 PoW 重试一次，失败冷却 15min；429 冷却 180s，仅双登录账号均 429 才切匿名兜底；满员 413 走 `continue_full.py` 摘要续接。
- 单文件硬基线：生产源码文件必须少于 1,000 行；达到 1,000 行即 CI 失败。按职责拆分为内聚的 400–800 行模块，并通过向后兼容的 facade re-exports 保持旧导入路径。
- `so-mcp` 调用红线：`chatgpt.job.wait` 的 `timeout_seconds` 必须 `<= 40`，并使用 `wait_cursor` 轮询；遇到 429/`OUTCOME_UNKNOWN`，先检查 `session.list`/`work_item.activity.list`，不得反复创建 `session.create`，应复用同任务健康会话。
- 部署红线：仅按第 2 节指定命令部署；禁止直接修改 `so-mcp-worker` 或在 `/srv/chatgpt-session-ops` 下原地编辑代码。

## 4. 禁止事项

- 严禁将 `cookies.json`、`access_token.txt`、`accounts/` 或任何会话凭据提交进仓库、PR 或日志。
- 严禁在 `chatgpt-session-ops` 中新增业务控制面数据库表、审批业务规则或本地熔断开关。
- 严禁擅自改写、截断或润色上游传入的提示词正文与收割的完整回复。
- 严禁在未同步更新 `MA_PINNED_SHA` 的情况下修改跨仓契约依赖。
- 严禁直接修改 `so-mcp-worker`，或在 `/srv/chatgpt-session-ops` 下原地编辑代码；生产部署仅按第 2 节规定通过 `svc-deploy` 执行。
- 严禁泄露、打印或写入任何 secrets、tokens、cookies 或私有凭据。
