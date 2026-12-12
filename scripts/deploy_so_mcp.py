from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

FORBIDDEN = [".git", "tests", "deploy", "*.bak-*", "**/*.bak-*"]
CRITICAL = {"runtime-tree.tar.gz", "snapshot_meta.json"}
OPTIONAL = {"so-mcp.service", "env-metadata.json", "work-items.sqlite3"}
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
VAULT = {"accounts", "credentials", ".ssh"}


class DeployError(RuntimeError):
    pass


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_write(path: Path, value: object) -> None:
    path.write_text(
        json.dumps(value, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(
        microsecond=0
    ).isoformat().replace("+00:00", "Z")


def git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        raise DeployError(
            "Git failed: " + result.stderr.decode("utf-8", "replace").strip()
        )
    return result.stdout


def clean_commit(repo: Path, ref: str) -> str:
    if git(repo, "status", "--porcelain"):
        raise DeployError("Git working tree is dirty")
    if not ref or ref.startswith("-") or "\0" in ref:
        raise DeployError("Invalid commit reference")
    commit = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    commit = commit.decode("ascii").strip()
    if not COMMIT_RE.fullmatch(commit):
        raise DeployError("Invalid full commit SHA")
    if git(repo, "cat-file", "-t", commit).decode().strip() != "commit":
        raise DeployError("Git object is not a commit")
    return commit


def managed_paths(path: Path) -> list[str]:
    result, seen = [], set()
    for number, line in enumerate(path.read_text("utf-8").splitlines(), 1):
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        p = PurePosixPath(value)
        if (p.is_absolute() or "\\" in value or "\0" in value
                or not p.parts or any(x in ("", ".", "..") for x in p.parts)
                or re.match(r"^[A-Za-z]:", value)):
            raise DeployError(f"Unsafe managed path on line {number}")
        if value in seen:
            raise DeployError(f"Duplicate managed path: {value}")
        seen.add(value)
        result.append(value)
    if not result:
        raise DeployError("No managed paths")
    return result


def blob_map(repo: Path, commit: str, paths: list[str]) -> dict[str, str]:
    output = git(
        repo, "ls-tree", "-r", "-z", "--full-tree", commit, "--", *paths
    )
    result = {}
    for entry in output.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        name = name.decode("utf-8")
        if kind == "blob":
            if mode == "120000":
                raise DeployError(f"Symlink in managed paths: {name}")
            result[name] = oid
    return result


def safe_name(name: str) -> PurePosixPath:
    p = PurePosixPath(name)
    if (p.is_absolute() or "\\" in name or "\0" in name
            or not p.parts or any(x in ("", ".", "..") for x in p.parts)):
        raise DeployError(f"Unsafe archive path: {name}")
    return p


def extract(archive: tarfile.TarFile, root: Path) -> list[Path]:
    root.mkdir(parents=True, exist_ok=True)
    base = root.resolve()
    files = []
    planned = []
    seen = set()
    for member in archive.getmembers():
        relative = safe_name(member.name)
        norm = relative.as_posix()
        if norm in seen:
            raise DeployError(f"Duplicate archive entry: {norm}")
        seen.add(norm)
        if not (member.isfile() or member.isdir()):
            raise DeployError(f"Unsupported archive entry: {member.name}")
        target = root.joinpath(*relative.parts)
        resolved = target.resolve()
        if resolved != base and base not in resolved.parents:
            raise DeployError("Archive path escapes destination")
        planned.append((member, target))

    for member, target in planned:
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        source = archive.extractfile(member)
        if source is None:
            raise DeployError("Cannot read archive member")
        with source, target.open("xb") as output:
            shutil.copyfileobj(source, output)
        target.chmod(member.mode & 0o777)
        files.append(target)
    return files


def verifier(repo: Path):
    root = str(repo.resolve())
    if root not in sys.path:
        sys.path.insert(0, root)
    path = repo / "tools" / "verify_deploy.py"
    spec = importlib.util.spec_from_file_location("_so_verify_deploy", path)
    if spec is None or spec.loader is None:
        raise DeployError("Cannot load tools/verify_deploy.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    previous_dont_write_bytecode = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous_dont_write_bytecode
    return module.verify


def external(kind: str, path: Path) -> dict:
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise DeployError(f"Invalid external object: {path}")
    data = path.read_bytes()
    return {"kind": kind, "path": str(path),
            "sha256": digest(data), "bytes": len(data)}


def db_contract(path: Path | None, requirements: list[str]):
    if path is None:
        if requirements:
            raise DeployError("--db-required-column needs --db-path")
        return None
    columns: dict[str, list[str]] = {}
    for item in requirements:
        if ":" not in item:
            raise DeployError("Expected TABLE:COLUMN")
        table, column = item.split(":", 1)
        for name in (table, column):
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise DeployError("Invalid database identifier")
        columns.setdefault(table, []).append(column)
    return {"path": str(path), "schema_version": 1,
            "required_columns": columns}


def _validate_build_paths(stage: Path, manifest_path: Path, deploy_root: Path) -> None:
    if stage.exists():
        raise DeployError(f"Stage already exists: {stage}")
    manifest_resolved = manifest_path.resolve()
    stage_resolved = stage.resolve()
    if stage_resolved in manifest_resolved.parents or manifest_resolved == stage_resolved:
        raise DeployError("Manifest must be outside stage directory")
    if deploy_root.resolve() in manifest_resolved.parents:
        raise DeployError("Manifest must be outside deploy root")


def _build_manifest_files(actual: dict[str, Path], blobs: dict[str, str]) -> list[dict]:
    files = []
    for name, path in sorted(actual.items()):
        raw = path.read_bytes()
        lf = raw.replace(b"\r\n", b"\n")
        files.append({
            "path": name, "git_blob_sha1": blobs[name],
            "sha256_lf": digest(lf), "sha256_raw": digest(raw),
            "bytes": len(lf),
        })
    return files


def _verify_release_stage(repo: Path, stage: Path, manifest_path: Path) -> None:
    if not (stage / "tools" / "verify_deploy.py").is_file():
        raise DeployError("Release omits tools/verify_deploy.py")
    result = verifier(repo)(stage, manifest_path, strict=True)
    if not isinstance(result, dict):
        raise DeployError("Unexpected strict verifier result")
    if result.get("ok") is False or result.get("valid") is False:
        raise DeployError(f"Strict verification failed: {result}")


def build_release(repo: Path, deploy_root: Path, manifest_path: Path,
                  *, commit_ref="HEAD", paths_file=None, stage_dir=None,
                  systemd_unit=None, nginx_snippet=None, env_file=None,
                  db_path=None, db_required_column=None,
                  allow_unmanaged=None) -> dict:
    repo = repo.resolve()
    commit = clean_commit(repo, commit_ref)
    paths = managed_paths(paths_file or repo / "deploy" / "paths.txt")
    stage = stage_dir or deploy_root.with_name(
        deploy_root.name + ".new-" + commit[:12]
    )
    _validate_build_paths(stage, manifest_path, deploy_root)

    blobs = blob_map(repo, commit, paths)
    if not blobs:
        raise DeployError("No managed Git blobs")
    data = git(repo, "archive", "--format=tar", commit, "--", *paths)

    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
            extracted = extract(tar, stage)
        actual = {p.relative_to(stage).as_posix(): p for p in extracted}
        if set(actual) != set(blobs):
            raise DeployError("Archive differs from Git blob inventory")

        files = _build_manifest_files(actual, blobs)

        external_objects = [
            external(kind, path) for kind, path in (
                ("systemd-unit", systemd_unit),
                ("nginx-snippet", nginx_snippet),
                ("environment-file", env_file),
            ) if path is not None
        ]
        manifest = {
            "format_version": 1, "commit": commit, "generated_at": now(),
            "files": files, "external_objects": external_objects,
            "forbidden": FORBIDDEN,
            "allowed_unmanaged": allow_unmanaged or [],
        }
        database = db_contract(db_path, db_required_column or [])
        if database:
            manifest["database"] = database
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        json_write(manifest_path, manifest)

        _verify_release_stage(repo, stage, manifest_path)
        return {"ok": True, "commit": commit, "stage_dir": str(stage),
                "manifest": str(manifest_path), "files": len(files)}
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def vault_path(path: Path) -> bool:
    return bool({p.lower() for p in path.parts} & VAULT) or any(
        p.lower().endswith((".pem", ".key")) for p in path.parts
    )


def _add_runtime_entry(tar: tarfile.TarFile, path: Path, rel: Path) -> int:
    if path.is_symlink():
        raise DeployError(f"Runtime symlink rejected: {rel}")
    mode = stat.S_IMODE(path.stat().st_mode)
    if path.is_dir():
        info = tarfile.TarInfo(rel.as_posix() + "/")
        info.type, info.mode, info.mtime = tarfile.DIRTYPE, mode, 0
        tar.addfile(info)
        return 0
    if not path.is_file():
        return 0
    info = tarfile.TarInfo(rel.as_posix())
    info.size, info.mode, info.mtime = path.stat().st_size, mode, 0
    with path.open("rb") as stream:
        tar.addfile(info, stream)
    return 1


def capture_runtime(root: Path, output: Path) -> int:
    if not root.is_dir():
        raise DeployError(f"Runtime root missing: {root}")
    count = 0
    with tarfile.open(output, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if vault_path(rel):
                continue
            count += _add_runtime_entry(tar, path, rel)
    return count


def env_metadata(path: Path) -> dict:
    raw = path.read_bytes()
    keys = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith(b"#"):
            continue
        if line.startswith(b"export "):
            line = line[7:].lstrip()
        if b"=" not in line:
            continue
        key = line.split(b"=", 1)[0].decode("utf-8")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise DeployError("Invalid environment variable name")
        keys.append(key)
    return {"variable_names": sorted(keys), "sha256": digest(raw),
            "bytes": len(raw)}


def quick_check(path: Path) -> int:
    with sqlite3.connect(path) as db:
        result = db.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise DeployError("SQLite quick_check failed")
        return int(db.execute("PRAGMA user_version").fetchone()[0])


def backup_db(source: Path, destination: Path) -> int:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination.parent.chmod(0o700)
    if destination.exists():
        destination.unlink()
    with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as src:
        with sqlite3.connect(destination) as dst:
            src.backup(dst)
    destination.chmod(0o600)
    return quick_check(destination)


def checksums(directory: Path) -> None:
    lines = []
    for path in sorted(directory.iterdir()):
        if path.name == "SHA256SUMS":
            continue
        if path.is_symlink() or not path.is_file():
            raise DeployError("Invalid snapshot entry")
        lines.append(f"{digest(path.read_bytes())}  {path.name}")
    target = directory / "SHA256SUMS"
    target.write_text("\n".join(lines) + "\n", encoding="ascii")
    target.chmod(0o600)


def _parse_checksums(sums: Path) -> dict[str, str]:
    expected = {}
    for line in sums.read_text("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9_.-]+)", line)
        if not match:
            raise DeployError("Malformed SHA256SUMS")
        value, name = match.groups()
        if name in expected or name == "SHA256SUMS":
            raise DeployError("Duplicate checksum entry")
        expected[name] = value
    return expected


def _verify_snapshot_artifacts(directory: Path, expected: dict[str, str]) -> None:
    for name, value in expected.items():
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise DeployError(f"Invalid artifact: {name}")
        if digest(path.read_bytes()) != value:
            raise DeployError(f"Checksum mismatch: {name}")


def verify_snapshot(directory: Path) -> dict:
    if directory.is_symlink() or not directory.is_dir():
        raise DeployError("Invalid snapshot directory")
    sums = directory / "SHA256SUMS"
    if sums.is_symlink() or not sums.is_file():
        raise DeployError("Missing SHA256SUMS")
    expected = _parse_checksums(sums)
    if not CRITICAL.issubset(expected):
        raise DeployError("Missing required snapshot artifacts")
    if not set(expected).issubset(CRITICAL | OPTIONAL):
        raise DeployError("Unknown snapshot artifact")
    actual = {p.name for p in directory.iterdir() if p.name != "SHA256SUMS"}
    if actual != set(expected):
        raise DeployError("Unaccounted or missing snapshot files")
    _verify_snapshot_artifacts(directory, expected)
    meta = json.loads((directory / "snapshot_meta.json").read_text("utf-8"))
    if meta.get("format_version") != 1 or set(meta.get("artifacts", [])) != set(expected):
        raise DeployError("Invalid snapshot metadata inventory")
    return {"ok": True, "files": len(expected)}


def capture_snapshot(directory: Path, deploy_root: Path, *,
                     systemd_unit=None, env_file=None, db_path=None) -> dict:
    if directory.exists():
        raise DeployError("Snapshot already exists")
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    try:
        count = capture_runtime(deploy_root, directory / "runtime-tree.tar.gz")
        artifacts = ["runtime-tree.tar.gz"]
        if systemd_unit is not None:
            if systemd_unit.is_symlink() or not systemd_unit.is_file():
                raise DeployError("Invalid systemd unit")
            shutil.copyfile(systemd_unit, directory / "so-mcp.service")
            (directory / "so-mcp.service").chmod(0o600)
            artifacts.append("so-mcp.service")
        if env_file is not None:
            json_write(directory / "env-metadata.json", env_metadata(env_file))
            (directory / "env-metadata.json").chmod(0o600)
            artifacts.append("env-metadata.json")
        version = None
        if db_path is not None:
            version = backup_db(db_path, directory / "work-items.sqlite3")
            artifacts.append("work-items.sqlite3")
        artifacts.append("snapshot_meta.json")
        json_write(directory / "snapshot_meta.json", {
            "format_version": 1, "generated_at": now(),
            "runtime_files": count, "database_user_version": version,
            "artifacts": sorted(artifacts),
        })
        (directory / "snapshot_meta.json").chmod(0o600)
        checksums(directory)
        verify_snapshot(directory)
        return {"ok": True, "snapshot_dir": str(directory),
                "artifacts": sorted(artifacts)}
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def restore_runtime(directory: Path, deploy_root: Path) -> Path:
    stage = Path(tempfile.mkdtemp(
        prefix=deploy_root.name + ".rollback-", dir=deploy_root.parent
    ))
    try:
        with tarfile.open(directory / "runtime-tree.tar.gz", "r:gz") as tar:
            extract(tar, stage)
        return stage
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def restore_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".restore-" + os.urandom(6).hex())
    shutil.copyfile(source, temporary)
    temporary.chmod(0o600)
    os.replace(temporary, destination)


def health_check(url: str) -> dict:
    if not url.startswith(("http://", "https://")):
        raise DeployError("Invalid health URL")
    if re.match(r"^https?://(localhost|127\.0\.0\.1|\[::1\])(?::|/|$)", url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    else:
        opener = urllib.request.build_opener()
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=5) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
    except (OSError, urllib.error.URLError) as exc:
        raise DeployError(f"Health check failed: {exc}") from exc
    if status != 200:
        raise DeployError(f"Health check returned HTTP {status}")
    return {"url": url, "status": status}


def _validate_rollback_snapshot(
    directory: Path, systemd_unit: Path | None, db_path: Path | None,
) -> dict:
    verified = verify_snapshot(directory)
    names = {p.name for p in directory.iterdir()}
    if systemd_unit is not None and "so-mcp.service" not in names:
        raise DeployError("Snapshot lacks systemd unit")
    if db_path is not None and "work-items.sqlite3" not in names:
        raise DeployError("Snapshot lacks database")
    return verified


def _restore_database_file(source: Path, db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db_path.parent.chmod(0o700)
    backup_db(source, db_path)
    db_path.chmod(0o600)


def _backup_rollback_targets(
    backup_dir: Path, systemd_unit: Path | None, db_path: Path | None,
) -> tuple[bool, bool, Path, Path]:
    unit_backup = backup_dir / "systemd.service"
    db_backup = backup_dir / "database.sqlite3"
    unit_existed = systemd_unit is not None and systemd_unit.exists()
    db_existed = db_path is not None and db_path.exists()
    if unit_existed:
        shutil.copyfile(systemd_unit, unit_backup)
    if db_existed:
        backup_db(db_path, db_backup)
    return unit_existed, db_existed, unit_backup, db_backup


def _apply_rollback_targets(
    directory: Path, deploy_root: Path, stage: Path,
    systemd_unit: Path | None, db_path: Path | None,
    health_url: str | None, state: dict[str, object],
) -> dict | None:
    if deploy_root.exists():
        failed = deploy_root.with_name(
            deploy_root.name + ".failed-" +
            dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        )
        state["failed"] = failed
        os.replace(deploy_root, failed)
    os.replace(stage, deploy_root)
    state["stage_installed"] = True
    if systemd_unit is not None:
        restore_file(directory / "so-mcp.service", systemd_unit)
    if db_path is not None:
        _restore_database_file(directory / "work-items.sqlite3", db_path)
    return health_check(health_url) if health_url else None


def _recover_deploy_root(
    deploy_root: Path, failed: Path | None, stage_installed: bool,
    errors: list[BaseException],
) -> None:
    try:
        if stage_installed and deploy_root.exists():
            if deploy_root.is_dir() and not deploy_root.is_symlink():
                shutil.rmtree(deploy_root)
            else:
                deploy_root.unlink()
        if failed is not None and failed.exists():
            os.replace(failed, deploy_root)
    except BaseException as exc:
        errors.append(exc)


def _recover_systemd_unit(
    systemd_unit: Path | None, unit_existed: bool, unit_backup: Path,
    errors: list[BaseException],
) -> None:
    if systemd_unit is None:
        return
    try:
        if unit_existed:
            restore_file(unit_backup, systemd_unit)
        elif systemd_unit.exists():
            systemd_unit.unlink()
    except BaseException as exc:
        errors.append(exc)


def _recover_database(
    db_path: Path | None, db_existed: bool, db_backup: Path,
    errors: list[BaseException],
) -> None:
    if db_path is None:
        return
    try:
        if db_existed:
            _restore_database_file(db_backup, db_path)
        elif db_path.exists():
            db_path.unlink()
    except BaseException as exc:
        errors.append(exc)


def _recover_rollback_failure(
    original: BaseException, deploy_root: Path, failed: Path | None,
    stage_installed: bool,
    systemd_unit: Path | None, unit_existed: bool, unit_backup: Path,
    db_path: Path | None, db_existed: bool, db_backup: Path,
) -> None:
    recovery_errors: list[BaseException] = []
    _recover_deploy_root(deploy_root, failed, stage_installed, recovery_errors)
    _recover_systemd_unit(systemd_unit, unit_existed, unit_backup, recovery_errors)
    _recover_database(db_path, db_existed, db_backup, recovery_errors)
    if recovery_errors and hasattr(original, "add_note"):
        original.add_note(
            "Rollback recovery errors: " +
            "; ".join(str(exc) for exc in recovery_errors)
        )


def _execute_rollback_with_backup(
    directory: Path, deploy_root: Path, stage: Path,
    systemd_unit: Path | None, db_path: Path | None,
    health_url: str | None, backup_dir: Path,
) -> tuple[Path | None, dict | None]:
    unit_existed, db_existed, unit_backup, db_backup = _backup_rollback_targets(
        backup_dir, systemd_unit, db_path,
    )
    state: dict[str, object] = {"failed": None, "stage_installed": False}
    try:
        health = _apply_rollback_targets(
            directory, deploy_root, stage, systemd_unit, db_path, health_url, state,
        )
        return state["failed"], health
    except BaseException as original:
        _recover_rollback_failure(
            original, deploy_root, state["failed"],
            bool(state["stage_installed"]) or not stage.exists(),
            systemd_unit, unit_existed, unit_backup,
            db_path, db_existed, db_backup,
        )
        raise


def rollback(directory: Path, deploy_root: Path, *,
             systemd_unit=None, db_path=None, health_url=None) -> dict:
    verified = _validate_rollback_snapshot(directory, systemd_unit, db_path)
    stage = restore_runtime(directory, deploy_root)
    try:
        with tempfile.TemporaryDirectory(prefix="so-mcp-rollback-") as backup_dir:
            failed, health = _execute_rollback_with_backup(
                directory, deploy_root, stage,
                systemd_unit, db_path, health_url, Path(backup_dir),
            )
        return {"ok": True, "snapshot": str(directory),
                "deploy_root": str(deploy_root),
                "failed_tree": str(failed) if failed else None,
                "snapshot_verified": verified["ok"],
                "unit_restored": systemd_unit is not None,
                "database_restored": db_path is not None, "health": health}
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def absolute(value: str | None):
    return Path(value).expanduser().absolute() if value else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SO MCP release and rollback")
    parser.add_argument("--repo")
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--deploy-root", required=True)
    parser.add_argument("--paths-file")
    parser.add_argument("--stage-dir")
    parser.add_argument("--manifest-out")
    parser.add_argument("--snapshot-dir")
    parser.add_argument("--rollback")
    parser.add_argument("--systemd-unit")
    parser.add_argument("--nginx-snippet")
    parser.add_argument("--env-file")
    parser.add_argument("--db-path")
    parser.add_argument("--db-required-column", action="append", default=[])
    parser.add_argument("--allow-unmanaged", action="append", default=[])
    parser.add_argument("--health-url")
    args = parser.parse_args(argv)
    try:
        repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parent.parent
        deploy_root = absolute(args.deploy_root)
        unit, db = absolute(args.systemd_unit), absolute(args.db_path)
        if args.rollback:
            result = rollback(
                absolute(args.rollback), deploy_root,
                systemd_unit=unit, db_path=db, health_url=args.health_url,
            )
        else:
            if not args.manifest_out:
                raise DeployError("--manifest-out is required")
            result = build_release(
                repo, deploy_root, absolute(args.manifest_out),
                commit_ref=args.commit, paths_file=absolute(args.paths_file),
                stage_dir=absolute(args.stage_dir), systemd_unit=unit,
                nginx_snippet=absolute(args.nginx_snippet),
                env_file=absolute(args.env_file), db_path=db,
                db_required_column=args.db_required_column,
                allow_unmanaged=args.allow_unmanaged,
            )
            if args.snapshot_dir:
                result["snapshot"] = capture_snapshot(
                    absolute(args.snapshot_dir), deploy_root,
                    systemd_unit=unit, env_file=absolute(args.env_file),
                    db_path=db,
                )
        print(json.dumps(result, sort_keys=True))
        return 0
    except (DeployError, OSError, ValueError, sqlite3.Error,
            tarfile.TarError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
