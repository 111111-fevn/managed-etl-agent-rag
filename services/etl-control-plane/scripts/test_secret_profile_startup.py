"""Offline subprocess contracts for the deployed async service entrypoints.

No broker, database, identity keys or real Vault is used. A failed configuration
must be rejected while Celery loads its app, before publisher polling starts.
"""
import base64
import os
import subprocess
import sys
import unittest


class SecretProfileStartupTests(unittest.TestCase):
    def run_service(self, *arguments, **profile):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("SECRET_", "VAULT_"))}
        env.update(DATABASE_URL="postgresql+psycopg://startup:startup@127.0.0.1:1/startup",
                   REDIS_URL="redis://127.0.0.1:1/0", EXECUTION_ADAPTER="real")
        env.update(profile)
        return subprocess.run([sys.executable, *arguments], env=env,
                              capture_output=True, text=True, timeout=15)

    def test_missing_default_master_key_rejects_both_service_entrypoints(self):
        for entrypoint in (("-m", "celery", "-A", "app.celery_app", "report"),
                           ("-m", "app.outbox_publisher")):
            with self.subTest(entrypoint=entrypoint):
                result = self.run_service(*entrypoint)
                self.assertNotEqual(result.returncode, 0, "service accepted a missing master key")
                self.assertIn("SECRET_MASTER_KEY", result.stderr,
                              "service reached another dependency before rejecting its master key")

    def test_api_lifespan_rejects_missing_master_key_before_database_startup(self):
        script = ("import asyncio; from app.main import app, lifespan\n"
                  "async def start():\n"
                  "    async with lifespan(app): pass\n"
                  "asyncio.run(start())")
        result = self.run_service("-c", script,
            EVIDENCE_SIGNING_KEY=base64.b64encode(bytes(range(32))).decode())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SECRET_MASTER_KEY", result.stderr)

    def test_malformed_master_keys_are_rejected_before_polling(self):
        for key in ("not-base64!", "c2hvcnQ="):
            with self.subTest(key_shape=len(key)):
                result = self.run_service("-m", "app.outbox_publisher", SECRET_MASTER_KEY=key)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("SECRET_MASTER_KEY", result.stderr)

    def test_valid_profiles_load_both_service_apps_without_network_access(self):
        profiles = ({"SECRET_MASTER_KEY": base64.b64encode(bytes(range(32))).decode()},
                    {"SECRET_PROFILE": "vault", "VAULT_ADDR": "http://127.0.0.1:1",
                     "VAULT_TOKEN": "offline-test-token"})
        for profile in profiles:
            for module in ("app.celery_app", "app.outbox_publisher"):
                with self.subTest(profile=profile.get("SECRET_PROFILE", "encrypted"), module=module):
                    result = self.run_service("-c", "import importlib,sys; importlib.import_module(sys.argv[1])",
                                              module, **profile)
                    self.assertEqual(result.returncode, 0, "valid deployment profile could not load service")


if __name__ == "__main__":
    unittest.main()
