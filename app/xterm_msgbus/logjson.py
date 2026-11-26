"""JSON-lines logging on stdout with secret redaction."""

import html
import json
import sys
import threading

from .model import format_ts, utcnow

LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}
REDACTED = "<redacted>"
# containerd splits stdout lines over 16 KiB into partial lines, which would
# break matching on events, so every line stays below this many UTF-8 bytes.
MAX_LINE_BYTES = 16000
# Short identifying fields that are never shortened.
KEPT_KEYS = ("ts", "level", "event", "id", "output", "output_type", "error_class", "reason")

_lock = threading.Lock()
_threshold = LEVELS["info"]
_secrets: tuple[str, ...] = ()
_stream = None  # None means "whatever sys.stdout is at call time"


def configure(level: str = "info", secrets=()) -> None:
    """Set the minimum printed level and the strings that must never appear."""
    global _threshold, _secrets
    forms = set()
    for secret in secrets:
        if not secret:
            continue
        # As it is, and as it looks after HTML escaping in a message body.
        for form in (secret, html.escape(secret, quote=False)):
            forms.add(form)
            # The same again inside a serialized JSON string.
            forms.add(json.dumps(form, ensure_ascii=False)[1:-1])
    _threshold = LEVELS[level]
    # Longest first, so a secret that contains another one is removed whole.
    _secrets = tuple(sorted(forms, key=len, reverse=True))


def set_stream(stream) -> None:
    global _stream
    _stream = stream


def redact(text: str) -> str:
    for secret in _secrets:
        text = text.replace(secret, REDACTED)
    return text


def _serialize(record: dict) -> str:
    """One compact, redacted, encodable JSON line (without the newline)."""
    text = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
    line = redact(text)
    # Lone surrogates cannot be encoded; escape them instead of failing.
    return line.encode("utf-8", "backslashreplace").decode("utf-8")


def _fits(line: str) -> bool:
    return len(line.encode("utf-8")) < MAX_LINE_BYTES


def _redact_strings(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: _redact_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_strings(item) for item in value]
    return value


def _longest_string(value) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        value = value.values()
    elif not isinstance(value, list):
        return 0
    return max((_longest_string(item) for item in value), default=0)


def _cut(value, limit: int, cut_keys: set, key: str = ""):
    """A copy with every string held to `limit` characters, noting where."""
    if isinstance(value, str):
        if len(value) <= limit:
            return value
        cut_keys.add(key)
        if key.endswith("traceback"):
            # The exception type and message are at the end: keep both ends.
            tail = limit - limit // 2
            return value[: limit // 2] + "..." + value[len(value) - tail :]
        return value[:limit]
    if isinstance(value, dict):
        return {k: _cut(v, limit, cut_keys, f"{key}.{k}") for k, v in value.items()}
    if isinstance(value, list):
        return [_cut(item, limit, cut_keys, key) for item in value]
    return value


def _shortened(record: dict, limit: int) -> dict:
    cut_keys: set = set()
    result = {
        key: value if key in KEPT_KEYS else _cut(value, limit, cut_keys, key)
        for key, value in record.items()
    }
    result["log_truncated"] = True
    if any(key.startswith("request.payload") for key in cut_keys):
        result["request"]["payload_text_truncated_in_log"] = True
    return result


def _shrink(record: dict) -> str:
    """Shorten the longest strings until the line fits, keeping valid JSON."""
    # A plain copy (the caller's objects stay untouched), redacted before any
    # cut so that a cut can never leave part of a secret behind.
    data = json.loads(json.dumps(record, ensure_ascii=False, default=str))
    data = {
        key: value if key in KEPT_KEYS else _redact_strings(value)
        for key, value in data.items()
    }
    best = None
    low, high = 0, min(_longest_string(data), MAX_LINE_BYTES)
    while low <= high:
        middle = (low + high) // 2
        line = _serialize(_shortened(data, middle))
        if _fits(line):
            best, low = line, middle + 1
        else:
            high = middle - 1
    if best is None:  # too many fields for shortening to be enough
        minimal = {key: data[key] for key in KEPT_KEYS if key in data}
        minimal["log_truncated"] = True
        best = _serialize(minimal)
    return best


def log_event(level: str, event: str, **fields) -> None:
    if LEVELS[level] < _threshold:
        return
    record = {"ts": format_ts(utcnow(), "milliseconds"), "level": level, "event": event}
    message_id = fields.pop("id", None)
    if message_id is not None:
        record["id"] = message_id
    record.update(fields)
    line = _serialize(record)
    if not _fits(line):
        line = _shrink(record)
    with _lock:
        stream = _stream if _stream is not None else sys.stdout
        try:
            stream.write(line + "\n")
            stream.flush()
        except (OSError, ValueError):
            pass  # a broken stdout must never take the service down
