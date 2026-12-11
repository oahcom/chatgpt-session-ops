import unittest
from types import SimpleNamespace as N
from unittest import mock
from src.session_ops.mcp_server_pkg import schemas, tool_handlers_sessions_events as thse


class TestMCPGeminiProvider(unittest.TestCase):
    def test_schemas_support_gemini_provider_and_long_prompt(self):
        expected_provider = {'type': 'string', 'enum': ['chatgpt', 'gemini'], 'default': 'chatgpt'}
        create_props = schemas.TOOL_SCHEMAS['chatgpt.session.create']['properties']
        send_props = schemas.TOOL_SCHEMAS['chatgpt.session.send']['properties']
        self.assertEqual(create_props['provider'], expected_provider)
        self.assertEqual(send_props['provider'], expected_provider)
        self.assertEqual(create_props['prompt'], {'type': 'string', 'minLength': 1, 'maxLength': 32768})
        self.assertIn("provider='gemini'", schemas.TOOL_DESCRIPTIONS['chatgpt.session.create'])
        self.assertIn("provider='gemini'", schemas.TOOL_DESCRIPTIONS['chatgpt.session.send'])

    def test_create_memory_budget_and_provider_forwarding(self):
        enq = []
        d = N(database_path=0, enqueue=lambda **k: enq.append(k))
        sv = N(
            store=d,
            memory_adapter_command=1,
            memory_capability_enabled=0,
            _session_ops=lambda: d,
            _run_db=lambda f, **k: k and f(),
            _memory_client=lambda t: N(retrieve=lambda **k: N(entries=[N(work_item_id='w1', content='c')])),
        )
        kw = {'tenant_id': 't1', 'principal_id': 'p1'}
        base_create = {'account': 'auto', 'provider': 'gemini', 'work_item_id': 'w1'}
        lp, mp = 'Z' * 20000, 'Y' * 16312

        with mock.patch.object(
            thse,
            '_facade_attr',
            side_effect=lambda n, default: (lambda r, o: r) if n == '_project_job_submission' else default,
        ):
            for ik, pr in (('k1', 'P'), ('k2', lp), ('k3', mp)):
                thse.dispatch_session_event_tool(
                    sv,
                    'chatgpt.session.create',
                    {**base_create, 'prompt': pr, 'idempotency_key': ik},
                    N(require=str),
                    N(**kw),
                    request_id='r',
                    request_session_id='',
                    started=0,
                    effective_deadline=1e18,
                )
            thse.dispatch_session_event_tool(
                sv,
                'chatgpt.session.create',
                {'account': 'auto', 'provider': 'chatgpt', 'prompt': 'ignored', 'idempotency_key': 'k4'},
                N(require=str),
                N(**kw),
                request_id='r',
                request_session_id='',
                started=0,
                effective_deadline=1e18,
            )
            thse.dispatch_session_event_tool(
                sv,
                'chatgpt.session.send',
                {'account': 'auto', 'provider': 'gemini', 'conversation_id': 'c1', 'prompt': 'hi', 'idempotency_key': 'k5'},
                N(require=str),
                N(**kw),
                request_id='r',
                request_session_id='',
                started=0,
                effective_deadline=1e18,
            )

        self.assertIn('c', enq[0]['arguments']['prompt'])
        self.assertIn('P', enq[0]['arguments']['prompt'])
        self.assertEqual(enq[0]['arguments']['provider'], 'gemini')
        self.assertEqual(enq[1]['arguments']['prompt'], lp)
        self.assertEqual(enq[2]['arguments']['prompt'], mp)
        self.assertEqual(enq[3]['arguments']['prompt'], 'ping')
        self.assertEqual(enq[3]['arguments']['provider'], 'chatgpt')
        self.assertEqual(enq[4]['operation'], 'session.send')
        self.assertEqual(enq[4]['arguments']['provider'], 'gemini')
