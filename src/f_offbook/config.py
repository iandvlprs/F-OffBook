"""Defaults, user overrides (config.toml, environment) and data-directory setup."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ConfigError

DEFAULT_DATA_DIR = "~/.local/f-offbook"
CONFIG_FILENAME = "config.toml"
ENV_PREFIX = "F_OFFBOOK_"
DIR_MODE = 0o700
FILE_MODE = 0o600
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@dataclass(frozen=True)
class Config:
    data_dir: Path
    batch_cap: int = 20
    min_delay_s: float = 10.0
    session_cap: int | None = None
    scan_max_age_days: int = 7
    nav_timeout_s: float = 30.0
    locator_timeout_s: float = 10.0
    dialog_timeout_s: float = 10.0
    login_timeout_s: float = 600.0
    scan_max_passes: int = 1000
    scan_no_growth_limit: int = 3
    scan_settle_s: float = 0.75
    review_port: int = 8765
    review_page_size: int = 50
    log_level: str = "INFO"
    log_max_bytes: int = 1_000_000
    log_retention_files: int = 5
    screenshots_enabled: bool = False
    remote_avatars: bool = False

    @property
    def profile_dir(self) -> Path:
        return self.data_dir / "profile"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def screenshots_dir(self) -> Path:
        return self.data_dir / "screenshots"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "f-offbook.db"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "f-offbook.lock"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "f-offbook.log"

    @property
    def runtime_dirs(self) -> tuple[Path, ...]:
        return (
            self.data_dir,
            self.profile_dir,
            self.logs_dir,
            self.backups_dir,
            self.exports_dir,
            self.screenshots_dir,
        )


def _positive_int(value: Any) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"expected a positive integer, got {value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"expected a positive integer, got {value!r}") from exc
    if number < 1:
        raise ConfigError(f"expected a positive integer, got {value!r}")
    return number


def _optional_positive_int(value: Any) -> int | None:
    if value is None or str(value).strip().lower() in ("", "none"):
        return None
    return _positive_int(value)


def _positive_float(value: Any) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"expected a positive number, got {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"expected a positive number, got {value!r}") from exc
    if not number > 0:
        raise ConfigError(f"expected a positive number, got {value!r}")
    return number


def _port(value: Any) -> int:
    number = _positive_int(value)
    if number > 65535:
        raise ConfigError(f"expected a port between 1 and 65535, got {value!r}")
    return number


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"expected a boolean, got {value!r}")


def _log_level(value: Any) -> str:
    level = str(value).strip().upper()
    if level not in LOG_LEVELS:
        raise ConfigError(f"log_level must be one of {', '.join(LOG_LEVELS)}, got {value!r}")
    return level


def _path(value: Any) -> Path:
    return Path(str(value)).expanduser()


_CONVERTERS: dict[str, Callable[[Any], Any]] = {
    "batch_cap": _positive_int,
    "min_delay_s": _positive_float,
    "session_cap": _optional_positive_int,
    "scan_max_age_days": _positive_int,
    "nav_timeout_s": _positive_float,
    "locator_timeout_s": _positive_float,
    "dialog_timeout_s": _positive_float,
    "login_timeout_s": _positive_float,
    "scan_max_passes": _positive_int,
    "scan_no_growth_limit": _positive_int,
    "scan_settle_s": _positive_float,
    "review_port": _port,
    "review_page_size": _positive_int,
    "log_level": _log_level,
    "log_max_bytes": _positive_int,
    "log_retention_files": _positive_int,
    "screenshots_enabled": _bool,
    "remote_avatars": _bool,
}


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build a Config: defaults < config.toml in the data directory < environment."""
    env = os.environ if env is None else env
    data_dir = _path(env.get(ENV_PREFIX + "DATA_DIR", DEFAULT_DATA_DIR))
    values: dict[str, Any] = {}
    config_file = data_dir / CONFIG_FILENAME
    if config_file.is_file():
        try:
            with config_file.open("rb") as handle:
                raw = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"cannot read {config_file}: {exc}") from exc
        unknown = sorted(set(raw) - set(_CONVERTERS))
        if unknown:
            raise ConfigError(f"unknown keys in {config_file}: {', '.join(unknown)}")
        values.update(raw)
    for name in _CONVERTERS:
        key = ENV_PREFIX + name.upper()
        if key in env:
            values[name] = env[key]
    parsed: dict[str, Any] = {}
    for name, value in values.items():
        try:
            parsed[name] = _CONVERTERS[name](value)
        except ConfigError as exc:
            raise ConfigError(f"{name}: {exc}") from exc
    return Config(data_dir=data_dir, **parsed)


def ensure_data_dirs(config: Config) -> None:
    """Create the runtime directories (0700) on first run and re-assert their mode."""
    for directory in config.runtime_dirs:
        directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        directory.chmod(DIR_MODE)


def harden_file(path: Path) -> None:
    """Restrict an existing runtime file to the owner (0600)."""
    if path.is_file():
        path.chmod(FILE_MODE)
