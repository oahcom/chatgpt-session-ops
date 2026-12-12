import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import scripts.chatgpt_send as cli


class TestCutCModelDiskCacheAndSSECid(unittest.TestCase):
    def test_extract_conversation_id_ignores_nested_content_uuid(self):
        fake_cid = "11111111-1111-4111-8111-111111111111"
        real_cid = "22222222-2222-4222-8222-222222222222"
        sse = (
            'data: {"message":{"content":{"parts":["{\\"conversation_id\\":\\"' + fake_cid + '\\"}"]}}}\n\n'
            'data: {"conversation_id":"' + real_cid + '"}\n\n'
            "data: [DONE]\n\n"
        )
        self.assertEqual(cli._extract_conversation_id_from_sse(sse), real_cid)

    def test_extract_conversation_id_supports_v_envelope(self):
        real_cid = "33333333-3333-4333-8333-333333333333"
        sse = f'data: {{"v":{{"conversation_id":"{real_cid}"}}}}\n\ndata: [DONE]\n\n'
        self.assertEqual(cli._extract_conversation_id_from_sse(sse), real_cid)

    def test_extract_conversation_id_returns_none_when_only_nested_in_parts(self):
        fake_cid = "11111111-1111-4111-8111-111111111111"
        sse = (
            'data: {"message":{"content":{"parts":["{\\"conversation_id\\":\\"' + fake_cid + '\\"}"]}}}\n\n'
            "data: [DONE]\n\n"
        )
        self.assertIsNone(cli._extract_conversation_id_from_sse(sse))

    def test_thinking_model_disk_cache_hits_across_memory_clear_and_invalidates(self):
        with tempfile.TemporaryDirectory() as td:
            rot = Path(td) / "account-rotation.json"
            models_body = json.dumps({
                "default_model_slug": "gpt-5-2",
                "models": [
                    {"slug": "gpt-5-2-t-mini", "title": "GPT-5", "max_tokens": 200000},
                    {"slug": "gpt-5-2", "title": "GPT-5", "max_tokens": 200000},
                ],
            })
            req_calls = []

            class _FakeAPI:
                account = "acct_cutc"

                def req(self, method, url, *args, **kwargs):
                    req_calls.append((method, url))
                    return 200, models_body

            with mock.patch.object(cli, "ROTATION_FILE", str(rot)), \
                 mock.patch.dict(os.environ, {"CHATGPT_MODEL": "", "CHATGPT_PREFERRED_THINKING": "gpt-5-2-t-mini", "CHATGPT_MODEL_CACHE_TTL_SEC": "86400"}, clear=False):
                cli._THINKING_MODEL_CACHE.clear()
                slug1 = cli.ChatGPTAPI.resolve_thinking_model(_FakeAPI())
                self.assertEqual(slug1, "gpt-5-2-t-mini")
                self.assertEqual(len(req_calls), 1)

                # Clear process memory cache -> should hit disk cache with 0 upstream GETs
                cli._THINKING_MODEL_CACHE.clear()
                slug2 = cli.ChatGPTAPI.resolve_thinking_model(_FakeAPI())
                self.assertEqual(slug2, "gpt-5-2-t-mini")
                self.assertEqual(len(req_calls), 1)

                # Invalidate -> should re-fetch upstream
                cli.invalidate_thinking_model_cache("acct_cutc")
                slug3 = cli.ChatGPTAPI.resolve_thinking_model(_FakeAPI())
                self.assertEqual(slug3, "gpt-5-2-t-mini")
                self.assertEqual(len(req_calls), 2)

                # Expire TTL -> should re-fetch upstream
                cache_path = Path(td) / "thinking-model-cache.json"
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                for v in data.values():
                    v["ts"] = time.time() - 90000
                cache_path.write_text(json.dumps(data), encoding="utf-8")
                cli._THINKING_MODEL_CACHE.clear()
                slug4 = cli.ChatGPTAPI.resolve_thinking_model(_FakeAPI())
                self.assertEqual(slug4, "gpt-5-2-t-mini")
                self.assertEqual(len(req_calls), 3)


if __name__ == "__main__":
    unittest.main()


