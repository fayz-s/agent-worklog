#!/usr/bin/env python3
"""Apply confirmed owner-private permissions to existing Worklog paths."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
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
from agent_worklog.paths import ApplicationPaths, resolve_paths  # noqa: E402
from agent_worklog.service import canonical_json  # noqa: E402


class RemediationError(RuntimeError):
    """A permission remediation could not be applied safely."""


def _resources(paths: ApplicationPaths) -> list[tuple[Path, int]]:
    values = [
        (paths.data_dir, 0o700),
        (paths.database.parent, 0o700),
        (paths.database, 0o600),
        (paths.database.with_name(paths.database.name + "-wal"), 0o600),
        (paths.database.with_name(paths.database.name + "-shm"), 0o600),
        (paths.state_dir, 0o700),
        (paths.device_file, 0o600),
        (paths.config_file.parent, 0o700),
        (paths.config_file, 0o600),
    ]
    unique: dict[Path, int] = {}
    for path, mode in values:
        resolved = path.expanduser()
        unique[resolved] = min(unique.get(resolved, mode), mode)
    return sorted(unique.items(), key=lambda item: (item[0].is_dir(), str(item[0])))


def _planned_changes(paths: ApplicationPaths) -> list[dict[str, Any]]:
    if os.name == "nt":
        raise RemediationError(
            "This utility implements POSIX modes only; use an owner-only ACL remediation on Windows"
        )
    current_uid = os.getuid()
    changes: list[dict[str, Any]] = []
    for path, required in _resources(paths):
        if path.is_symlink():
            raise RemediationError(f"Refusing to remediate a symlink: {path}")
        if not path.exists():
            continue
        observed_stat = path.stat()
        if observed_stat.st_uid != current_uid:
            raise RemediationError(
                f"Path is not owned by the current user: {path} "
                f"(owner={observed_stat.st_uid}, current={current_uid})"
            )
        observed = stat.S_IMODE(observed_stat.st_mode)
        if observed != required:
            changes.append(
                {
                    "path": str(path),
                    "observed": f"{observed:04o}",
                    "required": f"{required:04o}",
                    "observed_mode": observed,
                    "required_mode": required,
                }
            )
    return changes


def remediate(
    paths: ApplicationPaths,
    *,
    reason: str,
    confirmation_provider: ConfirmationProvider,
) -> dict[str, Any]:
    if not reason.strip():
        raise RemediationError("Permission remediation requires a non-empty reason")
    changes = _planned_changes(paths)
    if not changes:
        return {"result": "no_changes", "changes": [], "verified": True}
    public_changes = [
        {key: value for key, value in change.items() if not key.endswith("_mode")}
        for change in changes
    ]
    digest = hashlib.sha256(canonical_json(public_changes).encode("utf-8")).hexdigest()
    require_confirmation(
        confirmation_provider,
        ActionPreview(
            action="remediate worklog permissions",
            subject=digest,
            consequences=tuple(
                f"Changes {change['path']} from {change['observed']} to {change['required']}."
                for change in public_changes
            ),
            reason=reason,
        ),
    )

    applied: list[dict[str, Any]] = []
    try:
        for change in changes:
            path = Path(change["path"])
            os.chmod(path, int(change["required_mode"]))
            applied.append(change)
        for change in changes:
            observed = stat.S_IMODE(Path(change["path"]).stat().st_mode)
            if observed != int(change["required_mode"]):
                raise RemediationError(
                    f"Permission verification failed for {change['path']}: {observed:04o}"
                )
    except Exception as exc:
        for change in reversed(applied):
            try:
                os.chmod(Path(change["path"]), int(change["observed_mode"]))
            except OSError:
                pass
        if isinstance(exc, RemediationError):
            raise
        raise RemediationError(f"Permission remediation failed: {exc}") from exc

    return {
        "result": "remediated",
        "action_digest": digest,
        "changes": public_changes,
        "verified": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply exact owner-private modes after interactive human confirmation."
    )
    parser.add_argument("--data-dir")
    parser.add_argument("--database")
    parser.add_argument("--reason", required=True)
    arguments = parser.parse_args()
    try:
        report = remediate(
            resolve_paths(data_dir=arguments.data_dir, database=arguments.database),
            reason=arguments.reason,
            confirmation_provider=TerminalConfirmationProvider(),
        )
    except (RemediationError, OSError, ValueError) as exc:
        print(json.dumps({"result": "failed", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
