"""SQLite connection management and schema migrations."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import unicodedata
from pathlib import Path

from .errors import AuthorityError, IntegrityError, LockedError, WorklogError


SCHEMA_VERSION = 6


MIGRATION_1 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE records (
    id TEXT PRIMARY KEY,
    record_type TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    project_id TEXT,
    workstream_id TEXT,
    type_status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    closed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    current_revision_id TEXT,
    created_by_agent TEXT,
    created_by_session TEXT,
    created_on_device TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE workstreams (
    id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(id),
    display_name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE record_revisions (
    revision_id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES records(id),
    revision_number INTEGER NOT NULL,
    schema_version INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    correction_reason TEXT,
    created_at TEXT NOT NULL,
    agent TEXT,
    session_id TEXT,
    device_id TEXT NOT NULL,
    UNIQUE(record_id, revision_number)
);

CREATE TABLE record_events (
    event_id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES records(id),
    event_type TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    agent TEXT,
    session_id TEXT,
    device_id TEXT NOT NULL,
    idempotency_key TEXT UNIQUE
);

CREATE TABLE record_links (
    link_id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES records(id),
    link_type TEXT NOT NULL,
    label TEXT,
    target TEXT NOT NULL,
    version_or_digest TEXT,
    role TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(record_id, link_type, target, role)
);

CREATE TABLE record_relationships (
    relationship_id TEXT PRIMARY KEY,
    source_record_id TEXT NOT NULL REFERENCES records(id),
    relationship TEXT NOT NULL,
    target_record_id TEXT NOT NULL REFERENCES records(id),
    created_at TEXT NOT NULL,
    agent TEXT,
    session_id TEXT,
    device_id TEXT NOT NULL,
    UNIQUE(source_record_id, relationship, target_record_id)
);

CREATE TABLE tags (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL UNIQUE
);

CREATE TABLE record_tags (
    record_id TEXT NOT NULL REFERENCES records(id),
    tag_id TEXT NOT NULL REFERENCES tags(id),
    PRIMARY KEY(record_id, tag_id)
);

CREATE TABLE session_bindings (
    session_id TEXT NOT NULL,
    record_type TEXT NOT NULL,
    record_id TEXT NOT NULL REFERENCES records(id),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(session_id, record_type)
);

CREATE TABLE pending_captures (
    pending_id TEXT PRIMARY KEY,
    session_id TEXT,
    proposed_record_type TEXT,
    candidates_json TEXT NOT NULL DEFAULT '[]',
    checkpoint_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE changes (
    change_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    device_id TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE report_targets (
    report_target_id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES records(id),
    target_type TEXT NOT NULL,
    external_reference TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unreported',
    last_reported_change_id TEXT,
    last_reported_at TEXT,
    UNIQUE(record_id, target_type, external_reference)
);

CREATE VIRTUAL TABLE record_search USING fts5(
    record_id UNINDEXED,
    title,
    summary,
    content,
    tokenize='unicode61'
);

CREATE INDEX records_type_status ON records(record_type, type_status);
CREATE INDEX records_project_updated ON records(project_id, updated_at);
CREATE INDEX records_workstream_updated ON records(workstream_id, updated_at);
CREATE INDEX records_started ON records(started_at);
CREATE INDEX records_closed ON records(closed_at);
CREATE INDEX events_record_time ON record_events(record_id, occurred_at);
CREATE INDEX events_type_time ON record_events(event_type, occurred_at);
CREATE INDEX links_lookup ON record_links(link_type, target);
CREATE INDEX relationships_target ON record_relationships(target_record_id, relationship);
CREATE INDEX pending_status_time ON pending_captures(status, created_at);
CREATE INDEX changes_time ON changes(occurred_at, change_id);
"""


MIGRATION_2 = """
CREATE TABLE IF NOT EXISTS application_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS relationships_one_containment_parent
ON record_relationships(source_record_id)
WHERE relationship = 'part-of';
"""


