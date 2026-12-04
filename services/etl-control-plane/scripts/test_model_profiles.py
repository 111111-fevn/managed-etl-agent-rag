"""Managed model selection never accepts browser-provided endpoints or keys."""
import json
import unittest
import os
from unittest.mock import patch
from app.model_profiles import ModelProfiles, ProfileFailure


class ProfileTests(unittest.TestCase):
    def environment(self):
        return {'DESIGN_MODEL_PROFILES_JSON': json.dumps([
            {'id': 'primary', 'label': '主模型', 'base_url': 'https://model.example/v1', 'model': 'model-a', 'api_key_env': 'PROJECT_MODEL_A_KEY'},
            {'id': 'secondary', 'label': '备用模型', 'base_url': 'https://second.example/v1', 'model': 'model-b', 'api_key_env': 'PROJECT_MODEL_B_KEY'}]),
            'PROJECT_MODEL_A_KEY': 'PROFILE_SECRET_SENTINEL', 'PROJECT_MODEL_B_KEY': 'SECOND_SECRET_SENTINEL'}

    def test_list_two_safe_profiles_and_switch_by_id(self):
        registry = ModelProfiles.from_environment(self.environment())
        self.assertEqual([item['id'] for item in registry.public()], ['primary', 'secondary'])
        self.assertEqual(registry.select('secondary').model, 'model-b')
        self.assertEqual(registry.select(None).id, 'primary')
        text = str(registry.public()) + repr(registry) + repr(registry.select('primary'))
        for secret in ('PROFILE_SECRET_SENTINEL', 'SECOND_SECRET_SENTINEL', 'PROJECT_MODEL_A_KEY', 'https://model.example'):
            self.assertNotIn(secret, text)

    def test_unknown_profile_and_unconfigured_key_fail_closed(self):
        registry = ModelProfiles.from_environment(self.environment())
        with self.assertRaises(ProfileFailure):
            registry.select('https://attacker.example')
        env = self.environment(); del env['PROJECT_MODEL_B_KEY']
        registry = ModelProfiles.from_environment(env)
        self.assertFalse(registry.public()[1]['configured'])
        selected = registry.select('secondary')
        class EmptyDb:
            def get(self, cls, key): return None
        with self.assertRaises(ProfileFailure):
            registry.bootstrap_secret(selected, EmptyDb(), object(), 'tenant-a', 'project-a')

    def test_deployment_config_rejects_duplicate_ids_and_inline_credentials(self):
        for change in ('duplicate', 'inline', 'http_remote'):
            env = self.environment(); entries = json.loads(env['DESIGN_MODEL_PROFILES_JSON'])
            if change == 'duplicate': entries[1]['id'] = entries[0]['id']
            if change == 'inline': entries[0]['api_key'] = 'SHOULD_NEVER_BE_ACCEPTED'
            if change == 'http_remote': entries[0]['base_url'] = 'http://external.example/v1'
            env['DESIGN_MODEL_PROFILES_JSON'] = json.dumps(entries)
            with self.assertRaises(ProfileFailure):
                ModelProfiles.from_environment(env)

    def test_malformed_secret_scope_is_a_safe_configuration_failure(self):
        for extra in ({'secret_reference_id': 'ref', 'secret_tenant_id': 3, 'secret_project_id': 'p'},
                {'bootstrap_key_env': 3}, {'secret_project_id': 'orphan'}):
            env = self.environment(); entries = json.loads(env['DESIGN_MODEL_PROFILES_JSON'])
            if 'secret_reference_id' in extra: entries[0].pop('api_key_env')
            entries[0].update(extra); env['DESIGN_MODEL_PROFILES_JSON'] = json.dumps(entries)
            with self.subTest(extra=extra), self.assertRaises(ProfileFailure):
                ModelProfiles.from_environment(env)

    def test_bounded_transport_configuration(self):
        env = self.environment()
        entries = json.loads(env['DESIGN_MODEL_PROFILES_JSON'])
        entries[0].update(timeout_seconds=2, max_retries=2)
        env['DESIGN_MODEL_PROFILES_JSON'] = json.dumps(entries)
        profile = ModelProfiles.from_environment(env).select('primary')
        self.assertEqual(profile.public()['timeout_seconds'], 2)
        self.assertEqual(profile.public()['max_retries'], 2)
        for field, value in [('timeout_seconds', 0), ('timeout_seconds', 121), ('timeout_seconds', True),
                ('max_retries', -1), ('max_retries', 3), ('max_retries', 1.0)]:
            with self.subTest(field=field, value=value):
                bad = json.loads(env['DESIGN_MODEL_PROFILES_JSON']); bad[0][field] = value
                with self.assertRaises(ProfileFailure):
                    ModelProfiles.from_environment({'DESIGN_MODEL_PROFILES_JSON': json.dumps(bad)})

    def test_scoped_secret_reference_bootstraps_once_and_rejects_scope_or_revocation(self):
        import base64
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from app.managed_secrets import SecretProvider
        from app.models import SecretReference
        env = {'DESIGN_MODEL_PROFILES_JSON': json.dumps([{
            'id': 'scoped', 'label': '受管', 'base_url': 'https://model.example/v1', 'model': 'model-s',
            'secret_reference_id': 'profile-ref', 'secret_tenant_id': 'tenant-a', 'secret_project_id': 'project-a',
            'bootstrap_key_env': 'BOOTSTRAP_MODEL_KEY'}]), 'BOOTSTRAP_MODEL_KEY': 'SCOPED_KEY_SENTINEL'}
        registry = ModelProfiles.from_environment(env)
        class Db:
            def __init__(self): self.row = None; self.flushes = 0
            def get(self, cls, key): return self.row
            def add(self, row): self.row = row
            def flush(self): self.flushes += 1
        with patch.dict(os.environ, {'SECRET_MASTER_KEY': base64.b64encode(b'x' * 32).decode()}, clear=False):
            secrets = SecretProvider(); db = Db()
            profile = registry.bootstrap_secret(registry.select('scoped'), db, secrets, 'tenant-a', 'project-a')
            self.assertEqual(db.flushes, 1)
            self.assertNotIn('SCOPED_KEY_SENTINEL', repr(db.row))
            registry.bootstrap_secret(profile, db, secrets, 'tenant-a', 'project-a')
            self.assertEqual(db.flushes, 1)
            self.assertEqual(profile.provider(secret_provider=secrets, db=db, tenant_id='tenant-a', project_id='project-a').api_key,
                             'SCOPED_KEY_SENTINEL')
            with self.assertRaises(ProfileFailure) as mismatch:
                profile.provider(secret_provider=secrets, db=db, tenant_id='tenant-b', project_id='project-a')
            self.assertEqual(mismatch.exception.code, 'model_profile_scope_invalid')
            db.row.revoked_at = datetime.now(timezone.utc)
            with self.assertRaises(ProfileFailure) as revoked:
                profile.provider(secret_provider=secrets, db=db, tenant_id='tenant-a', project_id='project-a')
            self.assertEqual(revoked.exception.code, 'model_not_configured')

    def test_legacy_environment_key_bootstraps_scoped_secret_then_opens_it(self):
        import base64
        from app.managed_secrets import SecretProvider
        env = {'DESIGN_MODEL_BASE_URL': 'https://legacy.example/v1',
            'DESIGN_MODEL_NAME': 'legacy', 'DESIGN_MODEL_API_KEY': 'LEGACY_SENTINEL'}
        registry = ModelProfiles.from_environment(env)
        profile = registry.select('default')
        class Db:
            def __init__(self): self.row = None; self.flushes = 0
            def get(self, cls, key): return self.row
            def add(self, row): self.row = row
            def flush(self): self.flushes += 1
        with patch.dict(os.environ, {'SECRET_MASTER_KEY': base64.b64encode(b'y' * 32).decode()}, clear=False):
            secrets = SecretProvider(); db = Db()
            stored = registry.bootstrap_secret(profile, db, secrets, 'tenant-a', 'project-a')
            self.assertEqual(db.flushes, 1)
            self.assertEqual(db.row.tenant_id, 'tenant-a')
            self.assertEqual(db.row.project_id, 'project-a')
            self.assertNotEqual(db.row.ciphertext, b'LEGACY_SENTINEL')
            provider = stored.provider(secret_provider=secrets, db=db, tenant_id='tenant-a', project_id='project-a')
            self.assertEqual(provider.api_key, 'LEGACY_SENTINEL')
            self.assertEqual(registry.public()[0]['source'], 'managed_secret')
            self.assertNotIn('LEGACY_SENTINEL', repr(registry.public()) + repr(stored))
            registry.bootstrap_secret(stored, db, secrets, 'tenant-a', 'project-a')
            self.assertEqual(db.flushes, 1)
            without_bootstrap_key = ModelProfiles.from_environment({
                'DESIGN_MODEL_BASE_URL': 'https://legacy.example/v1', 'DESIGN_MODEL_NAME': 'legacy'})
            resumed = without_bootstrap_key.bootstrap_secret(
                without_bootstrap_key.select('default'), db, secrets, 'tenant-a', 'project-a')
            self.assertEqual(resumed.secret_reference_id, stored.secret_reference_id)
            self.assertEqual(db.flushes, 1)
            self.assertEqual(resumed.provider(secret_provider=secrets, db=db,
                tenant_id='tenant-a', project_id='project-a').api_key, 'LEGACY_SENTINEL')
            with self.assertRaises(ProfileFailure):
                stored.provider(secret_provider=secrets, db=db, tenant_id='tenant-b', project_id='project-a')
            from datetime import datetime, timezone
            db.row.revoked_at = datetime.now(timezone.utc)
            with self.assertRaises(ProfileFailure):
                stored.provider(secret_provider=secrets, db=db, tenant_id='tenant-a', project_id='project-a')
        self.assertEqual(ModelProfiles.from_environment({}).public(), [])


if __name__ == '__main__':
    unittest.main()
