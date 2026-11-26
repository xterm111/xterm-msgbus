"""Output-neutral data model."""

import secrets
from dataclasses import dataclass
from datetime import datetime, timezone

SEVERITIES = ("info", "warning", "critical")

_SEVERITY_ALIASES = {
    "info": "info",
    "ok": "info",
    "success": "info",
    "warning": "warning",
    "warn": "warning",
    "critical": "critical",
    "error": "critical",
    "crit": "critical",
}

ACCEPTED_SEVERITIES = tuple(_SEVERITY_ALIASES)


def normalize_severity(s: str) -> str:
    """Map a severity or one of its aliases to the canonical name."""
    # isascii() keeps non-ASCII look-alikes from being lower-cased into a match.
    if isinstance(s, str) and s.isascii():
        canonical = _SEVERITY_ALIASES.get(s.lower())
        if canonical is not None:
            return canonical
    raise ValueError("severity must be one of: " + ", ".join(ACCEPTED_SEVERITIES))


def new_id(now: datetime) -> str:
    """Return a correlation id: YYYYMMDDTHHMMSSZ-<8 hex>."""
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return stamp + "-" + secrets.token_hex(4)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def format_ts(moment: datetime, timespec: str = "seconds") -> str:
    """ISO 8601 in UTC with a trailing Z."""
    text = moment.astimezone(timezone.utc).isoformat(timespec=timespec)
    return text.replace("+00:00", "Z")


def parse_ts(value: str) -> datetime:
    """Parse a timestamp written by format_ts(). Raises ValueError."""
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("timestamp must carry a time zone")
    return moment.astimezone(timezone.utc)


@dataclass(frozen=True)
class Notification:
    id: str
    created_at: datetime  # tz-aware UTC
    subject: str  # sanitized (stripped, CR/LF -> space), NOT escaped
    severity: str  # canonical
    text: str  # raw, NOT escaped
    silent: bool
