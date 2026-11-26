"""Delivery thread and retry schedule."""

import heapq
import threading
import time
import traceback
from datetime import datetime, timedelta

from .logjson import log_event, redact
from .model import Notification, format_ts, parse_ts, utcnow
from .outputs.base import ERROR_CLASSES, DeliveryError, Exchange, Output
from .spool import CorruptRecord, Spool

PRUNE_INTERVAL_SECONDS = 3600
ERROR_BACKOFF_SECONDS = 60
MAX_RETRY_AFTER_SECONDS = 7 * 86400
LOG_BODY_CHARS = 4000
LOG_PAYLOAD_CHARS = 8000
MAX_LAST_ERROR_CHARS = 500
OUTPUT_REMOVED_ERROR = "output not configured"


def next_attempt_time(
    now: datetime,
    attempts_done: int,
    delays,
    retry_after: float | None = None,
) -> datetime | None:
    """When to try again after `attempts_done` failures; None when exhausted.

    retry_after is passed for rate limiting; the later of the two times wins.
    """
    if attempts_done > len(delays):
        return None
    wait = delays[max(attempts_done, 1) - 1]
    if retry_after is not None:
        wait = max(wait, min(retry_after, MAX_RETRY_AFTER_SECONDS))
    return now + timedelta(seconds=wait)


def _cap_strings(value, truncated: list):
    """Redact, then cap every string, so a cut can never expose half a secret."""
    if isinstance(value, str):
        value = redact(value)
        if len(value) > LOG_PAYLOAD_CHARS:
            truncated.append(True)
            return value[:LOG_PAYLOAD_CHARS]
        return value
    if isinstance(value, dict):
        return {key: _cap_strings(item, truncated) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_cap_strings(item, truncated) for item in value]
    return value


def _exchange_fields(exchange: Exchange | None) -> dict:
    if exchange is None:
        return {"request": None, "response": None}
    truncated: list = []
    request = {
        "method": exchange.method,
        "url": exchange.url,
        "headers": exchange.headers,
        "payload": _cap_strings(exchange.payload, truncated),
    }
    if truncated:
        request["payload_text_truncated_in_log"] = True
    response = None
    if exchange.response_status is not None:
        body = redact(exchange.response_body or "")[:LOG_BODY_CHARS]
        response = {"status": exchange.response_status, "body": body}
    return {"request": request, "response": response}


