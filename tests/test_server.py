"""The HTTP API, plus full-stack behaviour against the mock Bot API."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import unittest
from unittest import mock

import support

from xterm_msgbus import __version__

AUTH = {"Authorization": f"Bearer {support.PASSWORD}"}
GOOD = {"subject": "S", "severity": "info"}


class ApiTests(support.BusTestCase):
    def app(self, **kwargs):
        # Keep messages pending, so the queue can be inspected.
        kwargs.setdefault(
            "outputs", {"fake": support.fake_settings(script=["server"] * 50)}
        )
        kwargs.setdefault("delays", [900])
        return self.start_app(**kwargs)

    def test_accepted(self):
        app = self.app()
        status, headers, body = self.post(
            app, {"subject": "  two\r\nlines ", "severity": "OK", "extra": 1}
        )
        self.assertEqual(status, 202)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertRegex(body["id"], r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
        self.assertEqual(
            body, {"ok": True, "id": body["id"], "status": "queued", "outputs": ["fake"]}
        )
        record = self.read_spool("pending", body["id"])
        self.assertEqual(record["v"], 1)
        self.assertEqual(record["subject"], "two  lines")
        self.assertEqual(record["severity"], "info")
        self.assertEqual((record["text"], record["silent"]), ("", False))
        self.assertRegex(record["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(
            set(record["deliveries"]["fake"]),
            {"state", "attempts", "next_attempt_at", "last_error", "remote_id"},
        )
        queued = self.wait_event("queued", id=body["id"])
        self.assertEqual(
            (queued["severity"], queued["silent"], queued["outputs"]), ("info", False, ["fake"])
        )
        request = self.wait_event("request", id=body["id"])
        self.assertEqual(
            (request["client"], request["method"], request["path"], request["status"]),
            ("127.0.0.1", "POST", "/notify", 202),
        )
        self.assertEqual((request["severity"], request["subject"]), ("info", "two  lines"))
        self.assertEqual(request["level"], "info")

    def test_long_subject_is_shortened_in_the_request_log(self):
        app = self.app()
        message_id = self.submit(app, "s" * 256)
        self.assertEqual(self.wait_event("request", id=message_id)["subject"], "s" * 80)

    def test_bad_requests_name_the_field(self):
        app = self.app()
        cases = [
            (b"{", "invalid JSON"),
            (b"", "invalid JSON"),
            (b"\xff\xfe", "invalid JSON"),
            (b"[" * 20000, "invalid JSON"),
            (b"[1]", "object"),
            (b'"x"', "object"),
            ({"severity": "info"}, "subject"),
            ({**GOOD, "subject": 5}, "subject"),
            ({**GOOD, "subject": " \r\n "}, "subject"),
            ({**GOOD, "subject": "s" * 257}, "subject"),
            ({"subject": "S"}, "severity"),
            ({**GOOD, "severity": "loud"}, "info, ok, success, warning, warn, critical"),
            ({**GOOD, "severity": 3}, "severity"),
            ({**GOOD, "text": 5}, "text"),
            ({**GOOD, "text": None}, "text"),
            ({**GOOD, "silent": "true"}, "silent"),
            ({**GOOD, "silent": "yes"}, "silent"),
            ({**GOOD, "silent": 1}, "silent"),
            ({**GOOD, "silent": None}, "silent"),
        ]
        for body, expected in cases:
            with self.subTest(body=str(body)[:60]):
                status, _, reply = self.post(app, body)
                self.assertEqual(status, 400)
                self.assertIs(reply["ok"], False)
                self.assertIn(expected, reply["error"])
        self.assertEqual(self.files("pending"), [])

    def test_subject_limit_applies_after_stripping(self):
        app = self.app()
        self.submit(app, "  " + "s" * 256 + "  ")

    def test_lone_surrogates_are_replaced(self):
        app = self.app()
        status, _, body = self.post(
            app, b'{"subject":"a\\ud800","severity":"info","text":"\\udfff\\ud83d\\ude00"}'
        )
        self.assertEqual(status, 202)
        record = self.read_spool("pending", body["id"])
        self.assertEqual((record["subject"], record["text"]), ("a\ufffd", "\ufffd\U0001F600"))

    def test_authentication(self):
        app = self.app()
        attempts = [
            {},
            {"Authorization": "Bearer wrong-password-000000"},
            {"Authorization": "Bearer"},
            {"Authorization": f"Basic {support.PASSWORD}"},
            {"Authorization": f"Bearer {support.PASSWORD}x"},
            {"Authorization": "Bearer \u00e9\u00e9\u00e9"},
        ]
        for headers in attempts:
            with self.subTest(headers=headers):
                status, reply_headers, body = support.http_request(
                    app.port, "POST", "/notify", json.dumps(GOOD), headers
                )
                self.assertEqual(status, 401)
                self.assertEqual(reply_headers["WWW-Authenticate"], "Bearer")
                self.assertIs(body["ok"], False)
        self.assertEqual(len(self.logs.events("auth_failed")), len(attempts))
        self.assertEqual(self.logs.events("auth_failed")[0]["level"], "warning")
        self.assertEqual(self.files("pending"), [])
        self.assert_no_secrets()

    def test_auth_is_checked_before_the_body(self):
        app = self.app()
        reply = support.raw_request(
            app.port, b"POST /notify HTTP/1.1\r\nHost: x\r\nContent-Length: 99999999\r\n\r\n"
        )
        self.assertTrue(reply.startswith(b"HTTP/1.0 401"), reply)

    def test_unknown_path_and_wrong_method(self):
        app = self.app()
        for method in ("GET", "POST"):
            status, _, body = support.http_request(app.port, method, "/nope")
            self.assertEqual((status, body["ok"]), (404, False))
        for method, path, allowed in (
            ("GET", "/notify", "POST"),
            ("PUT", "/notify", "POST"),
            ("BREW", "/notify", "POST"),
            ("POST", "/healthz", "GET"),
            ("DELETE", "/healthz", "GET"),
        ):
            with self.subTest(method=method, path=path):
                status, headers, body = support.http_request(app.port, method, path)
                self.assertEqual((status, headers["Allow"], body["ok"]), (405, allowed, False))
        reply = support.raw_request(app.port, b"HEAD /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.0 405"))
        self.assertTrue(reply.endswith(b"\r\n\r\n"))

    def test_malformed_request_line_gets_json(self):
        app = self.app()
        reply = support.raw_request(app.port, b"GET /healthz HTTP/9.9\r\n\r\n")
        body = reply.split(b"\r\n\r\n", 1)[-1]
        self.assertIs(json.loads(body)["ok"], False)

    def content_length_request(self, app, *header_lines, body=b""):
        head = [b"POST /notify HTTP/1.1", b"Host: x"]
        head.append(f"Authorization: Bearer {support.PASSWORD}".encode())
        head.extend(header_lines)
        reply = support.raw_request(app.port, b"\r\n".join(head) + b"\r\n\r\n" + body)
        head, _, payload = reply.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(payload)

    def test_length_required(self):
        app = self.app()
        for lines in ((), (b"Transfer-Encoding: chunked",)):
            status, body = self.content_length_request(app, *lines)
            self.assertEqual((status, body["ok"]), (411, False))

    def test_invalid_content_length(self):
        app = self.app()
        for lines in (
            (b"Content-Length: abc",),
            (b"Content-Length: -1",),
            (b"Content-Length: 2", b"Content-Length: 3"),
        ):
            self.assertEqual(self.content_length_request(app, *lines)[0], 400)

    def test_body_too_large(self):
        app = self.app()
        # Declared only: answered without waiting for any body.
        self.assertEqual(self.content_length_request(app, b"Content-Length: 65537")[0], 413)
        # Actually sent: the client still receives the answer.
        for size in (70_000, 400_000):
            self.assertEqual(self.post(app, b"x" * size)[0], 413)
        self.assertEqual(self.files("pending"), [])

    def test_largest_allowed_body(self):
        app = self.app()
        body = json.dumps({**GOOD, "text": ""})
        body = body.replace('""', '"' + "x" * (65536 - len(body)) + '"')
        self.assertEqual(len(body), 65536)
        self.assertEqual(self.post(app, body)[0], 202)

    def test_incomplete_body(self):
        app = self.app()
        with socket.create_connection(("127.0.0.1", app.port), timeout=10) as sock:
            sock.sendall(
                b"POST /notify HTTP/1.1\r\nAuthorization: Bearer "
                + support.PASSWORD.encode()
                + b"\r\nContent-Length: 50\r\n\r\n{}"
            )
            sock.shutdown(socket.SHUT_WR)
            self.assertIn(b" 400 ", sock.recv(4096))

    def test_queue_full(self):
        app = self.app(max_pending=2)
        self.submit(app)
        self.submit(app)
        status, headers, body = self.post(app, GOOD)
        self.assertEqual((status, headers["Retry-After"]), (503, "60"))
        self.assertEqual(body, {"ok": False, "error": "queue full"})
        self.assertEqual(self.wait_event("queue_full")["pending"], 2)
        self.assertEqual(len(self.files("pending")), 2)

    def test_healthz(self):
        app = self.app()
        self.submit(app)
        status, headers, body = support.http_request(app.port, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(body, {"ok": True, "pending": 1, "outputs": ["fake"]})
        self.assertEqual(self.wait_event("request", path="/healthz")["level"], "debug")

    def test_healthz_is_not_logged_at_info_level(self):
        app = self.app(level="info")
        support.http_request(app.port, "GET", "/healthz")
        self.assertEqual(self.logs.events("request"), [])

    def assert_unavailable(self, app):
        status, _, body = support.http_request(app.port, "GET", "/healthz")
        self.assertEqual((status, body), (503, {"ok": False, "error": "spool not writable"}))
        status, headers, body = self.post(app, GOOD)
        self.assertEqual((status, headers["Retry-After"]), (503, "60"))
        self.assertEqual(body, {"ok": False, "error": "spool unavailable"})
        self.assertTrue(self.logs.events("spool_error", operation="enqueue"))

    def test_spool_becomes_unwritable(self):
        app = self.app()
        # Moving the directory away is a fault even for root, unlike chmod.
        (self.spool_dir / "pending").rename(self.spool_dir / "gone")
        self.assert_unavailable(app)
        self.assertEqual(self.files("tmp"), [])

    def test_spool_unusable_from_the_start(self):
        self.spool_dir.write_text("not a directory")
        app = self.app()  # must still start
        self.assert_unavailable(app)
        self.assertTrue(self.logs.events("spool_error", operation="setup"))

    def test_internal_error(self):
        app = self.app()
        failure = RuntimeError(f"boom {support.PASSWORD}")
        with mock.patch.object(app.spool, "enqueue", side_effect=failure):
            status, _, body = self.post(app, GOOD)
        self.assertEqual((status, body), (500, {"ok": False, "error": "internal error"}))
        self.assertIn("RuntimeError", self.wait_event("internal_error")["traceback"])
        self.assert_no_secrets()

    def test_secrets_sent_by_a_client_are_redacted(self):
        outputs = {
            "telegram": self.telegram_settings(),
            "fake": support.fake_settings(script=["server"]),
        }
        self.mock.set_mode("500")
        app = self.app(outputs=outputs)
        support.http_request(app.port, "GET", "/x/" + support.PASSWORD)
        support.http_request(app.port, "GET", "/x/" + "p" * 190 + support.PASSWORD)
        words = " ".join(support.SECRETS)
        message_id = self.submit(app, f"pw {words}", text=words)
        self.wait_event("delivery_failed", id=message_id, output="telegram")
        self.wait_event("delivery_failed", id=message_id, output="fake")
        self.assert_no_secrets()
        self.assertNotIn(support.PASSWORD[:8], self.logs.text())

    def test_startup_event(self):
        app = self.app()
        startup = self.wait_event("startup")
        self.assertEqual(startup["version"], __version__)
        self.assertEqual(startup["level"], "info")
        self.assertEqual(startup["listen"], f"127.0.0.1:{app.port}")
        self.assertEqual((startup["pending_count"], startup["failed_count"]), (0, 0))
        self.assertEqual(startup["outputs"], [{"name": "fake", "type": "fake"}])
        self.assertRegex(startup["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


class TelegramStackTests(support.BusTestCase):
    def app(self, **kwargs):
        kwargs.setdefault("outputs", {"telegram": self.telegram_settings()})
        return self.start_app(**kwargs)

    def texts(self):
        return [request["payload"]["text"] for request in self.mock.requests]

    def test_end_to_end_and_healthz_never_calls_out(self):
        app = self.app()
        status, _, body = support.http_request(app.port, "GET", "/healthz")
        self.assertEqual((status, body["outputs"]), (200, ["telegram"]))
        self.assertEqual(self.mock.requests, [])
        message_id = self.submit(app, "pod <web_1> & db", "CRIT", text="path /a_b/<x>")
        delivered = self.wait_event("delivered", id=message_id)
        self.assertEqual(delivered["message_id"], "1")
        self.assertEqual(delivered["output_type"], "telegram")
        payload = self.mock.requests[0]["payload"]
        self.assertEqual(
            payload["text"],
            "\U0001F534 <b>pod &lt;web_1&gt; &amp; db</b>\npath /a_b/&lt;x&gt;",
        )
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertNotIn("disable_notification", payload)
        silent = self.submit(app, silent=True)
        self.wait_event("delivered", id=silent)
        self.assertIs(self.mock.requests[1]["payload"]["disable_notification"], True)

    def test_footer_appears_after_failed_attempts(self):
        app = self.app(delays=[0.4] * 5)
        self.mock.set_mode("500")
        message_id = self.submit(app)
        self.wait_event("delivery_failed", id=message_id, attempt=2)
        self.mock.set_mode("ok")
        self.assertEqual(self.wait_event("delivered", id=message_id)["attempt"], 3)
        texts = self.texts()
        self.assertEqual(len(texts), 3)
        self.assertNotIn("Delayed", texts[0])
        self.assertIn("<i>Delayed: submitted ", texts[2])

    def test_failure_log_has_full_request_and_response(self):
        app = self.app(delays=[900])
        self.mock.set_mode("500")
        failed = self.wait_event("delivery_failed", id=self.submit(app, silent=True))
        self.assertEqual(failed["request"]["url"], f"{self.mock_url}/bot<redacted>/sendMessage")
        self.assertEqual(failed["request"]["payload"], self.mock.requests[0]["payload"])
        self.assertEqual(failed["response"]["status"], 500)
        self.assertIn("Internal Server Error", failed["response"]["body"])
        self.assert_no_secrets()

    def test_permanent_400(self):
        app = self.app()
        self.mock.set_mode("400")
        message_id = self.submit(app)
        self.wait_event("message_done", id=message_id)
        self.assertEqual(self.wait_event("delivery_gave_up")["reason"], "permanent")
        self.assertEqual(len(self.mock.requests), 1)
        self.assertEqual(self.files("failed"), [f"{message_id}.json"])
        self.assert_no_secrets()

    def test_exhaustion(self):
        app = self.app(delays=[0.05] * 5)
        self.mock.set_mode("500")
        message_id = self.submit(app)
        self.wait_event("message_done", id=message_id)
        self.assertEqual(self.wait_event("delivery_gave_up")["reason"], "retries_exhausted")
        self.assertEqual(len(self.mock.requests), 6)
        self.assert_no_secrets()

    def test_one_failing_message_does_not_block_another(self):
        app = self.app(delays=[30])
        self.mock.set_mode("ok", fail_text_contains="poison")
        first = self.submit(app, "poison")
        self.wait_event("delivery_failed", id=first)
        second = self.submit(app, "fine")
        self.wait_event("delivered", timeout=3, id=second)
        self.assertEqual(self.files("pending"), [f"{first}.json"])

    def test_slow_remote_times_out_and_api_stays_responsive(self):
        app = self.app(delays=[900])
        self.mock.set_mode("slow")
        started = time.monotonic()
        message_id = self.submit(app)
        self.submit(app)
        self.assertLess(time.monotonic() - started, 0.9)
        self.assertEqual(
            self.wait_event("delivery_failed", id=message_id)["error_class"], "timeout"
        )


class ProcessTests(support.BusTestCase):
    """The real entry point in its own process."""

    def spawn(self, **kwargs):
        config = self.write_config(**kwargs)
        output = self.tmp / "stdout.log"
        env = {**os.environ, "PYTHONPATH": str(support.APP_DIR), "MSGBUS_CONFIG": config}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        with output.open("wb") as handle:
            process = subprocess.Popen(
                [sys.executable, "-m", "xterm_msgbus"],
                stdout=handle,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=self.tmp,
            )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)

        def records():
            text = output.read_text(encoding="utf-8")
            return [json.loads(line) for line in text.split("\n")[:-1] if line]

        def event(name):
            return support.wait_for(
                lambda: [r for r in records() if r["event"] == name], 10, name
            )[0]

        port = int(event("startup")["listen"].rsplit(":", 1)[1])
        return process, port, event, lambda: output.read_text(encoding="utf-8")

    def test_sigterm_finishes_the_attempt_and_keeps_the_message(self):
        # The fake output is not registered in the child process.
        settings = self.telegram_settings(timeout_seconds=1)
        self.mock.set_mode("slow")
        process, port, event, text = self.spawn(
            outputs={"telegram": settings}, delays=[900]
        )
        status, _, body = support.http_request(port, "POST", "/notify", json.dumps(GOOD), AUTH)
        self.assertEqual(status, 202)
        support.wait_for(lambda: self.mock.requests, 5, "an attempt in flight")
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertEqual(event("delivery_failed")["error_class"], "timeout")
        self.assertEqual(self.files("pending"), [f"{body['id']}.json"])
        record = self.read_spool("pending", body["id"])
        self.assertEqual(record["deliveries"]["telegram"]["attempts"], 1)
        self.assert_no_secrets(text())

    def test_idle_sigterm(self):
        process, _, _, _ = self.spawn(outputs={"telegram": self.telegram_settings()})
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=5), 0)


if __name__ == "__main__":
    unittest.main()