class TestCutCHardeningAndConcurrency(unittest.TestCase):
    def test_delta_patch_list_conversation_id(self):
        real_cid = "44444444-4444-4444-8444-444444444444"
        sse = f'data: {{"v":[{{"o":"replace","p":"/conversation_id","v":"{real_cid}"}}]}}\n\ndata: [DONE]\n\n'
        self.assertEqual(cli._extract_conversation_id_from_sse(sse), real_cid)

    def test_ttl_rejects_nan_inf_and_clamps_max(self):
        with mock.patch.dict(os.environ, {"CHATGPT_MODEL_CACHE_TTL_SEC": "inf"}, clear=False):
            self.assertEqual(cli._thinking_model_cache_ttl(), 86400.0)
        with mock.patch.dict(os.environ, {"CHATGPT_MODEL_CACHE_TTL_SEC": "nan"}, clear=False):
            self.assertEqual(cli._thinking_model_cache_ttl(), 86400.0)
        with mock.patch.dict(os.environ, {"CHATGPT_MODEL_CACHE_TTL_SEC": "99999999"}, clear=False):
            self.assertEqual(cli._thinking_model_cache_ttl(), 604800.0)

    def test_concurrent_saves_do_not_lose_updates_or_collide(self):
        import threading
        with tempfile.TemporaryDirectory() as td:
            rot = Path(td) / "account-rotation.json"
            errors = []
            with mock.patch.object(cli, "ROTATION_FILE", str(rot)):
                def worker(idx):
                    try:
                        cli._save_thinking_model_disk_cache(f"acct_{idx}", "pref", f"gpt-5-t-{idx}")
                    except Exception as exc:
                        errors.append(exc)
                threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(errors, [])
                data = json.loads((Path(td) / "thinking-model-cache.json").read_text(encoding="utf-8"))
                self.assertEqual(len(data), 12)

    def test_corrupt_cache_file_reset_on_invalidate(self):
        with tempfile.TemporaryDirectory() as td:
            rot = Path(td) / "account-rotation.json"
            cache_path = Path(td) / "thinking-model-cache.json"
            cache_path.write_text("{corrupt json", encoding="utf-8")
            with mock.patch.object(cli, "ROTATION_FILE", str(rot)):
                self.assertIsNone(cli._load_thinking_model_disk_cache("acct1", "pref"))
                cli.invalidate_thinking_model_cache("acct1")
                self.assertEqual(json.loads(cache_path.read_text(encoding="utf-8")), {})

    def test_empty_account_never_persisted(self):
        with tempfile.TemporaryDirectory() as td:
            rot = Path(td) / "account-rotation.json"
            with mock.patch.object(cli, "ROTATION_FILE", str(rot)):
                cli._save_thinking_model_disk_cache("", "pref", "gpt-5-t-mini")
                cli._save_thinking_model_disk_cache(None, "pref", "gpt-5-t-mini")
                self.assertFalse((Path(td) / "thinking-model-cache.json").exists())

    def test_parse_utc_epoch_boundaries(self):
        self.assertIsNone(cli.parse_utc_epoch(None))
        self.assertIsNone(cli.parse_utc_epoch(True))
        self.assertIsNone(cli.parse_utc_epoch(0))
        self.assertIsNone(cli.parse_utc_epoch(-5))
        self.assertIsNone(cli.parse_utc_epoch(float("inf")))
        self.assertIsNone(cli.parse_utc_epoch("   "))
        self.assertIsNone(cli.parse_utc_epoch("not-a-timestamp"))
        self.assertAlmostEqual(cli.parse_utc_epoch(1700000000), 1700000000.0)
        self.assertAlmostEqual(cli.parse_utc_epoch(1700000000000), 1700000000.0)
        self.assertAlmostEqual(cli.parse_utc_epoch("1700000000000"), 1700000000.0)
        self.assertAlmostEqual(
            cli.parse_utc_epoch("2023-11-14T22:13:20Z"), 1700000000.0
        )
        self.assertAlmostEqual(
            cli.parse_utc_epoch("2023-11-14T22:13:20"), 1700000000.0
        )

    def test_extract_assistant_message_id_from_sse_boundaries(self):
        mid1 = "11111111-1111-1111-8111-111111111111"
        mid2 = "22222222-2222-2222-8222-222222222222"
        sse = "\n".join([
            "data: {bad-json",
            'data: {"message":{"id":"not-a-uuid","author":{"role":"assistant"}}}',
            f'data: {{"message":{{"id":"{mid1.upper()}","author":{{"role":"assistant"}}}}}}',
            f'data: {{"v":{{"message":{{"id":"{mid2}","author":{{"role":"assistant"}}}}}}}}',
            'data: {"message":{"id":"33333333-3333-3333-8333-333333333333","author":{"role":"user"}}}',
            "data: [DONE]",
        ])
        self.assertEqual(cli._extract_assistant_message_id_from_sse(sse), mid2)
        self.assertIsNone(cli._extract_assistant_message_id_from_sse(None))
        self.assertIsNone(cli._extract_assistant_message_id_from_sse('data: {"author":"user"}'))
