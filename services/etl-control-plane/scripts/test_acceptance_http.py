"""HTTP boundary: even unexpected product responses cannot expose live secrets."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import unittest

from acceptance_http import SafeClient, AcceptanceFailure


class SafeHttpContract(unittest.TestCase):
    def test_success_and_error_responses_are_scanned_before_return(self):
        sentinel = "PRIVATE_SENTINEL_NOT_FOR_REPORTS"
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                self.send_response(200 if self.path == "/success" else 500)
                self.end_headers()
                self.wfile.write(('{"detail":"' + sentinel + '"}').encode())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            client = SafeClient(f"http://127.0.0.1:{server.server_port}", [sentinel])
            for path in ("/success", "/error"):
                with self.assertRaises(AcceptanceFailure) as caught:
                    client.call("GET", path)
                self.assertEqual(caught.exception.code, "sensitive_response_rejected")
                self.assertNotIn(sentinel, str(caught.exception))
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=5)


if __name__ == "__main__": unittest.main()
