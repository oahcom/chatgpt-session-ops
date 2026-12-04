#!/usr/bin/env python3
"""Fetch baseline-digest branch BASELINE-DIGEST.md and atomically replace local cache."""
from __future__ import annotations

import os
import sys
import tempfile
import urllib.request

try:
    from scripts.baseline_prefix import DEFAULT_MAX_DIGEST_BYTES, _is_safe_text
except ImportError:
    from baseline_prefix import DEFAULT_MAX_DIGEST_BYTES, _is_safe_text

DEFAULT_URL = "https://raw.githubusercontent.com/oahcom/AiMemoryBrainArchitecture/baseline-digest/BASELINE-DIGEST.md"
DEFAULT_DEST = "/var/lib/aimba/baseline_digest.md"


def sync_once(url: str = DEFAULT_URL, dest: str = DEFAULT_DEST) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "aimba-baseline-sync/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read(DEFAULT_MAX_DIGEST_BYTES + 1)
    if not raw or len(raw) > DEFAULT_MAX_DIGEST_BYTES:
        print(f"ERROR: digest size invalid ({len(raw)} bytes)", file=sys.stderr)
        return 1
    text = raw.decode("utf-8").strip()
    if not _is_safe_text(text):
        print("ERROR: digest failed safety validation", file=sys.stderr)
        return 1
    dest_dir = os.path.dirname(dest)
    os.makedirs(dest_dir, mode=0o750, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".baseline_digest.", dir=dest_dir)
    try:
        os.chmod(tmp_path, 0o640)
        with os.fdopen(fd, "wb") as f:
            f.write((text + "\n").encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(
        sync_once(
            url=os.environ.get("AIMBA_BASELINE_DIGEST_URL", DEFAULT_URL),
            dest=os.environ.get("AIMBA_BASELINE_DIGEST_PATH", DEFAULT_DEST),
        )
    )
