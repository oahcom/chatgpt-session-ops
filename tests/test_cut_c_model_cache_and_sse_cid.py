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