MIGRATION_3 = """
CREATE TABLE IF NOT EXISTS project_aliases (
    project_id TEXT NOT NULL REFERENCES projects(id),
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    alias_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(project_id, normalized_alias)
);

CREATE TABLE IF NOT EXISTS project_locators (
    locator_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    locator_type TEXT NOT NULL,
    value TEXT NOT NULL,
    normalized_value TEXT NOT NULL,
    role TEXT NOT NULL,
    scope TEXT NOT NULL,
    device_id TEXT,
    verified_at TEXT,
    verification_basis TEXT,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS project_locators_global_unique
ON project_locators(locator_type, normalized_value)
WHERE scope = 'global';

CREATE UNIQUE INDEX IF NOT EXISTS project_locators_device_unique
ON project_locators(locator_type, normalized_value, device_id)
WHERE scope = 'device';

CREATE TABLE IF NOT EXISTS project_evidence (
    evidence_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    evidence_type TEXT NOT NULL,
    target TEXT NOT NULL,
    role TEXT NOT NULL,
    version_or_digest TEXT,
    observed_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(project_id, evidence_type, target, role)
);

CREATE TABLE IF NOT EXISTS record_projects (
    record_id TEXT NOT NULL REFERENCES records(id),
    project_id TEXT NOT NULL REFERENCES projects(id),
    role TEXT NOT NULL,
    added_at TEXT NOT NULL,
    agent TEXT,
    session_id TEXT,
    device_id TEXT NOT NULL,
    PRIMARY KEY(record_id, project_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS record_projects_one_primary
ON record_projects(record_id)
WHERE role = 'primary';

CREATE INDEX IF NOT EXISTS record_projects_project_record
ON record_projects(project_id, record_id);

CREATE TABLE IF NOT EXISTS record_workstreams (
    record_id TEXT NOT NULL REFERENCES records(id),
    workstream_id TEXT NOT NULL REFERENCES workstreams(id),
    role TEXT NOT NULL,
    added_at TEXT NOT NULL,
    agent TEXT,
    session_id TEXT,
    device_id TEXT NOT NULL,
    PRIMARY KEY(record_id, workstream_id)
);

CREATE TABLE IF NOT EXISTS project_proposals (
    proposal_id TEXT PRIMARY KEY,
    suggested_project_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    normalized_display_name TEXT NOT NULL,
    confidence REAL NOT NULL,
    existence_basis TEXT NOT NULL,
    proposal_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    proposed_by_agent TEXT,
    proposed_by_session TEXT,
    proposed_on_device TEXT,
    reviewed_at TEXT,
    resolved_project_id TEXT REFERENCES projects(id),
    rejection_reason TEXT
);

CREATE INDEX IF NOT EXISTS project_proposals_status_created
ON project_proposals(status, created_at);
"""


MIGRATION_4 = """
CREATE TABLE IF NOT EXISTS workstream_aliases (
    workstream_id TEXT NOT NULL REFERENCES workstreams(id),
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    alias_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(workstream_id, normalized_alias)
);

CREATE INDEX IF NOT EXISTS workstream_aliases_lookup
ON workstream_aliases(normalized_alias, workstream_id);

CREATE TABLE IF NOT EXISTS record_aliases (
    record_id TEXT NOT NULL REFERENCES records(id),
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    added_at TEXT NOT NULL,
    PRIMARY KEY(record_id, normalized_alias)
);

CREATE INDEX IF NOT EXISTS record_aliases_lookup
ON record_aliases(normalized_alias, record_id);

CREATE INDEX IF NOT EXISTS record_workstreams_workstream_record
ON record_workstreams(workstream_id, record_id);

CREATE INDEX IF NOT EXISTS record_tags_tag_record
ON record_tags(tag_id, record_id);

CREATE INDEX IF NOT EXISTS tags_normalized_name_lookup
ON tags(normalized_name, id);

CREATE INDEX IF NOT EXISTS changes_entity_cursor
ON changes(entity_type, entity_id, occurred_at, change_id);
"""


MIGRATION_5 = """
CREATE TABLE IF NOT EXISTS workstream_proposals (
    proposal_id TEXT PRIMARY KEY,
    suggested_workstream_id TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(id),
    display_name TEXT NOT NULL,
    normalized_display_name TEXT NOT NULL,
    confidence REAL NOT NULL,
    proposal_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    proposed_by_agent TEXT,
    proposed_by_session TEXT,
    proposed_on_device TEXT,
    reviewed_at TEXT,
    resolved_workstream_id TEXT REFERENCES workstreams(id),
    rejection_reason TEXT
);

CREATE INDEX IF NOT EXISTS workstream_proposals_status_created
ON workstream_proposals(status, created_at);
"""


