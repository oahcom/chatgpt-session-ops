"""Bounded pre-POST account cooldown deferral helpers for direct client operations."""

from __future__ import annotations

from .common import *  # noqa: F401,F403

DEFAULT_SEND_COOLDOWN_MAX_WAIT_SECONDS = 105.0
DEFAULT_SEND_COOLDOWN_MAX_DEFERRALS = 3
NON_DEFERRABLE_COOLDOWN_TOKENS = ("401", "403", "auth_unavailable", "quarantine")


def get_send_cooldown_max_wait_seconds(client) -> float:
    raw = getattr(
        client,
        "_send_cooldown_max_wait_seconds",
        os.getenv(
            "SO_MCP_SEND_COOLDOWN_MAX_WAIT_SEC",
            str(DEFAULT_SEND_COOLDOWN_MAX_WAIT_SECONDS),
        ),
    )
    try:
        val = float(raw)
        if math.isfinite(val) and val >= 0.0:
            return val
    except (TypeError, ValueError):
        pass
    return DEFAULT_SEND_COOLDOWN_MAX_WAIT_SECONDS


def resolve_deferrable_account_cooldown_until(
    client, account: str, *, include_rotation: bool = True, cooldown_scope: str = "harvest"
) -> tuple[bool, float | None]:
    """Inspect whether an account is currently blocked by cooldown.

    Returns ``(is_blocked, cooldown_until_epoch)``.
    ``cooldown_until_epoch`` is ``None`` when the account is unavailable for a
    non-deferrable reason (e.g., 401 auth rejection, 403 policy block, or
    unknown/unbounded unavailability), signaling callers to fail closed
    immediately without waiting.
    """
    now = time.time()
    blocked = False
    deferrable_until = 0.0

    if include_rotation:
        rotation = client._load_rotation_state()
        if client._cli.is_unavailable(rotation, account):
            blocked = True
            entry = (
                (rotation.get("unavailable") or {}).get(account)
                if isinstance(rotation, dict)
                else None
            )
            if not isinstance(entry, dict):
                return True, None
            reason = str(entry.get("reason") or "").lower()
            if any(tok in reason for tok in NON_DEFERRABLE_COOLDOWN_TOKENS):
                return True, None
            try:
                epoch = float(entry.get("epoch"))
                ttl = float(entry.get("ttl"))
            except (TypeError, ValueError):
                return True, None
            if not (math.isfinite(epoch) and math.isfinite(ttl) and ttl >= 0.0):
                return True, None
            rot_until = epoch + ttl
            if rot_until <= now:
                return True, None
            deferrable_until = max(deferrable_until, rot_until)

    if getattr(client, "_db_lock", None) is not None:
        getter = client._get_submit_cooldown_until if cooldown_scope == "submit" else client._get_harvest_cooldown_until
        scoped_until = float(getter(account) or 0.0)
        if scoped_until > now:
            blocked = True
            deferrable_until = max(deferrable_until, scoped_until)

    if not blocked:
        return False, None
    return True, deferrable_until


def wait_for_account_cooldown_or_raise(
    client,
    account: str,
    *,
    error_detail: str,
    include_rotation: bool = True,
    allow_wait: bool = True,
    cooldown_scope: str = "harvest",
) -> None:
    """Defer pre-POST admission until a bounded cooldown expires, else fail closed."""
    max_wait = client._get_send_cooldown_max_wait_seconds()
    total_waited = 0.0
    max_deferrals = DEFAULT_SEND_COOLDOWN_MAX_DEFERRALS
    for deferral_idx in range(max_deferrals + 1):
        blocked, cooldown_until = client._resolve_deferrable_account_cooldown_until(
            account, include_rotation=include_rotation, cooldown_scope=cooldown_scope
        )
        if not blocked:
            return
        if not allow_wait or cooldown_until is None or deferral_idx >= max_deferrals:
            raise SessionOpsError("RESOURCE_EXHAUSTED", error_detail, retryable=True)
        remaining = cooldown_until - time.time()
        if remaining <= 0.0:
            continue
        if total_waited + remaining > max_wait:
            raise SessionOpsError("RESOURCE_EXHAUSTED", error_detail, retryable=True)
        jitter_fn = getattr(client, "_jitter_fn", random.uniform)
        jitter = max(0.0, float(jitter_fn(0.5, 2.0)))
        sleep_sec = remaining + jitter
        logger.info(
            "chatgpt_submit_cooldown_deferred account=%s remaining=%.2fs jitter=%.2fs total_waited=%.2fs max_wait=%.2fs",
            account,
            remaining,
            jitter,
            total_waited,
            max_wait,
        )
        sleep_fn = getattr(client, "_sleep_fn", time.sleep)
        sleep_fn(sleep_sec)
        total_waited += sleep_sec
