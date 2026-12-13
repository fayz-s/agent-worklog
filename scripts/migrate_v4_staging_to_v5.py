#!/usr/bin/env python3
"""Copy one Agent Worklog staging database from schema V4 to V5."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

from pydantic import ValidationError as PydanticValidationError


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from agent_worklog.backfill import (  # noqa: E402
    STAGING_SCHEMA,
    STAGING_SCHEMA_VERSION,
    BackfillStore,
    ReviewDecisionInput,
    checkpoint_content_fingerprint,
    checkpoint_fingerprint,
)
from agent_worklog.errors import WorklogError  # noqa: E402
from agent_worklog.models import CheckpointInput  # noqa: E402
from agent_worklog.service import canonical_json  # noqa: E402
from agent_worklog.settings import DEFAULT_MAX_CONTAINMENT_DEPTH  # noqa: E402


SOURCE_VERSION = 4
TARGET_VERSION = 5


class MigrationError(RuntimeError):
    """A bounded, operator-actionable migration failure."""


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_digests(path: Path) -> dict[str, str]:
    # SQLite may update the shared-memory coordination file even for read-only
    # connections. The database and durable WAL are the source-of-truth files.
    paths = [path, path.with_name(path.name + "-wal")]
    return {item.name: _file_digest(item) for item in paths if item.is_file()}


def _require_private_directory(path: Path) -> None:
    if path.is_symlink():
        raise MigrationError(f"Destination directory cannot be a symlink: {path}")
    if not path.exists():
        path.mkdir(mode=0o700, parents=True)
        if os.name != "nt":
            os.chmod(path, 0o700)
        return
    if not path.is_dir():
        raise MigrationError(f"Destination parent is not a directory: {path}")
    if os.name != "nt" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise MigrationError(f"Destination directory must be owner-private (0700): {path}")


def _metadata(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute(
        "SELECT value FROM staging_metadata WHERE key = ?", (key,)
    ).fetchone()
    return str(row[0]) if row else None


def _set_metadata(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO staging_metadata(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _capture_reviews(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    reviews: list[dict[str, Any]] = []
    rows = connection.execute(
        "SELECT d.group_id, d.action, d.rationale, d.reviewer, d.decided_at, "
        "g.proposal_kind FROM review_decisions d "
        "JOIN dedup_groups g ON g.group_id = d.group_id ORDER BY d.group_id"
    )
    for row in rows:
        members = [
            (str(member[0]), str(member[1]))
            for member in connection.execute(
                "SELECT member_kind, member_id FROM dedup_members "
                "WHERE group_id = ? ORDER BY member_kind, member_id",
                (row[0],),
            )
        ]
        reviews.append(
            {
                "group_id": str(row[0]),
                "action": str(row[1]),
                "rationale": row[2],
                "reviewer": str(row[3]),
                "decided_at": str(row[4]),
                "proposal_kind": str(row[5]),
                "members": members,
            }
        )
    return reviews


def _preflight(source: Path) -> tuple[list[dict[str, Any]], bool]:
    uri = f"{source.as_uri()}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        connection.execute("PRAGMA query_only = ON")
        try:
            version = int(_metadata(connection, "schema_version") or 0)
        except sqlite3.Error as exc:
            raise MigrationError("Source is not an Agent Worklog staging database") from exc
        if version != SOURCE_VERSION:
            raise MigrationError(
                f"Source staging schema is V{version}; this utility accepts only V{SOURCE_VERSION}"
            )
        frozen = connection.execute(
            "SELECT key FROM staging_metadata WHERE key IN ('plan_digest', 'frozen_at') LIMIT 1"
        ).fetchone()
        if frozen:
            raise MigrationError(
                "Source contains legacy frozen-plan state; preserve it for explicit review instead "
                "of converting it automatically"
            )
        reviews = _capture_reviews(connection)
        snapshot_complete = (
            _metadata(connection, "canonical_snapshot_digest") is not None
            and _metadata(connection, "canonical_snapshot_at") is not None
        )
        if reviews and not snapshot_complete:
            raise MigrationError(
                "Reviewed proposals cannot be remapped without a complete canonical snapshot"
            )
        return reviews, snapshot_complete
    finally:
        connection.close()


def _copy_database(source: Path, destination: Path) -> None:
    source_uri = f"{source.as_uri()}?mode=ro&immutable=1"
    source_connection = sqlite3.connect(source_uri, uri=True, timeout=5.0)
    destination_connection = sqlite3.connect(destination, timeout=5.0)
    try:
        source_connection.backup(destination_connection)
        destination_connection.commit()
    finally:
        destination_connection.close()
        source_connection.close()
    if os.name != "nt":
        os.chmod(destination, 0o600)


def _recompute_fingerprints(connection: sqlite3.Connection) -> tuple[int, int]:
    candidate_count = 0
    for row in connection.execute(
        "SELECT candidate_id, checkpoint_json FROM candidates ORDER BY candidate_id"
    ).fetchall():
        checkpoint = CheckpointInput.model_validate(json.loads(row[1]))
        connection.execute(
            "UPDATE candidates SET fingerprint = ?, content_fingerprint = ? "
            "WHERE candidate_id = ?",
            (
                checkpoint_fingerprint(checkpoint),
                checkpoint_content_fingerprint(checkpoint),
                row[0],
            ),
        )
        candidate_count += 1

    canonical_count = 0
    for row in connection.execute(
        "SELECT record_id, checkpoint_json FROM canonical_fingerprints ORDER BY record_id"
    ).fetchall():
        if not row[1]:
            raise MigrationError(
                f"Canonical snapshot record lacks its checkpoint: {row[0]}"
            )
        checkpoint = CheckpointInput.model_validate(json.loads(row[1]))
        connection.execute(
            "UPDATE canonical_fingerprints SET fingerprint = ?, content_fingerprint = ? "
            "WHERE record_id = ?",
            (
                checkpoint_fingerprint(checkpoint),
                checkpoint_content_fingerprint(checkpoint),
                row[0],
            ),
        )
        canonical_count += 1
    return candidate_count, canonical_count


def _canonical_snapshot_digest(connection: sqlite3.Connection) -> str:
    records: list[dict[str, Any]] = []
    rows = connection.execute(
        "SELECT record_id, record_type, title, summary, project_id, workstream_id, "
        "type_status, started_at, checkpoint_json, fingerprint, content_fingerprint, "
        "parent_record_id FROM canonical_fingerprints ORDER BY record_id"
    )
    for row in rows:
        item = dict(zip((column[0] for column in rows.description), row, strict=True))
        if item["checkpoint_json"]:
            item["checkpoint_json"] = json.loads(item["checkpoint_json"])
        records.append(item)
    max_depth = int(
        _metadata(connection, "target_max_containment_depth")
        or DEFAULT_MAX_CONTAINMENT_DEPTH
    )
    return _digest({"records": records, "max_containment_depth": max_depth})


def _preserve_review_history(
    connection: sqlite3.Connection, reviews: list[dict[str, Any]]
) -> None:
    for review in reviews:
        history_id = "MIG-" + _digest(review)[:24].upper()
        connection.execute(
            "INSERT OR IGNORE INTO review_decision_history("
            "history_id, group_id, action, rationale, reviewer, decided_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                history_id,
                review["group_id"],
                review["action"],
                review["rationale"],
                review["reviewer"],
                review["decided_at"],
            ),
        )


def _prepare_target(
    target: Path,
    reviews: list[dict[str, Any]],
    *,
    snapshot_complete: bool,
) -> tuple[int, int]:
    connection = sqlite3.connect(target, timeout=5.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(STAGING_SCHEMA)
        with connection:
            candidate_count, canonical_count = _recompute_fingerprints(connection)
            _preserve_review_history(connection, reviews)
            connection.execute("DELETE FROM review_decisions")
            connection.execute("DELETE FROM dedup_members")
            connection.execute("DELETE FROM dedup_groups")
            connection.execute(
                "DELETE FROM staging_metadata WHERE key IN "
                "('proposals_input_digest', 'proposals_built_at', 'plan_digest', 'frozen_at')"
            )
            if snapshot_complete:
                _set_metadata(
                    connection,
                    "canonical_snapshot_digest",
                    _canonical_snapshot_digest(connection),
                )
            _set_metadata(connection, "schema_version", str(TARGET_VERSION))
        return candidate_count, canonical_count
    finally:
        connection.close()


def _proposal_members(store: BackfillStore) -> dict[tuple[str, tuple[tuple[str, str], ...]], list[str]]:
    proposals: dict[tuple[str, tuple[tuple[str, str], ...]], list[str]] = {}
    rows = store._connection.execute(  # noqa: SLF001 - one-off repository migration
        "SELECT group_id, proposal_kind FROM dedup_groups ORDER BY group_id"
    )
    for row in rows:
        members = tuple(
            (str(member[0]), str(member[1]))
            for member in store._connection.execute(  # noqa: SLF001
                "SELECT member_kind, member_id FROM dedup_members "
                "WHERE group_id = ? ORDER BY member_kind, member_id",
                (row[0],),
            )
        )
        proposals.setdefault((str(row[1]), members), []).append(str(row[0]))
    return proposals


def _rebuild_and_remap(
    target: Path,
    reviews: list[dict[str, Any]],
    *,
    snapshot_complete: bool,
) -> tuple[int, int, int]:
    if not snapshot_complete:
        return 0, 0, len(reviews)
    with BackfillStore(target) as store:
        build = store.build_dedup_proposals()
        proposal_map = _proposal_members(store)
        mapped = 0
        unmapped = 0
        for review in reviews:
            key = (review["proposal_kind"], tuple(review["members"]))
            matches = proposal_map.get(key, [])
            if len(matches) != 1:
                unmapped += 1
                continue
            try:
                decision = ReviewDecisionInput(
                    group_id=matches[0],
                    expected_input_digest=build["input_digest"],
                    expected_state="pending",
                    action=review["action"],
                    rationale=review["rationale"],
                    reviewer=review["reviewer"],
                    decided_at=review["decided_at"],
                )
                store.record_review(decision)
            except (PydanticValidationError, WorklogError, ValueError):
                unmapped += 1
                continue
            mapped += 1
        proposal_count = sum(
            int(build[key])
            for key in (
                "exact_count",
                "semantic_count",
                "continuation_count",
                "hierarchy_count",
            )
        )
        return proposal_count, mapped, unmapped


def _validate_target(target: Path) -> dict[str, Any]:
    uri = f"{target.as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_key_violations = len(list(connection.execute("PRAGMA foreign_key_check")))
        version = int(_metadata(connection, "schema_version") or 0)
    finally:
        connection.close()
    if integrity != "ok" or foreign_key_violations or version != TARGET_VERSION:
        raise MigrationError(
            "Target validation failed: "
            f"integrity={integrity}, foreign_keys={foreign_key_violations}, version={version}"
        )
    with BackfillStore(target, read_only=True):
        pass
    return {
        "integrity": integrity,
        "foreign_key_violations": foreign_key_violations,
        "schema_version": version,
    }


def _checkpoint_target(target: Path) -> None:
    connection = sqlite3.connect(target, timeout=5.0)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        connection.close()
    for suffix in ("-wal", "-shm"):
        sidecar = target.with_name(target.name + suffix)
        if sidecar.exists():
            sidecar.unlink()


def migrate(source: Path, destination: Path) -> dict[str, Any]:
    if STAGING_SCHEMA_VERSION != TARGET_VERSION:
        raise MigrationError(
            f"Package staging schema is V{STAGING_SCHEMA_VERSION}; expected V{TARGET_VERSION}"
        )
    source_input = source.expanduser()
    if source_input.is_symlink():
        raise MigrationError(f"Source cannot be a symlink: {source_input}")
    source = source_input.resolve()
    destination_input = destination.expanduser()
    if destination_input.is_symlink():
        raise MigrationError(f"Destination cannot be a symlink: {destination_input}")
    if destination_input.parent.is_symlink():
        raise MigrationError(
            f"Destination directory cannot be a symlink: {destination_input.parent}"
        )
    destination = destination_input.resolve()
    if source == destination:
        raise MigrationError("Source and destination must be different paths")
    if not source.is_file():
        raise MigrationError(f"Source must be a regular, non-symlink file: {source}")
    source_wal = source.with_name(source.name + "-wal")
    if source_wal.exists() and source_wal.stat().st_size:
        raise MigrationError(
            "Source has an active WAL; close all staging writers and checkpoint it before migration"
        )
    if destination.exists():
        raise MigrationError(f"Destination already exists: {destination}")
    _require_private_directory(destination.parent)

    source_before = _source_digests(source)
    reviews, snapshot_complete = _preflight(source)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    if os.name != "nt":
        os.chmod(temporary, 0o600)
    try:
        _copy_database(source, temporary)
        candidate_count, canonical_count = _prepare_target(
            temporary,
            reviews,
            snapshot_complete=snapshot_complete,
        )
        proposal_count, reviews_mapped, reviews_unmapped = _rebuild_and_remap(
            temporary,
            reviews,
            snapshot_complete=snapshot_complete,
        )
        _checkpoint_target(temporary)
        validation = _validate_target(temporary)
        source_after = _source_digests(source)
        if source_after != source_before:
            raise MigrationError("Source files changed during migration; target was not published")
        try:
            os.link(temporary, destination)
        except FileExistsError as exc:
            raise MigrationError(f"Destination already exists: {destination}") from exc
        if os.name != "nt":
            os.chmod(destination, 0o600)
    finally:
        temporary.unlink(missing_ok=True)

    return {
        "result": "migrated_copy",
        "source": str(source),
        "destination": str(destination),
        "source_schema_version": SOURCE_VERSION,
        "target_schema_version": STAGING_SCHEMA_VERSION,
        "source_digest": source_before.get(source.name),
        "candidates_recomputed": candidate_count,
        "canonical_records_recomputed": canonical_count,
        "proposals_rebuilt": proposal_count,
        "reviews_preserved_in_history": len(reviews),
        "reviews_mapped": reviews_mapped,
        "reviews_unmapped": reviews_unmapped,
        "validation": validation,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Copy an Agent Worklog V4 staging database to a validated V5 database."
    )
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    arguments = parser.parse_args()
    try:
        report = migrate(arguments.source, arguments.destination)
    except (MigrationError, OSError, sqlite3.Error, ValueError) as exc:
        print(json.dumps({"result": "failed", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
