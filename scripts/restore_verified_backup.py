#!/usr/bin/env python3
"""Restore a verified Agent Worklog backup outside the public CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from agent_worklog.confirmation import (  # noqa: E402
    ActionPreview,
    ConfirmationProvider,
    TerminalConfirmationProvider,
    require_confirmation,
)
from agent_worklog.database import SCHEMA_VERSION  # noqa: E402


class RestoreError(RuntimeError):
    """A bounded restore failure with no database mutation."""


def _digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def _require_private_file(path: Path, *, label: str) -> Path:
    candidate = path.expanduser()
    if candidate.is_symlink():
        raise RestoreError(f"{label} cannot be a symlink: {candidate}")
    candidate = candidate.resolve()
    if not candidate.is_file():
        raise RestoreError(f"{label} must be a regular file: {candidate}")
    if os.name != "nt" and stat.S_IMODE(candidate.stat().st_mode) & 0o077:
        raise RestoreError(f"{label} must be owner-private (0600): {candidate}")
    return candidate


def _require_private_parent(path: Path) -> None:
    parent = path.parent
    if parent.is_symlink():
        raise RestoreError(f"Recovery directory cannot be a symlink: {parent}")
    if not parent.exists():
        parent.mkdir(mode=0o700, parents=True)
        if os.name != "nt":
            os.chmod(parent, 0o700)
    if not parent.is_dir():
        raise RestoreError(f"Recovery parent is not a directory: {parent}")
    if os.name != "nt" and stat.S_IMODE(parent.stat().st_mode) & 0o077:
        raise RestoreError(f"Recovery directory must be owner-private (0700): {parent}")


def verify_database(path: Path) -> dict[str, Any]:
    uri = f"{path.as_uri()}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True, timeout=0)
    try:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_key_violations = len(list(connection.execute("PRAGMA foreign_key_check")))
        schema_version = int(
            connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()[0]
        )
    finally:
        connection.close()
    if integrity != "ok" or foreign_key_violations or schema_version != SCHEMA_VERSION:
        raise RestoreError(
            "Database verification failed: "
            f"integrity={integrity}, foreign_keys={foreign_key_violations}, "
            f"schema_version={schema_version}, expected={SCHEMA_VERSION}"
        )
    return {
        "sha256": _digest(path),
        "integrity": integrity,
        "foreign_key_violations": foreign_key_violations,
        "schema_version": schema_version,
    }


def _copy_private(source: Path, destination: Path) -> str:
    _require_private_parent(destination)
    if destination.exists() or destination.is_symlink():
        raise RestoreError(f"Recovery copy already exists: {destination}")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output, source.open("rb") as input_stream:
            shutil.copyfileobj(input_stream, output)
            output.flush()
            os.fsync(output.fileno())
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        os.link(temporary, destination)
        return _digest(destination)
    finally:
        temporary.unlink(missing_ok=True)


def _replace_database(source: Path, destination: Path) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".restore", dir=destination.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output, source.open("rb") as input_stream:
            shutil.copyfileobj(input_stream, output)
            output.flush()
            os.fsync(output.fileno())
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        directory_descriptor = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def restore(
    backup: Path,
    database: Path,
    recovery_copy: Path,
    *,
    reason: str,
    confirmation_provider: ConfirmationProvider,
) -> dict[str, Any]:
    backup = _require_private_file(backup, label="Backup")
    database = _require_private_file(database, label="Active database")
    recovery_input = recovery_copy.expanduser()
    if recovery_input.is_symlink():
        raise RestoreError(f"Recovery copy cannot be a symlink: {recovery_input}")
    recovery_copy = recovery_input.resolve()
    if len({backup, database, recovery_copy}) != 3:
        raise RestoreError("Backup, active database, and recovery copy must be distinct paths")
    if not reason.strip():
        raise RestoreError("Restore requires a non-empty reason")
    active_sidecars = [
        path
        for suffix in ("-wal", "-shm")
        if (path := database.with_name(database.name + suffix)).exists()
    ]
    if active_sidecars:
        raise RestoreError(
            "Active database has WAL/SHM sidecars; stop all Worklog processes and checkpoint "
            "the database before restoring"
        )

    backup_verification = verify_database(backup)
    active_digest = _digest(database)
    require_confirmation(
        confirmation_provider,
        ActionPreview(
            action="restore worklog database",
            subject=f"{database}@{backup_verification['sha256']}",
            consequences=(
                f"Copies the current database to {recovery_copy}.",
                f"Atomically replaces {database} with the verified backup.",
            ),
            reason=reason,
        ),
    )

    recovery_digest = _copy_private(database, recovery_copy)
    if recovery_digest != active_digest:
        raise RestoreError("Recovery copy digest does not match the active database")
    _replace_database(backup, database)
    restored = verify_database(database)
    return {
        "result": "restored",
        "database": str(database),
        "backup": str(backup),
        "recovery_copy": str(recovery_copy),
        "previous_sha256": active_digest,
        "restored_sha256": restored["sha256"],
        "verification": restored,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Restore a verified Agent Worklog backup after all writers are stopped."
    )
    parser.add_argument("backup", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("recovery_copy", type=Path)
    parser.add_argument("--reason", required=True)
    arguments = parser.parse_args()
    try:
        report = restore(
            arguments.backup,
            arguments.database,
            arguments.recovery_copy,
            reason=arguments.reason,
            confirmation_provider=TerminalConfirmationProvider(),
        )
    except (RestoreError, OSError, sqlite3.Error, ValueError) as exc:
        print(json.dumps({"result": "failed", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
