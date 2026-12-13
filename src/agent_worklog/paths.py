"""Resolve private application paths without coupling them to the source tree."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from .errors import AuthorityError, ValidationError


APP_NAME = "agent-worklog"


@dataclass(frozen=True)
class ApplicationPaths:
    data_dir: Path
    database: Path
    state_dir: Path
    device_file: Path
    config_file: Path


def _xdg_path(variable: str, fallback: Path) -> Path:
    value = os.environ.get(variable)
    return Path(value).expanduser() if value else fallback


def ensure_outside_source_repository(path: Path, *, purpose: str) -> Path:
    """Resolve a private artifact path and reject a checkout-local destination."""

    candidate = path.expanduser().resolve()
    source_root = Path(__file__).resolve().parents[2]
    if (source_root / "pyproject.toml").is_file() and (
        candidate == source_root or candidate.is_relative_to(source_root)
    ):
        raise ValidationError(f"{purpose} must not be stored inside the source repository")
    return candidate


def resolve_paths(*, data_dir: str | None = None, database: str | None = None) -> ApplicationPaths:
    home = Path.home()
    selected_data = ensure_outside_source_repository(
        Path(
            data_dir
            or os.environ.get("AGENT_WORKLOG_DATA_DIR")
            or (_xdg_path("XDG_DATA_HOME", home / ".local" / "share") / APP_NAME)
        ),
        purpose="Personal worklog data",
    )
    selected_database = (
        ensure_outside_source_repository(Path(database), purpose="Personal worklog data")
        if database
        else selected_data / "worklog.sqlite3"
    )
    state_dir = (_xdg_path("XDG_STATE_HOME", home / ".local" / "state") / APP_NAME).resolve()
    config_dir = (_xdg_path("XDG_CONFIG_HOME", home / ".config") / APP_NAME).resolve()

    return ApplicationPaths(
        data_dir=selected_data,
        database=selected_database,
        state_dir=state_dir,
        device_file=state_dir / "device.json",
        config_file=config_dir / "settings.json",
    )


def load_or_create_device_id(paths: ApplicationPaths) -> str:
    if paths.device_file.is_file():
        if os.name != "nt" and paths.device_file.stat().st_mode & 0o077:
            raise AuthorityError(
                f"Device identity permissions are not owner-private: {paths.device_file}",
                code="unsafe_storage_permissions",
                details={"path": str(paths.device_file), "required": "0600"},
            )
        data = json.loads(paths.device_file.read_text(encoding="utf-8"))
        device_id = data.get("device_id")
        if isinstance(device_id, str) and device_id:
            return device_id
        raise ValidationError(f"Invalid device identity file: {paths.device_file}")

    if paths.state_dir.exists():
        if os.name != "nt" and paths.state_dir.stat().st_mode & 0o077:
            raise AuthorityError(
                f"State directory permissions are not owner-private: {paths.state_dir}",
                code="unsafe_storage_permissions",
                details={"path": str(paths.state_dir), "required": "0700"},
            )
    else:
        paths.state_dir.mkdir(mode=0o700, parents=True)
    device_id = f"device-{uuid.uuid4()}"
    temporary = paths.device_file.with_suffix(".tmp")
    temporary.write_text(json.dumps({"device_id": device_id}, indent=2) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(paths.device_file)
    return device_id
