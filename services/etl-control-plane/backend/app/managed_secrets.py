"""Deployment-selected credential storage with one scoped seal/open contract.

The legacy nonce/ciphertext columns retain their encrypted meaning in the default
profile. In Vault they contain an explicit format marker and non-secret locator;
no schema change, arbitrary URL or implicit cross-profile fallback is permitted.
"""
import base64
import binascii
import hashlib
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VAULT_MARKER = b'vault-v1'


class SecretUnavailable(InvalidTag):
    """Safe external failure, compatible with existing fail-closed readers."""
    def __init__(self):
        super().__init__('受管凭据服务不可用或拒绝访问')


class SecretProvider:
    def __init__(self):
        self.profile = os.environ.get('SECRET_PROFILE', 'encrypted')
        if self.profile == 'vault':
            self.vault = VaultKVv2()
            return
        if self.profile != 'encrypted':
            raise RuntimeError('SECRET_PROFILE 必须为 encrypted 或 vault')
        try:
            key = base64.b64decode(os.environ['SECRET_MASTER_KEY'], validate=True)
        except (KeyError, ValueError, binascii.Error):
            raise RuntimeError('必须部署注入有效的 SECRET_MASTER_KEY（Base64 32字节），不可临时生成') from None
        if len(key) != 32:
            raise RuntimeError('SECRET_MASTER_KEY 必须为 Base64 编码的32字节主密钥')
        self.cipher = AESGCM(key)

    def seal(self, reference, plaintext):
        if self.profile == 'vault':
            return VAULT_MARKER, self.vault.seal(self.context(reference), plaintext)
        nonce = os.urandom(12)
        return nonce, self.cipher.encrypt(nonce, plaintext.encode('utf-8'), self.context(reference))

    def open(self, reference):
        if reference is None or getattr(reference, 'revoked_at', None) is not None:
            raise SecretUnavailable()
        if self.profile == 'vault':
            if reference.nonce != VAULT_MARKER:
                raise SecretUnavailable()
            return self.vault.open(self.context(reference), reference.ciphertext)
        if reference.nonce == VAULT_MARKER:
            raise SecretUnavailable()
        return self.cipher.decrypt(reference.nonce, reference.ciphertext, self.context(reference)).decode('utf-8')

    @staticmethod
    def context(reference):
        return json.dumps([reference.tenant_id, reference.project_id, reference.id, reference.version],
                          separators=(',', ':')).encode('utf-8')

    @staticmethod
    def stored_profile(reference):
        if reference is None:
            return None
        return 'vault' if reference.nonce == VAULT_MARKER else 'encrypted'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a deployment token to a redirected host.
        return None


class VaultKVv2:
    def __init__(self):
        self.address = os.environ.get('VAULT_ADDR', '').rstrip('/')
        parsed = urllib.parse.urlsplit(self.address)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise RuntimeError('Vault 必须配置有效的 VAULT_ADDR 服务根地址')
        if parsed.scheme == 'http' and parsed.hostname not in ('127.0.0.1', 'localhost', '::1'):
            if os.environ.get('VAULT_ALLOW_INSECURE_HTTP') != 'true':
                raise RuntimeError('非回环 Vault 必须使用 TLS；隔离测试才可显式允许 HTTP')
        self.mount = os.environ.get('VAULT_KV_MOUNT', 'secret')
        self.prefix = os.environ.get('VAULT_KV_PREFIX', 'etl-agent')
        for segment in (self.mount, self.prefix):
            if not re.fullmatch(r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*', segment):
                raise RuntimeError('Vault KV mount/prefix 必须为安全的相对路径')
        self.token_file = os.environ.get('VAULT_TOKEN_FILE')
        if not self.token_file and not os.environ.get('VAULT_TOKEN'):
            raise RuntimeError('Vault Profile 必须部署注入 VAULT_TOKEN_FILE 或 VAULT_TOKEN')
        try:
            self.timeout = float(os.environ.get('VAULT_TIMEOUT_SECONDS', '3'))
            if not 0 < self.timeout <= 30:
                raise ValueError()
            context = ssl.create_default_context(cafile=os.environ.get('VAULT_CACERT') or None)
        except (ValueError, OSError):
            raise RuntimeError('Vault 超时或 TLS 信任配置无效') from None
        self.client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                                 urllib.request.HTTPSHandler(context=context))

    def request(self, method, path, body=None):
        try:
            if self.token_file:
                with open(self.token_file, encoding='utf-8') as handle:
                    token = handle.read(8192).strip()
            else:
                token = os.environ['VAULT_TOKEN']
            if not token or len(token) > 8191:
                raise ValueError()
            data = json.dumps(body).encode() if body is not None else None
            request = urllib.request.Request(self.address + '/v1/' + self.mount + '/data/' + path,
                data=data, method=method, headers={'X-Vault-Token': token, 'Content-Type': 'application/json'})
            with self.client.open(request, timeout=self.timeout) as response:
                return json.loads(response.read(1024 * 1024))['data']
        except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError):
            # Do not chain upstream response/request exceptions (token/value/URL).
            raise SecretUnavailable() from None

    def path(self, context):
        return self.prefix + '/' + hashlib.sha256(context).hexdigest()

    def seal(self, context, plaintext):
        path = self.path(context)
        # CAS=0 may commit remotely before the caller's database transaction
        # rolls back. Reconcile the deterministic immutable value rather than
        # retrying a write that would strand the profile on a CAS conflict.
        try:
            receipt = self.request('POST', path, {'options': {'cas': 0}, 'data': {
                'value': plaintext, 'context': context.decode('utf-8')}})
            version = receipt.get('version')
        except SecretUnavailable:
            try:
                existing = self.request('GET', path)
                data, metadata = existing['data'], existing['metadata']
                version = metadata['version']
                if (type(version) is not int or version < 1
                        or data['context'] != context.decode('utf-8')
                        or data['value'] != plaintext):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise SecretUnavailable() from None
        if type(version) is not int or version < 1:
            raise SecretUnavailable()
        return json.dumps({'format': 'vault-v1', 'path': path, 'version': version},
                          separators=(',', ':')).encode('utf-8')

    def open(self, context, locator):
        try:
            locator = json.loads(locator)
            version = locator['version']
            if (locator['format'] != 'vault-v1' or locator['path'] != self.path(context)
                    or type(version) is not int or version < 1):
                raise ValueError()
            data = self.request('GET', locator['path'] + '?version=' + str(version))
            if (data['metadata']['version'] != version or data['data']['context'] != context.decode('utf-8')
                    or not isinstance(data['data']['value'], str)):
                raise ValueError()
            return data['data']['value']
        except (ValueError, KeyError, TypeError, UnicodeError):
            raise SecretUnavailable() from None
