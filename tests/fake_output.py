"""A test-only output with scripted outcomes.

It lives outside app/ on purpose: registering it in OUTPUT_TYPES shows that a
new backend needs no core changes.
"""

import sys
import threading
from pathlib import Path

_APP_DIR = str(Path(__file__).resolve().parent.parent / "app")
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

from xterm_msgbus.outputs.base import (  # noqa: E402
    ERROR_CLASSES,
    Delivered,
    DeliveryError,
    Exchange,
    Output,
)

_STATUS = {"server": 500, "rate_limited": 429, "permanent": 400, "ok": 200}


class FakeOutput(Output):
    type_name = "fake"

    def __init__(self, name, settings):
        super().__init__(name, settings)
        self.reject_unknown(settings, ("secret", "script", "retry_after"))
        secret = settings.get("secret")
        if not isinstance(secret, str) or not secret:
            raise self.config_error("secret", "is required")
        script = settings.get("script", [])
        if not isinstance(script, list) or any(
            item != "ok" and item not in ERROR_CLASSES for item in script
        ):
            raise self.config_error("script", "must be a list of outcomes")
        self._secret = secret
        self.script = list(script)
        self.retry_after = settings.get("retry_after")
        self.calls = []  # (notification, attempt)
        self._lock = threading.Lock()

    def secrets(self):
        return [self._secret]

    def send(self, n, attempt):
        with self._lock:
            self.calls.append((n, attempt))
            outcome = self.script.pop(0) if self.script else "ok"
            number = len(self.calls)
        exchange = Exchange(
            "POST",
            "fake://<redacted>/send",
            {"Content-Type": "application/json"},
            {"subject": n.subject, "text": n.text},
        )
        exchange.response_status = _STATUS.get(outcome)
        if exchange.response_status is not None:
            # Echo the secret, as a careless remote service might.
            exchange.response_body = f"fake reply for token={self._secret}"
        if outcome == "ok":
            return Delivered(f"fake-{number}", exchange)
        retry_after = self.retry_after if outcome == "rate_limited" else None
        raise DeliveryError(
            outcome, f"scripted {outcome} (token={self._secret})", exchange, retry_after
        )
