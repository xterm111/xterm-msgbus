"""Configuration loading and validation."""

import math
import re
import tomllib
from dataclasses import dataclass, field

from .logjson import LEVELS
from .outputs import ConfigError, Output, build_outputs

__all__ = ["Config", "ConfigError", "DEFAULT_CONFIG_PATH", "load_config"]

DEFAULT_CONFIG_PATH = "/etc/xterm-msgbus/config.toml"
DEFAULT_SPOOL_DIR = "/var/spool/xterm-msgbus"
DEFAULT_RETRY_DELAYS = (60, 120, 240, 480, 900)


@dataclass(frozen=True)
class Config:
    listen_host: str
    listen_port: int
    api_password: str = field(repr=False)
    spool_dir: str
    max_pending: int
    failed_retention_days: int
    retry_delays_seconds: tuple[float, ...]
    log_level: str
    outputs: dict[str, Output] = field(repr=False)  # enabled only, in config order

    def secrets(self) -> list[str]:
        """Everything that must be redacted from logs."""
        found = [self.api_password]
        for output in self.outputs.values():
            found.extend(output.secrets())
        return found


def _table(data: dict, name: str) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{name}: must be a table")
    return value


def _string(table: dict, key: str, where: str, default: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where}.{key}: must be a non-empty string")
    return value


def _integer(table: dict, key: str, where: str, default: int, low: int, high: int) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{where}.{key}: must be an integer from {low} to {high}")
    return value


def _password(server: dict) -> str:
    value = server.get("api_password")
    if value is None:
        raise ConfigError("server.api_password: is required")
    if not isinstance(value, str):
        raise ConfigError("server.api_password: must be a string")
    if value == "CHANGE_ME":
        raise ConfigError("server.api_password: is still the placeholder")
    if len(value) < 16:
        raise ConfigError("server.api_password: must be at least 16 characters")
    return value


def _retry_delays(delivery: dict) -> tuple[float, ...]:
    value = delivery.get("retry_delays_seconds", list(DEFAULT_RETRY_DELAYS))
    reason = "delivery.retry_delays_seconds: must be a list of 1 to 10 positive numbers"
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        raise ConfigError(reason)
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ConfigError(reason)
        # The upper bound (one year) keeps date arithmetic from overflowing.
        if not math.isfinite(item) or not 0 < item <= 31536000:
            raise ConfigError(reason)
    return tuple(value)


def _read_toml(path: str) -> dict:
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except OSError as error:
        raise ConfigError(f"{path}: cannot read: {error.strerror}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"{path}: not valid UTF-8") from None
    except tomllib.TOMLDecodeError as error:
        # Keep only the position: the parser's message can quote file content.
        position = re.search(r"\(at [^()]*\)$", str(error))
        suffix = " " + position.group(0) if position else ""
        raise ConfigError(f"{path}: invalid TOML{suffix}") from None


def load_config(path: str) -> Config:
    data = _read_toml(path)
    server = _table(data, "server")
    spool = _table(data, "spool")
    delivery = _table(data, "delivery")
    log = _table(data, "log")

    level = log.get("level", "info")
    if not isinstance(level, str) or level not in LEVELS:
        raise ConfigError("log.level: must be one of " + ", ".join(LEVELS))

    return Config(
        listen_host=_string(server, "listen_host", "server", "0.0.0.0"),
        listen_port=_integer(server, "listen_port", "server", 8080, 0, 65535),
        api_password=_password(server),
        spool_dir=_string(spool, "dir", "spool", DEFAULT_SPOOL_DIR),
        max_pending=_integer(spool, "max_pending", "spool", 1000, 1, 1000000),
        failed_retention_days=_integer(spool, "failed_retention_days", "spool", 30, 1, 36500),
        retry_delays_seconds=_retry_delays(delivery),
        log_level=level,
        outputs=build_outputs(data.get("outputs", {})),
    )
