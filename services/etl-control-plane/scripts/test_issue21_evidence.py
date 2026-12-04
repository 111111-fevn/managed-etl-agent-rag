"""Captured-channel boundary: raw database blobs cannot hide plaintext as hex."""
import json
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

from issue21_evidence import scan_value, TrackedClient


class CapturedEvidenceTests(unittest.TestCase):
    def test_binary_plaintext_is_rejected_in_every_nested_row_shape(self):
        sentinel = "OWNED_PLAINTEXT_SENTINEL"
        raw = b"prefix:" + sentinel.encode() + b":suffix"
        # PostgreSQL row_to_json encodes bytea: plain text search cannot detect this.
        self.assertNotIn(sentinel, json.dumps({"ciphertext": "\\x" + raw.hex()}))
        for value in (raw, bytearray(raw), memoryview(raw), {"ciphertext": raw}, [None, {"nested": memoryview(raw)}]):
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaisesRegex(AssertionError, "plaintext"):
                    scan_value(value, [sentinel])
        scan_value({"ciphertext": b"unrelated binary", "nullable": None, "version": 1}, [sentinel])

    def test_session_cookie_is_tracked_when_response_processing_fails(self):
        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(503 if self.path == "/status" else 200)
                self.send_header("Set-Cookie", "etl_session=" + "owned-session-token" + "; Path=/; HttpOnly")
                self.end_headers()
                self.wfile.write(b"not JSON" if self.path == "/json" else b'{"value":"sentinel"}')
            def log_message(self, *args): pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
        try:
            for failure in ("status", "json", "sensitive", "recorder"):
                with self.subTest(failure=failure):
                    tokens = []
                    def record(path, result):
                        if failure == "recorder": raise AssertionError("recording scan failed")
                    client = TrackedClient("http://127.0.0.1:" + str(server.server_port),
                        ["sentinel"] if failure == "sensitive" else [], tokens=tokens, on_response=record)
                    with self.assertRaises((AssertionError, ValueError)):
                        client.call("POST", "/" + failure)
                    self.assertEqual(set(tokens), {"owned-session-token"})
        finally:
            server.shutdown(); server.server_close(); worker.join(timeout=2)


if __name__ == "__main__": unittest.main()
