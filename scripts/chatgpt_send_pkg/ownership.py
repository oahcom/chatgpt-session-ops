# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

def _ownership_record_account_items(account, items, observations):
    invalid_ids = 0
    for item in items:
        if not isinstance(item, dict):
            continue

        raw_id = item.get("id")
        try:
            conv_id = safe_id(raw_id, "conversation id")
        except (TypeError, ValueError):
            invalid_ids += 1
            continue

        if conv_id != raw_id:
            invalid_ids += 1
            continue

        observations.setdefault(conv_id, set()).add(account)
    return invalid_ids


def _ownership_collect_observations(enumeration_results, configured):
    enumeration = {}
    all_complete = True
    observations = {}
    invalid_ids = 0

    for account in configured:
        result = enumeration_results.get(account)
        if not isinstance(result, dict):
            result = {
                "status": None,
                "error": "account was not enumerated",
                "items": [],
                "state": "not_attempted",
            }

        status = result.get("status")
        error = result.get("error") or ""
        state = result.get("state") or (
            "complete" if status == 200 and not error else "failed"
        )
        successful = (
            state == "complete"
            and status == 200
            and not error
        )

        enumeration[account] = {
            "state": "complete" if successful else state,
            "status": status,
            "error": error,
        }

        if not successful:
            all_complete = False
            continue

        items = result.get("items")
        if not isinstance(items, list):
            enumeration[account]["state"] = "failed"
            enumeration[account]["error"] = (
                "invalid internal item collection"
            )
            all_complete = False
            continue

        invalid_ids += _ownership_record_account_items(
            account, items, observations
        )

    return enumeration, all_complete, observations, invalid_ids


def _ownership_check_registry_conflict(conv_id, observed_accounts, existing):
    if not isinstance(existing, dict):
        return {
            "id": conv_id,
            "observed_accounts": observed_accounts,
            "registry_account": None,
            "reason": (
                "existing registry record is not a canonical dictionary"
            ),
        }

    registry_account = existing.get("account")
    if not validate_account_identity(registry_account):
        return {
            "id": conv_id,
            "observed_accounts": observed_accounts,
            "registry_account": None,
            "reason": "existing registry account is invalid",
        }

    observed_account = observed_accounts[0]
    try:
        registry_canonical = normalize_account_identity(registry_account)
        observed_canonical = normalize_account_identity(observed_account)
    except (TypeError, ValueError):
        return {
            "id": conv_id,
            "observed_accounts": observed_accounts,
            "registry_account": registry_account,
            "reason": "account identity normalization failed",
        }

    owner = existing.get("owner")
    if validate_account_identity(owner):
        try:
            owner_canonical = normalize_account_identity(owner)
        except (TypeError, ValueError):
            owner_canonical = None

        if (
            owner_canonical is not None
            and owner_canonical != registry_canonical
        ):
            return {
                "id": conv_id,
                "observed_accounts": observed_accounts,
                "registry_account": registry_account,
                "reason": "registry owner disagrees with registry account",
            }

    if registry_canonical != observed_canonical:
        return {
            "id": conv_id,
            "observed_accounts": observed_accounts,
            "registry_account": registry_account,
            "reason": "observed account disagrees with registered owner",
        }

    return None


def _ownership_reconcile_observed(observations, registry, configured):
    duplicates = []
    observed_not_registered = []
    registry_conflicts = []
    eligible_registrations = []

    for conv_id, accounts in sorted(observations.items()):
        observed_accounts = sorted(accounts)
        if len(observed_accounts) > 1:
            duplicates.append({
                "id": conv_id,
                "accounts": observed_accounts,
                "status": "duplicate_observation",
            })
            continue

        observed_account = observed_accounts[0]
        if conv_id not in registry:
            observed_not_registered.append({
                "id": conv_id,
                "account": observed_account,
            })
            if (
                observed_account in configured
                and observed_account != "nologin"
            ):
                eligible_registrations.append({
                    "id": conv_id,
                    "account": observed_account,
                })
            continue

        conflict = _ownership_check_registry_conflict(
            conv_id, observed_accounts, registry.get(conv_id)
        )
        if conflict is not None:
            registry_conflicts.append(conflict)

    return (
        duplicates,
        observed_not_registered,
        registry_conflicts,
        eligible_registrations,
    )


def _ownership_classify_unobserved_registry(registry, observed_ids):
    registered_not_observed = []
    malformed_registry_records = []

    for conv_id, record in registry.items():
        if conv_id in observed_ids:
            continue

        if isinstance(record, str):
            if not validate_account_identity(record):
                malformed_registry_records.append({
                    "id": conv_id,
                    "reason": "legacy registry account identity is invalid",
                })
                continue
            if record != "nologin":
                registered_not_observed.append({
                    "id": conv_id,
                    "account": record,
                })
            continue

        if not isinstance(record, dict):
            malformed_registry_records.append({
                "id": conv_id,
                "reason": (
                    "registry record is neither a dictionary "
                    "nor a legacy account string"
                ),
            })
            continue

        account = record.get("account")
        if not validate_account_identity(account):
            malformed_registry_records.append({
                "id": conv_id,
                "reason": "registry record account is missing or invalid",
            })
            continue

        if account != "nologin":
            registered_not_observed.append({
                "id": conv_id,
                "account": account,
            })

    return registered_not_observed, malformed_registry_records


