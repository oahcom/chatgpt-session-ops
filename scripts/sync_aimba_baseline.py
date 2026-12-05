#!/usr/bin/env python3
"""Fetch baseline-digest branch baseline-digest.md and atomically replace local cache."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import urllib.error
import urllib.request

try:
    from scripts.baseline_prefix import DEFAULT_MAX_DIGEST_BYTES, _is_safe_text
except ImportError:
    from baseline_prefix import DEFAULT_MAX_DIGEST_BYTES, _is_safe_text

DEFAULT_URL = "https://raw.githubusercontent.com/oahcom/AiMemoryBrainArchitecture/baseline-digest/baseline-digest.md"
DEFAULT_DEST = "/var/lib/aimba/baseline_digest.md"
FETCH_ATTEMPTS = 4  # initial request plus three retries


def sync_once(url: str = DEFAULT_URL, dest: str = DEFAULT_DEST) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "aimba-baseline-sync/1.0"})
    for attempt in range(FETCH_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read(DEFAULT_MAX_DIGEST_BYTES + 1)
            break
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and not 500 <= exc.code < 600:
                raise
            if attempt + 1 >= FETCH_ATTEMPTS:
                raise
            time.sleep(0.25 * (2 ** attempt))
        except (urllib.error.URLError, TimeoutError, ConnectionResetError, OSError):
            if attempt + 1 >= FETCH_ATTEMPTS:
                raise
            time.sleep(0.25 * (2 ** attempt))
    if not raw or len(raw) > DEFAULT_MAX_DIGEST_BYTES:
        print(f"ERROR: digest size invalid ({len(raw)} bytes)", file=sys.stderr)
        return 1
    text = raw.decode("utf-8").strip()
    if not _is_safe_text(text):
        print("ERROR: digest failed safety validation", file=sys.stderr)
        return 1
    dest_abs = os.path.abspath(dest)
    dest_dir = os.path.dirname(dest_abs)
    os.makedirs(dest_dir, mode=0o750, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".baseline_digest.", dir=dest_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write((text + "\n").encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o640)
        os.replace(tmp_path, dest_abs)
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        dir_fd = os.open(dest_dir, dir_flags)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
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
