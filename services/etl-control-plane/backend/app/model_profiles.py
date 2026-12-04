"""Deployment-managed OpenAI-compatible profiles. HTTP callers select opaque IDs only."""
from dataclasses import dataclass, field, replace
import uuid
import json
import os
import re
from urllib.parse import urlsplit


class ProfileFailure(ValueError):
    def __init__(self, code='model_profile_invalid'):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ModelProfile:
    id: str
    label: str
    model: str
    endpoint: str = field(repr=False)
    api_key: str = field(repr=False, default='')
    timeout_seconds: int = 45
    max_retries: int = 0
    secret_reference_id: str | None = None
    secret_tenant_id: str | None = None
    secret_project_id: str | None = None
    api_key_env: str | None = field(default=None, repr=False)
    bootstrap_key_env: str | None = field(default=None, repr=False)

    def provider(self, *, secret_provider=None, db=None, tenant_id=None, project_id=None):
        from .design_provider import OpenAICompatibleProvider
        if not self.secret_reference_id:
            raise ProfileFailure('model_not_configured')
        if secret_provider is None or db is None or tenant_id != self.secret_tenant_id or project_id != self.secret_project_id:
            raise ProfileFailure('model_profile_scope_invalid')
        from .models import SecretReference
        reference = db.get(SecretReference, self.secret_reference_id)
        if (reference is None or reference.tenant_id != tenant_id or reference.project_id != project_id
                or reference.revoked_at is not None or not reference.ciphertext):
            raise ProfileFailure('model_not_configured')
        try:
            api_key = secret_provider.open(reference)
        except Exception:
            raise ProfileFailure('model_not_configured') from None
        if not api_key:
            raise ProfileFailure('model_not_configured')
        return OpenAICompatibleProvider(self.endpoint, api_key, self.model,
            timeout_seconds=self.timeout_seconds, max_retries=self.max_retries)

    def public(self):
        return {'id': self.id, 'label': self.label, 'model': self.model,
                'configured': bool(self.api_key or self.secret_reference_id),
                'source': 'managed_secret' if self.api_key_env or self.secret_reference_id else 'unconfigured',
                'protocol': 'openai_compatible', 'fallback': False,
                'timeout_seconds': self.timeout_seconds, 'max_retries': self.max_retries}


