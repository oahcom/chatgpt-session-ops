# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

def atomic_write_conv_map(data, lock_held=False):
    """
    Persist the conversation registry atomically.

    Normal callers use _save_json(), which acquires the cross-process lock.
    Migration may pass lock_held=True after acquiring _file_lock itself.

    Never perform an unlocked write.
    """
    if not isinstance(data, dict):
        raise ValueError("conversation registry must be a dictionary")

    # DECISION-144 D3：任何写注册表的入口都必须过单调性守卫。
    # 调用方若已持锁（lock_held=True），这里只读不写，不会二次加锁。
    if lock_held:
        _registry_guard(CONV_MAP_FILE, _load_json(CONV_MAP_FILE, {}), data)
        _atomic_write(CONV_MAP_FILE, json.dumps(data, ensure_ascii=False, indent=2))
        _registry_commit_baseline(CONV_MAP_FILE, data)
    else:
        _save_json(CONV_MAP_FILE, data)
def _read_conv_map_for_migration():
    """
    Read the registry while its cross-process lock is held.

    Unlike the general-purpose _load_json(), this function refuses to
    replace a malformed registry with an empty dictionary.

    A corrupt source is preserved for operator diagnosis.
    """
    try:
        with open(CONV_MAP_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}

    if not isinstance(data, dict):
        raise ValueError("conversation registry root must be an object")

    return data
def _normalize_conv_registry_record(conv_id, raw):
    """
    Return (normalized_record, diagnostic).

    Invalid entries are preserved by the caller.
    Valid dictionary metadata is preserved without interpretation.
    """
    try:
        validated_id = safe_id(conv_id, "conversation id")
    except (TypeError, ValueError) as exc:
        return None, "invalid conversation id: %s" % exc

    if validated_id != conv_id:
        return None, "conversation id requires normalization"

    if isinstance(raw, str):
        if not validate_account_identity(raw):
            return None, "invalid legacy account identity"

        return {
            "account": raw,
            "prompt": None,
            "ts": None,
        }, None

    if not isinstance(raw, dict):
        return None, "record must be an object or legacy account string"

    account = raw.get("account")

    if not validate_account_identity(account):
        return None, "invalid or missing account identity"

    # Preserve every existing field, including note and free-form owner.
    # Missing ts is historical absence, not a reason to invent a timestamp.
    return dict(raw), None
def migrate_conv_accounts():
    """
    Convert valid legacy string records into canonical dictionary records.

    Safety:
    - Acquires the existing cross-process lock.
    - Reads the latest registry inside the lock.
    - Preserves malformed records and reports diagnostics.
    - Preserves all valid existing dictionary metadata.
    - Writes only when an actual conversion is required.
    - Uses atomic replacement.
    - Is idempotent.

    Returns a bounded summary dictionary.
    """
    summary = {
        "status": "ok",
        "total": 0,
        "migrated": 0,
        "unchanged": 0,
        "invalid": [],
        "changed": False,
    }

    with _file_lock(CONV_MAP_FILE, timeout=LOCK_TIMEOUT_SEC, strict=True):
        data = _read_conv_map_for_migration()
        summary["total"] = len(data)

        normalized = dict(data)
        changed = False

        for conv_id, raw in data.items():
            record, diagnostic = _normalize_conv_registry_record(
                conv_id, raw
            )

            if diagnostic is not None:
                summary["invalid"].append({
                    "conv_id": str(conv_id)[:80],
                    "reason": diagnostic,
                })
                summary["unchanged"] += 1
                continue

            if isinstance(raw, str):
                normalized[conv_id] = record
                summary["migrated"] += 1
                changed = True
            else:
                summary["unchanged"] += 1

        if changed:
            atomic_write_conv_map(normalized, lock_held=True)

        summary["changed"] = changed

    return summary
