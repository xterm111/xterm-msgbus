"""Core delivery behaviour, tested with the fake output alone."""

import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import support

from xterm_msgbus import logjson, worker
from xterm_msgbus.model import parse_ts
from xterm_msgbus.outputs.base import Exchange
from xterm_msgbus.worker import next_attempt_time

DELAYS = [60, 120, 240, 480, 900]
NOW = datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc)


class ScheduleTests(unittest.TestCase):
    def test_default_delays(self):
        moment, attempts = NOW, 1
        offsets = []
        while (due := next_attempt_time(moment, attempts, DELAYS)) is not None:
            offsets.append((due - NOW).total_seconds())
            moment, attempts = due, attempts + 1
        self.assertEqual(offsets, [60, 180, 420, 900, 1800])
        self.assertEqual(attempts, 6)  # one attempt plus five retries
        self.assertEqual(sum(DELAYS), 1800)
        self.assertIsNone(next_attempt_time(NOW, 6, DELAYS))
        self.assertIsNone(next_attempt_time(NOW, 9, DELAYS))

    def test_retry_after_takes_the_later_time(self):
        later = next_attempt_time(NOW, 1, DELAYS, retry_after=300)
        self.assertEqual(later, NOW + timedelta(seconds=300))
        sooner = next_attempt_time(NOW, 1, DELAYS, retry_after=5)
        self.assertEqual(sooner, NOW + timedelta(seconds=60))
        self.assertIsNone(next_attempt_time(NOW, 6, DELAYS, retry_after=5))
        # An absurd value must not overflow.
        capped = next_attempt_time(NOW, 1, DELAYS, retry_after=1e300)
        self.assertEqual(capped, NOW + timedelta(days=7))


class LogShapeTests(unittest.TestCase):
    def setUp(self):
        logjson.configure("info", ["TOPSECRETTOKEN"])
        self.addCleanup(logjson.configure)

    def test_no_exchange(self):
        self.assertEqual(worker._exchange_fields(None), {"request": None, "response": None})

    def test_caps_never_expose_part_of_a_secret(self):
        exchange = Exchange("POST", "u", {}, {"text": "a" * 7995 + "TOPSECRETTOKEN"})
        exchange.response_status = 500
        exchange.response_body = "b" * 3995 + "TOPSECRETTOKEN" + "c" * 1000
        fields = worker._exchange_fields(exchange)
        self.assertEqual(len(fields["response"]["body"]), 4000)
        self.assertEqual(len(fields["request"]["payload"]["text"]), 8000)
        self.assertTrue(fields["request"]["payload_text_truncated_in_log"])
        self.assertNotIn("TOPS", str(fields))
        self.assertEqual(len(exchange.payload["text"]), 7995 + 14)  # original untouched

    def test_short_payload_has_no_marker(self):
        exchange = Exchange("POST", "u", {}, {"text": "a" * 8000})
        self.assertNotIn(
            "payload_text_truncated_in_log", worker._exchange_fields(exchange)["request"]
        )


