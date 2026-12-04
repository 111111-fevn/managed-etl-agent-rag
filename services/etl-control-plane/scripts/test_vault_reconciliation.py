"""Offline SecretProvider protocol tests; not real Vault evidence."""
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.managed_secrets import SecretProvider, SecretUnavailable, VaultKVv2


class VaultReconciliationTests(unittest.TestCase):
    def test_remote_create_survives_local_rollback_and_lost_reply(self):
        state = {}
        calls = []
        def request(adapter, method, path, body=None):
            calls.append(method)
            if method == "POST":
                if path in state:
                    raise SecretUnavailable()
                state[path] = body["data"]
                # Remote commit succeeded but the client did not receive it.
                raise SecretUnavailable()
            return {"data": state[path.split("?")[0]], "metadata": {"version": 1}}
        ref = SimpleNamespace(tenant_id="t", project_id="p", id="owned-ref", version=1)
        env = {"SECRET_PROFILE": "vault", "VAULT_ADDR": "http://127.0.0.1:8200", "VAULT_TOKEN": "test-token"}
        with patch.dict(os.environ, env), patch.object(VaultKVv2, "request", request):
            first = SecretProvider().seal(ref, "owned-value")
            # Simulate DB rollback: discard locator; a new provider retries same context.
            second = SecretProvider().seal(ref, "owned-value")
            self.assertEqual(first, second)
            ref.nonce, ref.ciphertext = second
            self.assertEqual(SecretProvider().open(ref), "owned-value")
            with self.assertRaises(SecretUnavailable):
                SecretProvider().seal(ref, "different-value")
        self.assertEqual(calls[:4], ["POST", "GET", "POST", "GET"])

    def test_reconciliation_rejects_wrong_context_and_invalid_version(self):
        ref = SimpleNamespace(tenant_id="t", project_id="p", id="owned-ref", version=1)
        env = {"SECRET_PROFILE": "vault", "VAULT_ADDR": "http://127.0.0.1:8200", "VAULT_TOKEN": "test-token"}
        for context, version in [("wrong", 1), (SecretProvider.context(ref).decode(), True),
                                 (SecretProvider.context(ref).decode(), 0)]:
            def request(adapter, method, path, body=None):
                if method == "POST":
                    raise SecretUnavailable()
                return {"data": {"context": context, "value": "owned-value"}, "metadata": {"version": version}}
            with self.subTest(context=context, version=version), patch.dict(os.environ, env), patch.object(VaultKVv2, "request", request):
                with self.assertRaises(SecretUnavailable):
                    SecretProvider().seal(ref, "owned-value")


if __name__ == "__main__":
    unittest.main()
