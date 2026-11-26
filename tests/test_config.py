import contextlib
import io
import os
import re
import tempfile
import tomllib
import unittest
from unittest import mock

import support

from xterm_msgbus.__main__ import main
from xterm_msgbus.config import ConfigError, load_config
from xterm_msgbus.outputs import build_outputs

FIXTURES = support.ROOT / "tests" / "fixtures"
EXAMPLE = support.ROOT / "config.example.toml"
VALUE = "SENSITIVE-VALUE"
# The strict pattern deploy.sh uses to extract the password.
DEPLOY_PASSWORD_RE = r'^[ \t]*api_password[ \t]*=[ \t]*"([^"\\]*)"[ \t]*$'


class ConfigTests(support.BusTestCase):
    def sections(self):
        return {
            "server": {"api_password": support.PASSWORD},
            "outputs.fake": support.fake_settings(),
        }

    def load(self, sections):
        path = self.tmp / "c.toml"
        path.write_text(support.toml_text(sections), encoding="utf-8")
        return load_config(str(path))

    def assert_rejected(self, sections, expected_prefix):
        with self.assertRaises(ConfigError) as caught:
            self.load(sections)
        message = str(caught.exception)
        self.assertTrue(message.startswith(expected_prefix), message)
        self.assertNotIn("\n", message)
        self.assertNotIn(VALUE, message)
        return message

    def test_defaults(self):
        cfg = self.load(self.sections())
        self.assertEqual((cfg.listen_host, cfg.listen_port), ("0.0.0.0", 8080))
        self.assertEqual(cfg.spool_dir, "/var/spool/xterm-msgbus")
        self.assertEqual((cfg.max_pending, cfg.failed_retention_days), (1000, 30))
        self.assertEqual(cfg.retry_delays_seconds, (60, 120, 240, 480, 900))
        self.assertEqual(cfg.log_level, "info")
        self.assertEqual(list(cfg.outputs), ["fake"])
        self.assertEqual(cfg.outputs["fake"].timeout_seconds, 10)
        self.assertEqual(cfg.secrets(), [support.PASSWORD, support.FAKE_SECRET])
        self.assertNotIn(support.PASSWORD, repr(cfg))

    def test_bad_values_name_the_key_only(self):
        cases = [
            ("server", "api_password", VALUE[:15], "server.api_password"),
            ("server", "api_password", "CHANGE_ME", "server.api_password"),
            ("server", "api_password", 1234567890123456, "server.api_password"),
            ("server", "listen_host", "", "server.listen_host"),
            ("server", "listen_port", 70000, "server.listen_port"),
            ("server", "listen_port", True, "server.listen_port"),
            ("spool", "dir", 5, "spool.dir"),
            ("spool", "max_pending", 0, "spool.max_pending"),
            ("spool", "failed_retention_days", "30", "spool.failed_retention_days"),
            ("delivery", "retry_delays_seconds", [], "delivery.retry_delays_seconds"),
            ("delivery", "retry_delays_seconds", [1] * 11, "delivery.retry_delays_seconds"),
            ("delivery", "retry_delays_seconds", [1, 0], "delivery.retry_delays_seconds"),
            ("delivery", "retry_delays_seconds", [True], "delivery.retry_delays_seconds"),
            ("delivery", "retry_delays_seconds", 60, "delivery.retry_delays_seconds"),
            ("log", "level", VALUE, "log.level"),
            ("outputs.fake", "timeout_seconds", 0, "outputs.fake.timeout_seconds"),
            ("outputs.fake", "enabled", "yes", "outputs.fake.enabled"),
        ]
        for table, key, value, expected in cases:
            with self.subTest(key=expected, value=value):
                sections = self.sections()
                sections.setdefault(table, {})[key] = value
                self.assert_rejected(sections, expected)

    def test_missing_password(self):
        sections = self.sections()
        del sections["server"]["api_password"]
        self.assert_rejected(sections, "server.api_password: is required")

    def test_float_retry_delays(self):
        sections = self.sections()
        sections["delivery"] = {"retry_delays_seconds": [0.5, 2]}
        self.assertEqual(self.load(sections).retry_delays_seconds, (0.5, 2))

    def telegram(self, **settings):
        sections = {"server": {"api_password": support.PASSWORD}}
        sections["outputs.telegram"] = {
            "type": "telegram",
            "bot_token": support.BOT_TOKEN,
            "chat_id": "1",
            "api_base": "http://127.0.0.1:9",
            **settings,
        }
        return sections

    def test_telegram_settings(self):
        cases = {
            "bot_token": ["CHANGE_ME", "", 5, f"{VALUE} with space", f"{VALUE}/x"],
            "chat_id": ["CHANGE_ME", "", True, 1.5],
            "api_base": [f"ftp://{VALUE}", VALUE, "http://", "http://h:notaport", 3],
        }
        for key, values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assert_rejected(self.telegram(**{key: value}), f"outputs.telegram.{key}")
        for key in ("bot_token", "chat_id"):
            sections = self.telegram()
            del sections["outputs.telegram"][key]
            self.assert_rejected(sections, f"outputs.telegram.{key}: is required")

    def test_default_api_base(self):
        # Only builds the object; nothing is sent anywhere.
        output = build_outputs(
            {"telegram": {"type": "telegram", "bot_token": "1:a", "chat_id": 5}}
        )["telegram"]
        self.assertEqual(output.api_base, "https://api.telegram.org")

    def test_legacy_table_is_not_enough(self):
        sections = {
            "server": {"api_password": support.PASSWORD},
            "telegram": {"bot_token": support.BOT_TOKEN, "chat_id": "1"},
        }
        self.assert_rejected(sections, "outputs:")

    def test_outputs_keep_config_order_and_skip_disabled(self):
        sections = self.sections()
        sections["outputs.zeta"] = support.fake_settings()
        sections["outputs.alpha"] = support.fake_settings()
        sections["outputs.off"] = {"type": "fake", "enabled": False}
        self.assertEqual(list(self.load(sections).outputs), ["fake", "zeta", "alpha"])

    def test_file_problems(self):
        with self.assertRaises(ConfigError) as caught:
            load_config(str(self.tmp / "absent.toml"))
        self.assertIn("cannot read", str(caught.exception))
        path = self.tmp / "broken.toml"
        path.write_text(f'[server]\napi_password = "{VALUE}\n', encoding="utf-8")
        with self.assertRaises(ConfigError) as caught:
            load_config(str(path))
        self.assertIn("invalid TOML (at line 2", str(caught.exception))
        self.assertNotIn(VALUE, str(caught.exception))

    def run_main(self, argv):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(argv)
        return code, stderr.getvalue()

    def test_main_prints_one_line_and_exits_1(self):
        path = self.tmp / "c.toml"
        sections = self.sections()
        sections["server"]["api_password"] = VALUE[:15]
        path.write_text(support.toml_text(sections), encoding="utf-8")
        code, stderr = self.run_main(["--config", str(path)])
        self.assertEqual(code, 1)
        self.assertEqual(stderr.count("\n"), 1)
        self.assertIn("server.api_password", stderr)
        self.assertNotIn(VALUE[:15], stderr)

    def test_config_path_precedence(self):
        env_path, flag_path = str(self.tmp / "from-env"), str(self.tmp / "from-flag")
        with mock.patch.dict(os.environ, {"MSGBUS_CONFIG": env_path}):
            self.assertIn(flag_path, self.run_main(["--config", flag_path])[1])
            self.assertIn(env_path, self.run_main([])[1])
        with mock.patch.dict(os.environ):
            os.environ.pop("MSGBUS_CONFIG", None)
            with mock.patch("xterm_msgbus.__main__.load_config") as load:
                load.side_effect = ConfigError("stop here")
                self.run_main([])
            load.assert_called_once_with("/etc/xterm-msgbus/config.toml")


