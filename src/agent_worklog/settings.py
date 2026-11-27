"""Validated user and client preferences for bounded worklog reads."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .errors import ValidationError


DEFAULT_MAX_CONTAINMENT_DEPTH = 6
DEFAULT_TIMEZONE = "Europe/London"
DEFAULT_TREE_DEPTH = 1
DEFAULT_MAX_TREE_NODES = 100
DEFAULT_TREE_NODE_LIMIT = 25
MAX_CONFIGURABLE_DEPTH = 64
MAX_CONFIGURABLE_TREE_NODES = 1000


class ClientSettings(BaseModel):
    """Preferences local to a user-facing client rather than the shared database."""

    model_config = ConfigDict(extra="forbid")

    default_timezone: str = DEFAULT_TIMEZONE
    default_tree_depth: int = Field(default=DEFAULT_TREE_DEPTH, ge=0, le=MAX_CONFIGURABLE_DEPTH)
    max_tree_nodes: int = Field(default=DEFAULT_MAX_TREE_NODES, ge=1, le=MAX_CONFIGURABLE_TREE_NODES)

    @field_validator("default_timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown timezone: {value}") from exc
        return value


def load_client_settings(path: Path) -> ClientSettings:
    if not path.is_file():
        return ClientSettings()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return ClientSettings.model_validate(value)
    except (OSError, ValueError) as exc:
        raise ValidationError(f"Invalid client settings file {path}: {exc}") from exc


def save_client_settings(path: Path, settings: ClientSettings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(settings.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def update_client_setting(settings: ClientSettings, key: str, value: Any) -> ClientSettings:
    if key not in ClientSettings.model_fields:
        raise ValidationError(f"Unknown client setting: {key}")
    data = settings.model_dump(mode="python")
    data[key] = value
    try:
        return ClientSettings.model_validate(data)
    except ValueError as exc:
        raise ValidationError(f"Invalid value for {key}: {exc}") from exc
