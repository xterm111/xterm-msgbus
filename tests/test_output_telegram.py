import html
import re
import socket
import unittest
from datetime import datetime, timezone
from unittest import mock

import support

from xterm_msgbus.model import Notification
from xterm_msgbus.outputs import build_outputs
from xterm_msgbus.outputs.base import DeliveryError
from xterm_msgbus.outputs.httpjson import classify_status
from xterm_msgbus.outputs.telegram import SUFFIX, format_message, u16

SINCE = datetime(2026, 11, 26, 10, 15, 2, tzinfo=timezone.utc)
FOOTER = "\n\n<i>Delayed: submitted 2026-11-26 10:15:02 UTC</i>"


def visible(message: str) -> str:
    return html.unescape(re.sub(r"</?[bi]>", "", message))


class FormatTests(unittest.TestCase):
    def test_case_1_escaping(self):
        self.assertEqual(
            format_message("pod <web_1> & db", "CRIT", "path /a_b/<x>"),
            "\U0001F534 <b>pod &lt;web_1&gt; &amp; db</b>\npath /a_b/&lt;x&gt;",
        )

    def test_case_2_empty_text(self):
        self.assertEqual(
            format_message("Backup finished", "info", ""),
            "\U0001F7E2 <b>Backup finished</b>",
        )
        self.assertEqual(
            format_message("Backup finished", "info", " \n "),
            "\U0001F7E2 <b>Backup finished</b>",
        )

    def test_case_3_truncation(self):
        message = format_message("S", "warning", "x" * 5000)
        self.assertEqual(u16(visible(message)), 4096)
        self.assertTrue(message.endswith("\n\u2026 [truncated]"))
        self.assertTrue(message.startswith("\U0001F7E1 <b>S</b>\nxxx"))

    def test_case_4_no_partial_entity(self):
        message = format_message("S", "info", "&" * 5000)
        self.assertTrue(message.endswith("&amp;\n\u2026 [truncated]"))
        body = message.split("\n", 1)[1][: -len(SUFFIX)]
        self.assertEqual(body.replace("&amp;", ""), "")

    def test_case_5_delayed_footer(self):
        self.assertEqual(
            format_message("Backup finished", "info", "", delayed_since=SINCE),
            "\U0001F7E2 <b>Backup finished</b>"
            "\n\n<i>Delayed: submitted 2026-11-26 10:15:02 UTC</i>",
        )

    def test_footer_counts_against_the_limit(self):
        message = format_message("S", "info", "x" * 5000, delayed_since=SINCE)
        self.assertEqual(u16(visible(message)), 4096)
        self.assertTrue(message.endswith(SUFFIX + FOOTER))

    def test_exact_fit_is_not_truncated(self):
        budget = 4096 - u16("\U0001F7E2 S") - 1
        self.assertNotIn("truncated", format_message("S", "info", "x" * budget))
        self.assertIn("truncated", format_message("S", "info", "x" * (budget + 1)))

    def test_surrogate_pairs_are_not_split(self):
        for subject in ("S", "SS"):  # both parities of the budget
            message = format_message(subject, "info", "\U0001F600" * 3000)
            message.encode("utf-8")  # no lone surrogates
            self.assertLessEqual(u16(visible(message)), 4096)
            self.assertGreaterEqual(u16(visible(message)), 4095)
            self.assertTrue(message.endswith("\U0001F600" + SUFFIX))


