"""Public SecretProvider contract; --vault requires a real KVv2 deployment."""
import base64
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.exceptions import InvalidTag
from app.managed_secrets import SecretProvider


def rejected(call):
    try:
        call()
    except (InvalidTag, RuntimeError):
        return
    raise AssertionError('unsafe secret operation accepted')


def contract(profile):
    reference = SimpleNamespace(tenant_id='tenant', project_id='project', id=__import__('uuid').uuid4().hex, version=1)
    value = 'test-owned-profile-value'
    provider = SecretProvider()
    assert provider.profile == profile
    reference.nonce, reference.ciphertext = provider.seal(reference, value)
    assert value.encode() not in reference.ciphertext
    assert SecretProvider().open(reference) == value
    for key in ('tenant_id', 'project_id', 'id', 'version'):
        altered = SimpleNamespace(**vars(reference))
        setattr(altered, key, 2 if key == 'version' else 'other')
        rejected(lambda: SecretProvider().open(altered))
    with patch.dict(os.environ, {'SECRET_PROFILE': 'vault' if profile == 'encrypted' else 'encrypted'}):
        rejected(lambda: SecretProvider().open(reference))
    return reference


def main():
    with patch.dict(os.environ, {'SECRET_PROFILE': 'encrypted',
            'SECRET_MASTER_KEY': base64.b64encode(bytes(range(32))).decode()}):
        contract('encrypted')
    with patch.dict(os.environ, {'SECRET_PROFILE': 'unsupported'}):
        rejected(SecretProvider)
    with patch.dict(os.environ, {}, clear=True):
        rejected(SecretProvider)
    if '--vault' in __import__('sys').argv:
        with patch.dict(os.environ, {'SECRET_PROFILE': 'vault'}):
            contract('vault')
    print(json.dumps({'passed': ['profile contract: durable scoped reference; no plaintext; profile mismatch fails closed',
        'unknown profile and missing default master key fail startup'], 'real_vault': '--vault' in __import__('sys').argv}))


if __name__ == '__main__':
    main()
