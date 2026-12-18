import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_so_mcp.py"
VERIFY = ROOT / "tools" / "verify_deploy.py"


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


deploy = load_module(SCRIPT, "deploy_so_mcp_tests")
verifier = load_module(VERIFY, "verify_deploy_tests")


class HealthHandler(http.server.BaseHTTPRequestHandler):
    status = 200

    def do_GET(self):
        self.send_response(self.status if self.path == "/healthz" else 404)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


class DeployReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.deploy_root = self.base / "deploy"
        self.stage = self.base / "stage"
        self.manifest = self.base / "manifest.json"
        self.snapshot = self.base / "snapshot"

        self.repo.mkdir()
        (self.repo / "tools").mkdir()
        shutil.copy2(VERIFY, self.repo / "tools" / "verify_deploy.py")

        self.write(self.repo / "app.py", "VALUE = 'release-v1'\n")
        self.write(self.repo / "config.json", '{"version": 1}\n')
        self.write(
            self.repo / "deploy" / "paths.txt",
            "app.py\nconfig.json\ntools/verify_deploy.py\n",
        )

        self.git("init")
        self.git("config", "user.name", "Deploy Tests")
        self.git("config", "user.email", "deploy-tests@example.invalid")
        self.git("add", ".")
        self.git("commit", "-m", "initial release")

        self.deploy_root.mkdir()
        self.write(self.deploy_root / "app.py", "VALUE = 'runtime-v1'\n")
        (self.deploy_root / "accounts").mkdir()
        self.write(self.deploy_root / "accounts" / "private.txt",
                   "account-secret-must-not-be-snapshotted\n")

        self.unit = self.base / "so-mcp.service"
        self.write(self.unit, "[Service]\nExecStart=/old/version\n")

        self.env_file = self.base / "production.env"
        self.secret = "FAKE_DEPLOY_SECRET_928374"
        self.write(self.env_file, "TOKEN=" + self.secret + "\n")

        self.db_dir = self.base / "database"
        self.db_dir.mkdir(mode=0o700)
        self.db_path = self.db_dir / "work-items.sqlite3"
        self.create_database(self.db_path)

    def write(self, path, content):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def create_database(self, path):
        with sqlite3.connect(path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS work_items "
                "(id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
            )
            conn.execute("DELETE FROM work_items")
            conn.execute("INSERT INTO work_items(name) VALUES (?)",
                         ("original",))
            conn.commit()
        os.chmod(path.parent, 0o700)
        os.chmod(path, 0o600)

    def db_value(self):
        with sqlite3.connect(self.db_path) as conn:
            result = conn.execute(
                "SELECT name FROM work_items ORDER BY id"
            ).fetchall()
            check = conn.execute("PRAGMA quick_check").fetchone()[0]
        self.assertEqual(check, "ok")
        return result

    def build(self):
        return deploy.build_release(
            self.repo,
            self.deploy_root,
            self.manifest,
            commit_ref="HEAD",
            stage_dir=self.stage,
            env_file=self.env_file,
            db_path=self.db_path,
            systemd_unit=self.unit,
        )

    def snapshot_release(self):
        return deploy.capture_snapshot(
            self.snapshot,
            self.deploy_root,
            systemd_unit=self.unit,
            env_file=self.env_file,
            db_path=self.db_path,
        )

    def start_server(self, status):
        HealthHandler.status = status
        server = http.server.HTTPServer(("127.0.0.1", 0), HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/healthz"

    def test_dirty_git_working_tree_is_rejected(self):
        self.write(self.repo / "app.py", "VALUE = 'uncommitted'\n")
        with self.assertRaises(deploy.DeployError):
            self.build()

    def test_clean_head_builds_immutable_verified_release(self):
        self.build()

        self.assertTrue(self.stage.is_dir())
        self.assertTrue(
            (self.stage / "tools" / "verify_deploy.py").is_file()
        )
        self.assertTrue((self.stage / "app.py").is_file())
        self.assertEqual(
            (self.stage / "app.py").read_text(encoding="utf-8"),
            "VALUE = 'release-v1'\n",
        )
        self.assertTrue(self.manifest.is_file())

        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        content = b"VALUE = 'release-v1'\n"
        expected = {
            "sha256_raw": hashlib.sha256(content).hexdigest(),
            "sha256_lf": hashlib.sha256(
                content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            ).hexdigest(),
            "git_blob_sha1": hashlib.sha1(
                b"blob " + str(len(content)).encode() + b"\0" + content
            ).hexdigest(),
        }

        def dictionaries(value):
            if isinstance(value, dict):
                yield value
                for child in value.values():
                    yield from dictionaries(child)
            elif isinstance(value, list):
                for child in value:
                    yield from dictionaries(child)

        entries = list(dictionaries(manifest))
        app_entries = [
            item for item in entries
            if any(str(v).replace("\\", "/").endswith("app.py")
                   for v in item.values() if isinstance(v, str))
        ]
        self.assertTrue(app_entries, "manifest must describe app.py")
        for key, value in expected.items():
            self.assertTrue(
                any(item.get(key) == value for item in app_entries),
                f"app.py manifest entry must contain {key}",
            )

        result = verifier.verify(
            self.stage, self.manifest, strict=True
        )
        self.assertTrue(result["ok"])

        self.assertEqual(
            self.git("status", "--porcelain"),
            "",
            "building a release must not modify the source repository",
        )

    def test_snapshot_captures_runtime_unit_database_and_redacts_secrets(self):
        self.snapshot_release()

        result = deploy.verify_snapshot(self.snapshot)
        self.assertIsNotNone(result)

        tree = self.snapshot / "runtime-tree.tar.gz"
        unit = self.snapshot / "so-mcp.service"
        metadata = self.snapshot / "env-metadata.json"
        database = self.snapshot / "work-items.sqlite3"
        checksums = self.snapshot / "SHA256SUMS"

        for path in (tree, unit, metadata, database, checksums,
                     self.snapshot / "snapshot_meta.json"):
            self.assertTrue(path.is_file(), str(path))

        self.assertIn(
            "[Service]",
            unit.read_text(encoding="utf-8"),
        )

        with sqlite3.connect(database) as conn:
            self.assertEqual(
                conn.execute("PRAGMA quick_check").fetchone()[0], "ok"
            )
            self.assertEqual(
                conn.execute("SELECT name FROM work_items").fetchone()[0],
                "original",
            )

        with tarfile.open(tree, "r:gz") as archive:
            names = archive.getnames()
            self.assertTrue(any(name.endswith("app.py") for name in names))
            self.assertFalse(
                any("accounts" in Path(name).parts for name in names)
            )
            self.assertFalse(
                any("credentials" in Path(name).parts for name in names)
            )
            self.assertFalse(any(".ssh" in Path(name).parts for name in names))
            self.assertFalse(any(
                name.lower().endswith((".pem", ".key")) for name in names
            ))

        for path in self.snapshot.rglob("*"):
            if path.is_file():
                self.assertNotIn(
                    self.secret.encode(),
                    path.read_bytes(),
                    f"secret leaked into {path.name}",
                )
        self.assertNotIn(
            self.secret,
            self.manifest.read_text(encoding="utf-8")
            if self.manifest.exists() else "",
        )

    def test_rollback_restores_tree_unit_and_database_and_checks_health(self):
        self.snapshot_release()

        self.write(self.deploy_root / "app.py", "VALUE = 'mutated'\n")
        self.write(self.unit, "[Service]\nExecStart=/mutated\n")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DELETE FROM work_items")
            conn.execute("INSERT INTO work_items(name) VALUES ('mutated')")
            conn.commit()

        health_url = self.start_server(200)
        args = [
            "--rollback", str(self.snapshot),
            "--deploy-root", str(self.deploy_root),
            "--systemd-unit", str(self.unit),
            "--db-path", str(self.db_path),
            "--health-url", health_url,
        ]
        self.assertEqual(deploy.main(args), 0)

        self.assertEqual(
            (self.deploy_root / "app.py").read_text(encoding="utf-8"),
            "VALUE = 'runtime-v1'\n",
        )
        self.assertEqual(
            self.unit.read_text(encoding="utf-8"),
            "[Service]\nExecStart=/old/version\n",
        )
        self.assertEqual(self.db_value(), [("original",)])

        self.write(self.deploy_root / "app.py", "VALUE = 'mutated-again'\n")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE work_items SET name='mutated-again'")
            conn.commit()

        failing_health = self.start_server(500)
        failing_args = args[:-1] + [failing_health]
        self.assertNotEqual(deploy.main(failing_args), 0)

    def test_tampered_snapshot_fails_closed_without_modifying_targets(self):
        self.snapshot_release()

        tree = self.snapshot / "runtime-tree.tar.gz"
        with tree.open("ab") as stream:
            stream.write(b"tampered")

        original_tree = (self.deploy_root / "app.py").read_bytes()
        original_unit = self.unit.read_bytes()
        original_db = self.db_path.read_bytes()

        with self.assertRaises(deploy.DeployError):
            deploy.rollback(
                self.snapshot,
                self.deploy_root,
                systemd_unit=self.unit,
                db_path=self.db_path,
            )

        self.assertEqual(
            (self.deploy_root / "app.py").read_bytes(), original_tree
        )
        self.assertEqual(self.unit.read_bytes(), original_unit)
        self.assertEqual(self.db_path.read_bytes(), original_db)
        self.assertEqual(self.db_value(), [("original",)])


    def test_build_release_rejects_existing_stage_and_nested_manifest(self):
        self.stage.mkdir()
        with self.assertRaisesRegex(deploy.DeployError, "Stage already exists"):
            self.build()
        self.stage.rmdir()

        with self.assertRaisesRegex(deploy.DeployError, "outside stage directory"):
            deploy.build_release(self.repo, self.deploy_root, self.stage / "manifest.json", commit_ref="HEAD", stage_dir=self.stage)
        with self.assertRaisesRegex(deploy.DeployError, "outside deploy root"):
            deploy.build_release(self.repo, self.deploy_root, self.deploy_root / "manifest.json", commit_ref="HEAD", stage_dir=self.stage)

    def test_capture_runtime_rejects_symlink(self):
        (self.deploy_root / "link.py").symlink_to(self.deploy_root / "app.py")
        with self.assertRaisesRegex(deploy.DeployError, "Runtime symlink rejected"):
            deploy.capture_runtime(self.deploy_root, self.base / "runtime.tar.gz")

    def test_verify_snapshot_rejects_malformed_and_duplicate_checksums(self):
        self.snapshot_release()
        sums = self.snapshot / "SHA256SUMS"
        original = sums.read_text(encoding="ascii")
        sums.write_text("not-a-valid-line\n", encoding="ascii")
        with self.assertRaisesRegex(deploy.DeployError, "Malformed SHA256SUMS"):
            deploy.verify_snapshot(self.snapshot)
        first_line = original.splitlines()[0]
        sums.write_text(f"{first_line}\n{first_line}\n", encoding="ascii")
        with self.assertRaisesRegex(deploy.DeployError, "Duplicate checksum entry"):
            deploy.verify_snapshot(self.snapshot)

    def _mutate_targets(self, tag):
        self.snapshot_release()
        self.write(self.deploy_root / "app.py", f"VALUE = '{tag}'\n")
        self.write(self.unit, f"[Service]\nExecStart=/{tag}\n")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE work_items SET name=?", (tag,))
            conn.commit()

    def _assert_targets(self, tag):
        self.assertEqual((self.deploy_root / "app.py").read_text(encoding="utf-8"), f"VALUE = '{tag}'\n")
        self.assertEqual(self.unit.read_text(encoding="utf-8"), f"[Service]\nExecStart=/{tag}\n")
        self.assertEqual(self.db_value(), [(tag,)])

    def _assert_interrupt_recovery(self, fail_call, msg):
        self._mutate_targets("before-interrupt")
        real_replace, calls = deploy.os.replace, {"n": 0}
        def interrupt_after(src, dst):
            calls["n"] += 1
            res = real_replace(src, dst)
            if calls["n"] == fail_call:
                raise KeyboardInterrupt(msg)
            return res
        with mock.patch.object(deploy.os, "replace", side_effect=interrupt_after):
            with self.assertRaisesRegex(KeyboardInterrupt, msg):
                deploy.rollback(self.snapshot, self.deploy_root, systemd_unit=self.unit, db_path=self.db_path)
        self._assert_targets("before-interrupt")
        self.assertFalse(list(self.base.glob(self.deploy_root.name + ".restore-*")))
        self.assertFalse(list(self.base.glob(self.deploy_root.name + ".failed-*")))

    def test_rollback_recovers_all_targets_and_cleans_new_targets_on_health_failure(self):
        self._mutate_targets("pre-rollback")
        failing_health = self.start_server(500)
        with self.assertRaisesRegex(deploy.DeployError, "Health check returned HTTP 500"):
            deploy.rollback(self.snapshot, self.deploy_root, systemd_unit=self.unit, db_path=self.db_path, health_url=failing_health)
        self._assert_targets("pre-rollback")
        new_unit, new_db = self.base / "absent.service", self.base / "absent-db" / "work-items.sqlite3"
        with self.assertRaisesRegex(deploy.DeployError, "Health check returned HTTP 500"):
            deploy.rollback(self.snapshot, self.deploy_root, systemd_unit=new_unit, db_path=new_db, health_url=failing_health)
        self.assertFalse(new_unit.exists())
        self.assertFalse(new_db.exists())

    def test_rollback_rejects_snapshot_missing_requested_unit_or_db(self):
        minimal_snap = self.base / "minimal-snapshot"
        deploy.capture_snapshot(minimal_snap, self.deploy_root)
        with self.assertRaisesRegex(deploy.DeployError, "Snapshot lacks systemd unit"):
            deploy.rollback(minimal_snap, self.deploy_root, systemd_unit=self.unit)
        with self.assertRaisesRegex(deploy.DeployError, "Snapshot lacks database"):
            deploy.rollback(minimal_snap, self.deploy_root, db_path=self.db_path)

    def test_rollback_preserves_deploy_root_on_first_or_second_replace_failure(self):
        self.snapshot_release()
        self.write(self.deploy_root / "app.py", "VALUE = 'original'\n")
        real_replace = deploy.os.replace
        for fail_call, msg in ((1, "injected first rename failure"), (2, "injected second rename failure")):
            calls = {"n": 0}
            def fail_on(src, dst, target=fail_call, err=msg, state=calls):
                state["n"] += 1
                if state["n"] == target:
                    raise OSError(err)
                return real_replace(src, dst)
            with mock.patch.object(deploy.os, "replace", side_effect=fail_on):
                with self.assertRaisesRegex(OSError, msg):
                    deploy.rollback(self.snapshot, self.deploy_root)
            self.assertEqual((self.deploy_root / "app.py").read_text(encoding="utf-8"), "VALUE = 'original'\n")
            self.assertFalse(list(self.base.glob(self.deploy_root.name + ".restore-*")))

    def test_rollback_recovery_attaches_note_and_still_recovers_database(self):
        self._mutate_targets("pre")
        failing_health, real_restore, calls = self.start_server(500), deploy.restore_file, {"n": 0}
        def fail_unit_recovery(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("unit recovery boom")
            return real_restore(src, dst)
        with mock.patch.object(deploy, "restore_file", side_effect=fail_unit_recovery):
            with self.assertRaises(deploy.DeployError) as ctx:
                deploy.rollback(self.snapshot, self.deploy_root, systemd_unit=self.unit, db_path=self.db_path, health_url=failing_health)
        self.assertIn("unit recovery boom", "\n".join(getattr(ctx.exception, "__notes__", [])))
        self.assertEqual(self.db_value(), [("pre",)])

    def test_rollback_recovers_on_keyboard_interrupt_after_first_replace(self):
        self._assert_interrupt_recovery(1, "after first rename completed")

    def test_rollback_recovers_on_keyboard_interrupt_after_second_replace(self):
        self._assert_interrupt_recovery(2, "after second rename completed")

if __name__ == "__main__":
    unittest.main()
