"""Tests for synced MA v0.2/role KNOWN_ERROR_CODES and hardened capability key-file loading."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.session_ops.memory_adapter_client import (
    KNOWN_ERROR_CODES,
    UNKNOWN_ERROR_CODE,
    MemoryAdapterError,
    load_capability_key_file,
)
from src.session_ops.memory_adapter_ops import MemoryAdapterClient


class TestMemoryAdapterErrorCodesAndKeyFile(unittest.TestCase):
    def test_known_error_codes_include_all_nine_ma_v02_and_role_codes(self):
        expected_new_codes = {
            "CAPABILITY_ROLE_DENIED",
            "VERDICT_SELF_REVIEW_DENIED",
            "MERGE_UNAUTHORIZED",
            "COMPILE_CONTEXT_INVALID",
            "COMPILE_CONTEXT_FAILED",
            "INVALID_TYPED_MEMORY",
            "UNKNOWN_MEMORY_KIND",
            "IDENTITY_CONFLICT",
            "NOT_FOUND",
        }
        self.assertTrue(expected_new_codes.issubset(KNOWN_ERROR_CODES))

        for code in sorted(expected_new_codes):
            with self.subTest(code=code):
                with self.assertRaises(MemoryAdapterError) as ctx:
                    MemoryAdapterClient._raise_protocol_error(
                        {"ok": False, "error": {"code": code, "message": "denied", "retryable": False}},
                        "req-1",
                    )
                self.assertEqual(ctx.exception.code, code)
                self.assertIsNone(ctx.exception.raw_code)

    def test_unknown_error_code_still_maps_to_unknown_preserving_raw_code(self):
        with self.assertRaises(MemoryAdapterError) as ctx:
            MemoryAdapterClient._raise_protocol_error(
                {"ok": False, "error": {"code": "UNREGISTERED_FUTURE_CODE", "message": "oops", "retryable": False}},
                "req-2",
            )
        self.assertEqual(ctx.exception.code, UNKNOWN_ERROR_CODE)
        self.assertEqual(ctx.exception.raw_code, "UNREGISTERED_FUTURE_CODE")

    def test_load_capability_key_file_accepts_raw_32_bytes_ascii_hex_and_64_byte_raw(self):
        raw_key = bytes(range(32))
        raw_64 = bytes(range(64))
        with tempfile.TemporaryDirectory() as directory:
            raw_path = Path(directory) / "raw.key"
            raw_path.write_bytes(raw_key)
            hex_path = Path(directory) / "hex.key"
            hex_path.write_text(raw_key.hex() + "\n", encoding="ascii")
            raw64_path = Path(directory) / "raw64.key"
            raw64_path.write_bytes(raw_64)
            if os.name == "posix":
                os.chmod(raw_path, 0o600)
                os.chmod(hex_path, 0o600)
                os.chmod(raw64_path, 0o600)

            self.assertEqual(load_capability_key_file(str(raw_path)), raw_key)
            self.assertEqual(load_capability_key_file(str(hex_path)), raw_key)
            self.assertEqual(load_capability_key_file(str(raw64_path)), raw_64)

    def test_load_capability_key_file_rejects_relative_empty_short_malformed_and_oversized(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            load_capability_key_file("relative/cap.key")

        with tempfile.TemporaryDirectory() as directory:
            cases = {
                "empty.key": b"",
                "short31.key": b"\x01" * 31,
                "hex32_newline.key": (b"0123456789abcdef0123456789abcdef\n"),
                "odd63_hex.key": b"a" * 63,
                "oversized.key": b"\x01" * 4097,
            }
            for name, payload in cases.items():
                with self.subTest(name=name):
                    p = Path(directory) / name
                    p.write_bytes(payload)
                    if os.name == "posix":
                        os.chmod(p, 0o600)
                    with self.assertRaises(ValueError):
                        load_capability_key_file(str(p))

    def test_load_capability_key_file_missing_does_not_leak_path(self):
        secret_path = "/nonexistent-secret-dir-xyz/super-secret.key"
        with self.assertRaises(ValueError) as ctx:
            load_capability_key_file(secret_path)
        self.assertNotIn("super-secret.key", str(ctx.exception))

    @unittest.skipUnless(os.name == "posix", "POSIX permission, symlink, FIFO, and owner checks")
    def test_load_capability_key_file_posix_security_hardening(self):
        raw_key = bytes(range(32))
        with tempfile.TemporaryDirectory() as directory:
            wide_path = Path(directory) / "wide.key"
            wide_path.write_bytes(raw_key)
            os.chmod(wide_path, 0o644)
            with self.assertRaisesRegex(ValueError, "0600"):
                load_capability_key_file(str(wide_path))

            good_path = Path(directory) / "good.key"
            good_path.write_bytes(raw_key)
            os.chmod(good_path, 0o600)
            link_path = Path(directory) / "link.key"
            os.symlink(good_path, link_path)
            with self.assertRaises(ValueError):
                load_capability_key_file(str(link_path))

            fifo_path = Path(directory) / "pipe.key"
            os.mkfifo(fifo_path, 0o600)
            with self.assertRaisesRegex(ValueError, "regular"):
                load_capability_key_file(str(fifo_path))

            fake_stat = SimpleNamespace(
                st_mode=stat.S_IFREG | 0o600,
                st_uid=os.geteuid() + 1,
            )
            with patch("src.session_ops.memory_adapter_process.os.fstat", return_value=fake_stat):
                with self.assertRaisesRegex(ValueError, "owned"):
                    load_capability_key_file(str(good_path))


if __name__ == "__main__":
    unittest.main()


class TestRound1ReviewFixes(unittest.TestCase):
    def test_idempotency_conflict_preserved_alongside_v02_codes(self):
        from src.session_ops.memory_adapter_protocol import KNOWN_ERROR_CODES
        self.assertIn("IDEMPOTENCY_CONFLICT", KNOWN_ERROR_CODES)
        self.assertIn("IDENTITY_CONFLICT", KNOWN_ERROR_CODES)

    def test_short_env_hex_key_rejected(self):
        from src.session_ops.memory_adapter_client import parse_capability_key_hex
        with self.assertRaises(ValueError):
            parse_capability_key_hex("aa" * 16)
        self.assertEqual(len(parse_capability_key_hex("aa" * 32)), 32)
