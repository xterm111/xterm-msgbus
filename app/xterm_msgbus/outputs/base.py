"""The interface every output backend implements."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar

from ..model import Notification

ERROR_CLASSES = ("network", "timeout", "server", "rate_limited", "permanent")
DEFAULT_TIMEOUT_SECONDS = 10.0


class ConfigError(Exception):
    """Bad configuration. The message names the key and never echoes a value."""


def safe_key(key: str) -> str:
    """Make a configuration key name safe to print on one line."""
    return key if key.isprintable() else repr(key)


@dataclass
class Exchange:
    """What gets logged about one attempt. The output fills it in and redacts the URL."""

    method: str
    url: str  # secret parts replaced by <redacted>
    headers: dict[str, str]  # never include auth headers
    payload: object  # exact JSON body sent
    response_status: int | None = None
    response_body: str | None = None  # raw text; the core truncates it for logs


@dataclass
class Delivered:
    remote_id: str | None
    exchange: Exchange


class DeliveryError(Exception):
    def __init__(
        self,
        error_class: str,
        message: str,
        exchange: Exchange | None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.error_class = error_class
        self.message = message
        self.exchange = exchange
        self.retry_after = retry_after


class Output(ABC):
    type_name: ClassVar[str]
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def __init__(self, name: str, settings: dict) -> None:
        """Subclasses validate settings here and raise ConfigError."""
        self.name = name
        self.timeout_seconds = DEFAULT_TIMEOUT_SECONDS

    def config_error(self, key: str, reason: str) -> ConfigError:
        return ConfigError(f"outputs.{self.name}.{safe_key(key)}: {reason}")

    def reject_unknown(self, settings: dict, allowed: tuple[str, ...]) -> None:
        for key in settings:
            if key not in allowed:
                raise self.config_error(key, "unknown key")

    @abstractmethod
    def secrets(self) -> list[str]:
        """Strings that must be redacted everywhere."""

    @abstractmethod
    def send(self, n: Notification, attempt: int) -> Delivered:
        """Deliver once. attempt is 1-based. May raise DeliveryError only."""