class WorkerTests(support.BusTestCase):
    def app(self, script=(), delays=(0.1,) * 5, **settings):
        outputs = {"fake": support.fake_settings(script=list(script), **settings)}
        return self.start_app(outputs=outputs, delays=delays)

    def calls(self, app):
        return app.cfg.outputs["fake"].calls

    def attempts(self, app):
        return [attempt for _, attempt in self.calls(app)]

    def test_first_attempt_success(self):
        app = self.app()
        message_id = self.submit(app, "Hello", "warn", text="body", silent=True)
        done = self.wait_event("message_done", id=message_id)
        self.assertEqual(done["outcome"], "delivered")
        self.assertEqual(done["outputs"], {"fake": "delivered"})
        self.assertIsNone(done["dead_letter"])
        self.assertEqual(done["level"], "info")
        delivered = self.wait_event("delivered", id=message_id)
        self.assertEqual(delivered["attempt"], 1)
        self.assertEqual(delivered["message_id"], "fake-1")
        self.assertEqual((delivered["output"], delivered["output_type"]), ("fake", "fake"))
        self.assertGreaterEqual(delivered["delay_seconds"], 0)
        note, attempt = self.calls(app)[0]
        self.assertEqual(
            (note.id, note.subject, note.severity, note.text, note.silent, attempt),
            (message_id, "Hello", "warning", "body", True, 1),
        )
        self.assertEqual(note.created_at.utcoffset(), timedelta(0))
        self.assertEqual(self.files("pending") + self.files("failed"), [])

    def test_delivery_on_attempt_three(self):
        app = self.app(["server", "network"], delays=[0.2] * 5)
        started = time.monotonic()
        message_id = self.submit(app)
        self.assertEqual(self.wait_event("delivered", id=message_id)["attempt"], 3)
        self.assertGreaterEqual(time.monotonic() - started, 0.35)
        self.assertEqual(self.attempts(app), [1, 2, 3])
        failures = self.logs.events("delivery_failed", id=message_id)
        self.assertEqual([f["attempt"] for f in failures], [1, 2])
        self.assertEqual([f["error_class"] for f in failures], ["server", "network"])
        self.assertEqual(self.files("pending") + self.files("failed"), [])

    def test_failure_log_details_and_spool_state(self):
        app = self.app(["server"], delays=[30] * 5)
        message_id = self.submit(app, text="the body")
        failed = self.wait_event("delivery_failed", id=message_id)
        self.assertEqual(failed["level"], "warning")
        self.assertEqual((failed["attempt"], failed["max_attempts"]), (1, 6))
        self.assertEqual((failed["output"], failed["output_type"]), ("fake", "fake"))
        self.assertIs(failed["will_retry"], True)
        self.assertEqual(failed["error"], "scripted server (token=<redacted>)")
        self.assertEqual(failed["request"]["method"], "POST")
        self.assertEqual(failed["request"]["url"], "fake://<redacted>/send")
        self.assertEqual(failed["request"]["headers"], {"Content-Type": "application/json"})
        self.assertEqual(failed["request"]["payload"]["text"], "the body")
        self.assertEqual(
            failed["response"], {"status": 500, "body": "fake reply for token=<redacted>"}
        )
        record = self.read_spool("pending", message_id)
        entry = record["deliveries"]["fake"]
        self.assertEqual((entry["state"], entry["attempts"]), ("pending", 1))
        self.assertEqual(entry["next_attempt_at"], failed["next_attempt_at"])
        self.assertEqual(entry["last_error"], "scripted server (token=<redacted>)")
        wait = parse_ts(entry["next_attempt_at"]) - parse_ts(failed["ts"])
        self.assertAlmostEqual(wait.total_seconds(), 30, delta=2)
        self.assert_no_secrets()

    def test_no_response_logs_null(self):
        app = self.app(["timeout"], delays=[30])
        failed = self.wait_event("delivery_failed", id=self.submit(app))
        self.assertIsNone(failed["response"])
        self.assertEqual(failed["error_class"], "timeout")

    def test_rate_limit_is_honoured(self):
        app = self.app(["rate_limited"], delays=[0.1], retry_after=60)
        failed = self.wait_event("delivery_failed", id=self.submit(app))
        wait = parse_ts(failed["next_attempt_at"]) - parse_ts(failed["ts"])
        self.assertGreater(wait.total_seconds(), 55)

    def test_permanent_gives_up_after_one_attempt(self):
        app = self.app(["permanent"])
        message_id = self.submit(app)
        done = self.wait_event("message_done", id=message_id)
        self.assertEqual((done["outcome"], done["level"]), ("failed", "error"))
        self.assertEqual(done["dead_letter"], f"failed/{message_id}.json")
        gave_up = self.wait_event("delivery_gave_up", id=message_id)
        self.assertEqual((gave_up["reason"], gave_up["attempt"]), ("permanent", 1))
        self.assertEqual((gave_up["level"], gave_up["will_retry"]), ("error", False))
        self.assertIsNone(gave_up["next_attempt_at"])
        self.assertNotIn("dead_letter", gave_up)
        self.assertEqual(self.logs.events("delivery_failed"), [])
        self.assertEqual(len(self.calls(app)), 1)
        self.assertEqual(self.files("pending"), [])
        entry = self.read_spool("failed", message_id)["deliveries"]["fake"]
        self.assertEqual((entry["state"], entry["attempts"]), ("failed", 1))
        self.assertIsNone(entry["next_attempt_at"])

    def test_exhaustion_after_six_attempts(self):
        app = self.app(["server"] * 10, delays=[0.05] * 5)
        message_id = self.submit(app)
        done = self.wait_event("message_done", id=message_id)
        self.assertEqual(done["outcome"], "failed")
        gave_up = self.wait_event("delivery_gave_up", id=message_id)
        self.assertEqual((gave_up["reason"], gave_up["attempt"]), ("retries_exhausted", 6))
        self.assertIsNotNone(gave_up["request"])
        self.assertIsNotNone(gave_up["response"])
        self.assertEqual(len(self.logs.events("delivery_failed")), 5)
        time.sleep(0.2)
        self.assertEqual(self.attempts(app), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.files("failed"), [f"{message_id}.json"])

    def test_backoff_does_not_block_newer_messages(self):
        app = self.app(["server"], delays=[30] * 5)
        first = self.submit(app, "A")
        self.wait_event("delivery_failed", id=first)
        second = self.submit(app, "B")
        self.wait_event("delivered", timeout=3, id=second)
        self.assertEqual(self.files("pending"), [f"{first}.json"])

    def test_restart_continues_the_attempt_count(self):
        message_id = self.seed(self.make_record(attempts=2, due_in=-3600))
        app = self.app()
        self.assertEqual(self.wait_event("delivered", id=message_id)["attempt"], 3)
        self.assertEqual(self.attempts(app), [3])
        self.assertEqual(self.logs.events("startup")[0]["pending_count"], 1)

    def test_restart_does_not_send_early(self):
        message_id = self.seed(self.make_record(attempts=1, due_in=0.8))
        started = time.monotonic()
        app = self.app()
        time.sleep(0.3)
        self.assertEqual(self.calls(app), [])
        self.wait_event("delivered", id=message_id)
        self.assertGreaterEqual(time.monotonic() - started, 0.6)

    def test_state_survives_a_restart(self):
        first = self.app(["server"], delays=[0.6] * 5)
        message_id = self.submit(first)
        self.wait_event("delivery_failed", id=message_id)
        first.stop()
        self.assertEqual(self.files("pending"), [f"{message_id}.json"])
        second = self.app(delays=[0.6] * 5)
        self.assertEqual(self.wait_event("delivered", id=message_id)["attempt"], 2)
        self.assertEqual(self.attempts(second), [2])

    def test_stop_is_quick_while_backing_off(self):
        app = self.app(["server"], delays=[900])
        self.wait_event("delivery_failed", id=self.submit(app))
        started = time.monotonic()
        app.stop()
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(app.worker._thread.is_alive())

    def test_finished_leftovers_are_finalized_at_startup(self):
        all_sent = self.make_record()
        all_sent["deliveries"]["fake"].update(
            state="delivered", attempts=1, next_attempt_at=None, remote_id="7"
        )
        given_up = self.make_record()
        given_up["deliveries"]["fake"].update(
            state="failed", attempts=6, next_attempt_at=None, last_error="boom"
        )
        self.seed(all_sent)
        self.seed(given_up)
        app = self.app()
        self.assertEqual(self.files("pending"), [])
        self.assertEqual(self.files("failed"), [f"{given_up['id']}.json"])
        self.assertEqual(self.calls(app), [])
        self.assertEqual(
            self.wait_event("message_done", id=all_sent["id"])["outcome"], "delivered"
        )
        startup = self.logs.events("startup")[0]
        self.assertEqual((startup["pending_count"], startup["failed_count"]), (0, 1))

    def test_corrupt_file_and_tmp_leftovers_at_startup(self):
        self.seed(self.make_record(deliveries={}))
        (self.spool_dir / "tmp").mkdir()
        (self.spool_dir / "tmp" / "half.json").write_text("{")
        app = self.app()
        self.assertEqual(self.files("tmp"), [])
        self.assertEqual(self.files("pending"), [])
        self.assertEqual(len(self.files("corrupt")), 1)
        self.assertTrue(self.logs.events("spool_corrupt"))
        self.assertEqual(self.calls(app), [])

    def test_unexpected_exception_is_retried(self):
        app = self.app(delays=[0.1] * 5)
        output = app.cfg.outputs["fake"]
        real_send = output.send

        def send(n, attempt):
            if attempt == 1:
                raise RuntimeError(f"bug mentioning {support.FAKE_SECRET}")
            return real_send(n, attempt)

        with mock.patch.object(output, "send", send):
            message_id = self.submit(app)
            self.assertEqual(self.wait_event("delivered", id=message_id)["attempt"], 2)
        failed = self.wait_event("delivery_failed", id=message_id)
        self.assertEqual(failed["error_class"], "server")
        self.assertIsNone(failed["request"])
        internal = self.wait_event("internal_error", id=message_id)
        self.assertIn("RuntimeError: bug mentioning <redacted>", internal["traceback"])
        self.assert_no_secrets()

    def test_spool_update_failure_does_not_lose_the_schedule(self):
        app = self.app(["server"])
        with mock.patch.object(app.spool, "update", side_effect=OSError(28, "No space left")):
            message_id = self.submit(app)
            self.assertEqual(self.wait_event("delivered", id=message_id)["attempt"], 2)
        self.assertTrue(self.logs.events("spool_error", operation="update"))
        self.assertEqual(self.files("pending"), [])

    def test_large_payload_is_capped_in_logs_only(self):
        app = self.app(["permanent"])
        message_id = self.submit(app, text="y" * 9000)
        self.wait_event("message_done", id=message_id)
        request = self.wait_event("delivery_gave_up", id=message_id)["request"]
        self.assertEqual(request["payload"]["text"], "y" * 8000)
        self.assertIs(request["payload_text_truncated_in_log"], True)
        self.assertEqual(self.read_spool("failed", message_id)["text"], "y" * 9000)

    def test_periodic_prune(self):
        with mock.patch.object(worker, "PRUNE_INTERVAL_SECONDS", 0.1):
            app = self.app()
            with mock.patch.object(app.spool, "prune") as prune:
                support.wait_for(lambda: prune.call_count >= 2, 3, "two prunes")
                prune.assert_called_with(30)
                app.stop()


if __name__ == "__main__":
    unittest.main()
