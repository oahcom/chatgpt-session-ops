from pathlib import Path
import unittest


class DeploymentManifestPathsTests(unittest.TestCase):
    def test_runtime_import_closure_is_managed(self):
        root = Path(__file__).resolve().parents[1]
        managed = {
            line.strip()
            for line in (root / "deploy/paths.txt").read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        required = {
            "scripts/run_mcp_server.py",
            "scripts/chatgpt_send.py",
            "scripts/pow_solver.py",
            "src/session_ops/__init__.py",
            "src/session_ops/authority.py",
            "src/session_ops/chatgpt_direct_client.py",
            "src/session_ops/mcp_auth.py",
            "src/session_ops/mcp_server.py",
            "src/session_ops/memory_adapter_client.py",
            "src/session_ops/work_items.py",
            "requirements-mcp.txt",
            "tools/verify_deploy.py",
        }
        raw_paths = [
            line.strip()
            for line in (root / "deploy/paths.txt").read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        self.assertEqual(len(raw_paths), len(set(raw_paths)), "duplicate managed paths")
        self.assertTrue(required <= managed, sorted(required - managed))
        for relative in required:
            self.assertTrue((root / relative).is_file(), relative)


if __name__ == "__main__":
    unittest.main()
