"""One message, several outputs: independent state, retries and outcomes."""

import unittest

import support

from fake_output import FakeOutput
from xterm_msgbus.config import ConfigError
from xterm_msgbus.outputs import OUTPUT_TYPES


class FanoutTests(support.BusTestCase):
    def outputs(self, script=()):
        return {
            "telegram": self.telegram_settings(),
            "fake": support.fake_settings(script=list(script)),
        }

    def app(self, script=(), delays=(0.1,) * 5, outputs=None):
        return self.start_app(outputs=outputs or self.outputs(script), delays=delays)

    def test_retries_on_one_output_only(self):
        app = self.app(["server", "timeout"])
        status, _, body = self.post(app, {"subject": "S", "severity": "info"})
        self.assertEqual((status, body["outputs"]), (202, ["telegram", "fake"]))
        done = self.wait_event("message_done", id=body["id"])
        self.assertEqual(done["outcome"], "delivered")
        self.assertEqual(done["outputs"], {"telegram": "delivered", "fake": "delivered"})
        self.assertEqual(done["level"], "info")
        self.assertIsNone(done["dead_letter"])
        self.assertEqual(len(self.mock.requests), 1)
        self.assertEqual([a for _, a in app.cfg.outputs["fake"].calls], [1, 2, 3])
        self.assertEqual(self.files("pending") + self.files("failed"), [])
        self.assertEqual(len(self.logs.events("message_done")), 1)

    def test_partial_delivery(self):
        app = self.app(["permanent"])
        message_id = self.submit(app)
        done = self.wait_event("message_done", id=message_id)
        self.assertEqual((done["outcome"], done["level"]), ("partial", "error"))
        self.assertEqual(done["dead_letter"], f"failed/{message_id}.json")
        self.assertEqual(len(self.mock.requests), 1)
        deliveries = self.read_spool("failed", message_id)["deliveries"]
        self.assertEqual(deliveries["telegram"]["state"], "delivered")
        self.assertEqual(deliveries["telegram"]["remote_id"], "1")
        self.assertEqual(deliveries["fake"]["state"], "failed")
        self.assertEqual(self.files("pending"), [])

    def test_removed_output(self):
        first = self.app(["server"], delays=[900])
        message_id = self.submit(first)
        self.wait_event("delivery_failed", id=message_id, output="fake")
        self.wait_event("delivered", id=message_id, output="telegram")
        pending = self.read_spool("pending", message_id)["deliveries"]
        self.assertEqual(pending["telegram"]["state"], "delivered")
        self.assertEqual(pending["fake"]["state"], "pending")
        first.stop()

        self.app(outputs={"telegram": self.telegram_settings()}, delays=[900])
        gave_up = self.wait_event("delivery_gave_up", id=message_id, output="fake")
        self.assertEqual(gave_up["reason"], "output_removed")
        self.assertEqual(gave_up["error"], "output not configured")
        done = self.wait_event("message_done", id=message_id)
        self.assertEqual(done["outcome"], "partial")
        self.assertEqual(len(self.mock.requests), 1)
        entry = self.read_spool("failed", message_id)["deliveries"]["fake"]
        self.assertEqual(
            (entry["state"], entry["last_error"]), ("failed", "output not configured")
        )

    def test_removed_output_while_another_is_still_pending(self):
        message_id = self.seed(
            self.make_record(outputs=("telegram", "fake"), attempts=1, due_in=0.5)
        )
        app = self.app(outputs={"telegram": self.telegram_settings()})
        self.assertEqual(
            self.read_spool("pending", message_id)["deliveries"]["fake"]["state"], "failed"
        )
        self.assertEqual(self.wait_event("message_done", id=message_id)["outcome"], "partial")
        self.assertEqual(app.cfg.outputs.keys(), {"telegram"})

    def test_added_output_does_not_get_old_messages(self):
        message_id = self.seed(self.make_record(outputs=("telegram",)))
        app = self.app()
        done = self.wait_event("message_done", id=message_id)
        self.assertEqual(done["outputs"], {"telegram": "delivered"})
        self.assertEqual(app.cfg.outputs["fake"].calls, [])

    def test_captured_logs_hold_no_secret(self):
        app = self.app(["server", "permanent"])
        self.mock.set_mode("500")
        message_id = self.submit(app, text="body")
        self.wait_event("delivery_gave_up", id=message_id, output="fake")
        self.mock.set_mode("400")
        self.wait_event("message_done", id=message_id)
        support.http_request(app.port, "POST", "/notify", "{}", {"Authorization": "Bearer no"})
        self.wait_event("auth_failed")
        for event in ("startup", "queued", "delivery_failed", "delivery_gave_up"):
            self.assertTrue(self.logs.events(event), event)
        self.assert_no_secrets()
        self.assertIn("/bot<redacted>/sendMessage", self.logs.text())

    def assert_config_error(self, outputs, *expected):
        with self.assertRaises(ConfigError) as caught:
            self.make_config(outputs=outputs)
        for text in expected:
            self.assertIn(text, str(caught.exception))
        for secret in support.SECRETS:
            self.assertNotIn(secret, str(caught.exception))

    def test_unknown_type_lists_known_types(self):
        self.assert_config_error(
            {"x": {"type": "carrier-pigeon"}}, "outputs.x.type", "known types: fake, telegram"
        )
        self.assert_config_error({"x": {"secret": "s"}}, "outputs.x.type", "known types")

    def test_unknown_key(self):
        settings = self.telegram_settings(bot_tokn=support.BOT_TOKEN)
        self.assert_config_error({"telegram": settings}, "outputs.telegram.bot_tokn")

    def test_no_enabled_output(self):
        self.assert_config_error({}, "outputs")
        self.assert_config_error(
            {"fake": support.fake_settings(enabled=False)}, "outputs", "enabled"
        )

    def test_bad_names(self):
        for name in ("Bad", "-x", "a" * 33):
            with self.subTest(name=name):
                self.assert_config_error({name: support.fake_settings()}, f"outputs.{name}")
        self.make_config(outputs={"a" * 32: support.fake_settings()})
        self.make_config(outputs={"0_a-b": support.fake_settings()})

    def test_fake_type_needs_registration(self):
        outputs = {"fake": support.fake_settings()}
        self.assertIsInstance(self.make_config(outputs=outputs).outputs["fake"], FakeOutput)
        del OUTPUT_TYPES["fake"]
        self.assert_config_error(outputs, "outputs.fake.type", "known types: telegram")


if __name__ == "__main__":
    unittest.main()
