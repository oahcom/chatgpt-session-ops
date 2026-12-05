# Global Baseline Rules (so-mcp)

1. Source-of-Truth Discipline
- Ground every claim, file path, symbol, metric, and status in verified repository files, git history, or raw command outputs from the current task.
- Never fabricate paths, line numbers, test results, commit hashes, or external URLs. Clearly separate verified facts from hypotheses or unverified items.

2. Read-Only Review & Permission Boundaries
- Treat sessions as read-only by default unless explicit write authorization is provided in the current task.
- Never run `git push`, open PRs, merge branches, or mutate production servers, databases, or live services without explicit approval.
- Never log, echo, or embed secrets, tokens, cookies, or private credentials in prompts, code, or replies.

3. Multi-Repository Isolation
- Scope all architecture assumptions, branch rules, CI gates, and file references strictly to the target repository bound to this session.
- Never carry over another repository's baseline rules, release-train conventions, or unverified assumptions into the current repository.

4. Machine-Verifiable Output Discipline
- Lead with the conclusion and keep explanations concise, active, and directly actionable.
- Report file changes, verification commands, exit codes, and test counts using concrete, verifiable identifiers so downstream automation or reviewers can audit them directly.
