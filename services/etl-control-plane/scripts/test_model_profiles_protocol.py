"""L1 controlled OpenAI HTTP peer; this is NOT a real-model semantic (L2) run."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest

from app.model_profiles import ModelProfiles


@contextmanager
def peer(statuses=None):
    calls = []
    statuses = list(statuses or [])
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append({'model': body['model'], 'path': self.path, 'context': json.loads(body['messages'][1]['content'])})
            status = statuses.pop(0) if statuses else (503 if body['model'] == 'fails' else 200)
            if status == 'timeout':
                threading.Event().wait(2)
                return
            if status != 200:
                self.send_response(status); self.end_headers(); self.wfile.write(b'RAW_ERROR_SECRET_SENTINEL'); return
            questions = ['AUTHORIZATION_SECRET_SENTINEL'] if body['model'] == 'echoes' else ['请确认业务主键']
            response = {'choices': [{'message': {'content': json.dumps({'questions': questions})}}]}
            self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers()
            self.wfile.write(json.dumps(response).encode())
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    try:
        yield server.server_address[1], calls
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5)


class ProtocolTests(unittest.TestCase):
    def profiles(self, port):
        return ModelProfiles.from_environment({'DESIGN_MODEL_PROFILES_JSON': json.dumps([
            {'id': name, 'label': name, 'base_url': f'http://127.0.0.1:{port}/v1', 'model': name, 'api_key_env': 'L1_KEY'}
            for name in ('primary', 'secondary', 'fails', 'echoes')]), 'L1_KEY': 'AUTHORIZATION_SECRET_SENTINEL'})

    def provider(self, profiles, profile_id):
        import base64
        import os
        from unittest.mock import patch
        from app.managed_secrets import SecretProvider

        class Db:
            def __init__(self): self.rows = {}
            def get(self, cls, key): return self.rows.get(key)
            def add(self, row): self.rows[row.id] = row
            def flush(self): pass

        db = Db()
        with patch.dict(os.environ, {'SECRET_MASTER_KEY': base64.b64encode(b'p' * 32).decode()}, clear=False):
            secret_provider = SecretProvider()
            selected = profiles.bootstrap_secret(profiles.select(profile_id), db, secret_provider, 'tenant-a', 'project-a')
            return selected.provider(secret_provider=secret_provider, db=db,
                tenant_id='tenant-a', project_id='project-a')

    def test_two_profiles_reach_protocol_with_distinct_model_names(self):
        with peer() as (port, calls):
            profiles = self.profiles(port)
            for profile_id in ('primary', 'secondary'):
                result = self.provider(profiles, profile_id).propose({'requirement': '客户同步', 'metadata': []})
                self.assertTrue(result.questions)
            self.assertEqual([call['model'] for call in calls], ['primary', 'secondary'])
            self.assertTrue(all(call['path'] == '/v1/chat/completions' for call in calls))
            self.assertNotIn('AUTHORIZATION_SECRET_SENTINEL', str(calls))

    def test_echoed_authorization_secret_is_rejected_before_proposal(self):
        with peer() as (port, calls):
            with self.assertRaises(Exception) as raised:
                self.provider(self.profiles(port), 'echoes').propose({'requirement': '客户同步', 'metadata': []})
            self.assertEqual(getattr(raised.exception, 'code', None), 'model_output_invalid')
            self.assertNotIn('AUTHORIZATION_SECRET_SENTINEL', str(raised.exception))
            self.assertEqual(len(calls), 1)

    def test_transient_retries_are_bounded_and_other_failures_do_not_retry(self):
        from app.design_provider import OpenAICompatibleProvider, ModelFailure
        for statuses, retries, success, expected in [([503, 200], 1, True, 2),
                ([429, 200], 1, True, 2), ([400, 200], 2, False, 1),
                ([503, 503, 503, 200], 2, False, 3)]:
            with self.subTest(statuses=statuses), peer(statuses) as (port, calls):
                provider = OpenAICompatibleProvider(f'http://127.0.0.1:{port}/v1',
                    'AUTHORIZATION_SECRET_SENTINEL', 'primary', timeout_seconds=1, max_retries=retries)
                if success:
                    self.assertTrue(provider.propose({'metadata': []}).questions)
                else:
                    with self.assertRaises(ModelFailure) as error:
                        provider.propose({'metadata': []})
                    self.assertEqual(error.exception.code, 'model_unavailable')
                self.assertEqual(len(calls), expected)

    def test_timeout_retries_stop_at_configured_bound(self):
        from app.design_provider import OpenAICompatibleProvider, ModelFailure
        with peer(['timeout', 'timeout']) as (port, calls):
            provider = OpenAICompatibleProvider(f'http://127.0.0.1:{port}/v1',
                'AUTHORIZATION_SECRET_SENTINEL', 'primary', timeout_seconds=1, max_retries=1)
            with self.assertRaises(ModelFailure) as error:
                provider.propose({'metadata': []})
            self.assertEqual(error.exception.code, 'model_unavailable')
            self.assertEqual(len(calls), 2)

    def test_real_protocol_failure_has_no_fallback_or_error_body(self):
        with peer() as (port, calls):
            with self.assertRaises(Exception) as raised:
                self.provider(self.profiles(port), 'fails').propose({'requirement': '客户同步', 'metadata': []})
            self.assertEqual(getattr(raised.exception, 'code', None), 'model_unavailable')
            self.assertNotIn('RAW_ERROR_SECRET_SENTINEL', str(raised.exception))
            self.assertEqual([call['model'] for call in calls], ['fails'])


if __name__ == '__main__':
    unittest.main()
