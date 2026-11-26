"""HTTP API: routing, authentication, validation, queueing."""

import hmac
import json
import re
import socket
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .logjson import log_event, redact
from .model import format_ts, new_id, normalize_severity, utcnow
from .spool import QueueFull

MAX_BODY_BYTES = 65536
MAX_SUBJECT_CHARS = 256
LOG_SUBJECT_CHARS = 80
LOG_PATH_CHARS = 200
RETRY_AFTER_SECONDS = "60"
DISCARD_LIMIT_BYTES = 1 << 20
DISCARD_SECONDS = 1.0
ROUTES = {"/notify": "POST", "/healthz": "GET"}


class BadRequest(Exception):
    pass


def _clean(value: str) -> str:
    """Replace lone surrogates (valid in JSON, not encodable) with U+FFFD."""
    return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def parse_notification(body: bytes) -> dict:
    """Validate a /notify body. Returns the four message fields or raises BadRequest."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise BadRequest("invalid JSON") from None
    if not isinstance(data, dict):
        raise BadRequest("body must be a JSON object")

    subject = data.get("subject")
    if not isinstance(subject, str):
        raise BadRequest("subject is required and must be a string")
    subject = _clean(subject.strip().replace("\r", " ").replace("\n", " "))
    if not 1 <= len(subject) <= MAX_SUBJECT_CHARS:
        raise BadRequest(f"subject must be 1 to {MAX_SUBJECT_CHARS} characters")

    try:
        severity = normalize_severity(data.get("severity"))
    except ValueError as error:
        raise BadRequest(str(error)) from None

    text = data.get("text", "")
    if not isinstance(text, str):
        raise BadRequest("text must be a string")

    silent = data.get("silent", False)
    if not isinstance(silent, bool):
        raise BadRequest("silent must be true or false")

    return {"subject": subject, "severity": severity, "text": _clean(text), "silent": silent}


def _error(message: str) -> dict:
    return {"ok": False, "error": message}


class BusServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, *, api_password: str, spool, worker, output_names, max_pending: int):
        self.api_password = api_password.encode("utf-8")
        self.spool = spool
        self.worker = worker
        self.output_names = list(output_names)
        self.max_pending = max_pending
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return  # the client went away
        log_event("error", "internal_error", traceback=traceback.format_exc())


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "xterm-msgbus"
    sys_version = ""

    def __getattr__(self, name):
        # Route every method through one place, so unknown ones get 404/405.
        if name.startswith("do_"):
            return self._dispatch
        raise AttributeError(name)

    def log_message(self, format, *args):
        pass  # replaced by the JSON "request" event

    def send_error(self, code, message=None, explain=None):
        # Used by the base class for malformed requests: keep the JSON shape.
        reason = self.responses.get(code, ("error",))[0].lower()
        self._respond(code, _error(reason))

    def _dispatch(self):
        self._body_read = False
        path = self.path.split("?", 1)[0]
        details: dict = {}
        try:
            status, body, headers = self._route(path, details)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
            return
        except Exception:
            log_event("error", "internal_error", traceback=traceback.format_exc())
            status, body, headers = 500, _error("internal error"), {}

        log_event(
            "debug" if path == "/healthz" else "info",
            "request",
            client=self.client_address[0],
            method=self.command,
            path=redact(path)[:LOG_PATH_CHARS],
            status=status,
            **details,
        )
        self._respond(status, body, headers)
        if not self._body_read and self._declares_body():
            self._discard_unread()

    def _route(self, path: str, details: dict):
        allowed = ROUTES.get(path)
        if allowed is None:
            return 404, _error("not found"), {}
        if self.command != allowed:
            return 405, _error("method not allowed"), {"Allow": allowed}
        if path == "/healthz":
            return self._healthz()
        return self._notify(details)

    def _healthz(self):
        server = self.server
        if server.spool.writable():
            try:
                pending = server.spool.count_pending()
            except OSError:
                pass
            else:
                body = {"ok": True, "pending": pending, "outputs": server.output_names}
                return 200, body, {}
        return 503, _error("spool not writable"), {}

    def _authorized(self) -> bool:
        scheme, _, given = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            return False
        # Header bytes arrive decoded as latin-1; this restores them exactly.
        return hmac.compare_digest(given.strip().encode("latin-1"), self.server.api_password)

    def _notify(self, details: dict):
        server = self.server
        if not self._authorized():
            log_event("warning", "auth_failed", client=self.client_address[0])
            return 401, _error("unauthorized"), {"WWW-Authenticate": "Bearer"}

        lengths = {value.strip() for value in self.headers.get_all("Content-Length", [])}
        if not lengths:
            return 411, _error("Content-Length required"), {}
        raw_length = lengths.pop()
        if lengths or not re.fullmatch(r"[0-9]{1,18}", raw_length):
            return 400, _error("invalid Content-Length"), {}
        length = int(raw_length)
        if length > MAX_BODY_BYTES:
            return 413, _error(f"body larger than {MAX_BODY_BYTES} bytes"), {}

        body = self.rfile.read(length)
        self._body_read = True
        if len(body) != length:
            return 400, _error("incomplete request body"), {}
        try:
            fields = parse_notification(body)
        except BadRequest as error:
            return 400, _error(str(error)), {}
        details["severity"] = fields["severity"]
        details["subject"] = redact(fields["subject"])[:LOG_SUBJECT_CHARS]

        now = utcnow()
        message_id = new_id(now)
        due = format_ts(now, "milliseconds")
        deliveries = {
            name: {
                "state": "pending",
                "attempts": 0,
                "next_attempt_at": due,
                "last_error": None,
                "remote_id": None,
            }
            for name in server.output_names
        }
        record = {
            "v": 1,
            "id": message_id,
            "created_at": format_ts(now),
            **fields,
            "deliveries": deliveries,
        }
        retry = {"Retry-After": RETRY_AFTER_SECONDS}
        try:
            server.spool.enqueue(record, server.max_pending)
        except QueueFull as error:
            log_event("warning", "queue_full", pending=error.pending)
            return 503, _error("queue full"), retry
        except OSError as error:
            log_event("error", "spool_error", operation="enqueue", error=str(error))
            return 503, _error("spool unavailable"), retry

        details["id"] = message_id
        log_event(
            "info",
            "queued",
            id=message_id,
            severity=fields["severity"],
            silent=fields["silent"],
            outputs=server.output_names,
        )
        server.worker.submit(message_id, deliveries)
        body = {"ok": True, "id": message_id, "status": "queued", "outputs": server.output_names}
        return 202, body, {}

    def _respond(self, status: int, body: dict, headers: dict | None = None):
        data = json.dumps(body).encode("utf-8")
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            self.wfile.flush()
        except (ConnectionError, TimeoutError):
            pass

    def _declares_body(self) -> bool:
        if self.headers.get("Transfer-Encoding"):
            return True
        return self.headers.get("Content-Length", "0").strip() != "0"

    def _discard_unread(self):
        """Lingering close for a rejected request.

        Closing with unread input makes the kernel reset the connection, and
        the client could lose the response. So signal end of output, then throw
        away (never parse) a bounded amount of what is still arriving.
        """
        try:
            self.connection.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + DISCARD_SECONDS
            discarded = 0
            while discarded < DISCARD_LIMIT_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(65536)
                if not chunk:
                    break
                discarded += len(chunk)
        except OSError:
            pass
