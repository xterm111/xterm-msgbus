#!/usr/bin/env python3
"""Controllable mock of the Telegram Bot API, importable and runnable.

    python3 tests/mock_telegram.py --port 18081

POST /bot<token>/sendMessage   records {path, payload}, replies per mode
POST /_mode                    {"mode": ..., "retry_after": n, "fail_text_contains": s}
GET  /_requests                the recorded requests
POST /_reset                   clear the records, back to mode "ok"
"""

import argparse
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODES = ("ok", "500", "400", "429", "slow")
SLOW_SECONDS = 15
SEND_RE = re.compile(r"/bot[^/]+/sendMessage")


class MockServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, address):
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.message_id = 0
        self.reset()
        super().__init__(address, Handler)

    def reset(self):
        with self.lock:
            self.requests = []
            self.mode = "ok"
            self.retry_after = 1
            self.fail_text_contains = None

    def set_mode(self, mode, retry_after=1, fail_text_contains=None):
        if mode not in MODES:
            raise ValueError("unknown mode")
        with self.lock:
            self.mode = mode
            self.retry_after = retry_after
            self.fail_text_contains = fail_text_contains

    def shutdown(self):
        self.stopping.set()
        super().shutdown()


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, format, *args):
        pass

    def _reply(self, status, body):
        data = json.dumps(body).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass  # the client gave up

    def _error(self, code, description, **extra):
        self._reply(code, {"ok": False, "error_code": code, "description": description, **extra})

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        if self.path == "/_requests":
            with self.server.lock:
                recorded = list(self.server.requests)
            return self._reply(200, recorded)
        self._error(404, "Not Found")

    def do_POST(self):
        server = self.server
        try:
            body = self._body()
        except ValueError:
            return self._error(400, "Bad Request: invalid JSON")
        if self.path == "/_reset":
            server.reset()
            return self._reply(200, {"ok": True})
        if self.path == "/_mode":
            try:
                server.set_mode(
                    str(body.get("mode", server.mode)),
                    body.get("retry_after", 1),
                    body.get("fail_text_contains"),
                )
            except ValueError as error:
                return self._error(400, str(error))
            return self._reply(200, {"ok": True})
        if not SEND_RE.fullmatch(self.path):
            return self._error(404, "Not Found")

        with server.lock:
            server.requests.append({"path": self.path, "payload": body})
            mode, retry_after = server.mode, server.retry_after
            needle = server.fail_text_contains
        if needle and needle in str(body.get("text", "")):
            return self._error(500, "Internal Server Error")
        if mode == "500":
            return self._error(500, "Internal Server Error")
        if mode == "400":
            return self._error(400, "Bad Request: chat not found")
        if mode == "429":
            return self._error(
                429, "Too Many Requests", parameters={"retry_after": retry_after}
            )
        if mode == "slow":
            server.stopping.wait(SLOW_SECONDS)
        with server.lock:
            server.message_id += 1
            message_id = server.message_id
        self._reply(200, {"ok": True, "result": {"message_id": message_id}})


def start_mock(port=0):
    """Start the mock in a background thread. Returns (server, base_url).

    Stop it with server.shutdown() and server.server_close().
    """
    server = MockServer(("127.0.0.1", port))
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main():
    parser = argparse.ArgumentParser(description="mock Telegram Bot API")
    parser.add_argument("--port", type=int, default=18081)
    args = parser.parse_args()
    server = MockServer(("127.0.0.1", args.port))
    print(f"mock listening on http://127.0.0.1:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
