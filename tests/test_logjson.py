"""Log line shape: compact JSON and the hard size limit per line."""

import json
import unittest
from unittest import mock

import support

from xterm_msgbus import logjson, worker
from xterm_msgbus.logjson import log_event
from xterm_msgbus.outputs.base import Exchange

LIMIT = 16000
SECRET = "TOPSECRET-token-value-0123456789"
EMOJI = "\U0001F525"  # 4 bytes in UTF-8
CJK = "漢"  # 3 bytes
KEPT = {
    "id": "20261126T101502Z-9f3a1c07",
    "output": "telegram",
    "error_class": "server",
    "reason": "retries_exhausted",
}


class LineTests(unittest.TestCase):
    def setUp(self):
        self.logs = support.LogCapture()
        logjson.set_stream(self.logs)
        self.addCleanup(logjson.set_stream, None)
        logjson.configure("info", [SECRET])
        self.addCleanup(logjson.configure)

    def lines(self) -> list:
        return [line for line in self.logs.text().split("\n") if line]

    def only_line(self):
        (line,) = self.lines()
        self.assertLess(len(line.encode("utf-8")), LIMIT)
        return line, json.loads(line)

    def exchange_fields(self, text, body):
        exchange = Exchange("POST", "u", {"Content-Type": "application/json"}, {"text": text})
        exchange.response_status = 500
        exchange.response_body = body
        return worker._exchange_fields(exchange)

    def test_compact_separators_match_the_logql_filter(self):
        log_event("error", "delivery_gave_up", output="telegram", outputs={"a": "b"})
        line, _ = self.only_line()
        self.assertIn('"event":"delivery_gave_up"', line)
        self.assertIn('"output":"telegram"', line)
        self.assertNotIn('": ', line)
        self.assertNotIn("log_truncated", line)

    def test_large_failure_events_are_shortened(self):
        for event in ("delivery_failed", "delivery_gave_up"):
            for char in (EMOJI, CJK):
                with self.subTest(event=event, char=char):
                    self.logs = support.LogCapture()
                    logjson.set_stream(self.logs)
                    fields = {**KEPT, **self.exchange_fields(char * 9000, char * 9000)}
                    log_event("error", event, error="HTTP 500: " + char * 490, **fields)
                    line, record = self.only_line()
                    for key, value in {**KEPT, "event": event}.items():
                        self.assertEqual(record[key], value)
                    self.assertIs(record["log_truncated"], True)
                    self.assertIs(record["request"]["payload_text_truncated_in_log"], True)
                    # Shortened, not thrown away.
                    self.assertGreater(len(record["request"]["payload"]["text"]), 1000)
                    self.assertGreater(len(record["response"]["body"]), 1000)
                    self.assertEqual(record["response"]["status"], 500)
                    self.assertGreater(len(line.encode("utf-8")), LIMIT - 200)

    def test_escaping_that_inflates_the_line(self):
        nasty = ('"\\\x01\n\ud800' * 2000)[:8000]
        log_event("warning", "delivery_failed", **KEPT, **self.exchange_fields(nasty, nasty))
        _, record = self.only_line()
        self.assertEqual(record["error_class"], "server")
        self.assertIs(record["log_truncated"], True)

    def test_internal_error_keeps_both_ends_of_the_traceback(self):
        text = "Traceback (most recent call last):\n" + EMOJI * 20000 + "\nValueError: END"
        log_event("error", "internal_error", id=KEPT["id"], traceback=text)
        _, record = self.only_line()
        self.assertEqual(record["id"], KEPT["id"])
        self.assertTrue(record["traceback"].startswith("Traceback (most recent"))
        self.assertTrue(record["traceback"].endswith("ValueError: END"))
        self.assertNotIn("request", record)

    def test_a_cut_never_leaves_part_of_a_secret(self):
        # Slide the secret across the place where the cut lands.
        for lead in range(3700, 4000, 7):
            with self.subTest(lead=lead):
                self.logs = support.LogCapture()
                logjson.set_stream(self.logs)
                text = EMOJI * lead + SECRET + EMOJI * 4000
                log_event("error", "internal_error", traceback=text, other=text)
                line, _ = self.only_line()
                self.assertNotIn(SECRET[:6], line)
                self.assertNotIn(SECRET[-6:], line)

    def test_html_escaped_form_of_a_secret_is_redacted(self):
        logjson.configure("info", ["pa<ss>&word-0123456789"])
        log_event("info", "x", text="pa&lt;ss&gt;&amp;word-0123456789")
        self.assertEqual(self.only_line()[1]["text"], "<redacted>")

    def test_callers_objects_are_not_modified(self):
        names = [CJK * 10000]
        headers = {"X": EMOJI * 10000}
        log_event("info", "queued", outputs=names, request={"headers": headers})
        self.only_line()
        self.assertEqual(names, [CJK * 10000])
        self.assertEqual(headers, {"X": EMOJI * 10000})

    def test_too_many_fields_falls_back_to_the_kept_ones(self):
        log_event("error", "internal_error", **KEPT, many=list(range(20000)))
        _, record = self.only_line()
        self.assertEqual(
            set(record), {"ts", "level", "event", "log_truncated", *KEPT}
        )

    def test_the_boundary(self):
        log_event("info", "x", text="")
        overhead = len(self.lines()[0].encode("utf-8"))
        for extra, truncated in ((LIMIT - 1 - overhead, False), (LIMIT - overhead, True)):
            with self.subTest(extra=extra):
                self.logs = support.LogCapture()
                logjson.set_stream(self.logs)
                log_event("info", "x", text="a" * extra)
                self.assertEqual("log_truncated" in self.only_line()[1], truncated)


class DeliveryLineTests(support.BusTestCase):
    """The whole stack with oversized text and response bodies."""

    def assert_all_lines_fit(self):
        for line in self.logs.text().split("\n"):
            self.assertLess(len(line.encode("utf-8")), LIMIT)
        self.assert_no_secrets()

    def test_failed_and_gave_up_with_big_text_and_body(self):
        body = json.dumps({"ok": False, "description": CJK * 6000}, ensure_ascii=False)
        base = support.canned_server(self, 500, body.encode("utf-8"))
        outputs = {"telegram": self.telegram_settings(api_base=base)}
        app = self.start_app(outputs=outputs, delays=[0.05])
        message_id = self.submit(app, "big", text=(EMOJI + CJK) * 2000)
        self.wait_event("message_done", id=message_id)
        self.assert_all_lines_fit()
        for event, extra in (
            ("delivery_failed", {}),
            ("delivery_gave_up", {"reason": "retries_exhausted"}),
        ):
            record = self.wait_event(event, id=message_id, output="telegram", **extra)
            self.assertEqual(record["error_class"], "server")
            self.assertIs(record["log_truncated"], True)
            self.assertIs(record["request"]["payload_text_truncated_in_log"], True)

    def test_internal_error_with_a_huge_message(self):
        app = self.start_app(delays=[30])
        output = app.cfg.outputs["fake"]
        boom = RuntimeError(EMOJI * 20000 + support.FAKE_SECRET)
        with mock.patch.object(output, "send", side_effect=boom):
            message_id = self.submit(app)
            record = self.wait_event("internal_error", id=message_id)
        self.assertEqual(record["output"], "fake")
        self.assertIn("<redacted>", record["traceback"])
        self.assert_all_lines_fit()


if __name__ == "__main__":
    unittest.main()
