"""CLI seam: upstream failures cannot publish credentials, URLs, or response bodies."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest


class RealModelCliContract(unittest.TestCase):
    def test_upstream_failure_is_a_safe_nonzero_result(self):
        sentinel = "FAKE_CREDENTIAL_MUST_NEVER_APPEAR"
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                self.send_response(401); self.end_headers()
                self.wfile.write((sentinel + " raw upstream diagnostic").encode())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                credentials = Path(directory) / "authorized.json"
                endpoint = f"http://127.0.0.1:{server.server_port}/v1"
                credentials.write_text(json.dumps({"base_url": endpoint, "api_key": sentinel}))
                result = subprocess.run([sys.executable, str(Path(__file__).with_name("verify_real_model_endpoint.py")),
                                         "--credentials", str(credentials), "--discover"],
                                        capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(sentinel, result.stdout + result.stderr)
            self.assertNotIn(endpoint, result.stdout + result.stderr)
            self.assertNotIn("raw upstream diagnostic", result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout), {"error": "upstream_http_error", "http_status": 401})
            self.assertEqual(result.stderr, "")
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=5)


if __name__ == "__main__": unittest.main()