class ShippedFileTests(unittest.TestCase):
    def test_no_test_config_targets_the_real_api(self):
        fixtures = list(FIXTURES.glob("*.toml"))
        self.assertTrue(fixtures)
        for path in fixtures:
            self.assertNotIn("api.telegram.org", path.read_text(encoding="utf-8"))
            with path.open("rb") as handle:
                outputs = tomllib.load(handle)["outputs"]
            for table in outputs.values():
                if table["type"] == "telegram":
                    self.assertTrue(table["api_base"].startswith("http://127.0.0.1:"), path)

    def test_fixture_is_valid(self):
        path = FIXTURES / "test-config.toml"
        cfg = load_config(str(path))
        self.assertEqual(cfg.retry_delays_seconds, (2, 2, 2, 2, 2))
        self.assertEqual(cfg.listen_port, 8080)
        self.assertEqual(cfg.spool_dir, "/var/spool/xterm-msgbus")
        self.assertEqual(cfg.outputs["telegram"].api_base, "http://127.0.0.1:18081")
        self.assertEqual(path.stat().st_mode & 0o044, 0o044)  # readable in the container
        text = path.read_text(encoding="utf-8")
        self.assertEqual(re.findall(DEPLOY_PASSWORD_RE, text, re.M), [cfg.api_password])

    def test_example_needs_editing_then_loads(self):
        text = EXAMPLE.read_text(encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(str(EXAMPLE))
        self.assertEqual(re.findall(DEPLOY_PASSWORD_RE, text, re.M), ["CHANGE_ME"])
        # deploy.sh refuses a config containing the placeholder anywhere, so it
        # may only appear as the three values to be replaced.
        lines = [line for line in text.splitlines() if "CHANGE_ME" in line]
        self.assertEqual(
            lines,
            ['api_password = "CHANGE_ME"', 'bot_token = "CHANGE_ME"', 'chat_id = "CHANGE_ME"'],
        )
        filled = text.replace(
            'api_password = "CHANGE_ME"', f'api_password = "{support.PASSWORD}"'
        ).replace('bot_token = "CHANGE_ME"', f'bot_token = "{support.BOT_TOKEN}"')
        filled = filled.replace('chat_id = "CHANGE_ME"', 'chat_id = "1"')
        filled = filled.replace(
            '# api_base = "https://api.telegram.org"', 'api_base = "http://127.0.0.1:9"'
        )
        with tempfile.NamedTemporaryFile("w", suffix=".toml", encoding="utf-8") as handle:
            handle.write(filled)
            handle.flush()
            self.assertEqual(list(load_config(handle.name).outputs), ["telegram"])


if __name__ == "__main__":
    unittest.main()