def reconcile_conversation_ownership(
    enumeration_results,
    registry_snapshot,
    configured_accounts,
):
    """Compare complete per-account observations with a registry snapshot.

    enumeration_results maps account names to:
        {"status": int, "error": str, "items": list, "state": str}

    state is "complete", "failed", or "not_attempted".
    A successful result requires status == 200 and an empty error.
    This function is pure: it does not read or write files.
    """
    configured = tuple(configured_accounts)
    registry = (
        registry_snapshot
        if isinstance(registry_snapshot, dict)
        else {}
    )

    enumeration, all_complete, observations, invalid_ids = (
        _ownership_collect_observations(enumeration_results, configured)
    )
    (
        duplicates,
        observed_not_registered,
        registry_conflicts,
        eligible_registrations,
    ) = _ownership_reconcile_observed(observations, registry, configured)
    registered_not_observed, malformed_registry_records = (
        _ownership_classify_unobserved_registry(registry, set(observations))
    )

    if not all_complete:
        eligible_registrations = []

    return {
        "complete": all_complete,
        "enumeration": enumeration,
        "eligible_registrations": eligible_registrations,
        "registered": [],
        "registered_not_observed": registered_not_observed,
        "observed_not_registered": observed_not_registered,
        "duplicates": duplicates,
        "registry_conflicts": registry_conflicts,
        "malformed_registry_records": malformed_registry_records,
        "invalid_ids": invalid_ids,
    }


def _ownership_run_git(root, *args):
    import subprocess

    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(
            "git %s failed in declared root: %s"
            % (" ".join(args), detail or "exit %d" % completed.returncode)
        )
    return completed.stdout.strip()


def _ownership_normalize_git_origin(origin):
    normalized = origin.strip().lower()
    if normalized.startswith("git@github.com:"):
        normalized = "https://github.com/" + normalized[len("git@github.com:"):]
    elif normalized.startswith("ssh://git@github.com/"):
        normalized = (
            "https://github.com/" + normalized[len("ssh://git@github.com/"):]
        )
    if normalized.endswith(".git"):
        normalized = normalized[:-4]
    return normalized.rstrip("/")


def require_trusted_worktree_root():
    """Require an explicitly declared B-side Git worktree.

    This function must run before any src.session_ops import.
    The script's own location and the current working directory are not
    trust signals. The caller must explicitly set SO_MCP_TRUSTED_ROOT.
    """
    from pathlib import Path

    raw_root = os.environ.get("SO_MCP_TRUSTED_ROOT")
    if not raw_root:
        raise RuntimeError(
            "SO_MCP_TRUSTED_ROOT is not set; "
            "--work-item is permitted only from the declared B-side worktree"
        )

    declared = Path(raw_root).expanduser()
    if not declared.is_absolute():
        raise RuntimeError(
            "SO_MCP_TRUSTED_ROOT must be an absolute path"
        )

    try:
        root = declared.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(
            "SO_MCP_TRUSTED_ROOT does not resolve to an existing directory: %s"
            % exc
        ) from exc

    if not root.is_dir():
        raise RuntimeError(
            "SO_MCP_TRUSTED_ROOT is not a directory: %s" % root
        )

    git_marker = root / ".git"
    if not git_marker.exists():
        raise RuntimeError(
            "declared root has no .git worktree marker: %s" % root
        )

    required_files = (
        root / "src" / "session_ops" / "authority.py",
        root / "src" / "session_ops" / "work_items.py",
    )
    for required in required_files:
        if not required.is_file():
            raise RuntimeError(
                "declared worktree is missing required source file: %s"
                % required
            )

    reported_root = Path(
        _ownership_run_git(root, "rev-parse", "--show-toplevel")
    ).resolve(strict=True)

    if reported_root != root:
        raise RuntimeError(
            "declared root is not the Git worktree top level "
            "(declared=%s, git=%s)" % (root, reported_root)
        )

    origin = _ownership_run_git(root, "remote", "get-url", "origin")
    normalized_origin = _ownership_normalize_git_origin(origin)

    expected_origin = "https://github.com/oahcom/chatgpt-session-ops"
    if normalized_origin != expected_origin:
        raise RuntimeError(
            "Git origin does not identify the trusted repository "
            "(expected=%s, actual=%s)"
            % (expected_origin, origin)
        )

    # Explicitly prioritize this verified worktree. Do not rely on cwd,
    # script-relative import behavior, or an incidental src/ directory.
    root_text = str(root)
    sys.path[:] = [
        entry for entry in sys.path
        if entry and os.path.realpath(entry) != root_text
    ]
    sys.path.insert(0, root_text)

    return root
