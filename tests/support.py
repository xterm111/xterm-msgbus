"""Shared test helpers. Importing this also makes app/ importable."""

import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
# Never route the local mock through a proxy from the environment.
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"

from xterm_msgbus import logjson  # noqa: E402
from xterm_msgbus.__main__ import App  # noqa: E402
from xterm_msgbus.config import load_config  # noqa: E402
from xterm_msgbus.model import format_ts, new_id, utcnow  # noqa: E402
from xterm_msgbus.outputs import OUTPUT_TYPES  # noqa: E402

from fake_output import FakeOutput  # noqa: E402
from mock_telegram import start_mock  # noqa: E402

BOT_TOKEN = "123456:TEST-bot-token-not-real-abcdef"
PASSWORD = "test-password-0123456789"
FAKE_SECRET = "fake-secret-value-0123456789"
SECRETS = (BOT_TOKEN, PASSWORD, FAKE_SECRET)


def toml_text(sections: dict) -> str:
    """Just enough TOML: {"table.name": {key: scalar or list}}."""
    lines = []
    for name, table in sections.items():
        lines.append(f"[{name}]")
        for key, value in table.items():
            lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
        lines.append("")
    return "\n".join(lines)


def fake_settings(**overrides) -> dict:
    return {"type": "fake", "secret": FAKE_SECRET, **overrides}


class LogCapture:
    """A thread-safe stand-in for stdout."""

    def __init__(self):
        self._parts = []
        self._lock = threading.Lock()

    def write(self, text):
        with self._lock:
            self._parts.append(text)

    def flush(self):
        pass

    def text(self) -> str:
        with self._lock:
            return "".join(self._parts)

    def records(self) -> list:
        return [json.loads(line) for line in self.text().split("\n") if line]

    def events(self, name, **match) -> list:
        return [
            record
            for record in self.records()
            if record["event"] == name
            and all(record.get(key) == value for key, value in match.items())
        ]


def wait_for(predicate, timeout=10.0, what="condition"):
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result:
            return result
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.01)


def http_request(port, method, path, body=None, headers=None):
    """Returns (status, headers, decoded JSON body or None)."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        return response.status, response.headers, json.loads(data) if data else None
    finally:
        connection.close()


def raw_request(port, data: bytes) -> bytes:
    """Send exact bytes and return everything the server answers."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(data)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)


def canned_server(testcase, status, body: bytes, headers=None):
    """A server that answers every POST the same way. Returns its base URL."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    testcase.addCleanup(server.server_close)
    testcase.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_address[1]}"


class BusTestCase(unittest.TestCase):
    """Temp spool, captured logs, the fake output registered, in-process app."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.spool_dir = self.tmp / "spool"

        self.logs = LogCapture()
        logjson.set_stream(self.logs)
        self.addCleanup(logjson.set_stream, None)
        self.addCleanup(logjson.configure)

        registry = dict(OUTPUT_TYPES)
        OUTPUT_TYPES["fake"] = FakeOutput

        def restore():
            OUTPUT_TYPES.clear()
            OUTPUT_TYPES.update(registry)

        self.addCleanup(restore)
        self.mock = None
        self.mock_url = None

    def use_mock(self):
        if self.mock is None:
            self.mock, self.mock_url = start_mock(port=0)
            self.addCleanup(self.mock.server_close)
            self.addCleanup(self.mock.shutdown)
        return self.mock

    def telegram_settings(self, **overrides) -> dict:
        self.use_mock()
        return {
            "type": "telegram",
            "bot_token": BOT_TOKEN,
            "chat_id": "42",
            "api_base": self.mock_url,
            "timeout_seconds": 1,
            **overrides,
        }

    def config_text(self, outputs=None, delays=(0.2,) * 5, max_pending=1000, level="debug"):
        if outputs is None:
            outputs = {"fake": fake_settings()}
        sections = {
            "server": {"listen_host": "127.0.0.1", "listen_port": 0, "api_password": PASSWORD},
            "spool": {"dir": str(self.spool_dir), "max_pending": max_pending},
            "delivery": {"retry_delays_seconds": list(delays)},
            "log": {"level": level},
        }
        for name, settings in outputs.items():
            if settings.get("type") == "telegram":
                # Guard: tests must only ever talk to a local mock.
                assert settings.get("api_base", "").startswith("http://127.0.0.1:")
            sections[f"outputs.{name}"] = settings
        return toml_text(sections)

    def write_config(self, **kwargs) -> str:
        path = self.tmp / "config.toml"
        path.write_text(self.config_text(**kwargs), encoding="utf-8")
        return str(path)

    def make_config(self, **kwargs):
        return load_config(self.write_config(**kwargs))

    def start_app(self, **kwargs) -> App:
        app = App(self.make_config(**kwargs))
        self.addCleanup(app.stop)
        app.start()
        return app

    # --- requests ------------------------------------------------------

    def post(self, app, body, password=PASSWORD, path="/notify"):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        headers = {} if password is None else {"Authorization": f"Bearer {password}"}
        return http_request(app.port, "POST", path, body=body, headers=headers)

    def submit(self, app, subject="Subject", severity="info", **extra) -> str:
        status, _, body = self.post(app, {"subject": subject, "severity": severity, **extra})
        self.assertEqual(status, 202, body)
        return body["id"]

    def wait_event(self, name, timeout=10.0, **match) -> dict:
        found = wait_for(lambda: self.logs.events(name, **match), timeout, f"event {name} {match}")
        return found[0]

    # --- spool ---------------------------------------------------------

    def files(self, subdir) -> list:
        directory = self.spool_dir / subdir
        return sorted(path.name for path in directory.iterdir()) if directory.is_dir() else []

    def read_spool(self, subdir, message_id) -> dict:
        path = self.spool_dir / subdir / f"{message_id}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def make_record(self, outputs=("fake",), attempts=0, due_in=0.0, **fields) -> dict:
        now = utcnow()
        due = format_ts(now + timedelta(seconds=due_in), "milliseconds")
        return {
            "v": 1,
            "id": new_id(now),
            "created_at": format_ts(now),
            "subject": "Seeded",
            "severity": "info",
            "text": "",
            "silent": False,
            "deliveries": {
                name: {
                    "state": "pending",
                    "attempts": attempts,
                    "next_attempt_at": due,
                    "last_error": None,
                    "remote_id": None,
                }
                for name in outputs
            },
            **fields,
        }

    def seed(self, record, subdir="pending") -> str:
        directory = self.spool_dir / subdir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{record['id']}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        return record["id"]

    def assert_no_secrets(self, text=None):
        text = self.logs.text() if text is None else text
        for secret in SECRETS:
            self.assertNotIn(secret, text)
