from pathlib import Path
import subprocess


def test_deploy_manifest_contains_only_live_mcp_event_modules():
    root = Path(__file__).resolve().parents[1]
    paths = {
        line.strip()
        for line in (root / "deploy" / "paths.txt").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert {
        "scripts/run_mcp_server.py",
        "scripts/chatgpt_send.py",
        "scripts/pow_solver.py",
        "src/session_ops/mcp_events.py",
        "src/session_ops/chatgpt_direct_client.py",
        "src/session_ops/mcp_event_dispatcher.py",
        "src/session_ops/sqlite_security.py",
        "src/session_ops/scopes.py",
    } <= paths
    assert "src/session_ops/mcp_event_collector.py" not in paths
    assert "src/session_ops/sender_gateway_client.py" not in paths


def test_service_uses_the_immutable_runtime_artifact():
    root = Path(__file__).resolve().parents[1]
    service = (root / "deploy" / "so-mcp.service").read_text()
    assert "WorkingDirectory=/srv/chatgpt-session-ops" in service
    assert "ExecStart=/srv/chatgpt-session-ops/.venv/bin/python -m scripts.run_mcp_server" in service
    assert "/opt/so-mcp" not in service
    assert "SenderGatewayClient" not in service
    assert "Group=chatgpt-sender" in service
    assert "Environment=CHATGPT_SESSION_OPS_ACCOUNTS_DIR=/var/lib/chatgpt-session-ops/accounts" in service
    assert "Environment=CHATGPT_SESSION_OPS_RUNTIME_DIR=/var/lib/so-mcp/chatgpt-session-ops" in service
    assert "ReadWritePaths=/var/lib/so-mcp" in service
    assert "ReadOnlyPaths=/var/lib/chatgpt-session-ops/accounts" in service
    assert "TimeoutStopSec=1900" in service
    assert "LimitNOFILE=8192:524288" in service
    assert "UMask=0077" in service
    assert "Group=chatgpt-sender" in service
    assert "ReadOnlyPaths=/var/lib/chatgpt-session-ops/accounts" in service


def test_deploy_runbook_documents_least_privilege_vault_permissions():
    root = Path(__file__).resolve().parents[1]
    docs = (root / "docs" / "DEPLOY-so-mcp.md").read_text()
    assert "`0710`" in docs
    assert "`0750`" in docs
    assert "`0640`" in docs
    assert "must not be writable" in docs


def test_deploy_runbook_documents_events_opt_in_and_oauth_scope_gate():
    root = Path(__file__).resolve().parents[1]
    docs = (root / "docs" / "DEPLOY-so-mcp.md").read_text()
    assert "SO_MCP_EVENTS_KEY_FILE" in docs
    assert "SO_MCP_EVENTS_DB" in docs
    assert "session_ops.chatgpt.session.read" in docs
    assert "session_ops.chatgpt.session.write" in docs
    assert "does not prove" in docs
    assert "real ChatGPT Work" in docs
    assert "/readyz" in docs
    assert "oldest_pending_age_seconds" in docs
    assert "never returns event IDs" in docs
    assert "immutable for the lifetime" in docs
    assert "SQLite's online backup API" in docs
    recovery = (root / "docs" / "mcp-events-poc.md").read_text()
    assert "DELETE FROM event_subscriptions" in recovery
    assert "event_key_metadata WHERE singleton=1" in recovery


def test_runtime_scope_module_is_in_the_deployment_artifact():
    root = Path(__file__).resolve().parents[1]
    paths = {
        line.strip()
        for line in (root / "deploy" / "paths.txt").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    launcher = (root / "scripts" / "run_mcp_server.py").read_text()
    server = (root / "src" / "session_ops" / "mcp_server.py").read_text()
    assert "from src.session_ops.scopes import SUPPORTED_SCOPES" in launcher
    assert "from src.session_ops.scopes import (" in server
    assert "src/session_ops/scopes.py" in paths


def test_manifest_paths_exactly_match_the_documented_release_archive():
    root = Path(__file__).resolve().parents[1]
    managed = {
        line.strip()
        for line in (root / "deploy" / "paths.txt").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    archive_roots = (
        "scripts/run_mcp_server.py",
        "scripts/chatgpt_send.py",
        "scripts/chatgpt_send_pkg",
        "scripts/pow_solver.py",
        "scripts/baseline_prefix.py",
        "scripts/sync_aimba_baseline.py",
        "scripts/sync_repo_baselines.py",
        "config/global-baseline-prompt.md",
        "src",
        "requirements-mcp.txt",
        "tools/verify_deploy.py",
        "tools/verify_so_mcp_rollout.py",
    )
    archived = set()
    for archive_root in archive_roots:
        output = subprocess.check_output(
            ["git", "ls-tree", "-r", "--name-only", "HEAD", archive_root],
            cwd=root,
            text=True,
        )
        archived.update(line for line in output.splitlines() if line)
    assert managed == archived, (
        "deploy/paths.txt must exactly match the release git-archive selection; "
        f"missing={sorted(archived - managed)}, extra={sorted(managed - archived)}"
    )


def test_deploy_doc_documents_baseline_sync_systemd_units():
    doc_text = Path("docs/DEPLOY-so-mcp.md").read_text(encoding="utf-8")
    for required_token in (
        "deploy/aimba-baseline-sync.service",
        "deploy/aimba-baseline-sync.timer",
        "systemctl daemon-reload",
        "systemctl enable --now aimba-baseline-sync.timer",
        "/var/lib/aimba/baseline_digest.md",
    ):
        assert required_token in doc_text, f"missing {required_token} in docs/DEPLOY-so-mcp.md"