def record_conv(conv_id, account, prompt_file):
    """
    Register a successfully created/used conversation.

    Ownership cannot be silently transferred to a different account.
    Existing unrelated metadata is preserved.
    """
    if not conv_id:
        return

    try:
        conv_id = safe_id(conv_id, "conversation id")
    except (TypeError, ValueError) as exc:
        print(
            "WARN: 拒绝登记非法 conv_id：%r (%s)" % (conv_id, exc),
            flush=True,
        )
        return

    if not validate_account_identity(account):
        print(
            "WARN: 拒绝登记非法 account identity：%r" % (account,),
            flush=True,
        )
        return

    try:
        account_identity = normalize_account_identity(account)

        def mutate(data):
            if not isinstance(data, dict):
                raise ValueError("conversation registry must be a dictionary")

            exists = conv_id in data
            existing = data.get(conv_id)

            if exists:
                if isinstance(existing, str):
                    existing_account = existing
                    existing_metadata = {
                        "account": existing,
                    }
                elif isinstance(existing, dict):
                    existing_account = existing.get("account")
                    existing_metadata = dict(existing)
                else:
                    print(
                        "WARN: 会话归属记录格式非法，拒绝覆盖：%s"
                        % conv_id,
                        flush=True,
                    )
                    return False

                if not validate_account_identity(existing_account):
                    print(
                        "WARN: 会话归属记录身份非法，拒绝覆盖：%s"
                        % conv_id,
                        flush=True,
                    )
                    return False

                owner = existing_metadata.get("owner")
                if validate_account_identity(owner):
                    if (
                        normalize_account_identity(owner)
                        != normalize_account_identity(existing_account)
                    ):
                        print(
                            "WARN: 会话归属 owner/account 冲突，拒绝覆盖：%s"
                            % conv_id,
                            flush=True,
                        )
                        return False

                if (
                    normalize_account_identity(existing_account)
                    != account_identity
                ):
                    print(
                        "WARN: 会话归属冲突，拒绝覆盖：%s "
                        "(registered=%s, requested=%s)"
                        % (conv_id, existing_account, account),
                        flush=True,
                    )
                    return False

            else:
                existing_metadata = None

            if existing_metadata is None:
                record = {
                    "account": account,
                    "prompt": prompt_file,
                    "ts": _now(),
                }
            else:
                # Keep the historical spelling of account (e.g. default)
                # and preserve all unrelated metadata.
                record = existing_metadata
                record["prompt"] = prompt_file
                record["ts"] = _now()

            data[conv_id] = record

        _update_json(CONV_MAP_FILE, mutate, {})

    except LockTimeout as exc:
        print(
            "WARN: 会话归属登记失败（锁超时，本次未写入）：%s"
            % exc,
            flush=True,
        )
