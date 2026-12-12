import importlib
import os
import unittest
from types import SimpleNamespace as N
from unittest import mock
from src.session_ops.chatgpt_direct_client import SessionOpsError
from src.session_ops.mcp_server_pkg import schemas, tool_handlers_sessions_events as thse
from src.session_ops.memory_adapter_client import MemoryAdapterError


class TestMCPGeminiProvider(unittest.TestCase):
    def _make_server(self, enq, retrieve_fn):
        d = N(database_path=0, enqueue=lambda **k: enq.append(k))
        return N(
            store=d,
            memory_adapter_command=1,
            memory_capability_enabled=0,
            _session_ops=lambda: d,
            _run_db=lambda f, **k: k and f(),
            _memory_client=lambda t: N(retrieve=retrieve_fn),
        )

    def _dispatch(self, sv, name, args, *, gemini_backend=True):
        kw = {'tenant_id': 't1', 'principal_id': 'p1'}
        with mock.patch.object(
            thse,
            '_facade_attr',
            side_effect=lambda n, default: (lambda r, o: r) if n == '_project_job_submission' else default,
        ), mock.patch('importlib.util.find_spec', return_value=object() if gemini_backend else None):
            thse.dispatch_session_event_tool(
                sv,
                name,
                args,
                N(require=str),
                N(**kw),
                request_id='r',
                request_session_id='',
                started=0,
                effective_deadline=1e18,
            )

    def test_schemas_support_gemini_provider_and_long_prompt(self):
        expected_create_provider = {'type': 'string', 'enum': ['chatgpt', 'gemini'], 'default': 'chatgpt'}
        expected_send_provider = {'type': 'string', 'enum': ['chatgpt', 'gemini']}
        create_props = schemas.TOOL_SCHEMAS['chatgpt.session.create']['properties']
        send_props = schemas.TOOL_SCHEMAS['chatgpt.session.send']['properties']
        self.assertEqual(create_props['provider'], expected_create_provider)
        self.assertEqual(send_props['provider'], expected_send_provider)
        self.assertEqual(create_props['prompt'], {'type': 'string', 'minLength': 1, 'maxLength': 32768})
        self.assertIn("provider='gemini'", schemas.TOOL_DESCRIPTIONS['chatgpt.session.create'])
        self.assertIn("provider='gemini'", schemas.TOOL_DESCRIPTIONS['chatgpt.session.send'])
        with mock.patch.dict(os.environ, {'SO_MCP_DEFAULT_PROVIDER': 'gemini'}):
            try:
                importlib.reload(schemas)
                self.assertEqual(schemas.TOOL_SCHEMAS['chatgpt.session.create']['properties']['provider']['default'], 'gemini')
                self.assertEqual(schemas.TOOL_SCHEMAS['chatgpt.session.send']['properties']['provider'], expected_send_provider)
            finally:
                os.environ.pop('SO_MCP_DEFAULT_PROVIDER', None)
                importlib.reload(schemas)

    def test_create_memory_budget_and_provider_forwarding(self):
        enq = []
        mem_content = {'text': 'c'}
        sv = self._make_server(enq, lambda **k: N(entries=[N(work_item_id='w1', content=mem_content['text'])]))
        base_create = {'account': 'auto', 'provider': 'gemini', 'work_item_id': 'w1'}

        # 1) Short prompt injects memory
        self._dispatch(sv, 'chatgpt.session.create', {**base_create, 'prompt': 'P', 'idempotency_key': 'k1'})

        # 2) Over-budget memory (available > len(marker) and len(memory_body) > available) truncates memory only
        mem_content['text'] = 'M' * 17000
        up_trunc = 'U' * 100
        self._dispatch(sv, 'chatgpt.session.create', {**base_create, 'prompt': up_trunc, 'idempotency_key': 'k2'})

        # 3) Boundary cases where len(memory_body) > available and available <= len(marker):
        #    available == len(marker) (36), 0 < available < len(marker) (35), and available < 0 (-3687)
        mem_content['text'] = 'M' * 100
        up_eq = 'E' * 16277
        up_lt = 'Y' * 16278
        up_neg = 'Z' * 20000
        for ik, pr in (('k3', up_eq), ('k4', up_lt), ('k5', up_neg)):
            self._dispatch(sv, 'chatgpt.session.create', {**base_create, 'prompt': pr, 'idempotency_key': ik})

        # 4) Default chatgpt provider & session.send provider forwarding
        self._dispatch(sv, 'chatgpt.session.create', {'account': 'auto', 'provider': 'chatgpt', 'prompt': 'ignored', 'idempotency_key': 'k6'})
        self._dispatch(sv, 'chatgpt.session.send', {'account': 'auto', 'provider': 'gemini', 'conversation_id': 'c1', 'prompt': 'hi', 'idempotency_key': 'k7'})

        marker = '\n[Earlier memory context truncated.]'
        self.assertIn('c', enq[0]['arguments']['prompt'])
        self.assertIn('P', enq[0]['arguments']['prompt'])
        self.assertEqual(enq[0]['arguments']['provider'], 'gemini')

        p_trunc = enq[1]['arguments']['prompt']
        self.assertEqual(len(p_trunc), thse.MAX_CREATE_MEMORY_CONTEXT_CHARS)
        self.assertIn(marker, p_trunc)
        self.assertTrue(p_trunc.endswith(up_trunc))

        self.assertEqual(enq[2]['arguments']['prompt'], up_eq)
        self.assertEqual(enq[3]['arguments']['prompt'], up_lt)
        self.assertEqual(enq[4]['arguments']['prompt'], up_neg)
        for idx in (2, 3, 4):
            self.assertNotIn(marker, enq[idx]['arguments']['prompt'])

        self.assertEqual(enq[5]['arguments']['prompt'], 'ping')
        self.assertEqual(enq[5]['arguments']['provider'], 'chatgpt')
        self.assertEqual(enq[6]['operation'], 'session.send')
        self.assertEqual(enq[6]['arguments']['provider'], 'gemini')

    def test_memory_adapter_error_scope_violation_vs_fallback(self):
        enq = []
        base_create = {'account': 'auto', 'provider': 'gemini', 'work_item_id': 'w1', 'prompt': 'U_fallback'}

        def raise_scope(**k):
            raise MemoryAdapterError('SCOPE_VIOLATION', None, 'unauthorized scope')

        sv_scope = self._make_server(enq, raise_scope)
        with self.assertRaises(MemoryAdapterError) as cm:
            self._dispatch(sv_scope, 'chatgpt.session.create', {**base_create, 'idempotency_key': 'ks1'})
        self.assertEqual(cm.exception.code, 'SCOPE_VIOLATION')
        self.assertEqual(enq, [])

        sv_cross = self._make_server(enq, lambda **k: N(entries=[N(work_item_id='other_work_item', content='leak')]))
        with self.assertRaises(MemoryAdapterError) as cm2:
            self._dispatch(sv_cross, 'chatgpt.session.create', {**base_create, 'idempotency_key': 'ks2'})
        self.assertEqual(cm2.exception.code, 'SCOPE_VIOLATION')
        self.assertEqual(enq, [])

        def raise_transient(**k):
            raise MemoryAdapterError('DEPENDENCY_UNAVAILABLE', None, 'adapter down')

        sv_ok = self._make_server(enq, raise_transient)
        self._dispatch(sv_ok, 'chatgpt.session.create', {**base_create, 'idempotency_key': 'ks3'})
        self.assertEqual(len(enq), 1)
        self.assertEqual(enq[0]['arguments']['prompt'], 'U_fallback')
        self.assertEqual(enq[0]['arguments']['provider'], 'gemini')

    def test_gemini_provider_fail_closed_when_backend_unavailable(self):
        enq = []
        sv = self._make_server(enq, lambda **k: N(entries=[]))
        for tool, args in (
            ('chatgpt.session.create', {'account': 'auto', 'provider': 'gemini', 'prompt': 'hi', 'idempotency_key': 'k_fc1'}),
            ('chatgpt.session.send', {'account': 'auto', 'provider': 'gemini', 'conversation_id': 'c1', 'prompt': 'hi', 'idempotency_key': 'k_fc2'}),
        ):
            with self.assertRaises(SessionOpsError) as cm:
                self._dispatch(sv, tool, args, gemini_backend=False)
            self.assertEqual(cm.exception.code, 'DEPENDENCY_UNAVAILABLE')
            self.assertFalse(cm.exception.retryable)
        self.assertEqual(enq, [])
        # Non-gemini providers still proceed when gemini backend is absent
        self._dispatch(sv, 'chatgpt.session.create', {'account': 'auto', 'provider': 'chatgpt', 'idempotency_key': 'k_cg1'}, gemini_backend=False)
        self._dispatch(sv, 'chatgpt.session.send', {'account': 'auto', 'conversation_id': 'c1', 'prompt': 'hi', 'idempotency_key': 'k_cg2'}, gemini_backend=False)
        self.assertEqual(len(enq), 2)

    def test_env_default_provider_gemini_on_create_and_explicit_override(self):
        enq = []
        sv = self._make_server(enq, lambda **k: N(entries=[]))
        with mock.patch.dict(os.environ, {'SO_MCP_DEFAULT_PROVIDER': 'gemini'}):
            # Omitted provider on create defaults to gemini and preserves prompt
            self._dispatch(sv, 'chatgpt.session.create', {'account': 'auto', 'prompt': 'hello gemini', 'idempotency_key': 'kd1'})
            # Explicit provider='chatgpt' overrides default back to chatgpt
            self._dispatch(sv, 'chatgpt.session.create', {'account': 'auto', 'provider': 'chatgpt', 'prompt': 'ignored', 'idempotency_key': 'kd2'})
            # Omitted provider on session.send does NOT force gemini (preserves ChatGPT compatibility even if gemini backend is absent)
            self._dispatch(sv, 'chatgpt.session.send', {'account': 'auto', 'conversation_id': 'c1', 'prompt': 'hi', 'idempotency_key': 'kd3'}, gemini_backend=False)
            # Fail-closed if backend unavailable when default is gemini
            with self.assertRaises(SessionOpsError) as cm:
                self._dispatch(sv, 'chatgpt.session.create', {'account': 'auto', 'prompt': 'hi', 'idempotency_key': 'kd4'}, gemini_backend=False)
            self.assertEqual(cm.exception.code, 'DEPENDENCY_UNAVAILABLE')
        self.assertEqual(enq[0]['arguments']['provider'], 'gemini')
        self.assertEqual(enq[0]['arguments']['prompt'], 'hello gemini')
        self.assertEqual(enq[1]['arguments']['provider'], 'chatgpt')
        self.assertEqual(enq[1]['arguments']['prompt'], 'ping')
        self.assertNotIn('provider', enq[2]['arguments'])
