"""SQLite persistence adapter for the domain service."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence


class SQLiteRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._connection:
            yield

    def get_idempotent_response(self, key: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT response_json FROM idempotency_keys WHERE idempotency_key = ?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def save_idempotent_response(self, key: str, response: Mapping[str, Any], created_at: str) -> None:
        self._connection.execute(
            "INSERT INTO idempotency_keys(idempotency_key, response_json, created_at) VALUES (?, ?, ?)",
            (key, json.dumps(response, sort_keys=True, separators=(",", ":")), created_at),
        )

    def get_record(self, record_id: str) -> dict[str, Any] | None:
        row = self._connection.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
        return dict(row) if row else None

    def record_exists(self, record_id: str) -> bool:
        row = self._connection.execute("SELECT 1 FROM records WHERE id = ?", (record_id,)).fetchone()
        return row is not None

    def insert_record(self, values: Mapping[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connection.execute(
            f"INSERT INTO records ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608 - fixed internal columns
            tuple(values[column] for column in columns),
        )

    def update_record(self, record_id: str, values: Mapping[str, Any]) -> None:
        assignments = ", ".join(f"{column} = ?" for column in values)
        self._connection.execute(
            f"UPDATE records SET {assignments} WHERE id = ?",  # noqa: S608 - fixed internal columns
            (*values.values(), record_id),
        )

    def get_current_payload(self, record: Mapping[str, Any]) -> dict[str, Any]:
        revision_id = record.get("current_revision_id")
        if not revision_id:
            return {}
        row = self._connection.execute(
            "SELECT payload_json FROM record_revisions WHERE revision_id = ?", (revision_id,)
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def next_revision_number(self, record_id: str) -> int:
        row = self._connection.execute(
            "SELECT COALESCE(MAX(revision_number), 0) + 1 FROM record_revisions WHERE record_id = ?", (record_id,)
        ).fetchone()
        return int(row[0])

    def insert_revision(self, values: Mapping[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connection.execute(
            f"INSERT INTO record_revisions ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )

    def insert_event(self, values: Mapping[str, Any]) -> bool:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        cursor = self._connection.execute(
            f"INSERT OR IGNORE INTO record_events ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )
        return cursor.rowcount > 0

    def insert_link(self, values: Mapping[str, Any]) -> bool:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        cursor = self._connection.execute(
            f"INSERT OR IGNORE INTO record_links ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )
        return cursor.rowcount > 0

    def insert_relationship(self, values: Mapping[str, Any]) -> bool:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        cursor = self._connection.execute(
            f"INSERT OR IGNORE INTO record_relationships ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )
        return cursor.rowcount > 0

    def bind_session(self, session_id: str, record_type: str, record_id: str, updated_at: str) -> None:
        self._connection.execute(
            """
            INSERT INTO session_bindings(session_id, record_type, record_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id, record_type) DO UPDATE SET
                record_id = excluded.record_id,
                updated_at = excluded.updated_at
            """,
            (session_id, record_type, record_id, updated_at),
        )

    def get_session_bindings(self, session_id: str, record_type: str | None = None) -> list[dict[str, Any]]:
        sql = """
            SELECT r.* FROM session_bindings b
            JOIN records r ON r.id = b.record_id
            WHERE b.session_id = ? AND r.deleted_at IS NULL
        """
        parameters: list[Any] = [session_id]
        if record_type:
            sql += " AND b.record_type = ?"
            parameters.append(record_type)
        sql += " ORDER BY b.updated_at DESC"
        return [dict(row) for row in self._connection.execute(sql, parameters)]

    def find_by_link(self, target: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT DISTINCT r.* FROM record_links l
            JOIN records r ON r.id = l.record_id
            WHERE l.target = ? AND r.deleted_at IS NULL
            ORDER BY r.updated_at DESC
            """,
            (target,),
        )
        return [dict(row) for row in rows]

    def find_by_context(self, *, cwd: str | None, branch: str | None, project_id: str | None) -> list[dict[str, Any]]:
        clauses = ["r.deleted_at IS NULL"]
        parameters: list[Any] = []
        if project_id:
            clauses.append("r.project_id = ?")
            parameters.append(project_id)
        link_targets = [target for target in (cwd, branch) if target]
        if link_targets:
            placeholders = ", ".join("?" for _ in link_targets)
            clauses.append(
                f"EXISTS (SELECT 1 FROM record_links l WHERE l.record_id = r.id AND l.target IN ({placeholders}))"
            )
            parameters.extend(link_targets)
        if len(clauses) == 1:
            return []
        rows = self._connection.execute(
            f"SELECT r.* FROM records r WHERE {' AND '.join(clauses)} ORDER BY r.updated_at DESC LIMIT 10",
            parameters,
        )
        return [dict(row) for row in rows]

    def refresh_search(self, record_id: str, title: str, summary: str, payload_text: str) -> None:
        event_text = "\n".join(
            row[0]
            for row in self._connection.execute(
                "SELECT summary FROM record_events WHERE record_id = ? ORDER BY occurred_at", (record_id,)
            )
        )
        self._connection.execute("DELETE FROM record_search WHERE record_id = ?", (record_id,))
        self._connection.execute(
            "INSERT INTO record_search(record_id, title, summary, content) VALUES (?, ?, ?, ?)",
            (record_id, title, summary, f"{payload_text}\n{event_text}"),
        )

    def search_records(self, fts_query: str, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT r.* FROM record_search s
            JOIN records r ON r.id = s.record_id
            WHERE record_search MATCH ? AND r.deleted_at IS NULL
            ORDER BY bm25(record_search), r.updated_at DESC
            LIMIT ?
            """,
            (fts_query, limit),
        )
        return [dict(row) for row in rows]

    def query_records(
        self,
        *,
        clauses: Sequence[str],
        parameters: Sequence[Any],
        fts_query: str | None,
        date_column: str,
        from_time: str | None,
        to_time: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        joins = ""
        where = list(clauses)
        values = list(parameters)
        order = "r.updated_at DESC"
        if fts_query:
            joins = "JOIN record_search s ON s.record_id = r.id"
            where.append("record_search MATCH ?")
            values.append(fts_query)
            order = "bm25(record_search), r.updated_at DESC"
        if from_time:
            where.append(f"r.{date_column} >= ?")
            values.append(from_time)
        if to_time:
            where.append(f"r.{date_column} < ?")
            values.append(to_time)
        where.append("r.deleted_at IS NULL")
        values.append(limit)
        sql = f"SELECT DISTINCT r.* FROM records r {joins} WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?"
        return [dict(row) for row in self._connection.execute(sql, values)]

    def list_events(self, record_id: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM record_events WHERE record_id = ? ORDER BY occurred_at, event_id LIMIT ?",
            (record_id, limit),
        )
        return [dict(row) for row in rows]

    def list_links(self, record_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._connection.execute(
                "SELECT * FROM record_links WHERE record_id = ? ORDER BY link_type, target", (record_id,)
            )
        ]

    def list_relationships(self, record_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT * FROM record_relationships
            WHERE source_record_id = ? OR target_record_id = ?
            ORDER BY created_at, relationship_id
            """,
            (record_id, record_id),
        )
        return [dict(row) for row in rows]

    def list_revisions(self, record_id: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT * FROM record_revisions WHERE record_id = ?
            ORDER BY revision_number DESC LIMIT ?
            """,
            (record_id, limit),
        )
        return [dict(row) for row in rows]

    def insert_pending(self, values: Mapping[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connection.execute(
            f"INSERT INTO pending_captures ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )

    def get_pending(self, pending_id: str) -> dict[str, Any] | None:
        row = self._connection.execute("SELECT * FROM pending_captures WHERE pending_id = ?", (pending_id,)).fetchone()
        return dict(row) if row else None

    def list_pending(self) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM pending_captures WHERE status = 'pending' ORDER BY created_at"
        )
        return [dict(row) for row in rows]

    def resolve_pending(self, pending_id: str, status: str, resolved_at: str) -> None:
        self._connection.execute(
            "UPDATE pending_captures SET status = ?, resolved_at = ? WHERE pending_id = ?",
            (status, resolved_at, pending_id),
        )

    def insert_change(self, values: Mapping[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connection.execute(
            f"INSERT INTO changes ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )

    def export_changes(self, since: str | None = None) -> list[dict[str, Any]]:
        if since:
            rows = self._connection.execute(
                "SELECT * FROM changes WHERE occurred_at >= ? ORDER BY occurred_at, change_id", (since,)
            )
        else:
            rows = self._connection.execute("SELECT * FROM changes ORDER BY occurred_at, change_id")
        return [dict(row) for row in rows]

    def counts(self) -> dict[str, int]:
        return {
            "records": int(
                self._connection.execute("SELECT COUNT(*) FROM records WHERE deleted_at IS NULL").fetchone()[0]
            ),
            "events": int(self._connection.execute("SELECT COUNT(*) FROM record_events").fetchone()[0]),
            "pending": int(
                self._connection.execute("SELECT COUNT(*) FROM pending_captures WHERE status = 'pending'").fetchone()[0]
            ),
            "changes": int(self._connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0]),
        }

    def backup(self, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(destination)
        try:
            self._connection.backup(target)
        finally:
            target.close()
