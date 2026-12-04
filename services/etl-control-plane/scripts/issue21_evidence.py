"""Pure captured-channel boundaries, usable without application or deployment imports."""
from collections.abc import Mapping
from verify_identity import Client


def scan_value(value, forbidden):
    """Inspect original DBAPI values before JSON can hex-escape binary data."""
    if isinstance(value, str):
        raw = value.encode()
    elif isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
    elif isinstance(value, Mapping):
        return sum(scan_value(key, forbidden) + scan_value(item, forbidden) for key, item in value.items())
    elif isinstance(value, (list, tuple)):
        return sum(scan_value(item, forbidden) for item in value)
    else:
        return 0
    assert not any(secret and secret.encode() in raw for secret in forbidden), "plaintext present in captured channel"
    return len(raw)


class TrackedClient(Client):
    def __init__(self, url, forbidden_plaintext, *, tokens, on_response):
        super().__init__(url, forbidden_plaintext)
        self.tokens, self.on_response = tokens, on_response

    def call(self, method, path, body=None, expected=200):
        try:
            result = super().call(method, path, body, expected)
            self.on_response(path, result)
            return result
        finally:
            # Set-Cookie is processed before status, JSON, or recording assertions.
            for handler in self.opener.handlers:
                self.tokens.extend(item.value for item in getattr(handler, "cookiejar", ()))
