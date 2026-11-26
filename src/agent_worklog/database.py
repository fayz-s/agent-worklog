"""SQLite connection management and schema migrations."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .errors import WorklogError


SCHEMA_VERSION = 1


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


def connect(database: Path) -> sqlite3.Connection:
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database, timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    migrate(connection)
    return connection


def migrate(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    current = connection.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
    if current > SCHEMA_VERSION:
        raise WorklogError(f"Database schema version {current} is newer than supported version {SCHEMA_VERSION}")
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
