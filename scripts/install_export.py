#!/usr/bin/env python3
"""Install a ChatGPT export JSON directly into an account slot.

The export file format (from the browser console export):
    {"token": "eyJ...", "cookies": [{"name":..., "value":..., "domain":...}, ...]}

This script converts and installs it to the layout chatgpt_send.py expects:
    accounts/<acctN>/cookies.json       bare cookie array
    accounts/<acctN>/access_token.txt   single line, NO trailing newline

Usage:
    python install_export.py <export.json> <acctN>

Rules enforced (accounts/README.md):
  - Identity is judged by JWT sub, never by file name. The decoded sub is
    printed so it can be compared with existing slots before reuse.
  - Only chatgpt.com / openai.com cookie domains are kept; others are dropped.
  - Existing slot files are backed up to cred-backup-<ts>/ before overwrite.
"""
import base64
import json
import os
import shutil
import stat
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
ALLOWED_DOMAINS = ("chatgpt.com", "openai.com")


def die(msg):
    print("ERROR: " + msg, flush=True)
    sys.exit(2)


def decode_sub(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        d = json.loads(base64.urlsafe_b64decode(payload))
        return d.get("sub", ""), d.get("exp")
    except Exception:
        return "", None


def domain_allowed(d):
    d = (d or "").strip().lower().lstrip(".")
    return any(d == b or d.endswith("." + b) for b in ALLOWED_DOMAINS)


def ensure_directory(path, mode, gid):
    os.makedirs(path, mode=mode, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        die("account path must be a real directory, not a symlink: " + path)
    if os.geteuid() != 0 and info.st_uid != os.geteuid():
        die("account directory must be owned by the provisioning user: " + path)
    if info.st_gid != gid:
        try:
            os.chown(path, -1, gid)
        except OSError as exc:
            die("cannot set account directory group on %s: %s" % (path, exc))
    os.chmod(path, mode)


def write_credential(path, content, mode, gid, newline):
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        die("platform cannot safely open credential files without following symlinks")
    nonblock = getattr(os, "O_NONBLOCK", None)
    if nonblock is None or nonblock == 0:
        die("platform cannot safely open credential files without O_NONBLOCK support")
    flags = os.O_WRONLY | os.O_CREAT | nofollow | nonblock
    fd = -1
    truncated = False
    try:
        fd = os.open(path, flags, mode)
        info = os.fstat(fd)
        # Validate the opened inode before any destructive operation.
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            die("credential target must be a single-link regular file: " + path)
        if os.geteuid() != 0 and info.st_uid != os.geteuid():
            die("credential file must be owned by the provisioning user: " + path)
        if info.st_gid != gid:
            os.fchown(fd, -1, gid)
        os.fchmod(fd, mode)
        payload = content
        if newline and not payload.endswith("\n"):
            payload += "\n"
        encoded = payload.encode("utf-8")
        os.ftruncate(fd, 0)
        truncated = True
        view = memoryview(encoded)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write while installing credential")
            view = view[written:]
        os.fsync(fd)
    except OSError as exc:
        if fd >= 0 and truncated:
            try:
                os.ftruncate(fd, 0)
                os.fsync(fd)
            except OSError:
                pass
        die("cannot safely write credential file %s: %s" % (path, exc))
    finally:
        if fd >= 0:
            os.close(fd)


def main():
    if len(sys.argv) != 3:
        die("usage: python install_export.py <export.json> <acctN>")
    src, acct = sys.argv[1], sys.argv[2]
    if acct != "acct1" and not (acct.startswith("acct") and acct[4:].isdigit()):
        die("--account must be acct1, acct2, ... (acctN)")
    if not os.path.isfile(src):
        die("export file not found: " + src)

    data = json.load(open(src, encoding="utf-8"))
    token = (data.get("token") or data.get("accessToken") or "").strip()
    cookies = data.get("cookies") or []

    # --- self checks before touching disk ---
    if token.count(".") != 2:
        die("token is not a three-part JWT")
    sub, exp = decode_sub(token)
    if not sub:
        die("cannot decode sub from token")
    if not isinstance(cookies, list) or not cookies:
        die("cookies must be a non-empty array")
    kept, dropped = [], []
    for c in cookies:
        if not isinstance(c, dict) or not c.get("name") or "value" not in c:
            die("cookie entry missing name/value: " + repr(c)[:80])
        if not c.get("domain"):
            die("cookie entry missing domain: " + str(c.get("name")))
        (kept if domain_allowed(c.get("domain")) else dropped).append(c)
    if not kept:
        die("all cookies were non-OpenAI domains; nothing to install")

    # CHATGPT_AUTH_DIR targets the service vault. Without it, preserve the
    # legacy developer layout and keep local credentials owner-only.
    service_vault = bool(os.environ.get("CHATGPT_AUTH_DIR"))
    target_gid = int(os.environ.get("CHATGPT_AUTH_GID", os.getegid()))
    directory_mode = 0o750 if service_vault else 0o700
    credential_mode = 0o640 if service_vault else 0o600
    previous_umask = os.umask(0o027 if service_vault else 0o077)
    try:
        if service_vault:
            auth_root = os.path.abspath(os.environ["CHATGPT_AUTH_DIR"])
            root_info = os.lstat(auth_root)
            if not stat.S_ISDIR(root_info.st_mode):
                die("CHATGPT_AUTH_DIR must be a real directory, not a symlink")
            if os.geteuid() != 0 and root_info.st_uid != os.geteuid():
                die("CHATGPT_AUTH_DIR must be owned by the provisioning user")
            if root_info.st_gid != target_gid or not (root_info.st_mode & stat.S_IXGRP):
                die("CHATGPT_AUTH_DIR must be traversable by CHATGPT_AUTH_GID")
            accounts_root = os.path.join(auth_root, "accounts")
            ensure_directory(accounts_root, directory_mode, target_gid)
            outdir = os.path.join(accounts_root, acct)
            ensure_directory(outdir, directory_mode, target_gid)
        elif acct == "acct1":
            # acct1's legacy location is the scripts directory; do not chmod it.
            outdir = BASE
        else:
            accounts_root = os.path.join(BASE, "accounts")
            ensure_directory(accounts_root, directory_mode, target_gid)
            outdir = os.path.join(accounts_root, acct)
            ensure_directory(outdir, directory_mode, target_gid)

        # --- backup what is being replaced; backups stay owner-only ---
        existing = []
        for filename in ("cookies.json", "access_token.txt"):
            source = os.path.join(outdir, filename)
            try:
                info = os.lstat(source)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                die("existing credential must be a single-link regular file: " + source)
            existing.append(filename)
        if existing:
            bak = os.path.join(outdir, "cred-backup-" + time.strftime("%Y%m%d-%H%M%S"))
            os.makedirs(bak, mode=0o700, exist_ok=False)
            os.chmod(bak, 0o700)
            for filename in existing:
                source = os.path.join(outdir, filename)
                destination = os.path.join(bak, filename)
                shutil.copy2(source, destination)
                os.chmod(destination, 0o600)
            print("backup -> " + bak)

        # --- write in the exact layout the runtime expects ---
        cj_path = os.path.join(outdir, "cookies.json")
        at_path = os.path.join(outdir, "access_token.txt")
        write_credential(
            cj_path,
            json.dumps(kept, ensure_ascii=False) + "\n",
            credential_mode,
            target_gid,
            "\n",
        )
        write_credential(at_path, token, credential_mode, target_gid, "")
    finally:
        os.umask(previous_umask)

    print("installed -> " + outdir)
    print("identity sub=%s exp=%s" % (sub, exp))
    print("cookies kept=%d dropped_non_openai=%d" % (len(kept), len(dropped)))
    if dropped:
        for c in dropped[:5]:
            print("  dropped: %s domain=%s" % (c.get("name"), c.get("domain")))
    print("NEXT: verify with --new + PROBE_OK before trusting this slot")


if __name__ == "__main__":
    main()
