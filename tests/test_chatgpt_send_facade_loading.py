# -*- coding: utf-8 -*-
"""Regression tests for chatgpt_send.py facade loading."""

import importlib.util
import os
import sys
import tempfile
import types
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_DIR = os.path.join(ROOT, "scripts")
SCRIPT = os.path.join(SCRIPT_DIR, "chatgpt_send.py")

_MISSING = object()

_LOADER_GLOBALS = {
    "_SCRIPT_DIR",
    "_MODULE_ORDER",
    "_module_name",
    "_module_path",
    "_module_file",
    "_module_source",
    "_module_code",
    "_load_chatgpt_send_implementation",
}


def load_facade(module_name="chatgpt_send_facade_test"):
    spec = importlib.util.spec_from_file_location(module_name, SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not create facade import spec")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestFacadeLoading(unittest.TestCase):
    def setUp(self):
        self.original_sys_path = sys.path[:]
        self.original_package = sys.modules.get(
            "chatgpt_send_pkg", _MISSING
        )

    def tearDown(self):
        sys.path[:] = self.original_sys_path

        if self.original_package is _MISSING:
            sys.modules.pop("chatgpt_send_pkg", None)
        else:
            sys.modules["chatgpt_send_pkg"] = self.original_package

    def test_preloaded_package_cannot_hijack_facade(self):
        conflicting_package = types.ModuleType("chatgpt_send_pkg")
        conflicting_package.MODULE_ORDER = ("does_not_exist",)
        sys.modules["chatgpt_send_pkg"] = conflicting_package

        module = load_facade("chatgpt_send_preloaded_test")

        self.assertIs(
            sys.modules["chatgpt_send_pkg"],
            conflicting_package,
        )
        self.assertTrue(callable(module.main))
        self.assertTrue(callable(module.safe_id))

    def test_shadow_package_cannot_hijack_facade(self):
        sys.modules.pop("chatgpt_send_pkg", None)

        with tempfile.TemporaryDirectory(prefix="chatgpt-shadow-") as shadow:
            shadow_package = os.path.join(shadow, "chatgpt_send_pkg")
            os.makedirs(shadow_package)

            with open(
                os.path.join(shadow_package, "__init__.py"),
                "w",
                encoding="utf-8",
            ) as f:
                f.write('MODULE_ORDER = ("shadow",)\n')

            with open(
                os.path.join(shadow_package, "shadow.py"),
                "w",
                encoding="utf-8",
            ) as f:
                f.write("SHADOW_PACKAGE_LOADED = True\n")

            # Put the shadow first, with the real scripts directory later.
            # The facade must load its own package by absolute path.
            sys.path[:] = [
                shadow,
                *[p for p in self.original_sys_path if p != SCRIPT_DIR],
                SCRIPT_DIR,
            ]

            module = load_facade("chatgpt_send_shadow_test")

            self.assertTrue(callable(module.main))
            self.assertTrue(callable(module.safe_id))
            self.assertFalse(
                getattr(module, "SHADOW_PACKAGE_LOADED", False)
            )

    def test_loader_temporaries_are_not_left_in_module_globals(self):
        module = load_facade("chatgpt_send_globals_test")

        leaked = sorted(_LOADER_GLOBALS.intersection(module.__dict__))
        self.assertEqual(leaked, [])

    def test_repeated_loads_do_not_duplicate_scripts_sys_path_entry(self):
        # Start with no scripts-directory entry, so the first runtime load
        # must add exactly one and subsequent loads must leave it unchanged.
        sys.path[:] = [
            path for path in self.original_sys_path
            if path != SCRIPT_DIR
        ]

        for index in range(3):
            with self.subTest(load=index + 1):
                module = load_facade(
                    f"chatgpt_send_path_repeat_{index}"
                )
                self.assertTrue(callable(module.main))
                self.assertEqual(sys.path.count(SCRIPT_DIR), 1)


if __name__ == "__main__":
    unittest.main()
