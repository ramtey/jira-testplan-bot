"""A loopback-only stand-in for the calculator API, to test load-check and the
k6 script without touching any real host.

    python loadtests/mock_calculator_server.py [--port 0] [--mode ok|5xx|used|slow]

Prints ``LISTENING <port>`` and serves until killed. It records each request
(method, path, query keys, whether a bearer token came) to the file named by
``--log`` (JSON lines), so a test can assert what k6 actually sent.

Modes: ok (200s), 5xx (every request 503), used (getCalculator reports an
integration as "used"), slow (every answer waits 0.3s).
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def make_handler(mode: str, log_path: str | None):
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _record(self, body: bytes) -> None:
            if not log_path:
                return
            u = urlparse(self.path)
            try:
                parsed = json.loads(body) if body else None
            except ValueError:
                parsed = None
            entry = {"method": self.command, "path": u.path, "query_keys": sorted(parse_qs(u.query)),
                     "bearer": (self.headers.get("Authorization") or "").startswith("Bearer "),
                     "body": parsed}
            with lock, open(log_path, "a") as f:
                f.write(json.dumps(entry) + "\n")

        def _send(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _answer(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._record(body)
            if mode == "slow":
                time.sleep(0.3)
            if mode == "5xx":
                return self._send(503, {"message": "mock 503"})
            path = urlparse(self.path).path
            if self.command == "GET" and path.startswith("/v1/calculators/"):
                status = "used" if mode == "used" else "skipped"
                return self._send(200, {"id": path.rsplit("/", 1)[-1], "name": "mock", "description": "",
                                        "fields": [], "defaultValues": {},
                                        "integrationInfo": {"propertyInfo": {"status": status},
                                                            "fees": {"status": "skipped"}}})
            if self.command == "POST" and path == "/v1/calculations/preview":
                return self._send(200, {"calculatorId": "seller-net-sheet", "result": {"outputs": {"netProceeds": 1}}})
            if self.command == "POST" and path == "/v1/calculations":
                return self._send(201, {"id": "mock-calc"})
            return self._send(404, {"message": "not found"})

        do_GET = do_POST = _answer

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--mode", default="ok", choices=["ok", "5xx", "used", "slow"])
    ap.add_argument("--log")
    a = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(a.mode, a.log))
    print(f"LISTENING {server.server_address[1]}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
