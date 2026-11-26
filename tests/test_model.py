import dataclasses
import unittest
from datetime import datetime, timedelta, timezone

import support  # noqa: F401  (makes app/ importable)

from xterm_msgbus.model import (
    SEVERITIES,
    Notification,
    format_ts,
    new_id,
    normalize_severity,
    parse_ts,
)


class SeverityTests(unittest.TestCase):
    def test_aliases_case_insensitive(self):
        table = {
            "info": ("info", "ok", "success", "INFO", "Ok"),
            "warning": ("warning", "warn", "WARN"),
            "critical": ("critical", "error", "crit", "CRIT", "Error"),
        }
        self.assertEqual(tuple(table), SEVERITIES)
        for canonical, aliases in table.items():
            for alias in aliases:
                self.assertEqual(normalize_severity(alias), canonical, alias)

    def test_rejects_everything_else(self):
        # "\u0130NFO" would turn into something else when lower-cased.
        for value in ("", "debug", " info", "info ", "\u0130NFO", None, 1, ["info"]):
            with self.assertRaises(ValueError, msg=repr(value)) as caught:
                normalize_severity(value)
            self.assertIn("warning", str(caught.exception))


class IdAndTimeTests(unittest.TestCase):
    def test_new_id_uses_utc(self):
        local = datetime(2026, 11, 26, 11, 15, 2, tzinfo=timezone(timedelta(hours=1)))
        message_id = new_id(local)
        self.assertRegex(message_id, r"^20261126T101502Z-[0-9a-f]{8}$")
        self.assertNotEqual(message_id, new_id(local))

    def test_timestamps_round_trip(self):
        moment = datetime(2026, 11, 26, 10, 15, 2, 123000, tzinfo=timezone.utc)
        self.assertEqual(format_ts(moment), "2026-11-26T10:15:02Z")
        self.assertEqual(format_ts(moment, "milliseconds"), "2026-11-26T10:15:02.123Z")
        self.assertEqual(parse_ts("2026-11-26T10:15:02.123Z"), moment)
        self.assertEqual(parse_ts("2026-11-26T10:15:02Z"), moment.replace(microsecond=0))
        for bad in ("yesterday", "2026-11-26T10:15:02", None):
            with self.assertRaises(ValueError):
                parse_ts(bad)

    def test_notification_is_frozen(self):
        n = Notification("x", datetime.now(timezone.utc), "s", "info", "", False)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            n.subject = "other"


if __name__ == "__main__":
    unittest.main()