def register_conversations_batch(registrations):
    """
    Register a batch of conversations in one locked atomic replacement.

    The function:
    - Acquires the same strict cross-process registry lock as record_conv.
    - Reads the latest registry only after acquiring the lock.
    - Validates every candidate before making any change.
    - Preserves existing records when ownership already matches.
    - Rejects legacy strings and malformed/conflicting existing records.
    - Writes at most once through _atomic_write.
    - Re-reads and verifies the committed registry before releasing the lock.

    Returns the verified registered list.

    Raises on any validation, lock, read, write, or verification failure.
    No partial batch is intentionally committed.
    """
    if not isinstance(registrations, (list, tuple)):
        raise TypeError("registrations must be a list or tuple")

    normalized_candidates = []
    candidate_accounts = {}

    for registration in registrations:
        if not isinstance(registration, dict):
            raise ValueError("registration must be a dictionary")

        try:
            conv_id = safe_id(
                registration.get("id"),
                "conversation id",
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "invalid conversation id in batch: %r"
                % (registration.get("id"),)
            ) from exc

        account = registration.get("account")
        if not validate_account_identity(account):
            raise ValueError(
                "invalid account identity in batch: id=%s account=%r"
                % (conv_id, account)
            )

        canonical_account = normalize_account_identity(account)

        previous_account = candidate_accounts.get(conv_id)
        if previous_account is not None:
            if previous_account != canonical_account:
                raise ValueError(
                    "duplicate batch id has conflicting accounts: %s"
                    % conv_id
                )
            # Identical duplicate input is deduplicated.
            continue

        candidate_accounts[conv_id] = canonical_account
        normalized_candidates.append({
            "id": conv_id,
            "account": account,
            "canonical_account": canonical_account,
        })

    with _file_lock(
        CONV_MAP_FILE,
        timeout=LOCK_TIMEOUT_SEC,
        strict=True,
    ):
        registry = _read_conv_map_for_migration()
        registry_before = dict(registry) if isinstance(registry, dict) else registry

        if not isinstance(registry, dict):
            raise ValueError(
                "conversation registry must be a dictionary"
            )

        # Validate the complete candidate set before changing the registry.
        additions = []

        for candidate in normalized_candidates:
            conv_id = candidate["id"]
            requested_account = candidate["account"]
            requested_canonical = candidate["canonical_account"]

            if conv_id not in registry:
                additions.append({
                    "id": conv_id,
                    "account": requested_account,
                })
                continue

            existing = registry[conv_id]

            # Stage 2 policy: legacy bare strings are not canonical
            # ownership records. They must go through migrate_conv_accounts.
            if isinstance(existing, str):
                raise ValueError(
                    "legacy string registry record requires migration: %s"
                    % conv_id
                )

            if not isinstance(existing, dict):
                raise ValueError(
                    "registry record format is invalid: %s" % conv_id
                )

            existing_account = existing.get("account")
            if not validate_account_identity(existing_account):
                raise ValueError(
                    "registry record account is invalid: %s" % conv_id
                )

            owner = existing.get("owner")
            if validate_account_identity(owner):
                if (
                    normalize_account_identity(owner)
                    != normalize_account_identity(existing_account)
                ):
                    raise ValueError(
                        "registry owner/account conflict: %s" % conv_id
                    )

            existing_canonical = normalize_account_identity(
                existing_account
            )
            if existing_canonical != requested_canonical:
                raise ValueError(
                    "registry account conflict: id=%s registered=%s "
                    "requested=%s"
                    % (conv_id, existing_account, requested_account)
                )

        # No registry mutation occurs until every candidate has passed.
        for item in additions:
            registry[item["id"]] = {
                "account": item["account"],
                "prompt": None,
                "ts": _now(),
            }

        if additions:
            _registry_guard(CONV_MAP_FILE, registry_before, registry)
            _atomic_write(
                CONV_MAP_FILE,
                json.dumps(
                    registry,
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            _registry_commit_baseline(CONV_MAP_FILE, registry)

        # Verify the actual on-disk result while still holding the lock.
        final_registry = _read_conv_map_for_migration()

        if not isinstance(final_registry, dict):
            raise ValueError(
                "conversation registry is not a dictionary after write"
            )

        registered = []

        for candidate in normalized_candidates:
            conv_id = candidate["id"]
            expected_canonical = candidate["canonical_account"]
            record = final_registry.get(conv_id)

            if not isinstance(record, dict):
                raise RuntimeError(
                    "batch registration verification failed: %s"
                    % conv_id
                )

            actual_account = record.get("account")
            if not validate_account_identity(actual_account):
                raise RuntimeError(
                    "batch registration account verification failed: %s"
                    % conv_id
                )

            if (
                normalize_account_identity(actual_account)
                != expected_canonical
            ):
                raise RuntimeError(
                    "batch registration ownership verification failed: %s"
                    % conv_id
                )

            owner = record.get("owner")
            if validate_account_identity(owner):
                if (
                    normalize_account_identity(owner)
                    != normalize_account_identity(actual_account)
                ):
                    raise RuntimeError(
                        "batch registration owner verification failed: %s"
                        % conv_id
                    )

            registered.append({
                "id": conv_id,
                "account": actual_account,
            })

        # DECISION-151：`registered` 是「已验证归属的候选数」，不是「本次新增数」。
        # 传入已存在的候选时 registered 照常返回全部，但磁盘可能一字未写。
        # 幂等性判据必须是 added_count，不能用 registered 长度代替。
        _batch_last_added = len(additions)
        register_conversations_batch.last_added_count = _batch_last_added

        return registered
def restore_conv_map_minimal(candidate):
    """
    Restore missing conversation ownership records from an audited candidate.

    Safety properties:
      - Acquires the same strict registry lock used by normal writers.
      - Re-reads the live registry while holding that lock.
      - Never replaces or edits an existing registry entry.
      - Adds only valid, unambiguous candidate entries whose IDs are absent.
      - Converts validated legacy account strings to canonical records.
      - Performs at most one atomic write.
      - Reads the registry back under the lock and verifies the write.
      - Never prunes the registry.

    Returns a report. Conflicting candidate entries are reported and skipped.
    Raises on registry corruption/quarantine, invalid registry shape, lock
    timeout, write failure, or failed read-back verification.
    """
    if not isinstance(candidate, dict):
        raise ValueError("restore candidate must be a dictionary")

    path = CONV_MAP_FILE
    added = []
    preserved = []
    conflicts = []
    invalid_ids = 0

    def _canonical_candidate_record(raw):
        # Legacy strings are accepted only when the string itself is a
        # valid account identity. They are converted to the Stage 2 shape.
        if isinstance(raw, str):
            if not validate_account_identity(raw):
                return None, "invalid_legacy_account"
            return {
                "account": raw,
                "prompt": None,
                "ts": None,
            }, None

        if not isinstance(raw, dict):
            return None, "invalid_record_type"

        record = dict(raw)
        account = record.get("account")
        if not validate_account_identity(account):
            return None, "invalid_account"

        owner = record.get("owner")
        if validate_account_identity(owner):
            try:
                if (
                    normalize_account_identity(owner)
                    != normalize_account_identity(account)
                ):
                    return None, "owner_account_conflict"
            except (TypeError, ValueError):
                return None, "invalid_owner_identity"

        return record, None

    # All reads, comparisons, writes, and verification occur under the
    # exact same lock used by normal registry writers.
    with _file_lock(path, timeout=LOCK_TIMEOUT_SEC, strict=True):
        existed_before_read = os.path.exists(path)
        live = _load_json(path, {})

        # _load_json quarantines malformed JSON and returns the default.
        # Detect that transition and abort rather than treating corruption
        # as an empty registry and writing over the recovery state.
        if existed_before_read and not os.path.exists(path):
            raise RuntimeError(
                "registry was quarantined during restore; refusing to write"
            )

        if not isinstance(live, dict):
            raise RuntimeError(
                "live conversation registry is not a dictionary; refusing restore"
            )

        merged = dict(live)

        for raw_id, raw_record in candidate.items():
            try:
                conv_id = safe_id(raw_id, "conversation id")
            except (TypeError, ValueError):
                invalid_ids += 1
                conflicts.append({
                    "id": None,
                    "reason": "invalid_candidate_id",
                })
                continue

            candidate_record, reason = _canonical_candidate_record(raw_record)
            if reason:
                conflicts.append({
                    "id": conv_id,
                    "reason": reason,
                })
                continue

            # Existing live data always wins. Never replace an existing
            # entry with the older candidate snapshot.
            if conv_id in live:
                preserved.append(conv_id)

                live_record = live[conv_id]
                live_canonical, live_reason = _canonical_candidate_record(
                    live_record
                )

                if live_reason:
                    conflicts.append({
                        "id": conv_id,
                        "reason": "existing_live_record_" + live_reason,
                    })
                    continue

                try:
                    same_owner = (
                        normalize_account_identity(
                            live_canonical["account"]
                        )
                        == normalize_account_identity(
                            candidate_record["account"]
                        )
                    )
                except (KeyError, TypeError, ValueError):
                    same_owner = False

                if not same_owner:
                    conflicts.append({
                        "id": conv_id,
                        "reason": "live_candidate_account_conflict",
                    })
                continue

            # Candidate record is absent from the live registry and has
            # passed ID, account, and owner validation.
            merged[conv_id] = candidate_record
            added.append(conv_id)

        # One atomic write only, and only if there is something to add.
        # Deliberately bypass record_conv() pruning: recovery must not
        # delete historical records to enforce the normal 500-entry cap.
        if added:
            _registry_guard(path, live, merged)
            _atomic_write(
                path,
                json.dumps(merged, ensure_ascii=False, indent=2),
            )
            _registry_commit_baseline(path, merged)

        # Read back under the same lock. Detect quarantine here as well.
        existed_before_verify = os.path.exists(path)
        verified = _load_json(path, {})

        if existed_before_verify and not os.path.exists(path):
            raise RuntimeError(
                "registry was quarantined during restore verification"
            )

        if not isinstance(verified, dict):
            raise RuntimeError(
                "registry read-back is not a dictionary"
            )

        if verified != merged:
            raise RuntimeError(
                "registry read-back mismatch; restore verification failed"
            )

        for conv_id in added:
            if conv_id not in verified:
                raise RuntimeError(
                    "restored conversation missing after read-back: %s"
                    % conv_id
                )

    return {
        "status": "ok",
        "added": added,
        "added_count": len(added),
        "preserved": preserved,
        "preserved_count": len(preserved),
        "conflicts": conflicts,
        "conflict_count": len(conflicts),
        "invalid_ids": invalid_ids,
        "final_count": len(verified),
        "pruned": 0,
    }