class Worker:
    """One thread delivering (message, output) pairs in due order.

    The disk file holds each message; only the small delivery states are kept
    in memory. After enqueue, this class is the only writer.
    """

    def __init__(
        self,
        spool: Spool,
        outputs: dict[str, Output],
        retry_delays,
        retention_days: float,
        stop_event: threading.Event | None = None,
    ):
        self.spool = spool
        self.outputs = outputs
        self.delays = tuple(retry_delays)
        self.max_attempts = 1 + len(self.delays)
        self.retention_days = retention_days
        self.stop_event = stop_event or threading.Event()
        self._condition = threading.Condition()
        self._heap: list = []  # (next_attempt_at, id, output_name)
        self._messages: dict[str, dict] = {}  # id -> deliveries table
        self._thread: threading.Thread | None = None

    # --- control -------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="delivery", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the thread to exit after the attempt that is in flight."""
        self.stop_event.set()
        with self._condition:
            self._condition.notify_all()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def submit(self, message_id: str, deliveries: dict) -> None:
        """Schedule the pending deliveries of a message and wake the thread."""
        with self._condition:
            self._messages[message_id] = deliveries
            for name, entry in deliveries.items():
                if entry["state"] == "pending":
                    due = parse_ts(entry["next_attempt_at"])
                    heapq.heappush(self._heap, (due, message_id, name))
            self._condition.notify_all()

    # --- restart recovery ----------------------------------------------

    def recover(self) -> None:
        """Load pending/ before the thread starts."""
        for record in self.spool.load_all():
            message_id, deliveries = record["id"], record["deliveries"]
            removed = [
                name
                for name, entry in deliveries.items()
                if entry["state"] == "pending" and name not in self.outputs
            ]
            for name in removed:
                deliveries[name].update(
                    state="failed", next_attempt_at=None, last_error=OUTPUT_REMOVED_ERROR
                )
            done = all(entry["state"] != "pending" for entry in deliveries.values())
            # A finished file left over from a crash is finalized right here.
            outcome = None
            if done:
                outcome = self._finalize(record)
            elif removed:
                self._save(record)
            for name in removed:
                log_event(
                    "error",
                    "delivery_gave_up",
                    id=message_id,
                    output=name,
                    output_type=None,
                    attempt=deliveries[name]["attempts"],
                    max_attempts=self.max_attempts,
                    error_class=None,
                    error=OUTPUT_REMOVED_ERROR,
                    will_retry=False,
                    next_attempt_at=None,
                    request=None,
                    response=None,
                    reason="output_removed",
                )
            if done:
                self._log_done(message_id, outcome)
            else:
                self.submit(message_id, deliveries)

    # --- the thread ----------------------------------------------------

    def _run(self) -> None:
        next_prune = time.monotonic() + PRUNE_INTERVAL_SECONDS
        while not self.stop_event.is_set():
            item = None
            try:
                if time.monotonic() >= next_prune:
                    next_prune = time.monotonic() + PRUNE_INTERVAL_SECONDS
                    self.spool.prune(self.retention_days)
                with self._condition:
                    if self.stop_event.is_set():
                        break
                    wait = max(next_prune - time.monotonic(), 0)
                    if self._heap:
                        until_due = (self._heap[0][0] - utcnow()).total_seconds()
                        if until_due <= 0:
                            item = heapq.heappop(self._heap)
                        wait = min(wait, max(until_due, 0))
                    if item is None:
                        self._condition.wait(wait)
                if item is not None:
                    self._attempt(item[1], item[2])
            except Exception:
                log_event("error", "internal_error", traceback=traceback.format_exc())
                if item is not None:
                    self._reschedule_later(item[1], item[2])
                else:
                    self.stop_event.wait(1)

    def _reschedule_later(self, message_id: str, name: str) -> None:
        with self._condition:
            entry = self._messages.get(message_id, {}).get(name)
            if entry is not None and entry["state"] == "pending":
                due = utcnow() + timedelta(seconds=ERROR_BACKOFF_SECONDS)
                heapq.heappush(self._heap, (due, message_id, name))

    def _attempt(self, message_id: str, name: str) -> None:
        deliveries = self._messages.get(message_id)
        if deliveries is None or deliveries[name]["state"] != "pending":
            return
        try:
            record = self.spool.load(message_id)
        except FileNotFoundError as error:
            log_event("error", "spool_error", id=message_id, operation="load", error=str(error))
            self._messages.pop(message_id, None)
            return
        except CorruptRecord as error:
            self.spool.quarantine(message_id, str(error))
            self._messages.pop(message_id, None)
            return
        except OSError as error:
            log_event("error", "spool_error", id=message_id, operation="load", error=str(error))
            self._reschedule_later(message_id, name)
            return

        record["deliveries"] = deliveries  # memory is authoritative
        entry = deliveries[name]
        output = self.outputs[name]
        attempt = entry["attempts"] + 1
        notification = Notification(
            id=message_id,
            created_at=parse_ts(record["created_at"]),
            subject=record["subject"],
            severity=record["severity"],
            text=record["text"],
            silent=record["silent"],
        )
        try:
            result = output.send(notification, attempt)
        except DeliveryError as error:
            self._failed(record, name, attempt, error)
        except Exception as error:
            log_event(
                "error",
                "internal_error",
                id=message_id,
                output=name,
                traceback=traceback.format_exc(),
            )
            failure = DeliveryError("server", f"unexpected error: {type(error).__name__}", None)
            self._failed(record, name, attempt, failure)
        else:
            self._succeeded(record, notification, name, attempt, result.remote_id)

    def _succeeded(self, record, notification, name, attempt, remote_id) -> None:
        delay = (utcnow() - notification.created_at).total_seconds()
        record["deliveries"][name].update(
            state="delivered",
            attempts=attempt,
            next_attempt_at=None,
            last_error=None,
            remote_id=None if remote_id is None else str(remote_id),
        )
        done, outcome = self._persist(record)
        log_event(
            "info",
            "delivered",
            id=record["id"],
            output=name,
            output_type=self.outputs[name].type_name,
            attempt=attempt,
            message_id=remote_id,
            delay_seconds=round(max(delay, 0.0), 3),
        )
        if done:
            self._log_done(record["id"], outcome)

    def _failed(self, record, name, attempt, error: DeliveryError) -> None:
        error_class = error.error_class if error.error_class in ERROR_CLASSES else "server"
        message = redact(str(error.message))[:MAX_LAST_ERROR_CHARS]
        message = message.encode("utf-8", "backslashreplace").decode("utf-8")
        due = None
        reason = "permanent"
        if error_class != "permanent":
            retry_after = error.retry_after if error_class == "rate_limited" else None
            due = next_attempt_time(utcnow(), attempt, self.delays, retry_after)
            reason = "retries_exhausted"
        next_text = None if due is None else format_ts(due, "milliseconds")
        record["deliveries"][name].update(
            state="failed" if due is None else "pending",
            attempts=attempt,
            next_attempt_at=next_text,
            last_error=message,
        )
        done, outcome = self._persist(record)
        fields = {
            "id": record["id"],
            "output": name,
            "output_type": self.outputs[name].type_name,
            "attempt": attempt,
            "max_attempts": self.max_attempts,
            "error_class": error_class,
            "error": message,
            "will_retry": due is not None,
            "next_attempt_at": next_text,
            **_exchange_fields(error.exchange),
        }
        if due is None:
            log_event("error", "delivery_gave_up", reason=reason, **fields)
        else:
            log_event("warning", "delivery_failed", **fields)
            with self._condition:
                heapq.heappush(self._heap, (due, record["id"], name))
        if done:
            self._log_done(record["id"], outcome)

    # --- persistence ---------------------------------------------------

    def _save(self, record: dict) -> bool:
        try:
            self.spool.update(record)
            return True
        except OSError as error:
            log_event("error", "spool_error", id=record["id"], operation="update", error=str(error))
            return False

    def _persist(self, record: dict) -> tuple[bool, dict | None]:
        """Write the new state. Returns (message finished, message_done fields)."""
        if any(entry["state"] == "pending" for entry in record["deliveries"].values()):
            self._save(record)
            return False, None
        return True, self._finalize(record)

    def _finalize(self, record: dict) -> dict:
        """Remove or dead-letter a message whose deliveries are all terminal."""
        message_id = record["id"]
        states = {name: entry["state"] for name, entry in record["deliveries"].items()}
        dead_letter = None
        if all(state == "delivered" for state in states.values()):
            outcome = "delivered"
            try:
                self.spool.complete(message_id)
            except OSError as error:
                log_event(
                    "error", "spool_error", id=message_id, operation="complete", error=str(error)
                )
        else:
            outcome = "partial" if "delivered" in states.values() else "failed"
            # Save the final states first, then rename: a crash in between
            # leaves a finished file that recover() moves on the next start.
            if self._save(record):
                try:
                    self.spool.fail(message_id)
                    dead_letter = f"failed/{message_id}.json"
                except OSError as error:
                    log_event(
                        "error", "spool_error", id=message_id, operation="fail", error=str(error)
                    )
        self._messages.pop(message_id, None)
        return {"outcome": outcome, "outputs": states, "dead_letter": dead_letter}

    def _log_done(self, message_id: str, outcome: dict) -> None:
        level = "info" if outcome["outcome"] == "delivered" else "error"
        log_event(level, "message_done", id=message_id, **outcome)