MIGRATION_6 = """
CREATE TABLE IF NOT EXISTS workstream_projects (
    workstream_id TEXT NOT NULL REFERENCES workstreams(id),
    project_id TEXT NOT NULL REFERENCES projects(id),
    added_at TEXT NOT NULL,
    PRIMARY KEY(workstream_id, project_id)
);

CREATE INDEX IF NOT EXISTS workstream_projects_project_workstream
ON workstream_projects(project_id, workstream_id);
"""


PROJECT_COLUMN_ADDITIONS = {
    "summary": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT 'active'",
    "existence_basis": "TEXT NOT NULL DEFAULT 'user_confirmed'",
    "project_created_at": "TEXT",
    "registered_at": "TEXT",
    "archived_at": "TEXT",
    "merged_into_project_id": "TEXT REFERENCES projects(id)",
    "registration_authority": "TEXT",
    "registered_by_agent": "TEXT",
    "registered_by_session": "TEXT",
    "registered_on_device": "TEXT",
}

PROJECT_PROPOSAL_COLUMN_ADDITIONS = {
    "proposed_by_agent": "TEXT",
    "proposed_by_session": "TEXT",
    "proposed_on_device": "TEXT",
}

WORKSTREAM_COLUMN_ADDITIONS = {
    "summary": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT 'active'",
    "registered_at": "TEXT",
    "archived_at": "TEXT",
    "registration_authority": "TEXT",
    "registered_by_agent": "TEXT",
    "registered_by_session": "TEXT",
    "registered_on_device": "TEXT",
    "merged_into_workstream_id": "TEXT REFERENCES workstreams(id)",
}

TAG_COLUMN_ADDITIONS = {
    "normalized_name": "TEXT",
}

PROJECT_V6_COLUMN_ADDITIONS = {
    "revision": "INTEGER NOT NULL DEFAULT 1",
}

WORKSTREAM_V6_COLUMN_ADDITIONS = {
    "revision": "INTEGER NOT NULL DEFAULT 1",
}

PROJECT_PROPOSAL_V6_COLUMN_ADDITIONS = {
    "revision": "INTEGER NOT NULL DEFAULT 1",
    "content_digest": "TEXT",
    "decision_reason": "TEXT",
}

WORKSTREAM_PROPOSAL_V6_COLUMN_ADDITIONS = {
    "revision": "INTEGER NOT NULL DEFAULT 1",
    "content_digest": "TEXT",
    "decision_reason": "TEXT",
}

PENDING_V6_COLUMN_ADDITIONS = {
    "revision": "INTEGER NOT NULL DEFAULT 1",
    "disposition_reason": "TEXT",
    "disposition_actor": "TEXT",
    "resolved_record_id": "TEXT",
    "resolution_fingerprint": "TEXT",
    "resolution_response_json": "TEXT",
}

IDEMPOTENCY_V6_COLUMN_ADDITIONS = {
    "request_fingerprint": "TEXT",
}

CHANGE_V6_COLUMN_ADDITIONS = {
    "actor": "TEXT",
    "session_id": "TEXT",
    "reason": "TEXT",
    "action_digest": "TEXT",
}


