"""Configuration loaded from openHop's plugin data directory."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when plugin configuration is invalid."""


@dataclass(frozen=True)
class Settings:
    meshcore_host: str
    meshcore_port: int
    database_path: Path
    max_reply_bytes: int
    max_command_bytes: int
    duplicate_ttl_seconds: int
    auto_page_limit: int
    page_delay_seconds: float
    reply_settle_seconds: float
    max_active_players: int
    active_player_timeout_seconds: int
    busy_notice_ttl_seconds: int
    queue_max: int
    queue_offer_timeout_seconds: int
    queue_poll_seconds: int
    save_retention_days: int
    story_path: Path | None
    random_seed: int
    log_level: str

    @classmethod
    def from_env(cls) -> Settings:
        data_dir, config = _load_plugin_config()
        data_dir.mkdir(parents=True, exist_ok=True)

        settings = cls(
            meshcore_host=_get_str("MESHCORE_HOST", "127.0.0.1", config),
            meshcore_port=_get_int("MESHCORE_PORT", 5002, config),
            database_path=data_dir / "sessions.sqlite3",
            max_reply_bytes=_get_int("MAX_REPLY_BYTES", 145, config),
            max_command_bytes=_get_int("MAX_COMMAND_BYTES", 160, config),
            duplicate_ttl_seconds=_get_int("DUPLICATE_TTL_SECONDS", 600, config),
            auto_page_limit=_get_int("AUTO_PAGE_LIMIT", 4, config),
            page_delay_seconds=_get_float("PAGE_DELAY_SECONDS", 2.0, config),
            reply_settle_seconds=_get_float("REPLY_SETTLE_SECONDS", 3.5, config),
            max_active_players=_get_int("MAX_ACTIVE_PLAYERS", 3, config),
            active_player_timeout_seconds=_get_int(
                "ACTIVE_PLAYER_TIMEOUT_SECONDS", 900, config
            ),
            busy_notice_ttl_seconds=_get_int("BUSY_NOTICE_TTL_SECONDS", 300, config),
            queue_max=_get_int("QUEUE_MAX", 20, config),
            queue_offer_timeout_seconds=_get_int(
                "QUEUE_OFFER_TIMEOUT_SECONDS", 900, config
            ),
            queue_poll_seconds=_get_int("QUEUE_POLL_SECONDS", 30, config),
            save_retention_days=_get_int("SAVE_RETENTION_DAYS", 30, config),
            story_path=_get_optional_path("STORY_PATH", config),
            random_seed=_get_int("RANDOM_SEED", 117, config),
            log_level=_get_str("LOG_LEVEL", "INFO", config).upper(),
        )
        _validate(settings)
        return settings


def _load_plugin_config() -> tuple[Path, dict[str, Any]]:
    raw_data_dir = os.getenv("OPENHOP_PLUGIN_DATA", "").strip()
    data_dir = Path(raw_data_dir).expanduser() if raw_data_dir else Path("./data")
    config_path = data_dir / "config.json"
    if not config_path.exists():
        return data_dir, {}
    try:
        value = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Unable to read config.json: {exc}") from exc
    if not isinstance(value, dict):
        raise ConfigError("config.json must contain a JSON object")
    return data_dir, value


def _raw(name: str, default: Any, config: dict[str, Any]) -> Any:
    env_value = os.getenv(name)
    if env_value is not None and env_value.strip() != "":
        return env_value
    return config.get(name.lower(), default)


def _get_str(name: str, default: str, config: dict[str, Any]) -> str:
    value = _raw(name, default, config)
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string")
    return value.strip()


def _get_int(name: str, default: int, config: dict[str, Any]) -> int:
    value = _raw(name, default, config)
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be an integer") from exc


def _get_float(name: str, default: float, config: dict[str, Any]) -> float:
    value = _raw(name, default, config)
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a number")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a number") from exc


def _get_optional_path(name: str, config: dict[str, Any]) -> Path | None:
    value = _raw(name, "", config)
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string")
    return Path(value).expanduser() if value.strip() else None


def _validate(settings: Settings) -> None:
    if not settings.meshcore_host:
        raise ConfigError("MESHCORE_HOST must not be empty")
    if not 1 <= settings.meshcore_port <= 65535:
        raise ConfigError("MESHCORE_PORT must be between 1 and 65535")
    if not 40 <= settings.max_reply_bytes <= 180:
        raise ConfigError("MAX_REPLY_BYTES must be between 40 and 180")
    if not 1 <= settings.max_command_bytes <= 1024:
        raise ConfigError("MAX_COMMAND_BYTES must be between 1 and 1024")
    if settings.duplicate_ttl_seconds < 60:
        raise ConfigError("DUPLICATE_TTL_SECONDS must be at least 60")
    if not 1 <= settings.auto_page_limit <= 10:
        raise ConfigError("AUTO_PAGE_LIMIT must be between 1 and 10")
    if not 0.5 <= settings.page_delay_seconds <= 10:
        raise ConfigError("PAGE_DELAY_SECONDS must be between 0.5 and 10")
    if not 0 <= settings.reply_settle_seconds <= 10:
        raise ConfigError("REPLY_SETTLE_SECONDS must be between 0 and 10")
    if not 1 <= settings.max_active_players <= 20:
        raise ConfigError("MAX_ACTIVE_PLAYERS must be between 1 and 20")
    if not 60 <= settings.active_player_timeout_seconds <= 86400:
        raise ConfigError("ACTIVE_PLAYER_TIMEOUT_SECONDS must be between 60 and 86400")
    if not 30 <= settings.busy_notice_ttl_seconds <= 3600:
        raise ConfigError("BUSY_NOTICE_TTL_SECONDS must be between 30 and 3600")
    if not 0 <= settings.queue_max <= 100:
        raise ConfigError("QUEUE_MAX must be between 0 and 100")
    if not 60 <= settings.queue_offer_timeout_seconds <= 86400:
        raise ConfigError("QUEUE_OFFER_TIMEOUT_SECONDS must be between 60 and 86400")
    if not 5 <= settings.queue_poll_seconds <= 300:
        raise ConfigError("QUEUE_POLL_SECONDS must be between 5 and 300")
    if not 1 <= settings.save_retention_days <= 3650:
        raise ConfigError("SAVE_RETENTION_DAYS must be between 1 and 3650")
    if not 1 <= settings.random_seed <= 32767:
        raise ConfigError("RANDOM_SEED must be between 1 and 32767")
