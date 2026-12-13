"""Bootstrap-safe, read-only diagnostics."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
from pathlib import Path
from typing import Any

from .database import SCHEMA_VERSION
from .paths import ApplicationPaths
from .record_types import default_registry
from .settings import ClientSettings


def _check(
    check_id: str,
    status: str,
    evidence: Any,
    remediation: str | None = None,
    *,
    exit_category: int = 0,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "status": status,
        "evidence": evidence,
        "remediation": remediation,
        "exit_category": exit_category if status == "error" else 0,
    }


def _private_mode(path: Path) -> tuple[bool, str | None]:
    if os.name == "nt":
        return True, None
    mode = stat.S_IMODE(path.stat().st_mode)
    return mode & 0o077 == 0, f"{mode:04o}"


def _inspect_private_path(
    checks: list[dict[str, Any]],
    *,
    check_prefix: str,
    path: Path,
    required_mode: str,
) -> bool:
    """Report stable path-safety checks and return whether the path is safe to inspect."""

    evidence = {"path": str(path), "present": path.exists() or path.is_symlink()}
    if path.is_symlink():
        checks.extend(
            [
                _check(
                    f"{check_prefix}_no_symlink",
                    "error",
                    evidence,
                    "Replace the symlink with an owner-controlled regular path.",
                    exit_category=3,
                ),
                _check(
                    f"{check_prefix}_permissions",
                    "error",
                    evidence,
                    f"Use an owner-controlled path with mode {required_mode}.",
                    exit_category=3,
                ),
                _check(
                    f"{check_prefix}_ownership",
                    "error",
                    evidence,
                    "Move the resource to a path owned by the current user.",
                    exit_category=3,
                ),
            ]
        )
        return False
    checks.append(_check(f"{check_prefix}_no_symlink", "ok", evidence))
    if not path.exists():
        checks.append(_check(f"{check_prefix}_permissions", "ok", evidence))
        checks.append(_check(f"{check_prefix}_ownership", "ok", evidence))
        return True
    try:
        private, observed = _private_mode(path)
        stat_result = path.stat()
    except OSError as exc:
        failure = {**evidence, "error": str(exc)}
        checks.append(
            _check(
                f"{check_prefix}_permissions",
                "error",
                failure,
                f"Restore access and owner-only mode {required_mode}.",
                exit_category=3,
            )
        )
        checks.append(
            _check(
                f"{check_prefix}_ownership",
                "error",
                failure,
                "Restore ownership to the current user.",
                exit_category=3,
            )
        )
        return False
    checks.append(
        _check(
            f"{check_prefix}_permissions",
            "ok" if private else "error",
            {**evidence, "mode": observed, "required": required_mode},
            None
            if private
            else f"Confirm changing {path} to owner-only mode {required_mode}.",
            exit_category=3,
        )
    )
    current_uid = os.getuid() if hasattr(os, "getuid") else None
    owner_uid = stat_result.st_uid if hasattr(stat_result, "st_uid") else None
    owned = current_uid is None or owner_uid == current_uid
    checks.append(
        _check(
            f"{check_prefix}_ownership",
            "ok" if owned else "error",
            {**evidence, "owner_uid": owner_uid, "current_uid": current_uid},
            None if owned else "Restore ownership to the current user.",
            exit_category=3,
        )
    )
    return private and owned


def _result(checks: list[dict[str, Any]]) -> dict[str, Any]:
    statuses = {item["status"] for item in checks}
    overall = "error" if "error" in statuses else "warning" if "warning" in statuses else "ok"
    return {
        "overall_status": overall,
        "exit_category": max((int(item["exit_category"]) for item in checks), default=0),
        "checks": checks,
        "record_types": list(default_registry().names()),
    }


def diagnose(paths: ApplicationPaths) -> dict[str, Any]:
    """Inspect configuration and canonical storage without creating or changing either."""

    checks: list[dict[str, Any]] = []
    config_directory_safe = _inspect_private_path(
        checks,
        check_prefix="config.directory",
        path=paths.config_file.parent,
        required_mode="0700",
    )
    config_file_safe = _inspect_private_path(
        checks,
        check_prefix="config.file",
        path=paths.config_file,
        required_mode="0600",
    )
    _inspect_private_path(
        checks,
        check_prefix="state.directory",
        path=paths.state_dir,
        required_mode="0700",
    )
    _inspect_private_path(
        checks,
        check_prefix="state.device",
        path=paths.device_file,
        required_mode="0600",
    )
    storage_directory_safe = _inspect_private_path(
        checks,
        check_prefix="storage.directory",
        path=paths.database.parent,
        required_mode="0700",
    )

    if paths.config_file.exists() and config_directory_safe and config_file_safe:
        try:
            ClientSettings.model_validate_json(paths.config_file.read_text(encoding="utf-8"))
            checks.append(_check("config.valid", "ok", str(paths.config_file)))
        except (OSError, ValueError) as exc:
            checks.append(
                _check(
                    "config.valid",
                    "error",
                    {"path": str(paths.config_file), "error": str(exc)},
                    "Correct the settings file without adding secret-bearing keys.",
                    exit_category=2,
                )
            )
    elif paths.config_file.exists() or paths.config_file.is_symlink():
        checks.append(
            _check(
                "config.valid",
                "error",
                {"path": str(paths.config_file), "validation": "skipped_unsafe_path"},
                "Correct the path safety findings before parsing configuration.",
                exit_category=3,
            )
        )
    else:
        checks.append(_check("config.valid", "ok", "built-in defaults"))

    feature_connection = sqlite3.connect(":memory:")
    try:
        json_supported = int(
            feature_connection.execute("SELECT json_valid('{}')").fetchone()[0]
        ) == 1
        try:
            feature_connection.execute("CREATE VIRTUAL TABLE feature_fts USING fts5(value)")
            fts_supported = True
        except sqlite3.OperationalError:
            fts_supported = False
    finally:
        feature_connection.close()
    features_ok = json_supported and fts_supported
    checks.append(
        _check(
            "runtime.sqlite_features",
            "ok" if features_ok else "error",
            {"json": json_supported, "fts5": fts_supported},
            None if features_ok else "Install a Python SQLite build with JSON and FTS5 support.",
            exit_category=7,
        )
    )
    checks.append(
        _check(
            "runtime.record_types",
            "ok",
            list(default_registry().names()),
        )
    )

    database = paths.database
    if not database.is_file():
        _inspect_private_path(
            checks,
            check_prefix="storage.database",
            path=database,
            required_mode="0600",
        )
        checks.append(
            _check(
                "storage.present",
                "warning",
                str(database),
                "Run a canonical write operation when you are ready to initialise private storage.",
            )
        )
        return _result(checks)

    database_path_safe = _inspect_private_path(
        checks,
        check_prefix="storage.database",
        path=database,
        required_mode="0600",
    )
    database_safe = storage_directory_safe and database_path_safe

    checks.append(_check("storage.present", "ok", str(database)))
    sidecars = {
        suffix.removeprefix("-"): database.with_name(database.name + suffix)
        for suffix in ("-wal", "-shm")
    }
    sidecars_safe = True
    for suffix, sidecar in sidecars.items():
        sidecars_safe = _inspect_private_path(
            checks,
            check_prefix=f"storage.sidecar.{suffix}",
            path=sidecar,
            required_mode="0600",
        ) and sidecars_safe
    checks.append(
        _check(
            "storage.sidecars",
            "ok",
            [
                str(path)
                for path in sidecars.values()
                if path.exists() or path.is_symlink()
            ],
        )
    )
    database_safe = database_safe and sidecars_safe
    try:
        free = shutil.disk_usage(database.parent).free
        checks.append(_check("storage.free_space", "ok" if free > 0 else "error", {"bytes": free}))
    except OSError as exc:
        checks.append(_check("storage.free_space", "warning", str(exc)))

    if not database_safe:
        checks.append(
            _check(
                "storage.open_read_only",
                "error",
                "skipped_unsafe_path",
                "Correct storage path safety findings before opening the database.",
                exit_category=3,
            )
        )
        return _result(checks)

    uri = f"{database.resolve().as_uri()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only = ON")
            row = connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()
            version = int(row[0])
            versions = [
                int(item[0])
                for item in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]
            checks.append(
                _check(
                    "storage.schema_version",
                    "ok" if version == SCHEMA_VERSION else "error",
                    {"observed": version, "supported": SCHEMA_VERSION},
                    None
                    if version == SCHEMA_VERSION
                    else "Use the release-owned migration procedure on a verified backup.",
                    exit_category=7,
                )
            )
            expected_versions = list(range(1, version + 1))
            checks.append(
                _check(
                    "storage.migration_sequence",
                    "ok" if versions == expected_versions else "error",
                    {"observed": versions, "expected": expected_versions},
                    None
                    if versions == expected_versions
                    else "Restore a verified backup or use the release-owned recovery procedure.",
                    exit_category=7,
                )
            )
            integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
            checks.append(
                _check(
                    "storage.integrity",
                    "ok" if integrity == "ok" else "error",
                    integrity,
                    exit_category=7,
                )
            )
            foreign_keys = list(connection.execute("PRAGMA foreign_key_check"))
            checks.append(
                _check(
                    "storage.foreign_keys",
                    "ok" if not foreign_keys else "error",
                    {"violations": len(foreign_keys)},
                    exit_category=7,
                )
            )
            journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0])
            checks.append(
                _check(
                    "storage.journal_state",
                    "ok",
                    {
                        "mode": journal_mode,
                        "wal_present": database.with_name(database.name + "-wal").exists(),
                        "shm_present": database.with_name(database.name + "-shm").exists(),
                    },
                )
            )
            try:
                connection.execute("BEGIN")
                connection.execute("SELECT 1").fetchone()
                connection.rollback()
                checks.append(_check("storage.lock", "ok", "read lock acquired"))
            except sqlite3.OperationalError as exc:
                checks.append(
                    _check(
                        "storage.lock",
                        "error",
                        str(exc),
                        "Retry after the other writer completes.",
                        exit_category=6,
                    )
                )
        finally:
            connection.close()
    except sqlite3.Error as exc:
        locked = any(term in str(exc).casefold() for term in ("locked", "busy"))
        checks.append(
            _check(
                "storage.lock" if locked else "storage.open_read_only",
                "error",
                str(exc),
                "Retry after the other writer completes."
                if locked
                else "Verify ownership, permissions, schema state, and SQLite compatibility.",
                exit_category=6 if locked else 7,
            )
        )

    return _result(checks)
