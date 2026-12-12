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


def _safe_credential_open_flags():
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        die("platform cannot safely open credential files without following symlinks")
    nonblock = getattr(os, "O_NONBLOCK", None)
    if nonblock is None or nonblock == 0:
        die("platform cannot safely open credential files without O_NONBLOCK support")
    return os.O_WRONLY | os.O_CREAT | nofollow | nonblock


def _prepare_credential_fd(fd, path, mode, gid):
    info = os.fstat(fd)
    # Validate the opened inode before any destructive operation.
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        die("credential target must be a single-link regular file: " + path)
    if os.geteuid() != 0 and info.st_uid != os.geteuid():
        die("credential file must be owned by the provisioning user: " + path)
    if info.st_gid != gid:
        os.fchown(fd, -1, gid)
    os.fchmod(fd, mode)


def _write_all_fd(fd, encoded):
    view = memoryview(encoded)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write while installing credential")
        view = view[written:]


def _cleanup_truncated_fd(fd):
    try:
        os.ftruncate(fd, 0)
        os.fsync(fd)
    except OSError:
        pass


def write_credential(path, content, mode, gid, newline):
    flags = _safe_credential_open_flags()
    fd = -1
    truncated = False
    try:
        fd = os.open(path, flags, mode)
        _prepare_credential_fd(fd, path, mode, gid)
        payload = content + ("\n" if newline and not content.endswith("\n") else "")
        encoded = payload.encode("utf-8")
        os.ftruncate(fd, 0)
        truncated = True
        _write_all_fd(fd, encoded)
        os.fsync(fd)
    except OSError as exc:
        if fd >= 0 and truncated:
            _cleanup_truncated_fd(fd)
        die("cannot safely write credential file %s: %s" % (path, exc))
    finally:
        if fd >= 0:
            os.close(fd)


def _parse_cli_args(argv):
    if len(argv) != 3:
        die("usage: python install_export.py <export.json> <acctN>")
    src, acct = argv[1], argv[2]
    if acct != "acct1" and not (acct.startswith("acct") and acct[4:].isdigit()):
        die("--account must be acct1, acct2, ... (acctN)")
    if not os.path.isfile(src):
        die("export file not found: " + src)
    return src, acct


def _filter_cookies(cookies):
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
    return kept, dropped


def _load_and_validate_export(src):
    with open(src, encoding="utf-8") as fh:
        data = json.load(fh)
    token = (data.get("token") or data.get("accessToken") or "").strip()
    if token.count(".") != 2:
        die("token is not a three-part JWT")
    sub, exp = decode_sub(token)
    if not sub:
        die("cannot decode sub from token")
    kept, dropped = _filter_cookies(data.get("cookies") or [])
    return token, sub, exp, kept, dropped


def _validate_service_vault_root(auth_root, target_gid):
    root_info = os.lstat(auth_root)
    if not stat.S_ISDIR(root_info.st_mode):
        die("CHATGPT_AUTH_DIR must be a real directory, not a symlink")
    if os.geteuid() != 0 and root_info.st_uid != os.geteuid():
        die("CHATGPT_AUTH_DIR must be owned by the provisioning user")
    if root_info.st_gid != target_gid or not (root_info.st_mode & stat.S_IXGRP):
        die("CHATGPT_AUTH_DIR must be traversable by CHATGPT_AUTH_GID")


def _ensure_account_slot(root_dir, acct, directory_mode, target_gid):
    accounts_root = os.path.join(root_dir, "accounts")
    ensure_directory(accounts_root, directory_mode, target_gid)
    outdir = os.path.join(accounts_root, acct)
    ensure_directory(outdir, directory_mode, target_gid)
    return outdir


def _resolve_target_dir(acct, service_vault, directory_mode, target_gid):
    if service_vault:
        auth_root = os.path.abspath(os.environ["CHATGPT_AUTH_DIR"])
        _validate_service_vault_root(auth_root, target_gid)
        return _ensure_account_slot(auth_root, acct, directory_mode, target_gid)
    if acct == "acct1":
        # acct1's legacy location is the scripts directory; do not chmod it.
        return BASE
    return _ensure_account_slot(BASE, acct, directory_mode, target_gid)


def _collect_existing_credentials(outdir):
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
    return existing


def _backup_existing_credentials(outdir):
    existing = _collect_existing_credentials(outdir)
    if not existing:
        return
    bak = os.path.join(outdir, "cred-backup-" + time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(bak, mode=0o700, exist_ok=False)
    os.chmod(bak, 0o700)
    for filename in existing:
        destination = os.path.join(bak, filename)
        shutil.copy2(os.path.join(outdir, filename), destination)
        os.chmod(destination, 0o600)
    print("backup -> " + bak)


def _print_install_summary(outdir, sub, exp, kept, dropped):
    print("installed -> " + outdir)
    print("identity sub=%s exp=%s" % (sub, exp))
    print("cookies kept=%d dropped_non_openai=%d" % (len(kept), len(dropped)))
    for c in dropped[:5]:
        print("  dropped: %s domain=%s" % (c.get("name"), c.get("domain")))
    print("NEXT: verify with --new + PROBE_OK before trusting this slot")


def main():
    src, acct = _parse_cli_args(sys.argv)
    token, sub, exp, kept, dropped = _load_and_validate_export(src)

    # CHATGPT_AUTH_DIR targets the service vault. Without it, preserve the
    # legacy developer layout and keep local credentials owner-only.
    service_vault = bool(os.environ.get("CHATGPT_AUTH_DIR"))
    target_gid = int(os.environ.get("CHATGPT_AUTH_GID", os.getegid()))
    directory_mode = 0o750 if service_vault else 0o700
    credential_mode = 0o640 if service_vault else 0o600
    previous_umask = os.umask(0o027 if service_vault else 0o077)
    try:
        outdir = _resolve_target_dir(acct, service_vault, directory_mode, target_gid)
        _backup_existing_credentials(outdir)
        write_credential(
            os.path.join(outdir, "cookies.json"),
            json.dumps(kept, ensure_ascii=False) + "\n",
            credential_mode,
            target_gid,
            "\n",
        )
        write_credential(os.path.join(outdir, "access_token.txt"), token, credential_mode, target_gid, "")
    finally:
        os.umask(previous_umask)

    _print_install_summary(outdir, sub, exp, kept, dropped)


if __name__ == "__main__":
    main()
