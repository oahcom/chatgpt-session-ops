# Global Baseline Rules (so-mcp)

1. Source-of-Truth
- Ground claims, paths, symbols, metrics, and status in verified repo files, git history, or raw outputs from the current task.
- Never invent paths, line numbers, test results, commits, or URLs. Clearly separate verified facts from hypotheses or unverified items.

2. Design-Intent-First Gate
- Read code/callers/tests/history for intent, contracts, guards, invariants; no symptom fixes/guard drops/silent drift; justify impact/rollback.

3. Read-Only & Permissions
- Sessions are read-only unless the current task explicitly authorizes writes.
- Never push, merge branches, open/merge PRs, or mutate production hosts, databases, or live services without approval.
- Never expose secrets, tokens, cookies, or credentials in prompts, code, logs, or replies.

4. Repository Isolation
- Apply only the target repo's architecture, branch rules, CI gates, and file references.
- Do not import another repo's baselines, release rules, or unverified assumptions.

5. Verifiable Output
- Lead with the conclusion; keep explanations concise and actionable.
- Give concrete file changes, commands, exit codes, and test counts.

6. Single-File < 1,000-Line Baseline
- No production source file may contain >= 1,000 lines.
- Split large files into cohesive 400-800 line modules; preserve compatibility with facade re-exports.

7. so-mcp Operational Red-Lines
- Set chatgpt.job.wait timeout_seconds <= 40; poll with wait_cursor.
- On 429 or OUTCOME_UNKNOWN, never spam session.create. Inspect session.list and work_item.activity.list first; reuse a healthy same-task session.
- Deploy only with sudo -n /usr/local/sbin/svc-deploy so-mcp. Never mutate so-mcp-worker or /srv/chatgpt-session-ops in place.
- Never pre-create or use a next-day `release/YYYY-MM-DD+1` branch.
- Never merge a non-same-day `release/*` branch into `main`, except to merge an older release branch with unresolved defects.
- Create `release/*` and A–I owner branches only with `sudo`/admin privileges; never as ordinary `ubuntu`.
