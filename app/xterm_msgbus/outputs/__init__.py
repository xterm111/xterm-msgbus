"""Output registry. A new backend is one module plus one line in OUTPUT_TYPES."""

import math
import re

from .base import (
    DEFAULT_TIMEOUT_SECONDS,
    ERROR_CLASSES,
    ConfigError,
    Delivered,
    DeliveryError,
    Exchange,
    Output,
    safe_key,
)
from .telegram import TelegramOutput

OUTPUT_TYPES: dict[str, type[Output]] = {"telegram": TelegramOutput}

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")

__all__ = [
    "ERROR_CLASSES",
    "OUTPUT_TYPES",
    "ConfigError",
    "Delivered",
    "DeliveryError",
    "Exchange",
    "Output",
    "build_outputs",
]


def build_outputs(outputs_cfg: dict) -> dict[str, Output]:
    """Build the enabled outputs, keyed by name, in configuration order."""
    if not isinstance(outputs_cfg, dict) or not outputs_cfg:
        raise ConfigError("outputs: at least one [outputs.<name>] table is required")

    built: dict[str, Output] = {}
    for name, table in outputs_cfg.items():
        where = f"outputs.{safe_key(name)}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where}: must be a table")
        if not NAME_RE.fullmatch(name):
            raise ConfigError(f"{where}: name must match ^{NAME_RE.pattern}$")

        settings = dict(table)
        type_name = settings.pop("type", None)
        if not isinstance(type_name, str) or type_name not in OUTPUT_TYPES:
            known = ", ".join(sorted(OUTPUT_TYPES))
            reason = "is required" if type_name is None else "unknown output type"
            raise ConfigError(f"{where}.type: {reason} (known types: {known})")

        enabled = settings.pop("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"{where}.enabled: must be true or false")

        timeout = settings.pop("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ConfigError(f"{where}.timeout_seconds: must be a positive number")

        if not enabled:
            continue  # a disabled output may keep placeholder settings
        output = OUTPUT_TYPES[type_name](name, settings)
        output.timeout_seconds = float(timeout)
        built[name] = output

    if not built:
        raise ConfigError("outputs: at least one output must be enabled")
    return built
