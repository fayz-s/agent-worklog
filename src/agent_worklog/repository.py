"""SQLite persistence adapter for the domain service."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .errors import ConflictError


class SQLiteRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    @contextmanager
    def transaction(self) -> Iterator[None]:
        if not self._connection.in_transaction:
            with self._connection:
                yield
            return
        savepoint = f"worklog_{uuid.uuid4().hex}"
        self._connection.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
        except Exception:
            self._connection.execute(f"ROLLBACK TO {savepoint}")
            self._connection.execute(f"RELEASE {savepoint}")
            raise
        else:
            self._connection.execute(f"RELEASE {savepoint}")

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """Hold a stable SQLite snapshot across related read statements."""

        savepoint = f"worklog_read_{uuid.uuid4().hex}"
        self._connection.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
        except Exception:
            self._connection.execute(f"ROLLBACK TO {savepoint}")
            self._connection.execute(f"RELEASE {savepoint}")
            raise
        else:
            self._connection.execute(f"RELEASE {savepoint}")

    def get_idempotent_response(
        self,
        key: str,
        request_fingerprint: str | None = None,
    ) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT response_json, request_fingerprint FROM idempotency_keys "
            "WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if not row:
            return None
        stored_fingerprint = row[1]
        if request_fingerprint is not None and stored_fingerprint != request_fingerprint:
            raise ConflictError(
                "Idempotency key was already used for a different request",
                code="idempotency_conflict",
            )
        return json.loads(row[0])

    def save_idempotent_response(
        self,
        key: str,
        response: Mapping[str, Any],
        created_at: str,
        request_fingerprint: str | None = None,
    ) -> None:
        self._connection.execute(
            "INSERT INTO idempotency_keys("
            "idempotency_key, response_json, created_at, request_fingerprint"
            ") VALUES (?, ?, ?, ?)",
            (
                key,
                json.dumps(response, sort_keys=True, separators=(",", ":")),
                created_at,
                request_fingerprint,
            ),
        )

    def get_record(self, record_id: str) -> dict[str, Any] | None:
        row = self._connection.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
        return dict(row) if row else None

    def list_records(self) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM records WHERE deleted_at IS NULL ORDER BY created_at, id"
        )
        return [dict(row) for row in rows]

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

    def current_revision_number(self, record_id: str) -> int:
        row = self._connection.execute(
            "SELECT COALESCE(MAX(revision_number), 0) FROM record_revisions WHERE record_id = ?",
            (record_id,),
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

    def delete_relationship(self, source_record_id: str, relationship: str, target_record_id: str) -> bool:
        cursor = self._connection.execute(
            "DELETE FROM record_relationships "
            "WHERE source_record_id = ? AND relationship = ? AND target_record_id = ?",
            (source_record_id, relationship, target_record_id),
        )
        return cursor.rowcount > 0

    def get_parent(self, record_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            """
            SELECT r.* FROM record_relationships rel
            JOIN records r ON r.id = rel.target_record_id
            WHERE rel.source_record_id = ? AND rel.relationship = 'part-of'
              AND r.deleted_at IS NULL
            """,
            (record_id,),
        ).fetchone()
        return dict(row) if row else None

    def find_children(self, parent_record_id: str, record_type: str | None = None) -> list[dict[str, Any]]:
        sql = """
            SELECT r.* FROM record_relationships rel
            JOIN records r ON r.id = rel.source_record_id
            WHERE rel.target_record_id = ? AND rel.relationship = 'part-of'
              AND r.deleted_at IS NULL
        """
        parameters: list[Any] = [parent_record_id]
        if record_type:
            sql += " AND r.record_type = ?"
            parameters.append(record_type)
        sql += " ORDER BY r.updated_at DESC LIMIT 100"
        return [dict(row) for row in self._connection.execute(sql, parameters)]

    def ancestor_chain(self, record_id: str, *, limit: int = 65) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            WITH RECURSIVE ancestors(id, depth, path) AS (
                SELECT target_record_id, 1, ',' || source_record_id || ',' || target_record_id || ','
                FROM record_relationships
                WHERE source_record_id = ? AND relationship = 'part-of'
                UNION ALL
                SELECT rel.target_record_id, ancestors.depth + 1,
                       ancestors.path || rel.target_record_id || ','
                FROM record_relationships rel
                JOIN ancestors ON rel.source_record_id = ancestors.id
                WHERE rel.relationship = 'part-of' AND ancestors.depth < ?
                  AND instr(ancestors.path, ',' || rel.target_record_id || ',') = 0
            )
            SELECT r.*, ancestors.depth FROM ancestors
            JOIN records r ON r.id = ancestors.id
            WHERE r.deleted_at IS NULL
            ORDER BY ancestors.depth
            """,
            (record_id, limit),
        )
        return [dict(row) for row in rows]

    def hierarchy_rows(
        self, root_record_id: str, *, depth: int, limit: int, offset: int = 0
    ) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            WITH RECURSIVE tree(id, parent_id, depth, path) AS (
                SELECT ?, NULL, 0, ',' || ? || ','
                UNION ALL
                SELECT rel.source_record_id, rel.target_record_id, tree.depth + 1,
                       tree.path || rel.source_record_id || ','
                FROM record_relationships rel
                JOIN tree ON rel.target_record_id = tree.id
                WHERE rel.relationship = 'part-of' AND tree.depth < ?
                  AND instr(tree.path, ',' || rel.source_record_id || ',') = 0
            )
            SELECT r.*, tree.parent_id, tree.depth FROM tree
            JOIN records r ON r.id = tree.id
            WHERE r.deleted_at IS NULL
            ORDER BY tree.depth, r.started_at, r.id
            LIMIT ? OFFSET ?
            """,
            (root_record_id, root_record_id, depth, limit, offset),
        )
        return [dict(row) for row in rows]

    def hierarchy_rollup(self, root_record_id: str, *, depth: int) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            WITH RECURSIVE tree(id, depth, path) AS (
                SELECT ?, 0, ',' || ? || ','
                UNION ALL
                SELECT rel.source_record_id, tree.depth + 1,
                       tree.path || rel.source_record_id || ','
                FROM record_relationships rel
                JOIN tree ON rel.target_record_id = tree.id
                WHERE rel.relationship = 'part-of' AND tree.depth < ?
                  AND instr(tree.path, ',' || rel.source_record_id || ',') = 0
            )
            SELECT r.record_type, r.type_status, COUNT(*) AS count,
                   SUM(CASE WHEN tree.depth = 1 THEN 1 ELSE 0 END) AS direct_count
            FROM tree JOIN records r ON r.id = tree.id
            WHERE tree.depth > 0 AND r.deleted_at IS NULL
            GROUP BY r.record_type, r.type_status
            ORDER BY r.record_type, r.type_status
            """,
            (root_record_id, root_record_id, depth),
        )
        return [dict(row) for row in rows]

    def max_hierarchy_depth(self) -> int:
        row = self._connection.execute(
            """
            WITH RECURSIVE tree(id, depth, path) AS (
                SELECT r.id, 0, ',' || r.id || ',' FROM records r
                WHERE r.deleted_at IS NULL AND NOT EXISTS (
                    SELECT 1 FROM record_relationships rel
                    WHERE rel.source_record_id = r.id AND rel.relationship = 'part-of'
                )
                UNION ALL
                SELECT rel.source_record_id, tree.depth + 1,
                       tree.path || rel.source_record_id || ','
                FROM record_relationships rel
                JOIN tree ON rel.target_record_id = tree.id
                WHERE rel.relationship = 'part-of'
                  AND instr(tree.path, ',' || rel.source_record_id || ',') = 0
            )
            SELECT COALESCE(MAX(depth), 0) FROM tree
            """
        ).fetchone()
        return int(row[0])

    def subtree_height(self, record_id: str) -> int:
        row = self._connection.execute(
            """
            WITH RECURSIVE descendants(id, depth, path) AS (
                SELECT ?, 0, ',' || ? || ','
                UNION ALL
                SELECT rel.source_record_id, descendants.depth + 1,
                       descendants.path || rel.source_record_id || ','
                FROM record_relationships rel
                JOIN descendants ON rel.target_record_id = descendants.id
                WHERE rel.relationship = 'part-of'
                  AND instr(descendants.path, ',' || rel.source_record_id || ',') = 0
            )
            SELECT COALESCE(MAX(depth), 0) FROM descendants
            """,
            (record_id, record_id),
        ).fetchone()
        return int(row[0])

    def get_setting(self, key: str) -> Any | None:
        row = self._connection.execute(
            "SELECT value_json FROM application_settings WHERE key = ?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def set_setting(self, key: str, value: Any, updated_at: str) -> None:
        self._connection.execute(
            """
            INSERT INTO application_settings(key, value_json, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
            """,
            (key, json.dumps(value, sort_keys=True, separators=(",", ":")), updated_at),
        )

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = self._connection.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return dict(row) if row else None

    def project_exists(self, project_id: str) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM projects WHERE id = ? AND status = 'active'", (project_id,)
        ).fetchone() is not None

    def insert_project(self, values: Mapping[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connection.execute(
            f"INSERT INTO projects ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )

    def update_project(self, project_id: str, values: Mapping[str, Any]) -> None:
        assignments = ", ".join(f"{column} = ?" for column in values)
        self._connection.execute(
            f"UPDATE projects SET {assignments} WHERE id = ?",  # noqa: S608
            (*values.values(), project_id),
        )

    def insert_project_alias(self, values: Mapping[str, Any]) -> bool:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        cursor = self._connection.execute(
            f"INSERT OR IGNORE INTO project_aliases ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )
        return cursor.rowcount > 0

    def replace_project_aliases(
        self,
        project_id: str,
        aliases: Sequence[Mapping[str, Any]],
    ) -> None:
        self._connection.execute(
            "DELETE FROM project_aliases WHERE project_id = ?", (project_id,)
        )
        for alias in aliases:
            self.insert_project_alias(alias)

    def merge_project(self, source_id: str, target_id: str, *, now: str) -> None:
        memberships = self._connection.execute(
            "SELECT * FROM record_projects WHERE project_id = ? ORDER BY record_id",
            (source_id,),
        ).fetchall()
        for source in memberships:
            target = self._connection.execute(
                "SELECT role FROM record_projects WHERE record_id = ? AND project_id = ?",
                (source["record_id"], target_id),
            ).fetchone()
            if target:
                role = "primary" if "primary" in {source["role"], target["role"]} else "related"
                self._connection.execute(
                    "DELETE FROM record_projects WHERE record_id = ? AND project_id = ?",
                    (source["record_id"], source_id),
                )
                self._connection.execute(
                    "UPDATE record_projects SET role = ?, added_at = ? "
                    "WHERE record_id = ? AND project_id = ?",
                    (role, now, source["record_id"], target_id),
                )
            else:
                self._connection.execute(
                    "UPDATE record_projects SET project_id = ?, added_at = ? "
                    "WHERE record_id = ? AND project_id = ?",
                    (target_id, now, source["record_id"], source_id),
                )

        self._connection.execute(
            "DELETE FROM project_aliases WHERE project_id = ? AND normalized_alias IN "
            "(SELECT normalized_alias FROM project_aliases WHERE project_id = ?)",
            (source_id, target_id),
        )
        self._connection.execute(
            "UPDATE project_aliases SET project_id = ? WHERE project_id = ?",
            (target_id, source_id),
        )
        self._connection.execute(
            "DELETE FROM project_locators WHERE project_id = ? AND EXISTS ("
            "SELECT 1 FROM project_locators target WHERE target.project_id = ? "
            "AND target.locator_type = project_locators.locator_type "
            "AND target.normalized_value = project_locators.normalized_value "
            "AND COALESCE(target.device_id, '') = COALESCE(project_locators.device_id, ''))",
            (source_id, target_id),
        )
        self._connection.execute(
            "UPDATE project_locators SET project_id = ? WHERE project_id = ?",
            (target_id, source_id),
        )
        self._connection.execute(
            "DELETE FROM project_evidence WHERE project_id = ? AND EXISTS ("
            "SELECT 1 FROM project_evidence target WHERE target.project_id = ? "
            "AND target.evidence_type = project_evidence.evidence_type "
            "AND target.target = project_evidence.target AND target.role = project_evidence.role)",
            (source_id, target_id),
        )
        self._connection.execute(
            "UPDATE project_evidence SET project_id = ? WHERE project_id = ?",
            (target_id, source_id),
        )
        self._connection.execute(
            "UPDATE workstreams SET project_id = ?, updated_at = ? WHERE project_id = ?",
            (target_id, now, source_id),
        )
        self._connection.execute(
            "DELETE FROM workstream_projects WHERE project_id = ? AND workstream_id IN "
            "(SELECT workstream_id FROM workstream_projects WHERE project_id = ?)",
            (source_id, target_id),
        )
        self._connection.execute(
            "UPDATE workstream_projects SET project_id = ?, added_at = ? WHERE project_id = ?",
            (target_id, now, source_id),
        )

    def insert_project_locator(self, values: Mapping[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connection.execute(
            f"INSERT INTO project_locators ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )

    def insert_project_evidence(self, values: Mapping[str, Any]) -> bool:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        cursor = self._connection.execute(
            f"INSERT OR IGNORE INTO project_evidence ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )
        return cursor.rowcount > 0

    def list_projects(
        self, *, status: str | None = None, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM projects"
        parameters: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            parameters.append(status)
        sql += " ORDER BY display_name, id LIMIT ? OFFSET ?"
        parameters.extend((limit, offset))
        return [dict(row) for row in self._connection.execute(sql, parameters)]

    def find_projects_by_name(self, normalized_name: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT DISTINCT p.* FROM projects p
            LEFT JOIN project_aliases a ON a.project_id = p.id
            WHERE lower(p.display_name) = ? OR a.normalized_alias = ?
            ORDER BY p.id
            """,
            (normalized_name, normalized_name),
        )
        return [dict(row) for row in rows]

    def find_project_by_locator(
        self,
        locator_type: str,
        normalized_value: str,
        *,
        device_id: str | None,
    ) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT DISTINCT p.* FROM project_locators l
            JOIN projects p ON p.id = l.project_id
            WHERE l.locator_type = ? AND l.normalized_value = ?
              AND (l.scope = 'global' OR l.device_id = ?)
            ORDER BY p.id
            """,
            (locator_type, normalized_value, device_id),
        )
        return [dict(row) for row in rows]

    def list_project_aliases(self, project_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._connection.execute(
                "SELECT * FROM project_aliases WHERE project_id = ? ORDER BY alias_type, alias",
                (project_id,),
            )
        ]

    def list_project_locators(self, project_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._connection.execute(
                "SELECT * FROM project_locators WHERE project_id = ? ORDER BY role, locator_type, value",
                (project_id,),
            )
        ]

    def list_project_evidence(self, project_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._connection.execute(
                "SELECT * FROM project_evidence WHERE project_id = ? ORDER BY observed_at, evidence_id",
                (project_id,),
            )
        ]

    def list_record_projects(self, record_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT rp.*, p.display_name, p.status AS project_status
            FROM record_projects rp JOIN projects p ON p.id = rp.project_id
            WHERE rp.record_id = ?
            ORDER BY CASE rp.role WHEN 'primary' THEN 0 ELSE 1 END, p.display_name, p.id
            """,
            (record_id,),
        )
        return [dict(row) for row in rows]

    def replace_record_projects(
        self,
        record_id: str,
        memberships: Sequence[Mapping[str, Any]],
    ) -> None:
        self._connection.execute("DELETE FROM record_projects WHERE record_id = ?", (record_id,))
        for membership in memberships:
            columns = tuple(membership)
            placeholders = ", ".join("?" for _ in columns)
            self._connection.execute(
                f"INSERT INTO record_projects ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
                tuple(membership[column] for column in columns),
            )

    def get_workstream(self, workstream_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT * FROM workstreams WHERE id = ?", (workstream_id,)
        ).fetchone()
        return dict(row) if row else None

    def workstream_exists(self, workstream_id: str) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM workstreams WHERE id = ? AND status = 'active'",
            (workstream_id,),
        ).fetchone() is not None

    def insert_workstream(self, values: Mapping[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connection.execute(
            f"INSERT INTO workstreams ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )

    def update_workstream(self, workstream_id: str, values: Mapping[str, Any]) -> None:
        assignments = ", ".join(f"{column} = ?" for column in values)
        self._connection.execute(
            f"UPDATE workstreams SET {assignments} WHERE id = ?",  # noqa: S608
            (*values.values(), workstream_id),
        )

    def list_workstream_projects(self, workstream_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._connection.execute(
                "SELECT wp.*, p.display_name, p.status AS project_status "
                "FROM workstream_projects wp JOIN projects p ON p.id = wp.project_id "
                "WHERE wp.workstream_id = ? ORDER BY p.display_name, p.id",
                (workstream_id,),
            )
        ]

    def replace_workstream_projects(
        self,
        workstream_id: str,
        project_ids: Sequence[str],
        *,
        added_at: str,
    ) -> None:
        self._connection.execute(
            "DELETE FROM workstream_projects WHERE workstream_id = ?", (workstream_id,)
        )
        self._connection.executemany(
            "INSERT INTO workstream_projects(workstream_id, project_id, added_at) "
            "VALUES (?, ?, ?)",
            [(workstream_id, project_id, added_at) for project_id in project_ids],
        )

    def project_ids_for_workstreams(self, workstream_ids: Sequence[str]) -> dict[str, set[str]]:
        if not workstream_ids:
            return {}
        placeholders = ", ".join("?" for _ in workstream_ids)
        rows = self._connection.execute(
            "SELECT wp.workstream_id, wp.project_id FROM workstream_projects wp "
            "JOIN projects p ON p.id = wp.project_id "
            f"WHERE wp.workstream_id IN ({placeholders}) AND p.status = 'active'",
            tuple(workstream_ids),
        )
        output = {workstream_id: set() for workstream_id in workstream_ids}
        for row in rows:
            output[str(row[0])].add(str(row[1]))
        return output

    def record_ids_affected_by_project(self, project_id: str) -> list[str]:
        rows = self._connection.execute(
            "SELECT DISTINCT record_id FROM ("
            "SELECT rp.record_id FROM record_projects rp WHERE rp.project_id = ? "
            "UNION ALL "
            "SELECT rw.record_id FROM record_workstreams rw "
            "JOIN workstream_projects wp ON wp.workstream_id = rw.workstream_id "
            "WHERE wp.project_id = ?) ORDER BY record_id",
            (project_id, project_id),
        )
        return [str(row[0]) for row in rows]

    def record_ids_for_workstream(self, workstream_id: str) -> list[str]:
        return [
            str(row[0])
            for row in self._connection.execute(
                "SELECT record_id FROM record_workstreams WHERE workstream_id = ? "
                "ORDER BY record_id",
                (workstream_id,),
            )
        ]

    def membership_conflicts(self) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT rw.record_id, rw.workstream_id
            FROM record_workstreams rw
            JOIN workstreams w ON w.id = rw.workstream_id
            WHERE w.status = 'active'
              AND NOT EXISTS (
                SELECT 1
                FROM record_projects rp
                JOIN projects rp_project ON rp_project.id = rp.project_id
                JOIN workstream_projects wp
                  ON wp.workstream_id = rw.workstream_id
                 AND wp.project_id = rp.project_id
                JOIN projects ws_project ON ws_project.id = wp.project_id
                WHERE rp.record_id = rw.record_id
                  AND rp_project.status = 'active'
                  AND ws_project.status = 'active'
              )
            ORDER BY rw.record_id, rw.workstream_id
            """
        )
        return [dict(row) for row in rows]

    def insert_workstream_alias(self, values: Mapping[str, Any]) -> bool:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        cursor = self._connection.execute(
            f"INSERT OR IGNORE INTO workstream_aliases ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )
        return cursor.rowcount > 0

    def replace_workstream_aliases(
        self,
        workstream_id: str,
        aliases: Sequence[Mapping[str, Any]],
    ) -> None:
        self._connection.execute(
            "DELETE FROM workstream_aliases WHERE workstream_id = ?", (workstream_id,)
        )
        for alias in aliases:
            self.insert_workstream_alias(alias)

    def find_workstreams_by_name(
        self,
        normalized_name: str,
        *,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        parameters: list[Any] = [normalized_name, normalized_name]
        project_clause = ""
        if project_id:
            project_clause = (
                " AND EXISTS (SELECT 1 FROM workstream_projects wp "
                "WHERE wp.workstream_id = w.id AND wp.project_id = ?)"
            )
            parameters.append(project_id)
        rows = self._connection.execute(
            "SELECT DISTINCT w.* FROM workstreams w "
            "LEFT JOIN workstream_aliases a ON a.workstream_id = w.id "
            "WHERE (lower(w.display_name) = ? OR a.normalized_alias = ?)"
            f"{project_clause} ORDER BY w.id",  # noqa: S608 - fixed optional clause
            parameters,
        )
        return [dict(row) for row in rows]

    def merge_workstream(self, source_id: str, target_id: str, *, now: str) -> None:
        memberships = self._connection.execute(
            "SELECT * FROM record_workstreams WHERE workstream_id = ? ORDER BY record_id",
            (source_id,),
        ).fetchall()
        for source in memberships:
            target = self._connection.execute(
                "SELECT role FROM record_workstreams WHERE record_id = ? AND workstream_id = ?",
                (source["record_id"], target_id),
            ).fetchone()
            if target:
                role = "primary" if "primary" in {source["role"], target["role"]} else "related"
                self._connection.execute(
                    "DELETE FROM record_workstreams WHERE record_id = ? AND workstream_id = ?",
                    (source["record_id"], source_id),
                )
                self._connection.execute(
                    "UPDATE record_workstreams SET role = ?, added_at = ? "
                    "WHERE record_id = ? AND workstream_id = ?",
                    (role, now, source["record_id"], target_id),
                )
            else:
                self._connection.execute(
                    "UPDATE record_workstreams SET workstream_id = ?, added_at = ? "
                    "WHERE record_id = ? AND workstream_id = ?",
                    (target_id, now, source["record_id"], source_id),
                )
        self._connection.execute(
            "DELETE FROM workstream_aliases WHERE workstream_id = ? AND normalized_alias IN "
            "(SELECT normalized_alias FROM workstream_aliases WHERE workstream_id = ?)",
            (source_id, target_id),
        )
        self._connection.execute(
            "UPDATE workstream_aliases SET workstream_id = ? WHERE workstream_id = ?",
            (target_id, source_id),
        )

    def list_workstreams(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if project_id:
            clauses.append(
                "EXISTS (SELECT 1 FROM workstream_projects wp "
                "WHERE wp.workstream_id = workstreams.id AND wp.project_id = ?)"
            )
            parameters.append(project_id)
        if status:
            clauses.append("status = ?")
            parameters.append(status)
        sql = "SELECT * FROM workstreams"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY display_name, id LIMIT ? OFFSET ?"
        parameters.extend((limit, offset))
        return [dict(row) for row in self._connection.execute(sql, parameters)]

    def list_workstream_aliases(self, workstream_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM workstream_aliases WHERE workstream_id = ? "
            "ORDER BY alias_type, alias",
            (workstream_id,),
        )
        return [dict(row) for row in rows]

    def list_record_workstreams(self, record_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT rw.*, w.display_name, w.status AS workstream_status, w.project_id
            FROM record_workstreams rw JOIN workstreams w ON w.id = rw.workstream_id
            WHERE rw.record_id = ?
            ORDER BY CASE rw.role WHEN 'primary' THEN 0 ELSE 1 END, w.display_name, w.id
            """,
            (record_id,),
        )
        return [dict(row) for row in rows]

    def replace_record_workstreams(
        self,
        record_id: str,
        memberships: Sequence[Mapping[str, Any]],
    ) -> None:
        self._connection.execute(
            "DELETE FROM record_workstreams WHERE record_id = ?", (record_id,)
        )
        for membership in memberships:
            columns = tuple(membership)
            placeholders = ", ".join("?" for _ in columns)
            self._connection.execute(
                f"INSERT INTO record_workstreams ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
                tuple(membership[column] for column in columns),
            )

    def list_record_facets(self, record_id: str) -> list[str]:
        rows = self._connection.execute(
            """
            SELECT t.display_name FROM record_tags rt JOIN tags t ON t.id = rt.tag_id
            WHERE rt.record_id = ? ORDER BY t.display_name, t.id
            """,
            (record_id,),
        )
        return [str(row[0]) for row in rows]

    def replace_record_facets(
        self,
        record_id: str,
        facets: Sequence[tuple[str, str]],
    ) -> None:
        self._connection.execute("DELETE FROM record_tags WHERE record_id = ?", (record_id,))
        for normalized, display_name in facets:
            row = self._connection.execute(
                "SELECT id FROM tags WHERE normalized_name = ?", (normalized,)
            ).fetchone()
            if row is None:
                tag_id = f"TAG-{uuid.uuid4().hex.upper()}"
                self._connection.execute(
                    "INSERT INTO tags(id, display_name, normalized_name) VALUES (?, ?, ?)",
                    (tag_id, display_name, normalized),
                )
            else:
                tag_id = str(row[0])
            self._connection.execute(
                "INSERT INTO record_tags(record_id, tag_id) VALUES (?, ?)",
                (record_id, tag_id),
            )

    def list_record_aliases(self, record_id: str) -> list[str]:
        rows = self._connection.execute(
            "SELECT alias FROM record_aliases WHERE record_id = ? ORDER BY alias, normalized_alias",
            (record_id,),
        )
        return [str(row[0]) for row in rows]

    def replace_record_aliases(
        self,
        record_id: str,
        aliases: Sequence[tuple[str, str]],
        *,
        added_at: str,
    ) -> None:
        self._connection.execute("DELETE FROM record_aliases WHERE record_id = ?", (record_id,))
        self._connection.executemany(
            "INSERT INTO record_aliases(record_id, alias, normalized_alias, added_at) "
            "VALUES (?, ?, ?, ?)",
            [(record_id, alias, normalized, added_at) for normalized, alias in aliases],
        )

    def find_by_alias(self, normalized_alias: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT r.* FROM record_aliases a JOIN records r ON r.id = a.record_id
            WHERE a.normalized_alias = ? AND r.deleted_at IS NULL
            ORDER BY r.updated_at DESC, r.id
            """,
            (normalized_alias,),
        )
        return [dict(row) for row in rows]

    def insert_project_proposal(self, values: Mapping[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connection.execute(
            f"INSERT INTO project_proposals ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )

    def get_project_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT * FROM project_proposals WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_project_proposals(
        self, *, status: str = "pending", limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM project_proposals WHERE status = ? "
            "ORDER BY created_at, proposal_id LIMIT ? OFFSET ?",
            (status, limit, offset),
        )
        return [dict(row) for row in rows]

    def resolve_project_proposal(
        self,
        proposal_id: str,
        *,
        status: str,
        reviewed_at: str,
        resolved_project_id: str | None = None,
        rejection_reason: str | None = None,
        decision_reason: str | None = None,
    ) -> None:
        self._connection.execute(
            """
            UPDATE project_proposals SET status = ?, reviewed_at = ?, resolved_project_id = ?,
                rejection_reason = ?, decision_reason = ?, revision = revision + 1
            WHERE proposal_id = ?
            """,
            (
                status,
                reviewed_at,
                resolved_project_id,
                rejection_reason,
                decision_reason,
                proposal_id,
            ),
        )

    def insert_workstream_proposal(self, values: Mapping[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connection.execute(
            f"INSERT INTO workstream_proposals ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608
            tuple(values[column] for column in columns),
        )

    def get_workstream_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT * FROM workstream_proposals WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_workstream_proposals(
        self,
        *,
        status: str = "pending",
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM workstream_proposals WHERE status = ? "
            "ORDER BY created_at, proposal_id LIMIT ? OFFSET ?",
            (status, limit, offset),
        )
        return [dict(row) for row in rows]

    def resolve_workstream_proposal(
        self,
        proposal_id: str,
        *,
        status: str,
        reviewed_at: str,
        resolved_workstream_id: str | None = None,
        rejection_reason: str | None = None,
        decision_reason: str | None = None,
    ) -> None:
        self._connection.execute(
            "UPDATE workstream_proposals SET status = ?, reviewed_at = ?, "
            "resolved_workstream_id = ?, rejection_reason = ?, decision_reason = ?, "
            "revision = revision + 1 WHERE proposal_id = ?",
            (
                status,
                reviewed_at,
                resolved_workstream_id,
                rejection_reason,
                decision_reason,
                proposal_id,
            ),
        )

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

    def find_by_context(
        self,
        *,
        cwd: str | None,
        branch: str | None,
        project_id: str | None,
        parent_record_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["r.deleted_at IS NULL"]
        parameters: list[Any] = []
        if parent_record_id:
            clauses.append(
                "EXISTS (SELECT 1 FROM record_relationships parent_rel "
                "WHERE parent_rel.source_record_id = r.id "
                "AND parent_rel.relationship = 'part-of' "
                "AND parent_rel.target_record_id = ?)"
            )
            parameters.append(parent_record_id)
        if project_id:
            clauses.append(
                "(r.project_id = ? OR EXISTS ("
                "SELECT 1 FROM record_projects rp "
                "WHERE rp.record_id = r.id AND rp.project_id = ?))"
            )
            parameters.extend((project_id, project_id))
        for link_target in (cwd, branch):
            if not link_target:
                continue
            clauses.append(
                "EXISTS (SELECT 1 FROM record_links l "
                "WHERE l.record_id = r.id AND l.target = ?)"
            )
            parameters.append(link_target)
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
        offset: int = 0,
        ancestor_record_id: str | None = None,
        hierarchy_depth: int = 6,
    ) -> list[dict[str, Any]]:
        joins = ""
        where = list(clauses)
        values = list(parameters)
        order = "r.updated_at DESC, r.id"
        if fts_query:
            joins = "JOIN record_search s ON s.record_id = r.id"
            where.append("record_search MATCH ?")
            values.append(fts_query)
        if from_time:
            where.append(f"r.{date_column} >= ?")
            values.append(from_time)
        if to_time:
            where.append(f"r.{date_column} < ?")
            values.append(to_time)
        if ancestor_record_id:
            where.append(
                "r.id IN ("
                "WITH RECURSIVE descendants(id, depth, path) AS ("
                "SELECT source_record_id, 1, ',' || target_record_id || ',' || source_record_id || ',' "
                "FROM record_relationships WHERE target_record_id = ? AND relationship = 'part-of' "
                "UNION ALL "
                "SELECT rel.source_record_id, descendants.depth + 1, "
                "descendants.path || rel.source_record_id || ',' "
                "FROM record_relationships rel JOIN descendants ON rel.target_record_id = descendants.id "
                "WHERE rel.relationship = 'part-of' AND descendants.depth < ? "
                "AND instr(descendants.path, ',' || rel.source_record_id || ',') = 0"
                ") SELECT id FROM descendants)"
            )
            values.extend((ancestor_record_id, hierarchy_depth))
        where.append("r.deleted_at IS NULL")
        values.extend((limit, offset))
        sql = (
            f"SELECT DISTINCT r.* FROM records r {joins} WHERE {' AND '.join(where)} "
            f"ORDER BY {order} LIMIT ? OFFSET ?"
        )
        return [dict(row) for row in self._connection.execute(sql, values)]

    def list_events(self, record_id: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT * FROM (
                SELECT * FROM record_events WHERE record_id = ?
                ORDER BY occurred_at DESC, event_id DESC LIMIT ?
            ) ORDER BY occurred_at, event_id
            """,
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

    def list_pending(
        self, *, status: str = "pending", limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM pending_captures WHERE status = ? "
            "ORDER BY created_at, pending_id LIMIT ? OFFSET ?",
            (status, limit, offset),
        )
        return [dict(row) for row in rows]

    def resolve_pending(
        self,
        pending_id: str,
        status: str,
        resolved_at: str,
        *,
        reason: str | None = None,
        actor: str | None = None,
        record_id: str | None = None,
        resolution_fingerprint: str | None = None,
        resolution_response: Mapping[str, Any] | None = None,
    ) -> None:
        self._connection.execute(
            "UPDATE pending_captures SET status = ?, resolved_at = ?, revision = revision + 1, "
            "disposition_reason = ?, disposition_actor = ?, resolved_record_id = ?, "
            "resolution_fingerprint = ?, resolution_response_json = ? WHERE pending_id = ?",
            (
                status,
                resolved_at,
                reason,
                actor,
                record_id,
                resolution_fingerprint,
                json.dumps(resolution_response, sort_keys=True, separators=(",", ":"))
                if resolution_response is not None
                else None,
                pending_id,
            ),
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

    def list_changes(
        self,
        *,
        after_time: str | None,
        after_change_id: str | None,
        entity_types: Sequence[str],
        entity_ids: Sequence[str],
        limit: int,
        before_time: str | None = None,
        before_change_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if after_time:
            if after_change_id:
                clauses.append("(occurred_at > ? OR (occurred_at = ? AND change_id > ?))")
                parameters.extend((after_time, after_time, after_change_id))
            else:
                clauses.append("occurred_at >= ?")
                parameters.append(after_time)
        if before_time:
            if before_change_id:
                clauses.append("(occurred_at < ? OR (occurred_at = ? AND change_id <= ?))")
                parameters.extend((before_time, before_time, before_change_id))
            else:
                clauses.append("occurred_at <= ?")
                parameters.append(before_time)
        if entity_types:
            placeholders = ", ".join("?" for _ in entity_types)
            clauses.append(f"entity_type IN ({placeholders})")
            parameters.extend(entity_types)
        if entity_ids:
            placeholders = ", ".join("?" for _ in entity_ids)
            clauses.append(f"entity_id IN ({placeholders})")
            parameters.extend(entity_ids)
        sql = "SELECT * FROM changes"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY occurred_at, change_id LIMIT ?"
        parameters.append(limit)
        return [dict(row) for row in self._connection.execute(sql, parameters)]

    def journal_watermark(self) -> tuple[str, str] | None:
        row = self._connection.execute(
            "SELECT occurred_at, change_id FROM changes "
            "ORDER BY occurred_at DESC, change_id DESC LIMIT 1"
        ).fetchone()
        return (str(row[0]), str(row[1])) if row else None

    def portfolio(
        self,
        *,
        project_id: str | None,
        workstream_id: str | None,
        attention_limit: int,
        attention_offset: int = 0,
    ) -> dict[str, Any]:
        clauses = ["r.deleted_at IS NULL"]
        parameters: list[Any] = []
        if project_id:
            clauses.append(
                "(r.project_id = ? OR EXISTS (SELECT 1 FROM record_projects rp "
                "WHERE rp.record_id = r.id AND rp.project_id = ?))"
            )
            parameters.extend((project_id, project_id))
        if workstream_id:
            clauses.append(
                "(r.workstream_id = ? OR EXISTS (SELECT 1 FROM record_workstreams rw "
                "WHERE rw.record_id = r.id AND rw.workstream_id = ?))"
            )
            parameters.extend((workstream_id, workstream_id))
        where = " AND ".join(clauses)
        groups = [
            dict(row)
            for row in self._connection.execute(
                f"SELECT r.record_type, r.type_status, COUNT(*) AS count FROM records r "  # noqa: S608
                f"WHERE {where} GROUP BY r.record_type, r.type_status "
                "ORDER BY r.record_type, r.type_status",
                parameters,
            )
        ]
        attention_parameters = [*parameters, attention_limit + 1, attention_offset]
        attention_rows = [
            dict(row)
            for row in self._connection.execute(
                f"SELECT r.* FROM records r WHERE {where} "  # noqa: S608
                "AND r.type_status IN ('blocked', 'partial', 'inconclusive', 'proposed') "
                "ORDER BY r.updated_at DESC, r.id LIMIT ? OFFSET ?",
                attention_parameters,
            )
        ]
        attention_has_more = len(attention_rows) > attention_limit
        attention = attention_rows[:attention_limit]
        pending_clauses = ["status = 'pending'"]
        pending_parameters: list[Any] = []
        if project_id:
            pending_clauses.append(
                "(json_extract(checkpoint_json, '$.project_id') = ? OR EXISTS ("
                "SELECT 1 FROM json_each(checkpoint_json, '$.project_memberships') item "
                "WHERE json_extract(item.value, '$.project_id') = ?))"
            )
            pending_parameters.extend((project_id, project_id))
        if workstream_id:
            pending_clauses.append(
                "(json_extract(checkpoint_json, '$.workstream_id') = ? OR EXISTS ("
                "SELECT 1 FROM json_each(checkpoint_json, '$.workstream_memberships') item "
                "WHERE json_extract(item.value, '$.workstream_id') = ?))"
            )
            pending_parameters.extend((workstream_id, workstream_id))
        pending_count = int(
            self._connection.execute(
                "SELECT COUNT(*) FROM pending_captures WHERE " + " AND ".join(pending_clauses),
                pending_parameters,
            ).fetchone()[0]
        )
        return {
            "groups": groups,
            "attention": attention,
            "attention_has_more": attention_has_more,
            "pending_count": pending_count,
        }

    def counts(self) -> dict[str, int]:
        return {
            "records": int(
                self._connection.execute("SELECT COUNT(*) FROM records WHERE deleted_at IS NULL").fetchone()[0]
            ),
            "events": int(self._connection.execute("SELECT COUNT(*) FROM record_events").fetchone()[0]),
            "pending": int(
                self._connection.execute("SELECT COUNT(*) FROM pending_captures WHERE status = 'pending'").fetchone()[0]
            ),
            "projects": int(
                self._connection.execute("SELECT COUNT(*) FROM projects WHERE status != 'merged'").fetchone()[0]
            ),
            "project_memberships": int(
                self._connection.execute("SELECT COUNT(*) FROM record_projects").fetchone()[0]
            ),
            "workstreams": int(
                self._connection.execute("SELECT COUNT(*) FROM workstreams").fetchone()[0]
            ),
            "workstream_memberships": int(
                self._connection.execute("SELECT COUNT(*) FROM record_workstreams").fetchone()[0]
            ),
            "record_aliases": int(
                self._connection.execute("SELECT COUNT(*) FROM record_aliases").fetchone()[0]
            ),
            "record_facets": int(
                self._connection.execute("SELECT COUNT(*) FROM record_tags").fetchone()[0]
            ),
            "project_proposals": int(
                self._connection.execute(
                    "SELECT COUNT(*) FROM project_proposals WHERE status = 'pending'"
                ).fetchone()[0]
            ),
            "workstream_proposals": int(
                self._connection.execute(
                    "SELECT COUNT(*) FROM workstream_proposals WHERE status = 'pending'"
                ).fetchone()[0]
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
