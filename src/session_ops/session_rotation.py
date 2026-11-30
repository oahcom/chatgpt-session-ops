"""Coordinate a session rotation through the trusted send CLI."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from src.session_ops.authority import AuthorityError, Principal
from src.session_ops.session_retirement import (
    RotationInProgress,
    SessionRetirementService,
)


SendNew = Callable[[str, str, str], Dict[str, Any]]


def _rotation_error(code: str, detail: str) -> AuthorityError:
    error = AuthorityError(detail)
    error.error_code = code
    return error


def _default_send_new(
    account: str,
    work_item_id: str,
    prompt_path: str,
) -> Dict[str, Any]:
    command = [
        sys.executable,
        "scripts/chatgpt_send.py",
        "--account",
        account,
        "--work-item",
        work_item_id,
        "--new",
        prompt_path,
    ]
    completed = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    output_lines = [
        line.strip()
        for line in completed.stdout.splitlines()
        if line.strip()
    ]
    if not output_lines:
        detail = completed.stderr.strip() or "send command produced no JSON output"
        raise _rotation_error("ROTATION_SEND_FAILED", detail)

    try:
        result = json.loads(output_lines[-1])
    except (TypeError, ValueError) as exc:
        raise _rotation_error(
            "ROTATION_SEND_FAILED",
            "send command output did not end with valid JSON",
        ) from exc

    if not isinstance(result, dict):
        raise _rotation_error(
            "ROTATION_SEND_FAILED",
            "send command returned a non-object result",
        )

    if completed.returncode != 0:
        detail = result.get("link_error") or result.get("detail")
        if not isinstance(detail, str) or not detail:
            detail = "send command exited with status %s" % completed.returncode
        raise _rotation_error("ROTATION_SEND_FAILED", detail)

    return result


class SessionRotationCoordinator:
    """Coordinate a rotation without depending on remote MCP session tools."""

    def __init__(
        self,
        store: Any,
        send_new: Optional[SendNew] = None,
    ) -> None:
        self.retirement = SessionRetirementService(store)
        self.send_new = send_new or _default_send_new
        self._lock = threading.RLock()
        self._inflight: Dict[Tuple[str, str, str], str] = {}
        self._claimed_rotation_ids = set()
        self._results: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
        self._errors: Dict[Tuple[str, str, str, str], BaseException] = {}

    @staticmethod
    def _principal_key(principal: Principal) -> Tuple[str, str]:
        return principal.tenant_id, principal.principal_id

    @staticmethod
    def _validate_inputs(
        account: str,
        idempotency_key: str,
        handoff_prompt: str,
    ) -> None:
        if not isinstance(account, str) or not account:
            raise AuthorityError("account is required")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise AuthorityError("idempotency_key is required")
        if not isinstance(handoff_prompt, str):
            raise AuthorityError("handoff_prompt must be text")
        if len(handoff_prompt.encode("utf-8")) > 2048:
            raise _rotation_error(
                "ROTATION_HANDOFF_TOO_LARGE",
                "handoff prompt exceeds the 2048-byte UTF-8 limit",
            )

    @staticmethod
    def _write_handoff(path: str, prompt: str) -> str:
        target = Path(path)
        target.write_bytes(prompt.encode("utf-8"))
        return str(target)

    @staticmethod
    def _send_result(
        result: Dict[str, Any],
        work_item_id: str,
    ) -> Tuple[str, str]:
        if result.get("result") != "ok" or result.get("status") != 200:
            detail = result.get("link_error") or result.get("detail")
            if not isinstance(detail, str) or not detail:
                detail = "new session send or trusted landing failed"
            raise _rotation_error("ROTATION_SEND_FAILED", detail)

        link = result.get("link")
        if not isinstance(link, dict):
            raise _rotation_error(
                "ROTATION_LINK_FAILED",
                "send command did not return a trusted session link",
            )

        link_id = link.get("link_id")
        session_id = link.get("session_id")
        if (
            not isinstance(link_id, str)
            or not link_id
            or not isinstance(session_id, str)
            or not session_id
        ):
            raise _rotation_error(
                "ROTATION_LINK_FAILED",
                "send command returned an incomplete session link",
            )

        return session_id, link_id

    @staticmethod
    def _failure_code(exc: BaseException) -> str:
        code = getattr(exc, "error_code", None)
        if isinstance(code, str) and code:
            return code
        return "ROTATION_FAILED"

    def _mark_failed(
        self,
        principal: Principal,
        rotation_id: str,
        exc: BaseException,
    ) -> None:
        try:
            run = self.retirement.get_rotation_run(principal, rotation_id)
            if run.get("status") not in ("COMPLETED", "FAILED"):
                self.retirement.advance_session_rotation(
                    principal,
                    rotation_id,
                    status="FAILED",
                    error_code=self._failure_code(exc),
                )
        except BaseException:
            # Preserve the original failure. A failed state update is
            # intentionally not treated as a successful recovery.
            pass

    def rotate(
        self,
        principal: Principal,
        *,
        work_item_id: str,
        source_session_id: str,
        state_pack_id: str,
        state_pack_hash: str,
        handoff_prompt: str,
        handoff_file: str,
        account: str,
        idempotency_key: str,
    ) -> Dict[str, Any]:
        """Create, link, and retire sessions after validating the handoff."""
        self._validate_inputs(account, idempotency_key, handoff_prompt)

        principal_key = self._principal_key(principal)
        replay_key = (
            principal_key[0],
            principal_key[1],
            work_item_id,
            idempotency_key,
        )
        inflight_key = (
            principal_key[0],
            principal_key[1],
            work_item_id,
        )

        with self._lock:
            if replay_key in self._results:
                return dict(self._results[replay_key])
            if replay_key in self._errors:
                raise self._errors[replay_key]
            if inflight_key in self._inflight:
                raise RotationInProgress(
                    "a rotation is already executing for this WorkItem"
                )
            self._inflight[inflight_key] = idempotency_key

        rotation_id = None
        retirement_committed = False
        try:
            run = self.retirement.begin_session_rotation(
                principal,
                work_item_id,
                source_session_id,
                state_pack_id,
                state_pack_hash,
            )
            rotation_id = run["rotation_id"]

            with self._lock:
                if rotation_id in self._claimed_rotation_ids:
                    raise RotationInProgress(
                        "the active rotation is already owned by another call"
                    )
                self._claimed_rotation_ids.add(rotation_id)

            if run.get("status") != "PREPARING":
                raise RotationInProgress(
                    "an active rotation already exists and cannot be replayed "
                    "safely by this coordinator instance"
                )

            prompt_path = self._write_handoff(handoff_file, handoff_prompt)

            send_result = self.send_new(
                account,
                work_item_id,
                prompt_path,
            )
            successor_session_id, link_id = self._send_result(
                send_result,
                work_item_id,
            )

            self.retirement.advance_session_rotation(
                principal,
                rotation_id,
                status="SESSION_CREATED",
            )
            self.retirement.advance_session_rotation(
                principal,
                rotation_id,
                status="LINKED",
                successor_session_id=successor_session_id,
            )
            self.retirement.advance_session_rotation(
                principal,
                rotation_id,
                status="LINKED_RETIRE_PENDING",
                successor_session_id=successor_session_id,
            )

            source_link = self.retirement.store.get_active_link(
                principal,
                source_session_id,
            )
            if source_link is None:
                raise _rotation_error(
                    "ROTATION_SOURCE_LINK_MISSING",
                    "source session no longer has an active link",
                )

            retirement_result = self.retirement.retire_session(
                principal,
                source_session_id,
                expected_link_id=source_link.link_id,
                successor_session_id=successor_session_id,
                state_pack_id=state_pack_id,
                rotation_id=rotation_id,
                idempotency_key=idempotency_key,
            )
            retirement_committed = True

            completed = self.retirement.advance_session_rotation(
                principal,
                rotation_id,
                status="COMPLETED",
                successor_session_id=successor_session_id,
            )

            result = {
                "rotation_id": rotation_id,
                "status": completed["status"],
                "source_session_id": source_session_id,
                "successor_session_id": successor_session_id,
                "link_id": link_id,
                "retirement": retirement_result,
            }
            with self._lock:
                self._results[replay_key] = dict(result)
            return result

        except BaseException as exc:
            if rotation_id is not None and not retirement_committed:
                self._mark_failed(principal, rotation_id, exc)
            with self._lock:
                self._errors[replay_key] = exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(inflight_key, None)