class SendTests(support.BusTestCase):
    def output(self, **overrides):
        settings = self.telegram_settings(**overrides)
        settings.pop("type")
        timeout = settings.pop("timeout_seconds")
        built = build_outputs(
            {"telegram": {"type": "telegram", "timeout_seconds": timeout, **settings}}
        )
        return built["telegram"]

    def note(self, **overrides):
        fields = dict(
            id="20261126T101502Z-00000000",
            created_at=SINCE,
            subject="Backup finished",
            severity="info",
            text="",
            silent=False,
        )
        return Notification(**{**fields, **overrides})

    def failure(self, output, **overrides) -> DeliveryError:
        with self.assertRaises(DeliveryError) as caught:
            output.send(self.note(**overrides), 1)
        return caught.exception

    def test_success_payload_and_redacted_url(self):
        output = self.output()
        result = output.send(self.note(), 1)
        self.assertEqual(result.remote_id, "1")
        expected = {
            "chat_id": "42",
            "text": "\U0001F7E2 <b>Backup finished</b>",
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        self.assertEqual(
            self.mock.requests, [{"path": f"/bot{support.BOT_TOKEN}/sendMessage", "payload": expected}]
        )
        self.assertEqual(result.exchange.url, f"{self.mock_url}/bot<redacted>/sendMessage")
        self.assertEqual(result.exchange.payload, expected)
        self.assertEqual(result.exchange.method, "POST")
        self.assertEqual(result.exchange.headers, {"Content-Type": "application/json"})
        self.assertEqual(result.exchange.response_status, 200)
        self.assertEqual(output.secrets(), [support.BOT_TOKEN])

    def test_silent_maps_to_disable_notification(self):
        output = self.output()
        output.send(self.note(silent=True), 1)
        output.send(self.note(silent=False), 1)
        first, second = (request["payload"] for request in self.mock.requests)
        self.assertIs(first["disable_notification"], True)
        self.assertNotIn("disable_notification", second)

    def test_delayed_footer_only_from_attempt_two(self):
        output = self.output()
        for attempt in (1, 2, 3):
            output.send(self.note(), attempt)
        texts = [request["payload"]["text"] for request in self.mock.requests]
        self.assertNotIn("Delayed", texts[0])
        self.assertTrue(texts[1].endswith(FOOTER))
        self.assertTrue(texts[2].endswith(FOOTER))

    def test_integer_chat_id_and_trailing_slash(self):
        self.use_mock()
        output = self.output(chat_id=-100123, api_base=self.mock_url + "/")
        output.send(self.note(), 1)
        self.assertEqual(self.mock.requests[0]["payload"]["chat_id"], -100123)
        self.assertEqual(self.mock.requests[0]["path"], f"/bot{support.BOT_TOKEN}/sendMessage")

    def test_429_carries_retry_after(self):
        output = self.output()
        self.mock.set_mode("429", retry_after=77)
        error = self.failure(output)
        self.assertEqual(error.error_class, "rate_limited")
        self.assertEqual(error.retry_after, 77)
        self.assertEqual(error.exchange.response_status, 429)
        self.assertIn("retry_after", error.exchange.response_body)

    def test_400_and_500_from_the_mock(self):
        output = self.output()
        self.mock.set_mode("400")
        error = self.failure(output)
        self.assertEqual(error.error_class, "permanent")
        self.assertIn("chat not found", error.message)
        self.mock.set_mode("500")
        self.assertEqual(self.failure(output).error_class, "server")

    def test_status_classification(self):
        cases = [
            (400, b'{"ok":false}', "permanent"),
            (401, b'{"ok":false,"description":"Unauthorized"}', "permanent"),
            (403, b'{"ok":false,"description":"Forbidden: bot was blocked"}', "permanent"),
            (404, b"not found", "permanent"),
            (500, b"", "server"),
            (502, b"<html>bad gateway</html>", "server"),
            (504, b"", "server"),
            (200, b'{"ok":false,"description":"odd"}', "server"),
            (200, b"not json", "server"),
            (200, b"[1]", "server"),
        ]
        for status, body, expected in cases:
            with self.subTest(status=status, body=body):
                base = support.canned_server(self, status, body)
                error = self.failure(self.output(api_base=base))
                self.assertEqual(error.error_class, expected)
                self.assertEqual(error.exchange.response_status, status)
                self.assertEqual(error.exchange.response_body, body.decode())
                self.assertNotIn(support.BOT_TOKEN, error.message + error.exchange.url)

    def test_redirects_are_not_followed(self):
        self.use_mock()
        base = support.canned_server(self, 302, b"", {"Location": self.mock_url + "/_requests"})
        error = self.failure(self.output(api_base=base))
        self.assertEqual(error.error_class, "server")
        self.assertEqual(error.exchange.response_status, 302)

    def test_timeout(self):
        output = self.output(timeout_seconds=0.3)
        self.mock.set_mode("slow")
        error = self.failure(output)
        self.assertEqual(error.error_class, "timeout")
        self.assertIsNone(error.exchange.response_status)

    def assert_network_error(self, base):
        error = self.failure(self.output(api_base=base))
        self.assertEqual(error.error_class, "network")
        self.assertIsNone(error.exchange.response_status)
        self.assertNotIn(support.BOT_TOKEN, error.message)

    def test_connection_refused(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.assert_network_error(f"http://127.0.0.1:{port}")

    def test_dns_failure(self):
        # Simulated, so the suite never sends a query off this host.
        failure = socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        with mock.patch("socket.getaddrinfo", side_effect=failure) as lookup:
            self.assert_network_error("http://nonexistent.invalid")
        lookup.assert_called()

    def test_unexpected_exception_becomes_server_error(self):
        output = self.output()
        error = self.failure(output, severity="nonsense")
        self.assertEqual(error.error_class, "server")
        self.assertEqual(error.message, "unexpected error: ValueError")

    def test_classify_status(self):
        self.assertIsNone(classify_status(200))
        self.assertIsNone(classify_status(204))
        self.assertEqual(classify_status(429), "rate_limited")
        self.assertEqual(classify_status(503), "server")
        self.assertEqual(classify_status(418), "permanent")
        self.assertEqual(classify_status(301), "server")
        self.assertEqual(classify_status(101), "server")


if __name__ == "__main__":
    unittest.main()
