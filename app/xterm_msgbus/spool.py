"""Durable on-disk queue: one JSON file per message."""

import json
import os
import threading
import time

from .logjson import log_event
from .model import SEVERITIES, parse_ts

SUBDIRS = ("tmp", "pending", "failed", "corrupt")
STATES = ("pending", "delivered", "failed")


class QueueFull(Exception):
    def __init__(self, pending: int):
        super().__init__("queue full")
        self.pending = pending


class CorruptRecord(Exception):
    pass


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise CorruptRecord(reason)


def _is_text(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _validate_time(value, field: str) -> None:
    try:
        parse_ts(value)
    except (ValueError, OverflowError):
        raise CorruptRecord(f"invalid {field}") from None


def _validate(record, message_id: str) -> None:
    _require(isinstance(record, dict), "not a JSON object")
    version = record.get("v")
    _require(type(version) is int and version == 1, "unsupported or missing v")
    _require(record.get("id") == message_id, "id missing or not matching the file name")
    _validate_time(record.get("created_at"), "created_at")
    _require(_is_text(record.get("subject")), "invalid subject")
    _require(_is_text(record.get("text")), "invalid text")
    _require(record.get("severity") in SEVERITIES, "invalid severity")
    _require(isinstance(record.get("silent"), bool), "invalid silent")

    deliveries = record.get("deliveries")
    _require(isinstance(deliveries, dict) and bool(deliveries), "empty or invalid deliveries")
    for name, entry in deliveries.items():
        _require(_is_text(name) and isinstance(entry, dict), "invalid delivery entry")
        _require(entry.get("state") in STATES, "invalid delivery state")
        attempts = entry.get("attempts")
        _require(type(attempts) is int and attempts >= 0, "invalid delivery attempts")
        if entry["state"] == "pending":
            _validate_time(entry.get("next_attempt_at"), "next_attempt_at")
        for key in ("last_error", "remote_id"):
            _require(key in entry, f"delivery without {key}")
            _require(entry[key] is None or _is_text(entry[key]), f"invalid delivery {key}")


def _fsync_dir(path: str) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class Spool:
    def __init__(self, directory: str):
        self.root = directory
        self.tmp_dir, self.pending_dir, self.failed_dir, self.corrupt_dir = (
            os.path.join(directory, name) for name in SUBDIRS
        )
        self._enqueue_lock = threading.Lock()

    def path(self, directory: str, message_id: str) -> str:
        return os.path.join(directory, message_id + ".json")

    # --- startup and housekeeping -------------------------------------

    def setup(self) -> None:
        """Create the layout and drop half-written files. Never raises OSError."""
        # An unusable spool must not stop the service: /healthz reports it.
        try:
            os.makedirs(self.root, mode=0o700, exist_ok=True)
            for directory in (self.tmp_dir, self.pending_dir, self.failed_dir, self.corrupt_dir):
                os.makedirs(directory, mode=0o700, exist_ok=True)
            _fsync_dir(self.root)
            for name in os.listdir(self.tmp_dir):
                os.unlink(os.path.join(self.tmp_dir, name))
        except OSError as error:
            log_event("error", "spool_error", operation="setup", error=str(error))

    def prune(self, retention_days: float) -> None:
        cutoff = time.time() - retention_days * 86400
        for directory in (self.failed_dir, self.corrupt_dir):
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if entry.is_file(follow_symlinks=False):
                            if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                                os.unlink(entry.path)
            except OSError as error:
                log_event("error", "spool_error", operation="prune", error=str(error))

    # --- queries -------------------------------------------------------

    def writable(self) -> bool:
        return os.access(self.pending_dir, os.W_OK)

    def _names(self, directory: str) -> list[str]:
        return [name for name in os.listdir(directory) if name.endswith(".json")]

    def count_pending(self) -> int:
        """Raises OSError when the spool is unreadable."""
        return len(self._names(self.pending_dir))

    def count_failed(self) -> int:
        try:
            return len(self._names(self.failed_dir))
        except OSError:
            return 0

    # --- writing -------------------------------------------------------

    def _write(self, record: dict) -> None:
        """Atomically write pending/<id>.json: tmp file, fsync, rename."""
        data = json.dumps(record, ensure_ascii=False).encode("utf-8")
        temporary = self.path(self.tmp_dir, record["id"])
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path(self.pending_dir, record["id"]))
        except BaseException:
            _remove_quietly(temporary)
            raise

    def enqueue(self, record: dict, max_pending: int) -> None:
        """Store a new message durably. Raises QueueFull or OSError."""
        with self._enqueue_lock:
            pending = self.count_pending()
            if pending >= max_pending:
                raise QueueFull(pending)
            self._write(record)
            try:
                _fsync_dir(self.pending_dir)
            except OSError:
                # The caller will be told it failed, so do not keep the message.
                _remove_quietly(self.path(self.pending_dir, record["id"]))
                raise

    def update(self, record: dict) -> None:
        self._write(record)
        _fsync_dir(self.pending_dir)

    def complete(self, message_id: str) -> None:
        os.unlink(self.path(self.pending_dir, message_id))
        _fsync_dir(self.pending_dir)

    def fail(self, message_id: str) -> None:
        """Move a pending file to failed/ (the dead letters)."""
        destination = self.path(self.failed_dir, message_id)
        os.replace(self.path(self.pending_dir, message_id), destination)
        os.utime(destination)  # retention counts from now
        _fsync_dir(self.failed_dir)
        _fsync_dir(self.pending_dir)

    # --- reading -------------------------------------------------------

    def load(self, message_id: str) -> dict:
        """Read one pending record. Raises OSError or CorruptRecord."""
        with open(self.path(self.pending_dir, message_id), "rb") as handle:
            data = handle.read()
        try:
            record = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            raise CorruptRecord("not valid JSON") from None
        _validate(record, message_id)
        return record

    def quarantine(self, message_id: str, reason: str) -> None:
        """Move an unreadable pending file to corrupt/. Never deletes it."""
        name = message_id + ".json"
        destination = os.path.join(self.corrupt_dir, name)
        try:
            if os.path.exists(destination):
                destination += f".{time.time_ns()}"
            os.replace(os.path.join(self.pending_dir, name), destination)
            os.utime(destination)  # otherwise an old file would be pruned at once
            _fsync_dir(self.corrupt_dir)
            _fsync_dir(self.pending_dir)
        except OSError as error:
            log_event("error", "spool_error", operation="quarantine", error=str(error))
        log_event("error", "spool_corrupt", file=name, error=reason)

    def load_all(self) -> list[dict]:
        """Load every pending record, quarantining the corrupt ones."""
        try:
            names = sorted(self._names(self.pending_dir))
        except OSError as error:
            log_event("error", "spool_error", operation="load", error=str(error))
            return []
        records = []
        for name in names:
            message_id = name[: -len(".json")]
            try:
                records.append(self.load(message_id))
            except CorruptRecord as error:
                self.quarantine(message_id, str(error))
            except OSError as error:
                log_event("error", "spool_error", operation="load", error=str(error))
        return records
