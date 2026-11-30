#!/usr/bin/env python3
"""Run one SO session rotation through the trusted ChatGPT send CLI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict

# Verify against the SecureWorkItemStore constructor signature when rebasing.
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from src.session_ops.authority import Principal, SecureWorkItemStore
from src.session_ops.session_rotation import SessionRotationCoordinator


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Rotate an SO session using a bounded handoff prompt."
    )
    parser.add_argument("--database", required=True)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--principal", required=True)
    parser.add_argument("--work-item", required=True)
    parser.add_argument("--source-session", required=True)
    parser.add_argument("--state-pack-id", required=True)
    parser.add_argument("--state-pack-hash", required=True)
    parser.add_argument("--handoff-file", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--idempotency-key",
        required=True,
        help="Stable caller-generated key reused for retries.",
    )
    return parser


def _error_code(exc: BaseException) -> str:
    code = getattr(exc, "error_code", None)
    if isinstance(code, str) and code:
        return code
    return "ROTATION_FAILED"


def main(argv: Any = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)

    try:
        handoff_path = Path(args.handoff_file)
        prompt = handoff_path.read_text(encoding="utf-8")

        store = SecureWorkItemStore(args.database)
        store.initialize()
        principal = Principal(
            tenant_id=args.tenant,
            principal_id=args.principal,
        )
        coordinator = SessionRotationCoordinator(store)

        result: Dict[str, Any] = coordinator.rotate(
            principal,
            work_item_id=args.work_item,
            source_session_id=args.source_session,
            state_pack_id=args.state_pack_id,
            state_pack_hash=args.state_pack_hash,
            handoff_prompt=prompt,
            handoff_file=str(handoff_path),
            account=args.account,
            idempotency_key=args.idempotency_key,
        )
        output = {
            "rotation_id": result["rotation_id"],
            "status": result["status"],
            "source_session_id": result["source_session_id"],
            "successor_session_id": result["successor_session_id"],
            "link_id": result["link_id"],
        }
        print(json.dumps(output, sort_keys=True, separators=(",", ":")))
        return 0
    except Exception as exc:
        output = {
            "result": "error",
            "error_code": _error_code(exc),
            "detail": str(exc),
        }
        print(json.dumps(output, sort_keys=True, separators=(",", ":")))
        return 1


if __name__ == "__main__":
    sys.exit(main())
