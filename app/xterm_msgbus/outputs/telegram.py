"""Telegram Bot API output: formatting, delivery and error parsing."""

import html
import json
import math
import urllib.parse
from datetime import datetime

from ..model import Notification, normalize_severity
from .base import Delivered, DeliveryError, Exchange, Output
from .httpjson import classify_status, post_json

EMOJI = {
    "info": "\U0001F7E2",
    "warning": "\U0001F7E1",
    "critical": "\U0001F534",
}
LIMIT = 4096  # UTF-16 units, counted after entities are parsed
SUFFIX = "\n… [truncated]"
DEFAULT_API_BASE = "https://api.telegram.org"


def esc(s: str) -> str:
    return html.escape(s, quote=False)


def u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _cut_u16(s: str, units: int) -> str:
    """Longest prefix of s within `units` UTF-16 units, never splitting a pair."""
    # Decoding with "ignore" drops a trailing half of a surrogate pair.
    return s.encode("utf-16-le")[: units * 2].decode("utf-16-le", "ignore")


def format_message(
    subject: str, severity: str, text: str, delayed_since: datetime | None = None
) -> str:
    emoji = EMOJI[normalize_severity(severity)]
    footer = ""
    if delayed_since is not None:
        footer = f"Delayed: submitted {delayed_since:%Y-%m-%d %H:%M:%S} UTC"

    message = f"{emoji} <b>{esc(subject)}</b>"
    if text.strip():
        visible_footer = "\n\n" + footer if footer else ""
        budget = LIMIT - u16(f"{emoji} {subject}") - 1 - u16(visible_footer)
        if u16(text) > budget:
            # Cut the raw text first, so an HTML entity can never be split.
            text = _cut_u16(text, budget - u16(SUFFIX)) + SUFFIX
        message += "\n" + esc(text)
    if footer:
        message += f"\n\n<i>{footer}</i>"
    return message


def _parse_body(body: str) -> dict:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _retry_after(data: dict) -> float | None:
    parameters = data.get("parameters")
    if not isinstance(parameters, dict):
        return None
    value = parameters.get("retry_after")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


class TelegramOutput(Output):
    type_name = "telegram"

    def __init__(self, name: str, settings: dict) -> None:
        super().__init__(name, settings)
        self.reject_unknown(settings, ("bot_token", "chat_id", "api_base"))
        self._token = self._check_token(settings.get("bot_token"))
        self.chat_id = self._check_chat_id(settings.get("chat_id"))
        self.api_base = self._check_api_base(settings.get("api_base", DEFAULT_API_BASE))

    def _check_token(self, token) -> str:
        if token is None:
            raise self.config_error("bot_token", "is required")
        if not isinstance(token, str) or not token:
            raise self.config_error("bot_token", "must be a non-empty string")
        if token == "CHANGE_ME":
            raise self.config_error("bot_token", "is still the placeholder")
        printable = token.isascii() and token.isprintable()
        if not printable or any(c in token for c in " /?#"):
            raise self.config_error("bot_token", "contains characters a bot token cannot have")
        return token

    def _check_chat_id(self, chat_id):
        if chat_id is None:
            raise self.config_error("chat_id", "is required")
        if isinstance(chat_id, bool) or not isinstance(chat_id, (str, int)) or chat_id == "":
            raise self.config_error("chat_id", "must be a string or an integer")
        if chat_id == "CHANGE_ME":
            raise self.config_error("chat_id", "is still the placeholder")
        return chat_id

    def _check_api_base(self, api_base) -> str:
        reason = "must be an http(s) URL"
        if not isinstance(api_base, str) or any(c.isspace() for c in api_base):
            raise self.config_error("api_base", reason)
        api_base = api_base.rstrip("/")
        try:
            parts = urllib.parse.urlsplit(api_base)
            parts.port  # raises ValueError on a bad port
        except ValueError:
            raise self.config_error("api_base", reason) from None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise self.config_error("api_base", reason)
        return api_base

    def secrets(self) -> list[str]:
        return [self._token]

    def _payload(self, n: Notification, attempt: int) -> dict:
        delayed_since = n.created_at if attempt >= 2 else None
        payload = {
            "chat_id": self.chat_id,
            "text": format_message(n.subject, n.severity, n.text, delayed_since),
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if n.silent:
            payload["disable_notification"] = True
        return payload

    def send(self, n: Notification, attempt: int) -> Delivered:
        exchange = None
        try:
            payload = self._payload(n, attempt)
            headers = {"Content-Type": "application/json"}
            exchange = Exchange(
                "POST", f"{self.api_base}/bot<redacted>/sendMessage", headers, payload
            )
            try:
                status, body = post_json(
                    f"{self.api_base}/bot{self._token}/sendMessage",
                    payload,
                    self.timeout_seconds,
                    headers,
                )
            except DeliveryError as error:
                error.exchange = exchange
                raise
            exchange.response_status = status
            exchange.response_body = body
            return self._result(status, _parse_body(body), exchange)
        except DeliveryError:
            raise
        except Exception as error:
            # The exception text may contain the real URL: report the type only.
            raise DeliveryError(
                "server", f"unexpected error: {type(error).__name__}", exchange
            ) from None

    def _result(self, status: int, data: dict, exchange: Exchange) -> Delivered:
        error_class = classify_status(status)
        if error_class is None and data.get("ok") is True:
            result = data.get("result")
            message_id = result.get("message_id") if isinstance(result, dict) else None
            return Delivered(None if message_id is None else str(message_id), exchange)

        description = data.get("description")
        if not isinstance(description, str):
            description = "unparseable or ok:false response" if error_class is None else ""
        message = f"HTTP {status}: {description}" if description else f"HTTP {status}"
        raise DeliveryError(error_class or "server", message, exchange, _retry_after(data))
