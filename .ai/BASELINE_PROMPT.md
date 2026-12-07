# BASELINE_PROMPT — oahcom/chatgpt-session-ops

- Repository: `oahcom/chatgpt-session-ops`
- Default Branch: `main` (CI runs on all pushed branches and PRs)
- Stack: Python 3.11+ stdlib (`scripts/`, `src/`, `tools/`, `tests/`, `deploy/`); optional CDP helper
- Baseline Date: `2026-12-07`
- Authority Sources: `README.md`, `SKILL.md`, `.github/workflows/ci.yml`, `integration/cross_repo_contract/check_ma_contract_freshness.py`

## 1. 定位与边界

本仓库是 ChatGPT 会话操控与生命周期层（`so-mcp` / `chatgpt_send.py`），负责 API 投递、PoW、SSE、多账号轮转、413 摘要续接与匿名通道留存。

- 严格保持轻量会话传输与生命周期通道定位：严禁引入业务控制面 SQLite 表或本地业务熔断开关。
- 核心纪律（`SKILL.md`）：提示词正文由上游调用方或 ChatGPT 会话自产；操控层只做 I/O、路由和生命周期管理，不得自撰、改写或替换任务正文。
- 通道优先级：P0 API（`scripts/chatgpt_send.py`） > P1 CDP（`scripts/continue_full.py`） > P2 Playwright（仅兼容，不扩展）。

## 2. 分支与发布规则

- 在独立特性/修复分支开发并经 PR 合入 `main`；禁止在生产机 `vm-43-ubuntu` 原地改生产代码。
- 部署须经 GitHub 合入 `main` 后由运维执行：`so-mcp` 仅用 `sudo -n /usr/local/sbin/svc-deploy so-mcp`，`so-sender` 仅用 `sudo -n /usr/local/sbin/svc-deploy so-sender`；禁止改 `so-mcp-worker` 或在 `/srv/chatgpt-session-ops` 原地编辑。
- `ci.yml` 中 `MA_PINNED_SHA` 锚定 `oahcom/ai-memory-adapter` 的已审查基线提交；任何依赖 MA 侧变更的 PR 必须在同一 PR 中同步更新 `MA_PINNED_SHA` 并通过新鲜度校验。

- 严禁提前创建或使用次日 `release/YYYY-MM-DD+1` 分支。
- 严禁非当天 `release/*` 分支合入 `main`；旧 `release/*` 存在未解缺陷且必须合入时例外。
- `release/*` 与 A–I 主理人分支只能由 `sudo`/管理员特权创建；严禁普通 `ubuntu` 权限创建。

## 3. 审查与验收红线

- Python 3.11+；核心路径仅用标准库（`extract_auth.py` / `continue_full.py` 的 `cdp` 为可选外部依赖，CI 用 import shim 验证）。
- 必过：`python integration/cross_repo_contract/check_ma_contract_freshness.py`、CI 的 `unit tests`、`cross-repository contract (pinned MA)` 和 workflow 守卫防篡改检查。
- 认证与凭据安全：`cookies.json` 与 `access_token.txt` 落盘权限 `0600`，`nologin` 匿名通道落盘前必须剔除 `*-session-token`/`authjs`/`next-auth`/`access_token` 登录态凭据。
- 容错契约：401 封禁 6h、不降级匿名；403 补 cookie 并重算 PoW 重试一次，失败冷却 15min；429 冷却 180s，仅双登录账号均 429 才切匿名；满员 413 用 `continue_full.py` 摘要续接。
- 单文件硬基线：生产源码必须少于 1,000 行，达到即 CI 失败；按职责拆为内聚的 400–800 行模块，以向后兼容 facade re-exports 保持旧导入路径。
- `so-mcp` 调用红线：`chatgpt.job.wait` 的 `timeout_seconds` 必须 `<= 40` 并用 `wait_cursor` 轮询；遇 429/`OUTCOME_UNKNOWN`，先查 `session.list`/`work_item.activity.list`，不得反复 `session.create`，应复用同任务健康会话。
- 部署红线：仅按第 2 节命令部署。

## 4. 禁止事项

- 严禁将 `cookies.json`、`access_token.txt`、`accounts/` 或任何会话凭据提交进仓库、PR 或日志。
- 严禁在 `chatgpt-session-ops` 中新增业务控制面数据库表、审批业务规则或本地熔断开关。
- 严禁擅自改写、截断或润色上游传入的提示词正文与收割的完整回复。
- 严禁在未同步更新 `MA_PINNED_SHA` 的情况下修改跨仓契约依赖。
- 严禁直接修改 `so-mcp-worker`，或在 `/srv/chatgpt-session-ops` 下原地编辑代码；生产部署仅按第 2 节规定通过 `svc-deploy` 执行。
- 严禁泄露、打印或写入任何 secrets、tokens、cookies 或私有凭据。