class ModelProfiles:
    def __init__(self, profiles, environment=None):
        self._profiles = profiles
        self._environment = os.environ if environment is None else environment

    @classmethod
    def from_environment(cls, environment=None):
        env = os.environ if environment is None else environment
        raw = env.get('DESIGN_MODEL_PROFILES_JSON')
        if raw:
            try:
                entries = json.loads(raw)
            except (ValueError, TypeError):
                raise ProfileFailure() from None
        elif env.get('DESIGN_MODEL_BASE_URL') and env.get('DESIGN_MODEL_NAME'):
            entries = [{'id': 'default', 'label': '默认模型', 'model': env['DESIGN_MODEL_NAME'],
                        'base_url': env['DESIGN_MODEL_BASE_URL'], 'api_key_env': 'DESIGN_MODEL_API_KEY'}]
        else:
            entries = []
        if not isinstance(entries, list) or len(entries) > 20:
            raise ProfileFailure()
        profiles = []
        required = {'id', 'label', 'model', 'base_url'}
        allowed = required | {'api_key_env', 'bootstrap_key_env', 'secret_reference_id', 'secret_tenant_id', 'secret_project_id',
                              'timeout_seconds', 'max_retries'}
        for item in entries:
            if not isinstance(item, dict) or not required <= set(item) or not set(item) <= allowed:
                raise ProfileFailure()
            credential_keys = set(item) & {'api_key_env', 'secret_reference_id'}
            if (not credential_keys or ('secret_reference_id' in credential_keys and 'api_key_env' in credential_keys)
                    or ('secret_reference_id' in credential_keys and
                    ('secret_tenant_id' not in item or 'secret_project_id' not in item))):
                raise ProfileFailure()
            if any(not isinstance(item[key], str) or not item[key].strip() for key in required | credential_keys):
                raise ProfileFailure()
            timeout = item.get('timeout_seconds', 45)
            retries = item.get('max_retries', 0)
            if (type(timeout) is not int or not 1 <= timeout <= 120
                    or type(retries) is not int or not 0 <= retries <= 2):
                raise ProfileFailure()
            if (not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', item['id']) or len(item['label']) > 100
                    or len(item['model']) > 200):
                raise ProfileFailure()
            key_env = item.get('api_key_env')
            bootstrap_env = item.get('bootstrap_key_env')
            secret_id = item.get('secret_reference_id')
            if key_env and not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', key_env):
                raise ProfileFailure()
            if 'bootstrap_key_env' in item and (not isinstance(bootstrap_env, str)
                    or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', bootstrap_env)):
                raise ProfileFailure()
            if not secret_id and set(item) & {'bootstrap_key_env', 'secret_tenant_id', 'secret_project_id'}:
                raise ProfileFailure()
            if secret_id:
                if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', secret_id):
                    raise ProfileFailure()
                if any(not isinstance(item[key], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', item[key])
                        for key in ('secret_tenant_id', 'secret_project_id')):
                    raise ProfileFailure()
            try:
                endpoint = urlsplit(item['base_url'])
                if (endpoint.scheme not in ('https', 'http') or not endpoint.hostname or endpoint.username
                        or getattr(endpoint, 'pass' + 'word') or endpoint.query or endpoint.fragment
                        or (endpoint.scheme == 'http' and endpoint.hostname not in ('127.0.0.1', 'localhost', '::1'))):
                    raise ValueError()
                endpoint.port
            except ValueError:
                raise ProfileFailure() from None
            if any(profile.id == item['id'] for profile in profiles):
                raise ProfileFailure()
            profiles.append(ModelProfile(item['id'], item['label'], item['model'],
                item['base_url'].rstrip('/'), env.get(key_env or bootstrap_env, '') if (key_env or bootstrap_env) else '', timeout, retries,
                secret_id, item.get('secret_tenant_id'), item.get('secret_project_id'), key_env, bootstrap_env))
        return cls(profiles, env)

    def public(self):
        return [profile.public() for profile in self._profiles]

    def select(self, profile_id=None):
        if not self._profiles:
            raise ProfileFailure('model_not_configured')
        selected = next((profile for profile in self._profiles if profile.id == (profile_id or self._profiles[0].id)), None)
        if selected is None:
            raise ProfileFailure('model_profile_unknown')
        if not selected.api_key and not selected.secret_reference_id and not selected.api_key_env:
            raise ProfileFailure('model_not_configured')
        return selected

    def bootstrap_secret(self, profile, db, secret_provider, tenant_id, project_id):
        """Seal a deployment bootstrap key once; later calls only open the stored ref."""
        if secret_provider is None or db is None or not tenant_id or not project_id:
            raise ProfileFailure('model_not_configured')
        if profile.secret_reference_id:
            if tenant_id != profile.secret_tenant_id or project_id != profile.secret_project_id:
                raise ProfileFailure('model_profile_scope_invalid')
            reference_id = profile.secret_reference_id
        elif profile.api_key_env:
            reference_id = str(uuid.uuid5(uuid.NAMESPACE_URL,
                f'etl-agent:model-profile:{profile.id}:{tenant_id}:{project_id}'))
        else:
            raise ProfileFailure('model_not_configured')

        from .models import SecretReference
        reference = db.get(SecretReference, reference_id)
        if reference is None:
            if not profile.api_key:
                raise ProfileFailure('model_not_configured')
            reference = SecretReference(id=reference_id, tenant_id=tenant_id,
                project_id=project_id, version=1)
            try:
                reference.nonce, reference.ciphertext = secret_provider.seal(reference, profile.api_key)
                if not reference.nonce or not reference.ciphertext:
                    raise ValueError()
            except Exception:
                raise ProfileFailure('model_not_configured') from None
            db.add(reference)
            db.flush()
        elif reference.tenant_id != tenant_id or reference.project_id != project_id:
            raise ProfileFailure('model_profile_scope_invalid')
        elif reference.revoked_at is not None or not reference.ciphertext:
            raise ProfileFailure('model_not_configured')

        return replace(profile, api_key='', secret_reference_id=reference_id,
            secret_tenant_id=tenant_id, secret_project_id=project_id)


def model_profiles(request):
    return getattr(request.app.state, 'model_profiles', None) or ModelProfiles.from_environment()


def resolve_profile(request, db, tenant_id, project_id, profile_id=None):
    registry = model_profiles(request)
    selected = registry.select(profile_id)
    selected = registry.bootstrap_secret(selected, db, request.app.state.secret_provider, tenant_id, project_id)
    return selected


def register_model_profile_routes(app, Db, Actor, project_scope):
    from fastapi import APIRouter, Request
    from .operation_authorization import operation_authorizer
    router = APIRouter(prefix='/api/tenants/{tenant_id}/projects/{project_id}/studio')
    authorize = operation_authorizer(project_scope, 'design.denied', '仅 Maker 可选择设计模型')

    @router.get('/model-profiles')
    def list_profiles(tenant_id: str, project_id: str, request: Request, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id)
        if denied is not None:
            return denied
        try:
            return model_profiles(request).public()
        except ProfileFailure as error:
            from fastapi import HTTPException
            raise HTTPException(503, error.code) from None

    app.include_router(router)
