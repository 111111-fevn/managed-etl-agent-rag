"""No-key chat-only protocol fixture. Never evidence of real Chat quality or usage."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class ChatProtocolState:
    def __init__(self):
        self.scenario = "ok"
        self.requests = []
        self.on_chunk = None
        self.lock = threading.Lock()

    def record(self, payload):
        with self.lock:
            self.requests.append(payload)

    def calls(self):
        with self.lock:
            return len(self.requests)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        state = self.server.state
        payload = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
        state.record(payload)
        scenario, on_chunk = state.scenario, state.on_chunk
        if scenario == "rate_limited":
            return self._json(429, {"error": {"message": "slow down"}})
        if scenario == "invalid":
            return self._json(200, {"unexpected": True})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if scenario == "drop":
            return
        text = "AX-100 过滤器应每运行 500 小时清洁一次。清洁前断开电源。[证据1]\n\n```python\ninterval = 500\n```\n"
        pieces = [text[i:i + 4] for i in range(0, len(text), 4)]
        try:
            for index, piece in enumerate(pieces):
                self._event({"model": "chat-protocol-fixture", "choices": [{"delta": {"content": piece}, "finish_reason": None}]})
                if scenario == "slow":
                    time.sleep(0.06)
                    if index == 6 and on_chunk:
                        on_chunk()
            reason = {"ok": "stop", "slow": "stop", "length": "length", "content_filter": "content_filter"}[scenario]
            self._event({"choices": [{"delta": {}, "finish_reason": reason}]})
            self._event({"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _event(self, event):
        self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode())
        self.wfile.flush()

    def _json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ChatProtocolServer:
    def __init__(self):
        self.state = ChatProtocolState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.state = self.state
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def endpoint(self):
        return f"{self.base_url}/chat/completions"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
