"""A loopback-only stand-in for integ read routes, to test authz-check without
touching any real host.

    python securitytests/mock_authz_server.py [--port 0] [--log requests.jsonl]

Prints ``LISTENING <port>`` and serves on 127.0.0.1 until killed. The caller is
read from the bearer token's ``sub`` claim (the unsigned mock tokens
``authz_check.local_token`` makes). Every object belongs to
``mock-account-b``. The path prefix picks the behaviour:

  /secure/<id>    B 200; A 403; anonymous 401          (allowed + denied)
  /leaky/<id>     B 200; A 200 with B's body; anon 401 (an authz hole)
  /open/<id>      everyone 200                         (anonymous hole)
  /broken/<id>    B 404 too                            (control fails)
  /redirect/<id>  302 to a production-looking host     (never followed)

Anything but GET/HEAD gets 405 (and is logged, so a test can assert none came).
"""

from __future__ import annotations

import argparse
import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

OWNER = "mock-account-b"


def caller(auth: str) -> str | None:
    if not auth.startswith("Bearer "):
        return None
    parts = auth[7:].split(".")
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return None
    return claims.get("sub")


def make_handler(log_path: str | None):
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _record(self, who: str | None) -> None:
            if not log_path:
                return
            entry = {"method": self.command, "path": urlparse(self.path).path, "caller": who}
            with lock, open(log_path, "a") as f:
                f.write(json.dumps(entry) + "\n")

        def _send(self, status: int, payload: dict | None = None, headers: dict | None = None) -> None:
            data = json.dumps(payload).encode() if payload is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _answer(self) -> None:
            who = caller(self.headers.get("Authorization") or "")
            self._record(who)
            if self.command not in ("GET", "HEAD"):
                self._send(405, {"error": "method not allowed"})
                return
            parts = urlparse(self.path).path.strip("/").split("/")
            kind, obj = (parts + ["", ""])[:2]
            body = {"result": {"data": {"id": obj, "owner": OWNER, "name": "B's fixture",
                                        "ownerEmail": "mock-b@authz.test", "total": 1234}}}
            if kind == "redirect":
                self._send(302, None, {"Location": "https://prod.example.com/login"})
            elif kind == "open":
                self._send(200, body)
            elif kind == "broken":
                self._send(404, {"error": "not found"})
            elif who is None:
                self._send(401, {"error": "unauthorized"})
            elif who == OWNER or kind == "leaky":
                self._send(200, body)
            else:
                self._send(403, {"error": "forbidden"})

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _answer

    return Handler


def serve(port: int = 0, log_path: str | None = None) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(log_path))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--log")
    args = ap.parse_args()
    server = serve(args.port, args.log)
    print(f"LISTENING {server.server_address[1]}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