def _column_names(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _add_missing_columns(
    connection: sqlite3.Connection,
    table: str,
    additions: dict[str, str],
) -> None:
    present = _column_names(connection, table)
    for column, declaration in additions.items():
        if column not in present:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def _normalized_project_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(normalized.split())


def _legacy_aliases(aliases_json: str) -> list[str]:
    try:
        aliases = json.loads(aliases_json)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(aliases, list):
        return []
    return [
        alias.strip()
        for alias in aliases
        if isinstance(alias, str) and alias.strip()
    ]


def _ensure_project_schema(connection: sqlite3.Connection) -> None:
    """Finish migration 3 safely after an interrupted schema change."""

    _add_missing_columns(connection, "projects", PROJECT_COLUMN_ADDITIONS)
    connection.execute("UPDATE projects SET registered_at = created_at WHERE registered_at IS NULL")
    connection.executescript(MIGRATION_3)
    _add_missing_columns(
        connection,
        "project_proposals",
        PROJECT_PROPOSAL_COLUMN_ADDITIONS,
    )
    for project_id, display_name, created_at in connection.execute(
        "SELECT id, display_name, created_at FROM projects"
    ):
        connection.execute(
            """
            INSERT OR IGNORE INTO project_aliases(
                project_id, alias, normalized_alias, alias_type, created_at
            ) VALUES (?, ?, ?, 'name', ?)
            """,
            (project_id, display_name, _normalized_project_name(display_name), created_at),
        )


def _ensure_v4_schema(connection: sqlite3.Connection) -> None:
    """Finish migration 4 safely after an interrupted schema change."""

    _add_missing_columns(connection, "workstreams", WORKSTREAM_COLUMN_ADDITIONS)
    _add_missing_columns(connection, "tags", TAG_COLUMN_ADDITIONS)
    connection.execute(
        "UPDATE workstreams SET registered_at = created_at WHERE registered_at IS NULL"
    )
    for tag_id, display_name in connection.execute("SELECT id, display_name FROM tags"):
        connection.execute(
            "UPDATE tags SET normalized_name = ? WHERE id = ?",
            (_normalized_project_name(display_name), tag_id),
        )
    connection.executescript(MIGRATION_4)
    for workstream_id, display_name, aliases_json, created_at in connection.execute(
        "SELECT id, display_name, aliases_json, created_at FROM workstreams"
    ):
        aliases = [(display_name, "name")]
        aliases.extend(
            (alias, "name") for alias in _legacy_aliases(aliases_json)
        )
        for alias, alias_type in aliases:
            connection.execute(
                """
                INSERT OR IGNORE INTO workstream_aliases(
                    workstream_id, alias, normalized_alias, alias_type, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    workstream_id,
                    alias,
                    _normalized_project_name(alias),
                    alias_type,
                    created_at,
                ),
            )
    primary_conflict = connection.execute(
        "SELECT 1 FROM record_workstreams WHERE role = 'primary' "
        "GROUP BY record_id HAVING COUNT(*) > 1 LIMIT 1"
    ).fetchone()
    if primary_conflict is None:
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS record_workstreams_one_primary "
            "ON record_workstreams(record_id) WHERE role = 'primary'"
        )


def _ensure_v5_schema(connection: sqlite3.Connection) -> None:
    """Finish migration 5 safely after an interrupted schema change."""

    _add_missing_columns(connection, "workstreams", WORKSTREAM_COLUMN_ADDITIONS)
    connection.executescript(MIGRATION_5)


def _ensure_v6_schema(connection: sqlite3.Connection) -> None:
    """Add Target V3 concurrency, authority, and workstream membership state."""

    _add_missing_columns(connection, "projects", PROJECT_V6_COLUMN_ADDITIONS)
    _add_missing_columns(connection, "workstreams", WORKSTREAM_V6_COLUMN_ADDITIONS)
    _add_missing_columns(
        connection, "project_proposals", PROJECT_PROPOSAL_V6_COLUMN_ADDITIONS
    )
    _add_missing_columns(
        connection, "workstream_proposals", WORKSTREAM_PROPOSAL_V6_COLUMN_ADDITIONS
    )
    _add_missing_columns(connection, "pending_captures", PENDING_V6_COLUMN_ADDITIONS)
    _add_missing_columns(connection, "idempotency_keys", IDEMPOTENCY_V6_COLUMN_ADDITIONS)
    _add_missing_columns(connection, "changes", CHANGE_V6_COLUMN_ADDITIONS)
    connection.executescript(MIGRATION_6)
    connection.execute(
        "INSERT OR IGNORE INTO workstream_projects(workstream_id, project_id, added_at) "
        "SELECT id, project_id, COALESCE(registered_at, created_at) FROM workstreams "
        "WHERE project_id IS NOT NULL"
    )


def _is_owner_private(path: Path) -> bool:
    if os.name == "nt":
        return True
    return stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


def _ensure_private_existing(path: Path, *, kind: str) -> None:
    if not _is_owner_private(path):
        raise AuthorityError(
            f"{kind} permissions are not owner-private: {path}",
            code="unsafe_storage_permissions",
            details={"path": str(path), "required": "owner-only"},
            next_actions=["Run agent-worklog doctor for the exact confirmed remediation."],
        )


def _prepare_writable_database(database: Path) -> None:
    if database.parent.exists():
        _ensure_private_existing(database.parent, kind="Database directory")
    else:
        database.parent.mkdir(mode=0o700, parents=True)
        if os.name != "nt":
            os.chmod(database.parent, 0o700)
    if database.exists():
        _ensure_private_existing(database, kind="Database file")


def connect(database: Path, *, read_only: bool = False) -> sqlite3.Connection:
    database = database.expanduser().resolve()
    try:
        if read_only:
            if not database.is_file():
                raise IntegrityError(
                    f"Worklog storage does not exist: {database}",
                    code="storage_absent",
                )
            _ensure_private_existing(database.parent, kind="Database directory")
            _ensure_private_existing(database, kind="Database file")
            uri = f"{database.as_uri()}?mode=ro"
            connection = sqlite3.connect(uri, timeout=5.0, uri=True)
        else:
            _prepare_writable_database(database)
            connection = sqlite3.connect(database, timeout=5.0)
            if os.name != "nt":
                os.chmod(database, 0o600)
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).casefold() or "busy" in str(exc).casefold():
            raise LockedError(f"Unable to open locked Worklog storage: {database}") from exc
        raise IntegrityError(
            f"Unable to open Worklog storage: {database}",
            code="storage_open_failed",
            details={"path": str(database)},
        ) from exc
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    if read_only:
        connection.execute("PRAGMA query_only = ON")
        _validate_read_only_schema(connection)
        return connection
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    if os.name != "nt":
        for sidecar in (database.with_name(database.name + "-wal"), database.with_name(database.name + "-shm")):
            if sidecar.exists():
                os.chmod(sidecar, 0o600)
    try:
        migrate(connection)
    except Exception:
        connection.close()
        raise
    return connection


def _validate_read_only_schema(connection: sqlite3.Connection) -> None:
    try:
        row = connection.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        connection.close()
        if "locked" in str(exc).casefold() or "busy" in str(exc).casefold():
            raise LockedError("Worklog storage is locked by another process") from exc
        raise IntegrityError(
            "Worklog storage is not initialized; open it once with write access before reading"
            , code="schema_uninitialized"
        ) from exc
    current = int(row[0])
    if current != SCHEMA_VERSION:
        connection.close()
        if current > SCHEMA_VERSION:
            raise IntegrityError(
                f"Database schema version {current} is newer than supported version {SCHEMA_VERSION}"
                , code="schema_newer"
            )
        raise IntegrityError(
            f"Database schema version {current} requires migration to {SCHEMA_VERSION}; "
            "open it once with write access before reading"
            , code="schema_migration_required"
        )


def migrate(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    current = connection.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
    if current > SCHEMA_VERSION:
        raise IntegrityError(
            f"Database schema version {current} is newer than supported version {SCHEMA_VERSION}",
            code="schema_newer",
        )
    if current < 1:
        try:
            connection.executescript(MIGRATION_1)
        except sqlite3.OperationalError as exc:
            if "fts5" in str(exc).lower():
                raise WorklogError("This SQLite build does not provide required FTS5 support") from exc
            raise
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
            "VALUES (1, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"
        )
        connection.commit()
        current = 1
    if current < 2:
        connection.executescript(MIGRATION_2)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
            "VALUES (2, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"
        )
        connection.commit()
        current = 2
    if current < 3:
        _ensure_project_schema(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
            "VALUES (3, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"
        )
        connection.commit()
        current = 3
    elif current == 3:
        _ensure_project_schema(connection)
        connection.commit()
    if current < 4:
        _ensure_v4_schema(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
            "VALUES (4, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"
        )
        connection.commit()
        current = 4
    elif current == 4:
        _ensure_v4_schema(connection)
        connection.commit()
    if current < 5:
        _ensure_v5_schema(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
            "VALUES (5, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"
        )
        connection.commit()
        current = 5
    elif current == 5:
        _ensure_v5_schema(connection)
        connection.commit()
    if current < 6:
        _ensure_v6_schema(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
            "VALUES (6, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"
        )
        connection.commit()
    elif current == 6:
        _ensure_v6_schema(connection)
        connection.commit()
