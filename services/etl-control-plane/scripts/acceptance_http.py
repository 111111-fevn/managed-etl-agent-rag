"""Small credential-safe public HTTP client for opt-in real acceptance."""
import http.cookiejar
import json
import urllib.error
import urllib.request
from urllib.parse import urlsplit


class AcceptanceFailure(Exception):
    def __init__(self, code, status=None):
        self.code, self.status = code, status
        super().__init__(code)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_): return None


def require(condition, code):
    if not condition: raise AcceptanceFailure(code)


class SafeClient:
    def __init__(self, url, forbidden=()):
        parsed = urlsplit(url)
        require(bool(parsed.hostname) and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
                and (parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"))), "api_url_invalid")
        self.url, self.forbidden = url.rstrip("/"), list(forbidden)
        self.count = 0
        self.opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method, path, body=None, expected=200):
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            try: response = self.opener.open(request, timeout=130)
            except urllib.error.HTTPError as error: response = error
            with response:
                status, raw = response.code, response.read(4194305)
        except OSError:
            raise AcceptanceFailure("api_unavailable") from None
        require(len(raw) <= 4194304, "api_response_too_large")
        raw = raw.decode("utf-8", errors="replace")
        require(not any(value and value in raw for value in self.forbidden), "sensitive_response_rejected")
        self.count += 1
        if status != expected: raise AcceptanceFailure("unexpected_api_status", status)
        try: return json.loads(raw)
        except ValueError: raise AcceptanceFailure("api_output_invalid") from None

    def login(self, identity, username="maker"):
        self.call("POST", "/api/login", {"tenant": identity["tenant"], "username": username,
                  "password": identity["accounts"][username]["password"]})
        return self
