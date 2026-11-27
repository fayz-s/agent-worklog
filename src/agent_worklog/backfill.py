"""Private staging ledger for resumable, review-gated historical backfills."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field

from .errors import ConflictError, NotFoundError, ValidationError
from .models import CheckpointInput
from .record_types import RecordTypeRegistry, default_registry
from .service import canonical_json, ensure_no_secret_material, to_utc_text, utc_now
from .settings import DEFAULT_MAX_CONTAINMENT_DEPTH


STAGING_SCHEMA_VERSION = 5
MAX_REVIEW_ROWS = 10
MAX_MATCH_POOL = 50
MAX_BLOCK_MEMBERS = 100
MAX_PROPOSALS_PER_CANDIDATE = 5
CONVERSATION_LINK_TYPES = {
    "conversation",
    "source-conversation",
    "codex-session",
    "kiro-session",
}


class StagingModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SourceConversationInput(StagingModel):
    source_key: str = Field(pattern=r"^(codex|kiro):[^\s]+$", max_length=500)
    harness: Literal["codex", "kiro"]
    conversation_id: str = Field(min_length=1, max_length=500)
    source_path: str = Field(min_length=1, max_length=4000)
    started_at: datetime
    updated_at: datetime | None = None
    project_locator: str | None = Field(default=None, max_length=4000)
    title: str | None = Field(default=None, max_length=500)
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    parser_version: str = Field(min_length=1, max_length=100)
    batch_id: str = Field(min_length=1, max_length=200)
    compressed: bool = False
    archived: bool = False
    parent_source_key: str | None = Field(default=None, max_length=500)


class ProvenanceInput(StagingModel):
    message_index: int = Field(ge=0)
    occurred_at: datetime | None = None
    message_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_code: str = Field(pattern=r"^[a-z][a-z0-9_-]*$", max_length=100)


class CandidateParentInput(StagingModel):
    source_key: str | None = Field(default=None, min_length=3, max_length=500)
    ordinal: int = Field(ge=1)
    confidence: float = Field(ge=0, le=1)
    rationale: str = Field(min_length=1, max_length=1000)


class CandidateInput(StagingModel):
    source_key: str = Field(min_length=3, max_length=500)
    ordinal: int = Field(ge=1)
    checkpoint: CheckpointInput
    confidence: float = Field(ge=0, le=1)
    evidence_codes: list[str] = Field(default_factory=list, max_length=30)
    provenance: list[ProvenanceInput] = Field(default_factory=list, max_length=100)
    parent: CandidateParentInput | None = None


class CandidateParentAssignmentInput(StagingModel):
    child_candidate_id: str = Field(min_length=1, max_length=200)
    parent_candidate_id: str = Field(min_length=1, max_length=200)
    confidence: float = Field(ge=0, le=1)
    rationale: str = Field(min_length=1, max_length=1000)


class ExistingRecordInput(StagingModel):
    record_id: str = Field(min_length=1, max_length=200)
    record_type: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    title: str = Field(min_length=1, max_length=300)
    summary: str = Field(default="", max_length=2000)
    project_id: str | None = Field(default=None, max_length=200)
    workstream_id: str | None = Field(default=None, max_length=200)
    type_status: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    started_at: datetime | None = None
    checkpoint_json: dict[str, Any]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    parent_record_id: str | None = Field(default=None, max_length=200)


class ProposalBuildResult(StagingModel):
    exact_count: int = Field(ge=0)
    semantic_count: int = Field(ge=0)
    continuation_count: int = Field(ge=0)
    hierarchy_count: int = Field(ge=0)
    uncertain_count: int = Field(ge=0)
    input_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    built_at: str


class ReviewDecisionInput(StagingModel):
    group_id: str = Field(min_length=1, max_length=100)
    action: Literal["attach_existing", "collapse_create", "create_separately", "relate", "skip", "needs_more"]
    rationale: str | None = Field(default=None, max_length=1000)
    reviewer: str = Field(min_length=1, max_length=200)
    decided_at: datetime | None = None


class ImportResultInput(StagingModel):
    import_key: str = Field(min_length=1, max_length=300)
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_or_group_id: str = Field(min_length=1, max_length=200)
    status: Literal["created", "updated", "skipped", "failed"]
    record_id: str | None = Field(default=None, max_length=200)
    response_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]*$", max_length=100)


STAGING_SCHEMA = """
CREATE TABLE IF NOT EXISTS staging_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_conversations (
    source_key TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    started_at TEXT NOT NULL,
    updated_at TEXT,
    project_locator TEXT,
    title TEXT,
    content_digest TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    compressed INTEGER NOT NULL,
    archived INTEGER NOT NULL,
    parent_source_key TEXT,
    processing_status TEXT NOT NULL DEFAULT 'inventoried',
    no_material_reason TEXT,
    staged_at TEXT NOT NULL,
    UNIQUE(harness, conversation_id)
);

CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    source_key TEXT NOT NULL REFERENCES source_conversations(source_key),
    ordinal INTEGER NOT NULL,
    record_type TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    project_id TEXT,
    type_status TEXT NOT NULL,
    checkpoint_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    evidence_codes_json TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    content_fingerprint TEXT,
    parent_source_key TEXT,
    parent_ordinal INTEGER,
    parent_confidence REAL,
    parent_rationale TEXT,
    staged_at TEXT NOT NULL,
    UNIQUE(source_key, ordinal)
);

CREATE TABLE IF NOT EXISTS candidate_provenance (
    candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
    message_index INTEGER NOT NULL,
    occurred_at TEXT,
    message_digest TEXT NOT NULL,
    evidence_code TEXT NOT NULL,
    PRIMARY KEY(candidate_id, message_index, evidence_code)
);

CREATE TABLE IF NOT EXISTS canonical_fingerprints (
    record_id TEXT PRIMARY KEY,
    record_type TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    project_id TEXT,
    workstream_id TEXT,
    type_status TEXT,
    started_at TEXT,
    checkpoint_json TEXT,
    fingerprint TEXT NOT NULL,
    content_fingerprint TEXT,
    parent_record_id TEXT
);

CREATE TABLE IF NOT EXISTS dedup_groups (
    group_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    proposed_action TEXT NOT NULL,
    match_reason TEXT NOT NULL,
    proposal_kind TEXT NOT NULL DEFAULT 'exact_duplicate',
    score REAL NOT NULL DEFAULT 1.0,
    signals_json TEXT NOT NULL DEFAULT '{}',
    requires_review INTEGER NOT NULL DEFAULT 1,
    relationship TEXT,
    source_member_kind TEXT,
    source_member_id TEXT,
    target_member_kind TEXT,
    target_member_id TEXT,
    input_digest TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dedup_members (
    group_id TEXT NOT NULL REFERENCES dedup_groups(group_id),
    member_kind TEXT NOT NULL,
    member_id TEXT NOT NULL,
    PRIMARY KEY(group_id, member_kind, member_id)
);

CREATE TABLE IF NOT EXISTS review_decisions (
    group_id TEXT PRIMARY KEY REFERENCES dedup_groups(group_id),
    action TEXT NOT NULL,
    rationale TEXT,
    reviewer TEXT NOT NULL,
    decided_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS import_results (
    import_key TEXT PRIMARY KEY,
    plan_digest TEXT NOT NULL,
    candidate_or_group_id TEXT NOT NULL,
    status TEXT NOT NULL,
    record_id TEXT,
    response_digest TEXT,
    error_code TEXT,
    imported_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS processing_errors (
    error_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT REFERENCES source_conversations(source_key),
    error_code TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    UNIQUE(source_key, error_code)
);

CREATE INDEX IF NOT EXISTS candidates_fingerprint ON candidates(fingerprint);
CREATE INDEX IF NOT EXISTS source_status_batch ON source_conversations(processing_status, batch_id);
CREATE INDEX IF NOT EXISTS canonical_fingerprint ON canonical_fingerprints(fingerprint);
"""


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _normalize(value: str | None) -> str:
    if not value:
        return ""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(normalized.split())


def _normalize_content(value: Any) -> Any:
    if isinstance(value, str):
        return _normalize(value)
    if isinstance(value, dict):
        return {
            str(key): _normalize_content(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_content(item) for item in value]
    return value


def _normalized_memberships(
    memberships: Sequence[Any] | None,
    *,
    id_field: str,
) -> list[dict[str, str]]:
    normalized = [
        {
            id_field: _normalize(str(getattr(membership, id_field))),
            "role": _normalize(str(membership.role)),
        }
        for membership in memberships or []
    ]
    return sorted(normalized, key=canonical_json)


def _primary_membership_id(
    memberships: Sequence[Any] | None,
    *,
    id_field: str,
    legacy_id: str | None,
) -> str | None:
    if memberships is None:
        return legacy_id
    return next(
        (
            str(getattr(membership, id_field))
            for membership in memberships
            if membership.role == "primary"
        ),
        None,
    )


def checkpoint_fingerprint(checkpoint: CheckpointInput) -> str:
    record_type = checkpoint.record_type or ""
    payload = checkpoint.payload or {}
    defining_key = {"decision": "decision", "investigation": "question", "work-item": "objective"}.get(
        record_type, ""
    )
    references = sorted(
        f"{_normalize(link.link_type)}:{_normalize(link.target)}"
        for link in checkpoint.links
        if link.target and link.link_type not in CONVERSATION_LINK_TYPES
    )
    return _digest(
        {
            "record_type": record_type,
            "project_id": _normalize(checkpoint.project_id),
            "project_memberships": _normalized_memberships(
                checkpoint.project_memberships,
                id_field="project_id",
            ),
            "workstream_memberships": _normalized_memberships(
                checkpoint.workstream_memberships,
                id_field="workstream_id",
            ),
            "title": _normalize(checkpoint.title),
            "defining_value": _normalize(str(payload.get(defining_key, ""))),
            "references": references,
        }
    )


def checkpoint_content_fingerprint(
    checkpoint: CheckpointInput,
    *,
    registry: RecordTypeRegistry | None = None,
) -> str:
    """Fingerprint normalized semantic content without source-specific identity or timing."""

    record_type = checkpoint.record_type or ""
    status = checkpoint.status or ""
    payload = checkpoint.payload or {}
    if record_type and checkpoint.payload is not None:
        handler = (registry or default_registry()).get(record_type)
        status = status or handler.default_status
        payload = handler.validate(payload, status)
    if record_type == "decision":
        payload = {key: value for key, value in payload.items() if key != "decided_at"}
    links = sorted(
        (
            {
                "type": link.link_type,
                "target": link.target,
                "label": link.label,
                "version_or_digest": link.version_or_digest,
                "role": link.role,
            }
            for link in checkpoint.links
            if link.target and link.link_type not in CONVERSATION_LINK_TYPES
        ),
        key=canonical_json,
    )
    return _digest(
        _normalize_content(
            {
                "record_type": record_type,
                "title": checkpoint.title or "",
                "summary": checkpoint.summary or "",
                "project_id": checkpoint.project_id or "",
                "workstream_id": checkpoint.workstream_id or "",
                "project_memberships": _normalized_memberships(
                    checkpoint.project_memberships,
                    id_field="project_id",
                ),
                "workstream_memberships": _normalized_memberships(
                    checkpoint.workstream_memberships,
                    id_field="workstream_id",
                ),
                "status": status,
                "payload": payload,
                "links": links,
            }
        )
    )


def _candidate_id(source_key: str, ordinal: int, fingerprint: str) -> str:
    return "CAND-" + _digest([source_key, ordinal, fingerprint])[:24].upper()


def _tokens(value: str) -> set[str]:
    return {token for token in re.findall(r"[a-z0-9]+", _normalize(value)) if len(token) > 2}


def _similarity(left: str, right: str) -> float:
    left_normalized = _normalize(left)
    right_normalized = _normalize(right)
    if not left_normalized or not right_normalized:
        return 0.0
    if left_normalized == right_normalized:
        return 1.0
    left_tokens = _tokens(left_normalized)
    right_tokens = _tokens(right_normalized)
    return round(_token_similarity(left_tokens, right_tokens), 4)


def _token_similarity(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _defining_value(checkpoint: CheckpointInput) -> str:
    key = {
        "decision": "decision",
        "investigation": "question",
        "work-item": "objective",
    }.get(checkpoint.record_type or "", "")
    return str((checkpoint.payload or {}).get(key, ""))


def _stable_references(checkpoint: CheckpointInput) -> set[str]:
    return {
        f"{_normalize(link.link_type)}:{_normalize(link.target)}"
        for link in checkpoint.links
        if link.target and link.link_type not in CONVERSATION_LINK_TYPES
    }


def _member_key(member: dict[str, Any]) -> tuple[str, str]:
    return str(member["member_kind"]), str(member["member_id"])


class BackfillStore:
    """Own the private staging database; canonical writes remain outside this adapter."""

    def __init__(
        self,
        database: Path,
        *,
        registry: RecordTypeRegistry | None = None,
    ) -> None:
        database.parent.mkdir(parents=True, exist_ok=True)
        self.database = database
        self._connection = sqlite3.connect(database, timeout=5.0)
        self._connection.row_factory = sqlite3.Row
        try:
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.execute("PRAGMA journal_mode = WAL")
            self._connection.execute("PRAGMA busy_timeout = 5000")
            self._connection.executescript(STAGING_SCHEMA)
            self._registry = registry or default_registry()
            self._initialize_version()
        except Exception:
            self._connection.close()
            raise

    def __enter__(self) -> "BackfillStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    def _initialize_version(self) -> None:
        row = self._connection.execute(
            "SELECT value FROM staging_metadata WHERE key = 'schema_version'"
        ).fetchone()
        version = int(row[0]) if row else None
        if version == 1:
            self._migrate_v1_to_current()
            version = STAGING_SCHEMA_VERSION
        elif version == 2:
            self._migrate_v2_to_v3()
            version = 3
        if version == 3:
            self._migrate_v3_to_v4()
            version = 4
        if version == 4:
            self._migrate_v4_to_v5()
            version = 5
        if version not in {None, STAGING_SCHEMA_VERSION}:
            raise ValidationError(f"Unsupported staging schema version: {version}")
        elif version is None:
            with self._connection:
                self._connection.execute(
                    "INSERT INTO staging_metadata(key, value) VALUES ('schema_version', ?)",
                    (str(STAGING_SCHEMA_VERSION),),
                )
        self._create_v2_indexes()

    def _migrate_v1_to_current(self) -> None:
        frozen = self._connection.execute(
            "SELECT value FROM staging_metadata WHERE key = 'plan_digest'"
        ).fetchone()
        if frozen:
            raise ConflictError(
                "Cannot migrate a frozen v1 backfill plan; retain it for import or start a new staging database"
            )

        additions = {
            "candidates": {
                "content_fingerprint": "TEXT",
                "parent_source_key": "TEXT",
                "parent_ordinal": "INTEGER",
                "parent_confidence": "REAL",
                "parent_rationale": "TEXT",
            },
            "canonical_fingerprints": {
                "workstream_id": "TEXT",
                "type_status": "TEXT",
                "started_at": "TEXT",
                "checkpoint_json": "TEXT",
                "content_fingerprint": "TEXT",
                "parent_record_id": "TEXT",
            },
            "dedup_groups": {
                "proposal_kind": "TEXT NOT NULL DEFAULT 'exact_duplicate'",
                "score": "REAL NOT NULL DEFAULT 1.0",
                "signals_json": "TEXT NOT NULL DEFAULT '{}'",
                "requires_review": "INTEGER NOT NULL DEFAULT 1",
                "relationship": "TEXT",
                "source_member_kind": "TEXT",
                "source_member_id": "TEXT",
                "target_member_kind": "TEXT",
                "target_member_id": "TEXT",
                "input_digest": "TEXT",
            },
        }
        try:
            with self._connection:
                for table, columns in additions.items():
                    existing = self._column_names(table)
                    for column, declaration in columns.items():
                        if column not in existing:
                            self._connection.execute(
                                f"ALTER TABLE {table} ADD COLUMN {column} {declaration}"
                            )

                for row in self._connection.execute(
                    "SELECT candidate_id, checkpoint_json FROM candidates"
                ).fetchall():
                    checkpoint = CheckpointInput.model_validate(json.loads(row["checkpoint_json"]))
                    self._connection.execute(
                        "UPDATE candidates SET fingerprint = ?, content_fingerprint = ? "
                        "WHERE candidate_id = ?",
                        (
                            checkpoint_fingerprint(checkpoint),
                            checkpoint_content_fingerprint(checkpoint, registry=self._registry),
                            row["candidate_id"],
                        ),
                    )

                # A v1 canonical row contains only an identity fingerprint. It cannot be
                # upgraded into a trustworthy full-content snapshot, so require refresh.
                self._connection.execute("DELETE FROM canonical_fingerprints")
                self._connection.execute(
                    "DELETE FROM staging_metadata WHERE key IN "
                    "('canonical_snapshot_digest', 'canonical_snapshot_at', "
                    "'proposals_input_digest', 'proposals_built_at')"
                )
                self._connection.execute(
                    "UPDATE dedup_groups SET input_digest = NULL, "
                    "signals_json = ?, requires_review = 1",
                    (canonical_json({"legacy_v1_proposal": True}),),
                )
                self._connection.execute(
                    "UPDATE staging_metadata SET value = ? WHERE key = 'schema_version'",
                    (str(STAGING_SCHEMA_VERSION),),
                )
        except (ValueError, json.JSONDecodeError) as error:
            raise ValidationError(f"Cannot migrate invalid v1 candidate checkpoint: {error}") from error

    def _migrate_v2_to_v3(self) -> None:
        if self._connection.execute(
            "SELECT value FROM staging_metadata WHERE key = 'plan_digest'"
        ).fetchone():
            raise ConflictError(
                "Cannot migrate a frozen v2 backfill plan; retain it for import or start a new staging database"
            )
        try:
            with self._connection:
                for row in self._connection.execute(
                    "SELECT candidate_id, checkpoint_json FROM candidates"
                ).fetchall():
                    checkpoint = CheckpointInput.model_validate(json.loads(row["checkpoint_json"]))
                    self._connection.execute(
                        "UPDATE candidates SET content_fingerprint = ? WHERE candidate_id = ?",
                        (
                            checkpoint_content_fingerprint(checkpoint, registry=self._registry),
                            row["candidate_id"],
                        ),
                    )
                for row in self._connection.execute(
                    "SELECT record_id, checkpoint_json FROM canonical_fingerprints "
                    "WHERE checkpoint_json IS NOT NULL"
                ).fetchall():
                    checkpoint = CheckpointInput.model_validate(json.loads(row["checkpoint_json"]))
                    self._connection.execute(
                        "UPDATE canonical_fingerprints SET content_fingerprint = ? WHERE record_id = ?",
                        (
                            checkpoint_content_fingerprint(checkpoint, registry=self._registry),
                            row["record_id"],
                        ),
                    )
                self._connection.execute("DELETE FROM review_decisions")
                self._connection.execute("DELETE FROM dedup_members")
                self._connection.execute("DELETE FROM dedup_groups")
                self._connection.execute(
                    "DELETE FROM staging_metadata WHERE key IN "
                    "('proposals_input_digest', 'proposals_built_at', 'plan_digest', 'frozen_at')"
                )
                self._connection.execute(
                    "UPDATE staging_metadata SET value = ? WHERE key = 'schema_version'",
                    ("3",),
                )
        except (ValueError, json.JSONDecodeError) as error:
            raise ValidationError(f"Cannot migrate invalid v2 checkpoint: {error}") from error

    def _migrate_v3_to_v4(self) -> None:
        additions = {
            "candidates": {
                "parent_source_key": "TEXT",
                "parent_ordinal": "INTEGER",
                "parent_confidence": "REAL",
                "parent_rationale": "TEXT",
            },
            "canonical_fingerprints": {"parent_record_id": "TEXT"},
        }
        with self._connection:
            for table, columns in additions.items():
                existing = self._column_names(table)
                for column, declaration in columns.items():
                    if column not in existing:
                        self._connection.execute(
                            f"ALTER TABLE {table} ADD COLUMN {column} {declaration}"
                        )
            self._connection.execute(
                "UPDATE staging_metadata SET value = ? WHERE key = 'schema_version'",
                ("4",),
            )

    def _migrate_v4_to_v5(self) -> None:
        frozen = self._connection.execute(
            "SELECT key FROM staging_metadata "
            "WHERE key IN ('plan_digest', 'frozen_at') LIMIT 1"
        ).fetchone()
        if frozen:
            raise ConflictError(
                "Cannot migrate a frozen v4 backfill plan; retain it for import or start a new staging database"
            )
        snapshot_complete = (
            self._metadata("canonical_snapshot_digest") is not None
            and self._metadata("canonical_snapshot_at") is not None
        )
        try:
            with self._connection:
                for row in self._connection.execute(
                    "SELECT candidate_id, checkpoint_json FROM candidates"
                ).fetchall():
                    checkpoint = CheckpointInput.model_validate(json.loads(row["checkpoint_json"]))
                    self._connection.execute(
                        "UPDATE candidates SET fingerprint = ?, content_fingerprint = ? "
                        "WHERE candidate_id = ?",
                        (
                            checkpoint_fingerprint(checkpoint),
                            checkpoint_content_fingerprint(checkpoint, registry=self._registry),
                            row["candidate_id"],
                        ),
                    )
                for row in self._connection.execute(
                    "SELECT record_id, checkpoint_json FROM canonical_fingerprints"
                ).fetchall():
                    if not row["checkpoint_json"]:
                        raise ValidationError(
                            "Cannot migrate v4 canonical fingerprint without a checkpoint: "
                            f"{row['record_id']}"
                        )
                    checkpoint = CheckpointInput.model_validate(json.loads(row["checkpoint_json"]))
                    self._connection.execute(
                        "UPDATE canonical_fingerprints "
                        "SET fingerprint = ?, content_fingerprint = ? WHERE record_id = ?",
                        (
                            checkpoint_fingerprint(checkpoint),
                            checkpoint_content_fingerprint(checkpoint, registry=self._registry),
                            row["record_id"],
                        ),
                    )
                self._connection.execute("DELETE FROM review_decisions")
                self._connection.execute("DELETE FROM dedup_members")
                self._connection.execute("DELETE FROM dedup_groups")
                self._delete_metadata(
                    "proposals_input_digest",
                    "proposals_built_at",
                    "plan_digest",
                    "frozen_at",
                )
                if snapshot_complete:
                    self._set_metadata(
                        "canonical_snapshot_digest",
                        str(self.canonical_snapshot_status()["current_digest"]),
                    )
                self._connection.execute(
                    "UPDATE staging_metadata SET value = ? WHERE key = 'schema_version'",
                    (str(STAGING_SCHEMA_VERSION),),
                )
        except (ValueError, json.JSONDecodeError) as error:
            raise ValidationError(f"Cannot migrate invalid v4 checkpoint: {error}") from error

    def _column_names(self, table: str) -> set[str]:
        return {str(row[1]) for row in self._connection.execute(f"PRAGMA table_info({table})")}

    def _create_v2_indexes(self) -> None:
        with self._connection:
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS candidates_content_fingerprint "
                "ON candidates(record_type, content_fingerprint)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS canonical_content_fingerprint "
                "ON canonical_fingerprints(record_type, content_fingerprint)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS dedup_groups_review "
                "ON dedup_groups(requires_review, proposal_kind, group_id)"
            )

    def _metadata(self, key: str) -> str | None:
        row = self._connection.execute(
            "SELECT value FROM staging_metadata WHERE key = ?", (key,)
        ).fetchone()
        return str(row[0]) if row else None

    def _set_metadata(self, key: str, value: str) -> None:
        self._connection.execute(
            "INSERT OR REPLACE INTO staging_metadata(key, value) VALUES (?, ?)",
            (key, value),
        )

    def _delete_metadata(self, *keys: str) -> None:
        if not keys:
            return
        placeholders = ", ".join("?" for _ in keys)
        self._connection.execute(
            f"DELETE FROM staging_metadata WHERE key IN ({placeholders})", keys
        )

    def _review_started(self) -> bool:
        return bool(self._connection.execute("SELECT 1 FROM review_decisions LIMIT 1").fetchone())

    def _clear_unreviewed_proposals(self) -> None:
        if self._review_started():
            raise ConflictError("Cannot change proposal inputs after review has started")
        self._connection.execute("DELETE FROM dedup_members")
        self._connection.execute("DELETE FROM dedup_groups")
        self._delete_metadata("proposals_input_digest", "proposals_built_at")

    def _assert_mutable(self) -> None:
        if self.plan_digest() is not None:
            raise ConflictError("The backfill plan is frozen; staging content can no longer change")

    def upsert_source(self, source: SourceConversationInput) -> None:
        self._assert_mutable()
        ensure_no_secret_material(source.model_dump(mode="json", exclude_none=True))
        existing = self._connection.execute(
            "SELECT content_digest, processing_status FROM source_conversations WHERE source_key = ?",
            (source.source_key,),
        ).fetchone()
        if existing and existing[0] != source.content_digest and existing[1] != "inventoried":
            raise ConflictError(f"Processed source content changed: {source.source_key}")
        values = source.model_dump(mode="json", exclude_none=False)
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO source_conversations(
                    source_key, harness, conversation_id, source_path, started_at, updated_at,
                    project_locator, title, content_digest, parser_version, batch_id, compressed,
                    archived, parent_source_key, staged_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    source_path = excluded.source_path,
                    started_at = excluded.started_at,
                    updated_at = excluded.updated_at,
                    project_locator = excluded.project_locator,
                    title = excluded.title,
                    parser_version = excluded.parser_version,
                    batch_id = excluded.batch_id,
                    compressed = excluded.compressed,
                    archived = excluded.archived,
                    parent_source_key = excluded.parent_source_key,
                    content_digest = excluded.content_digest
                """,
                (
                    values["source_key"],
                    values["harness"],
                    values["conversation_id"],
                    values["source_path"],
                    to_utc_text(source.started_at),
                    to_utc_text(source.updated_at),
                    values["project_locator"],
                    values["title"],
                    values["content_digest"],
                    values["parser_version"],
                    values["batch_id"],
                    int(source.compressed),
                    int(source.archived),
                    values["parent_source_key"],
                    utc_now(),
                ),
            )

    def add_candidate(self, candidate: CandidateInput) -> str:
        self._assert_mutable()
        checkpoint = candidate.checkpoint
        if checkpoint.record_id or checkpoint.pending or checkpoint.payload_patch is not None:
            raise ValidationError("Backfill candidates must describe a new complete record")
        if not checkpoint.record_type or not checkpoint.title or checkpoint.payload is None:
            raise ValidationError("Backfill candidates require record_type, title, and payload")
        if checkpoint.relationships:
            raise ValidationError("Backfill candidate relationships must be planned after record IDs exist")
        if checkpoint.parent_record_id:
            raise ValidationError("Use the candidate parent reference instead of parent_record_id during backfill")
        handler = self._registry.get(checkpoint.record_type)
        status = checkpoint.status or handler.default_status
        payload = handler.validate(checkpoint.payload, status)
        normalized = checkpoint.model_copy(update={"status": status, "payload": payload})
        serialized = normalized.model_dump(mode="json", exclude_none=True)
        ensure_no_secret_material(serialized)
        for code in candidate.evidence_codes:
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", code):
                raise ValidationError(f"Invalid evidence code: {code!r}")
        source = self._connection.execute(
            "SELECT processing_status FROM source_conversations WHERE source_key = ?", (candidate.source_key,)
        ).fetchone()
        if not source:
            raise NotFoundError(f"Staged source not found: {candidate.source_key}")
        if source[0] in {"no_material", "error"}:
            raise ConflictError(f"Source is already finalized as {source[0]}: {candidate.source_key}")
        parent_source_key = None
        parent_ordinal = None
        parent_confidence = None
        parent_rationale = None
        if candidate.parent:
            parent_source_key = candidate.parent.source_key or candidate.source_key
            parent_ordinal = candidate.parent.ordinal
            parent_confidence = candidate.parent.confidence
            parent_rationale = candidate.parent.rationale
            if parent_source_key == candidate.source_key and parent_ordinal == candidate.ordinal:
                raise ValidationError("A backfill candidate cannot contain itself")
            if not self._connection.execute(
                "SELECT 1 FROM source_conversations WHERE source_key = ?", (parent_source_key,)
            ).fetchone():
                raise NotFoundError(f"Parent source is not staged: {parent_source_key}")

        fingerprint = checkpoint_fingerprint(normalized)
        content_fingerprint = checkpoint_content_fingerprint(normalized, registry=self._registry)
        candidate_id = _candidate_id(candidate.source_key, candidate.ordinal, fingerprint)
        checkpoint_json = canonical_json(serialized)
        evidence_json = canonical_json(sorted(set(candidate.evidence_codes)))
        existing = self._connection.execute(
            "SELECT candidate_id, checkpoint_json, confidence, evidence_codes_json, "
            "content_fingerprint, parent_source_key, parent_ordinal, parent_confidence, "
            "parent_rationale FROM candidates "
            "WHERE source_key = ? AND ordinal = ?",
            (candidate.source_key, candidate.ordinal),
        ).fetchone()
        if existing:
            expected = (
                candidate_id,
                checkpoint_json,
                candidate.confidence,
                evidence_json,
                content_fingerprint,
                parent_source_key,
                parent_ordinal,
                parent_confidence,
                parent_rationale,
            )
            if tuple(existing) == expected:
                return candidate_id
            raise ConflictError(
                f"Candidate ordinal already contains different content: {candidate.source_key}#{candidate.ordinal}"
            )

        with self._connection:
            self._clear_unreviewed_proposals()
            self._connection.execute(
                """
                INSERT INTO candidates(
                    candidate_id, source_key, ordinal, record_type, title, summary, project_id,
                    type_status, checkpoint_json, confidence, evidence_codes_json, fingerprint,
                    content_fingerprint, parent_source_key, parent_ordinal, parent_confidence,
                    parent_rationale, staged_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate_id,
                    candidate.source_key,
                    candidate.ordinal,
                    checkpoint.record_type,
                    checkpoint.title,
                    checkpoint.summary or "",
                    checkpoint.project_id,
                    status,
                    checkpoint_json,
                    candidate.confidence,
                    evidence_json,
                    fingerprint,
                    content_fingerprint,
                    parent_source_key,
                    parent_ordinal,
                    parent_confidence,
                    parent_rationale,
                    utc_now(),
                ),
            )
            for item in candidate.provenance:
                self._connection.execute(
                    """
                    INSERT INTO candidate_provenance(
                        candidate_id, message_index, occurred_at, message_digest, evidence_code
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        candidate_id,
                        item.message_index,
                        to_utc_text(item.occurred_at),
                        item.message_digest,
                        item.evidence_code,
                    ),
                )
            self._connection.execute(
                "UPDATE source_conversations SET processing_status = 'candidates_staged', "
                "no_material_reason = NULL WHERE source_key = ?",
                (candidate.source_key,),
            )
        return candidate_id

    def record_no_material(self, source_key: str, reason_code: str) -> None:
        self._assert_mutable()
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", reason_code):
            raise ValidationError("No-material reason must be a concise reason code")
        if self._connection.execute(
            "SELECT 1 FROM candidates WHERE source_key = ?", (source_key,)
        ).fetchone():
            raise ConflictError(f"Source already has candidates: {source_key}")
        with self._connection:
            cursor = self._connection.execute(
                "UPDATE source_conversations SET processing_status = 'no_material', "
                "no_material_reason = ? WHERE source_key = ?",
                (reason_code, source_key),
            )
        if cursor.rowcount == 0:
            raise NotFoundError(f"Staged source not found: {source_key}")

    def assign_candidate_parents(
        self,
        assignments: Sequence[CandidateParentAssignmentInput],
        *,
        preserve_reviewed_plan: bool = False,
    ) -> None:
        self._assert_mutable()
        if not assignments:
            raise ValidationError("At least one parent assignment is required")
        child_ids = [assignment.child_candidate_id for assignment in assignments]
        if len(child_ids) != len(set(child_ids)):
            raise ValidationError("A parent assignment batch cannot repeat a child candidate")
        reviewed = self._review_started()
        if reviewed and not preserve_reviewed_plan:
            raise ConflictError(
                "Changing candidate parents after review requires preserve_reviewed_plan"
            )
        resolved: list[tuple[CandidateParentAssignmentInput, sqlite3.Row, sqlite3.Row]] = []
        for assignment in assignments:
            ensure_no_secret_material(assignment.model_dump(mode="json"))
            if assignment.child_candidate_id == assignment.parent_candidate_id:
                raise ValidationError("A backfill candidate cannot contain itself")
            child = self._connection.execute(
                "SELECT candidate_id, source_key, ordinal FROM candidates WHERE candidate_id = ?",
                (assignment.child_candidate_id,),
            ).fetchone()
            parent = self._connection.execute(
                "SELECT candidate_id, source_key, ordinal, record_type FROM candidates WHERE candidate_id = ?",
                (assignment.parent_candidate_id,),
            ).fetchone()
            if not child:
                raise NotFoundError(f"Child candidate not found: {assignment.child_candidate_id}")
            if not parent:
                raise NotFoundError(f"Parent candidate not found: {assignment.parent_candidate_id}")
            if parent["record_type"] == "decision":
                raise ValidationError("Decisions cannot be backfill containment parents")
            resolved.append((assignment, child, parent))
        candidate_rows = self._connection.execute(
            "SELECT candidate_id, source_key, ordinal, parent_source_key, parent_ordinal FROM candidates"
        ).fetchall()
        candidate_by_ref = {
            (row["source_key"], row["ordinal"]): row["candidate_id"] for row in candidate_rows
        }
        parent_by_child = {
            row["candidate_id"]: candidate_by_ref.get(
                (row["parent_source_key"], row["parent_ordinal"])
            )
            for row in candidate_rows
            if row["parent_ordinal"] is not None
        }
        for assignment, _, _ in resolved:
            parent_by_child[assignment.child_candidate_id] = assignment.parent_candidate_id
        target_max_depth = int(
            self._metadata("target_max_containment_depth")
            or DEFAULT_MAX_CONTAINMENT_DEPTH
        )
        for child_id in parent_by_child:
            seen = {child_id}
            cursor = parent_by_child.get(child_id)
            depth = 0
            while cursor is not None:
                depth += 1
                if cursor in seen:
                    raise ValidationError("Backfill containment assignments would create a cycle")
                seen.add(cursor)
                cursor = parent_by_child.get(cursor)
            if depth > target_max_depth:
                raise ValidationError(
                    f"Backfill containment depth {depth} exceeds target maximum {target_max_depth}"
                )
        with self._connection:
            if not reviewed:
                self._clear_unreviewed_proposals()
            for assignment, child, parent in resolved:
                self._connection.execute(
                    """
                    UPDATE candidates SET parent_source_key = ?, parent_ordinal = ?,
                        parent_confidence = ?, parent_rationale = ?
                    WHERE candidate_id = ?
                    """,
                    (
                        parent["source_key"],
                        parent["ordinal"],
                        assignment.confidence,
                        assignment.rationale,
                        child["candidate_id"],
                    ),
                )

    def record_processing_error(self, source_key: str, error_code: str) -> None:
        self._assert_mutable()
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", error_code):
            raise ValidationError("Processing errors must use a concise non-content code")
        with self._connection:
            cursor = self._connection.execute(
                "UPDATE source_conversations SET processing_status = 'error' WHERE source_key = ?",
                (source_key,),
            )
            if cursor.rowcount == 0:
                raise NotFoundError(f"Staged source not found: {source_key}")
            self._connection.execute(
                "INSERT OR IGNORE INTO processing_errors(source_key, error_code, occurred_at) VALUES (?, ?, ?)",
                (source_key, error_code, utc_now()),
            )

    def get_source(self, source_key: str) -> dict[str, Any]:
        row = self._connection.execute(
            "SELECT * FROM source_conversations WHERE source_key = ?", (source_key,)
        ).fetchone()
        if not row:
            raise NotFoundError(f"Staged source not found: {source_key}")
        return dict(row)

    def list_sources(
        self,
        *,
        batch_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if limit < 1 or limit > 1000 or offset < 0:
            raise ValidationError("Source pagination requires limit 1..1000 and non-negative offset")
        clauses: list[str] = []
        parameters: list[Any] = []
        if batch_id:
            clauses.append("batch_id = ?")
            parameters.append(batch_id)
        if status:
            clauses.append("processing_status = ?")
            parameters.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.extend((limit, offset))
        rows = self._connection.execute(
            f"""
            SELECT source_key, harness, conversation_id, started_at, updated_at,
                   project_locator, title, batch_id, compressed, archived,
                   processing_status, no_material_reason
            FROM source_conversations
            {where}
            ORDER BY started_at, source_key
            LIMIT ? OFFSET ?
            """,  # noqa: S608 - clauses are assembled only from fixed internal fragments
            parameters,
        )
        return [dict(row) for row in rows]

    def list_project_signals(self, *, limit: int = 1000) -> list[dict[str, Any]]:
        """Return bounded, grouped project hints without conversation content."""

        if limit < 1 or limit > 1000:
            raise ValidationError("Project discovery signal limit must be between 1 and 1000")
        rows = self._connection.execute(
            """
            SELECT 'source_locator' AS signal_type, project_locator AS value,
                   COUNT(*) AS occurrences, MIN(source_key) AS sample_source_key,
                   MIN(started_at) AS first_seen_at, MAX(updated_at) AS last_seen_at
            FROM source_conversations
            WHERE project_locator IS NOT NULL AND trim(project_locator) != ''
            GROUP BY project_locator
            UNION ALL
            SELECT 'candidate_label' AS signal_type, project_id AS value,
                   COUNT(*) AS occurrences, MIN(source_key) AS sample_source_key,
                   NULL AS first_seen_at, NULL AS last_seen_at
            FROM candidates
            WHERE project_id IS NOT NULL AND trim(project_id) != ''
            GROUP BY project_id
            ORDER BY signal_type, value
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(row) for row in rows]

    def list_batches(self) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT batch_id, harness, COUNT(*) AS conversations,
                   MIN(started_at) AS started_at, MAX(started_at) AS ended_at,
                   SUM(CASE WHEN processing_status = 'inventoried' THEN 1 ELSE 0 END) AS remaining
            FROM source_conversations
            GROUP BY batch_id, harness
            ORDER BY batch_id
            """
        )
        return [dict(row) for row in rows]

    def replace_existing_records(
        self,
        records: Sequence[ExistingRecordInput],
        *,
        preserve_reviewed_plan: bool = False,
        max_containment_depth: int = DEFAULT_MAX_CONTAINMENT_DEPTH,
    ) -> None:
        self._assert_mutable()
        serialized_records: list[dict[str, Any]] = []
        for record in records:
            serialized = record.model_dump(mode="json", exclude_none=False)
            ensure_no_secret_material(serialized)
            try:
                checkpoint = CheckpointInput.model_validate(record.checkpoint_json)
            except ValueError as error:
                raise ValidationError(
                    f"Canonical snapshot contains an invalid checkpoint for {record.record_id}: {error}"
                ) from error
            if (
                checkpoint.record_type != record.record_type
                or checkpoint.title != record.title
                or (checkpoint.summary or "") != record.summary
                or _primary_membership_id(
                    checkpoint.project_memberships,
                    id_field="project_id",
                    legacy_id=checkpoint.project_id,
                )
                != record.project_id
                or _primary_membership_id(
                    checkpoint.workstream_memberships,
                    id_field="workstream_id",
                    legacy_id=checkpoint.workstream_id,
                )
                != record.workstream_id
                or checkpoint.status != record.type_status
                or to_utc_text(checkpoint.started_at) != to_utc_text(record.started_at)
                or checkpoint.parent_record_id != record.parent_record_id
            ):
                raise ValidationError(
                    f"Canonical checkpoint metadata does not match snapshot fields: {record.record_id}"
                )
            if checkpoint.payload is None or checkpoint.payload_patch is not None or checkpoint.pending:
                raise ValidationError(
                    f"Canonical snapshot requires a complete checkpoint payload: {record.record_id}"
                )
            if checkpoint_fingerprint(checkpoint) != record.fingerprint:
                raise ValidationError(
                    f"Canonical identity fingerprint does not match checkpoint: {record.record_id}"
                )
            if (
                checkpoint_content_fingerprint(checkpoint, registry=self._registry)
                != record.content_fingerprint
            ):
                raise ValidationError(
                    f"Canonical content fingerprint does not match checkpoint: {record.record_id}"
                )
            serialized["checkpoint_json"] = checkpoint.model_dump(mode="json", exclude_none=True)
            serialized_records.append(serialized)

        if max_containment_depth < 1:
            raise ValidationError("Canonical max_containment_depth must be positive")
        serialized_records.sort(key=lambda item: str(item["record_id"]))
        snapshot_digest = _digest(
            {
                "records": serialized_records,
                "max_containment_depth": max_containment_depth,
            }
        )
        snapshot_at = utc_now()
        with self._connection:
            if self._review_started():
                if not preserve_reviewed_plan:
                    raise ConflictError(
                        "Refreshing the canonical snapshot after review requires preserve_reviewed_plan"
                    )
            else:
                self._clear_unreviewed_proposals()
            self._connection.execute("DELETE FROM canonical_fingerprints")
            self._connection.executemany(
                """
                INSERT INTO canonical_fingerprints(
                    record_id, record_type, title, summary, project_id, workstream_id,
                    type_status, started_at, checkpoint_json, fingerprint, content_fingerprint,
                    parent_record_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        record["record_id"],
                        record["record_type"],
                        record["title"],
                        record["summary"],
                        record["project_id"],
                        record["workstream_id"],
                        record["type_status"],
                        to_utc_text(record["started_at"]),
                        canonical_json(record["checkpoint_json"]),
                        record["fingerprint"],
                        record["content_fingerprint"],
                        record["parent_record_id"],
                    )
                    for record in serialized_records
                ],
            )
            self._set_metadata("canonical_snapshot_digest", snapshot_digest)
            self._set_metadata("canonical_snapshot_at", snapshot_at)
            self._set_metadata("target_max_containment_depth", str(max_containment_depth))

    def canonical_snapshot_status(self) -> dict[str, Any]:
        digest = self._metadata("canonical_snapshot_digest")
        captured_at = self._metadata("canonical_snapshot_at")
        records = []
        for row in self._connection.execute(
            """
            SELECT record_id, record_type, title, summary, project_id, workstream_id,
                   type_status, started_at, checkpoint_json, fingerprint, content_fingerprint,
                   parent_record_id
            FROM canonical_fingerprints ORDER BY record_id
            """
        ):
            item = dict(row)
            if item["checkpoint_json"]:
                item["checkpoint_json"] = json.loads(item["checkpoint_json"])
            records.append(item)
        max_depth = int(
            self._metadata("target_max_containment_depth") or DEFAULT_MAX_CONTAINMENT_DEPTH
        )
        current_digest = _digest(
            {"records": records, "max_containment_depth": max_depth}
        )
        exists = digest is not None and captured_at is not None
        return {
            "exists": exists,
            "fresh": exists and digest == current_digest,
            "digest": digest,
            "current_digest": current_digest,
            "captured_at": captured_at,
            "record_count": len(records),
            "max_containment_depth": max_depth,
        }

    def _current_proposal_input_digest(self) -> str | None:
        snapshot = self.canonical_snapshot_status()
        snapshot_digest = snapshot["current_digest"] if snapshot["exists"] else None
        if snapshot_digest is None:
            return None
        candidates = [
            dict(row)
            for row in self._connection.execute(
                """
                SELECT candidate_id, record_type, fingerprint, content_fingerprint, checkpoint_json,
                       parent_source_key, parent_ordinal, parent_confidence, parent_rationale
                FROM candidates ORDER BY candidate_id
                """
            )
        ]
        return _digest(
            {
                "canonical_snapshot_digest": snapshot_digest,
                "candidates": candidates,
            }
        )

    def proposal_status(self) -> dict[str, Any]:
        built_digest = self._metadata("proposals_input_digest")
        current_digest = self._current_proposal_input_digest()
        counts = {
            str(row["proposal_kind"]): int(row["count"])
            for row in self._connection.execute(
                "SELECT proposal_kind, COUNT(*) AS count FROM dedup_groups GROUP BY proposal_kind"
            )
        }
        unresolved = int(
            self._connection.execute(
                """
                SELECT COUNT(*)
                FROM dedup_groups g
                LEFT JOIN review_decisions d ON d.group_id = g.group_id
                WHERE g.requires_review = 1
                  AND (d.group_id IS NULL OR d.action = 'needs_more')
                """
            ).fetchone()[0]
        )
        return {
            "built": built_digest is not None,
            "fresh": built_digest is not None and built_digest == current_digest,
            "input_digest": built_digest,
            "current_input_digest": current_digest,
            "built_at": self._metadata("proposals_built_at"),
            "counts": counts,
            "unresolved_uncertain_count": unresolved,
        }

    def _proposal_members(self) -> list[dict[str, Any]]:
        members: list[dict[str, Any]] = []
        rows = self._connection.execute(
            """
            SELECT candidate_id AS member_id, source_key, ordinal, record_type, title, summary,
                   project_id, type_status, checkpoint_json, fingerprint, content_fingerprint,
                   parent_source_key, parent_ordinal, parent_confidence, parent_rationale
            FROM candidates ORDER BY candidate_id
            """
        )
        for row in rows:
            if not row["content_fingerprint"]:
                raise ValidationError(
                    f"Candidate lacks a content fingerprint: {row['member_id']}"
                )
            checkpoint = CheckpointInput.model_validate(json.loads(row["checkpoint_json"]))
            defining_value = _defining_value(checkpoint)
            members.append(
                {
                    **dict(row),
                    "member_kind": "candidate",
                    "checkpoint": checkpoint,
                    "workstream_id": checkpoint.workstream_id,
                    "started_at": to_utc_text(checkpoint.started_at),
                    "normalized_title": _normalize(row["title"]),
                    "title_tokens": _tokens(row["title"]),
                    "defining_value": defining_value,
                    "defining_tokens": _tokens(defining_value),
                    "stable_references": _stable_references(checkpoint),
                }
            )

        rows = self._connection.execute(
            """
            SELECT record_id AS member_id, record_type, title, summary, project_id,
                   workstream_id, type_status, started_at, checkpoint_json,
                   fingerprint, content_fingerprint, parent_record_id
            FROM canonical_fingerprints ORDER BY record_id
            """
        )
        for row in rows:
            if not row["checkpoint_json"] or not row["content_fingerprint"] or not row["type_status"]:
                raise ValidationError(
                    f"Canonical snapshot is incomplete; refresh record {row['member_id']}"
                )
            checkpoint = CheckpointInput.model_validate(json.loads(row["checkpoint_json"]))
            defining_value = _defining_value(checkpoint)
            members.append(
                {
                    **dict(row),
                    "member_kind": "canonical",
                    "source_key": None,
                    "ordinal": None,
                    "parent_source_key": None,
                    "parent_ordinal": None,
                    "parent_confidence": None,
                    "parent_rationale": None,
                    "checkpoint": checkpoint,
                    "normalized_title": _normalize(row["title"]),
                    "title_tokens": _tokens(row["title"]),
                    "defining_value": defining_value,
                    "defining_tokens": _tokens(defining_value),
                    "stable_references": _stable_references(checkpoint),
                }
            )
        candidate_index = {
            (member["source_key"], member["ordinal"]): member
            for member in members
            if member["member_kind"] == "candidate"
        }
        canonical_index = {
            member["member_id"]: member
            for member in members
            if member["member_kind"] == "canonical"
        }
        for member in members:
            parent: dict[str, Any] | None = None
            if member["member_kind"] == "candidate" and member.get("parent_ordinal") is not None:
                parent_key = (member.get("parent_source_key") or member["source_key"], member["parent_ordinal"])
                parent = candidate_index.get(parent_key)
                if parent is None:
                    raise ValidationError(
                        f"Candidate parent is not staged: {parent_key[0]}#{parent_key[1]}"
                    )
            elif member["member_kind"] == "canonical" and member.get("parent_record_id"):
                parent = canonical_index.get(member["parent_record_id"])
                if parent is None:
                    raise ValidationError(
                        f"Canonical parent is not snapshotted: {member['parent_record_id']}"
                    )
            member["parent_member"] = _member_key(parent) if parent else None
            member["parent_scope"] = (
                f"{parent['record_type']}:{parent['fingerprint']}" if parent else None
            )
        return members

    @staticmethod
    def _match_signals(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
        left_references = left["stable_references"]
        right_references = right["stable_references"]
        shared_references = sorted(left_references & right_references)
        same_project = bool(
            _normalize(left.get("project_id"))
            and _normalize(left.get("project_id")) == _normalize(right.get("project_id"))
        )
        same_workstream = bool(
            _normalize(left.get("workstream_id"))
            and _normalize(left.get("workstream_id"))
            == _normalize(right.get("workstream_id"))
        )
        return {
            "title_similarity": _similarity(left["title"], right["title"]),
            "defining_value_similarity": _similarity(
                left["defining_value"], right["defining_value"]
            ),
            "summary_similarity": _similarity(left["summary"], right["summary"]),
            "shared_references": shared_references[:10],
            "shared_reference_count": len(shared_references),
            "same_project": same_project,
            "same_workstream": same_workstream,
            "same_parent_scope": left.get("parent_scope") == right.get("parent_scope"),
            "status_changed": left["type_status"] != right["type_status"],
        }

    @staticmethod
    def _proposal_for_pair(
        left: dict[str, Any], right: dict[str, Any], input_digest: str
    ) -> dict[str, Any] | None:
        if (
            left["member_kind"] == "candidate"
            and right["member_kind"] == "candidate"
            and left["source_key"] == right["source_key"]
        ):
            return None
        if left.get("parent_scope") != right.get("parent_scope"):
            return None
        signals = BackfillStore._match_signals(left, right)
        reference_score = 1.0 if signals["shared_reference_count"] else 0.0
        duplicate_score = round(
            0.30 * signals["title_similarity"]
            + 0.35 * signals["defining_value_similarity"]
            + 0.20 * signals["summary_similarity"]
            + 0.10 * reference_score
            + 0.05 * float(signals["same_project"]),
            4,
        )
        pair = sorted((_member_key(left), _member_key(right)))
        left_started = left.get("started_at")
        right_started = right.get("started_at")
        continuation_eligible = (
            left["record_type"] != "decision"
            and (signals["status_changed"] or signals["shared_reference_count"])
            and signals["same_project"]
            and left_started
            and right_started
            and left_started != right_started
        )
        if continuation_eligible:
            continuation_score = round(
                0.35 * signals["title_similarity"]
                + 0.25 * signals["defining_value_similarity"]
                + 0.15 * signals["summary_similarity"]
                + 0.10 * reference_score
                + 0.10
                + 0.05 * float(signals["same_workstream"]),
                4,
            )
            if continuation_score >= 0.60:
                later, earlier = (left, right) if left_started > right_started else (right, left)
                source = _member_key(later)
                target = _member_key(earlier)
                descriptor = {
                    "proposal_kind": "continuation",
                    "source": source,
                    "target": target,
                    "relationship": "continues",
                }
                fingerprint = _digest(descriptor)
                signals["temporal_direction"] = "source_started_after_target"
                return {
                    "group_id": "CONT-" + fingerprint[:24].upper(),
                    "fingerprint": fingerprint,
                    "proposal_kind": "continuation",
                    "score": continuation_score,
                    "signals": signals,
                    "proposed_action": "relate",
                    "match_reason": "bounded_continuation_similarity",
                    "requires_review": True,
                    "relationship": "continues",
                    "source": source,
                    "target": target,
                    "members": pair,
                    "input_digest": input_digest,
                }

        if duplicate_score >= 0.80:
            has_canonical = any(kind == "canonical" for kind, _ in pair)
            descriptor = {"proposal_kind": "semantic_duplicate", "members": pair}
            fingerprint = _digest(descriptor)
            return {
                "group_id": "SEM-" + fingerprint[:24].upper(),
                "fingerprint": fingerprint,
                "proposal_kind": "semantic_duplicate",
                "score": duplicate_score,
                "signals": signals,
                "proposed_action": "attach_existing" if has_canonical else "collapse_create",
                "match_reason": "bounded_semantic_similarity",
                "requires_review": True,
                "relationship": None,
                "source": None,
                "target": None,
                "members": pair,
                "input_digest": input_digest,
            }
        return None

    @staticmethod
    def _pool_rank(left: dict[str, Any], right: dict[str, Any]) -> tuple[float, tuple[str, str]]:
        """Rank blocked matches before applying the bounded comparison limit."""

        title_similarity = _token_similarity(left["title_tokens"], right["title_tokens"])
        defining_similarity = _token_similarity(
            left["defining_tokens"], right["defining_tokens"]
        )
        shared_references = len(left["stable_references"] & right["stable_references"])
        score = (
            4.0 * float(left["fingerprint"] == right["fingerprint"])
            + 2.0 * title_similarity
            + 2.0 * defining_similarity
            + min(shared_references, 2)
            + 0.5
            * float(
                bool(_normalize(left.get("project_id")))
                and _normalize(left.get("project_id")) == _normalize(right.get("project_id"))
            )
        )
        return score, _member_key(right)

    def build_dedup_proposals(self, *, revalidate_reviews: bool = False) -> dict[str, Any]:
        self._assert_mutable()
        snapshot = self.canonical_snapshot_status()
        if not snapshot["exists"]:
            raise ConflictError("Refresh the canonical snapshot before building deduplication proposals")
        if not snapshot["fresh"]:
            raise ConflictError("Canonical snapshot content changed; refresh it before proposal building")
        saved_reviews = [
            dict(row)
            for row in self._connection.execute(
                """
                SELECT d.group_id, d.action, d.rationale, d.reviewer, d.decided_at,
                       g.fingerprint
                FROM review_decisions d
                JOIN dedup_groups g ON g.group_id = d.group_id
                ORDER BY d.group_id
                """
            )
        ]
        if saved_reviews and not revalidate_reviews:
            raise ConflictError(
                "Cannot rebuild after review has started without revalidate_reviews"
            )
        input_digest = self._current_proposal_input_digest()
        if input_digest is None:
            raise ConflictError("Canonical snapshot metadata is unavailable")

        members = self._proposal_members()
        candidates = [member for member in members if member["member_kind"] == "candidate"]
        exact_sets: dict[tuple[str, str, str | None], list[dict[str, Any]]] = defaultdict(list)
        for member in members:
            exact_sets[
                (member["record_type"], member["content_fingerprint"], member["parent_scope"])
            ].append(member)

        proposals: dict[str, dict[str, Any]] = {}
        for (record_type, content_fingerprint, parent_scope), values in sorted(
            exact_sets.items(), key=lambda item: (item[0][0], item[0][1], item[0][2] or "")
        ):
            if len(values) < 2 or not any(item["member_kind"] == "candidate" for item in values):
                continue
            pair_members = sorted(_member_key(item) for item in values)
            descriptor = {
                "proposal_kind": "exact_duplicate",
                "record_type": record_type,
                "content_fingerprint": content_fingerprint,
                "members": pair_members,
            }
            if parent_scope is not None:
                descriptor["parent_scope"] = parent_scope
            fingerprint = _digest(descriptor)
            proposals[fingerprint] = {
                "group_id": "EXACT-" + fingerprint[:24].upper(),
                "fingerprint": fingerprint,
                "proposal_kind": "exact_duplicate",
                "score": 1.0,
                "signals": {
                    "exact_content": True,
                    "content_fingerprint": content_fingerprint,
                },
                "proposed_action": (
                    "attach_existing"
                    if any(item["member_kind"] == "canonical" for item in values)
                    else "collapse_create"
                ),
                "match_reason": "exact_content_fingerprint",
                "requires_review": False,
                "relationship": None,
                "source": None,
                "target": None,
                "members": pair_members,
                "input_digest": input_digest,
            }

        identity_sets: dict[tuple[str, str, str | None], list[dict[str, Any]]] = defaultdict(list)
        for member in members:
            identity_sets[(member["record_type"], member["fingerprint"], member["parent_scope"])].append(member)
        identity_group_members: set[tuple[str, str]] = set()
        for (record_type, identity_fingerprint, parent_scope), values in sorted(
            identity_sets.items(), key=lambda item: (item[0][0], item[0][1], item[0][2] or "")
        ):
            content_variants = {item["content_fingerprint"] for item in values}
            if (
                len(values) < 2
                or len(content_variants) < 2
                or not any(item["member_kind"] == "candidate" for item in values)
            ):
                continue
            group_members = sorted(_member_key(item) for item in values)
            descriptor = {
                "proposal_kind": "semantic_duplicate",
                "identity_fingerprint": identity_fingerprint,
                "members": group_members,
            }
            if parent_scope is not None:
                descriptor["parent_scope"] = parent_scope
            fingerprint = _digest(descriptor)
            proposals[fingerprint] = {
                "group_id": "SEMID-" + fingerprint[:24].upper(),
                "fingerprint": fingerprint,
                "proposal_kind": "semantic_duplicate",
                "score": 0.95,
                "signals": {
                    "exact_identity": True,
                    "identity_fingerprint": identity_fingerprint,
                    "content_variant_count": len(content_variants),
                },
                "proposed_action": (
                    "attach_existing"
                    if any(item["member_kind"] == "canonical" for item in values)
                    else "collapse_create"
                ),
                "match_reason": "exact_identity_with_content_variants",
                "requires_review": True,
                "relationship": None,
                "source": None,
                "target": None,
                "members": group_members,
                "input_digest": input_digest,
            }
            identity_group_members.update(group_members)

        identity_index: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        title_index: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        reference_index: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        token_index: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for member in members:
            identity_index[(member["record_type"], member["fingerprint"])].append(member)
            normalized_title = member["normalized_title"]
            if normalized_title:
                title_index[(member["record_type"], normalized_title)].append(member)
            for reference in member["stable_references"]:
                reference_index[(member["record_type"], reference)].append(member)
            for token in member["title_tokens"] | member["defining_tokens"]:
                token_index[(member["record_type"], token)].append(member)

        pair_proposals: dict[str, dict[str, Any]] = {}
        for candidate in sorted(candidates, key=_member_key):
            if _member_key(candidate) in identity_group_members:
                continue
            pool: dict[tuple[str, str], dict[str, Any]] = {}
            block_keys: list[tuple[dict[tuple[str, str], list[dict[str, Any]]], tuple[str, str]]] = [
                (
                    identity_index,
                    (candidate["record_type"], candidate["fingerprint"]),
                ),
                (
                    title_index,
                    (candidate["record_type"], candidate["normalized_title"]),
                ),
            ]
            block_keys.extend(
                (reference_index, (candidate["record_type"], reference))
                for reference in candidate["stable_references"]
            )
            block_keys.extend(
                (token_index, (candidate["record_type"], token))
                for token in candidate["title_tokens"] | candidate["defining_tokens"]
            )
            for index, key in block_keys:
                blocked = index.get(key, [])
                if len(blocked) > MAX_BLOCK_MEMBERS:
                    continue
                for member in blocked:
                    pool[_member_key(member)] = member
            pool.pop(_member_key(candidate), None)

            ranked: list[dict[str, Any]] = []
            ranked_pool = [
                other
                for _, _, other in sorted(
                    (
                        (-score, member_key, other)
                        for other in pool.values()
                        for score, member_key in (self._pool_rank(candidate, other),)
                    ),
                    key=lambda item: (item[0], item[1]),
                )[:MAX_MATCH_POOL]
            ]
            for other in ranked_pool:
                if other["record_type"] != candidate["record_type"]:
                    continue
                if _member_key(other) in identity_group_members:
                    continue
                if other["fingerprint"] == candidate["fingerprint"]:
                    continue
                if other["content_fingerprint"] == candidate["content_fingerprint"]:
                    continue
                proposal = self._proposal_for_pair(candidate, other, input_digest)
                if proposal is not None:
                    ranked.append(proposal)
            ranked.sort(
                key=lambda item: (-item["score"], item["proposal_kind"], item["fingerprint"])
            )
            for proposal in ranked[:MAX_PROPOSALS_PER_CANDIDATE]:
                pair_proposals[proposal["fingerprint"]] = proposal
        proposals.update(pair_proposals)

        candidate_by_key = {
            (candidate["source_key"], candidate["ordinal"]): candidate for candidate in candidates
        }
        for child in candidates:
            if child.get("parent_ordinal") is None:
                continue
            parent_key = (
                child.get("parent_source_key") or child["source_key"],
                child["parent_ordinal"],
            )
            parent = candidate_by_key.get(parent_key)
            if parent is None:
                raise ValidationError(
                    f"Candidate parent is not staged: {parent_key[0]}#{parent_key[1]}"
                )
            if parent["record_type"] == "decision":
                raise ValidationError("Decisions cannot be backfill containment parents")
            lineage = {
                (child["source_key"], child["ordinal"]),
                (parent["source_key"], parent["ordinal"]),
            }
            containment_depth = 1
            cursor = parent
            while cursor.get("parent_ordinal") is not None:
                cursor_key = (
                    cursor.get("parent_source_key") or cursor["source_key"],
                    cursor["parent_ordinal"],
                )
                if cursor_key in lineage:
                    raise ValidationError("Backfill containment references contain a cycle")
                lineage.add(cursor_key)
                containment_depth += 1
                next_parent = candidate_by_key.get(cursor_key)
                if next_parent is None:
                    raise ValidationError(
                        f"Candidate parent is not staged: {cursor_key[0]}#{cursor_key[1]}"
                    )
                cursor = next_parent
            target_max_depth = int(
                self._metadata("target_max_containment_depth")
                or DEFAULT_MAX_CONTAINMENT_DEPTH
            )
            if containment_depth > target_max_depth:
                raise ValidationError(
                    f"Backfill containment depth {containment_depth} exceeds target maximum "
                    f"{target_max_depth}"
                )
            source = _member_key(child)
            target = _member_key(parent)
            descriptor = {
                "proposal_kind": "hierarchy",
                "source": source,
                "target": target,
                "relationship": "part-of",
            }
            fingerprint = _digest(descriptor)
            proposals[fingerprint] = {
                "group_id": "HIER-" + fingerprint[:24].upper(),
                "fingerprint": fingerprint,
                "proposal_kind": "hierarchy",
                "score": child["parent_confidence"],
                "signals": {
                    "extracted_parent_reference": True,
                    "rationale": child["parent_rationale"],
                },
                "proposed_action": "relate",
                "match_reason": "reviewed_candidate_parent_reference",
                "requires_review": True,
                "relationship": "part-of",
                "source": source,
                "target": target,
                "members": sorted((source, target)),
                "input_digest": input_digest,
            }

        built_at = utc_now()
        with self._connection:
            if saved_reviews:
                self._connection.execute("DELETE FROM review_decisions")
            self._connection.execute("DELETE FROM dedup_members")
            self._connection.execute("DELETE FROM dedup_groups")
            for proposal in sorted(proposals.values(), key=lambda item: item["group_id"]):
                source = proposal["source"] or (None, None)
                target = proposal["target"] or (None, None)
                self._connection.execute(
                    """
                    INSERT INTO dedup_groups(
                        group_id, fingerprint, proposed_action, match_reason, proposal_kind,
                        score, signals_json, requires_review, relationship,
                        source_member_kind, source_member_id, target_member_kind,
                        target_member_id, input_digest, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        proposal["group_id"],
                        proposal["fingerprint"],
                        proposal["proposed_action"],
                        proposal["match_reason"],
                        proposal["proposal_kind"],
                        proposal["score"],
                        canonical_json(proposal["signals"]),
                        int(proposal["requires_review"]),
                        proposal["relationship"],
                        source[0],
                        source[1],
                        target[0],
                        target[1],
                        input_digest,
                        built_at,
                    ),
                )
                self._connection.executemany(
                    "INSERT INTO dedup_members(group_id, member_kind, member_id) VALUES (?, ?, ?)",
                    [
                        (proposal["group_id"], member_kind, member_id)
                        for member_kind, member_id in proposal["members"]
                    ],
                )
            self._set_metadata("proposals_input_digest", input_digest)
            self._set_metadata("proposals_built_at", built_at)

            preserved_reviews = 0
            for review in saved_reviews:
                current = self._connection.execute(
                    "SELECT fingerprint FROM dedup_groups WHERE group_id = ?",
                    (review["group_id"],),
                ).fetchone()
                if not current or current["fingerprint"] != review["fingerprint"]:
                    continue
                decision = ReviewDecisionInput(
                    group_id=review["group_id"],
                    action=review["action"],
                    rationale=review["rationale"],
                    reviewer=review["reviewer"],
                    decided_at=review["decided_at"],
                )
                try:
                    self._validate_review_decision(decision)
                except (ConflictError, NotFoundError, ValidationError):
                    continue
                self._connection.execute(
                    """
                    INSERT INTO review_decisions(group_id, action, rationale, reviewer, decided_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        decision.group_id,
                        decision.action,
                        decision.rationale,
                        decision.reviewer,
                        to_utc_text(decision.decided_at, default=built_at),
                    ),
                )
                preserved_reviews += 1

        counts = {
            kind: sum(1 for proposal in proposals.values() if proposal["proposal_kind"] == kind)
            for kind in ("exact_duplicate", "semantic_duplicate", "continuation", "hierarchy")
        }
        result = ProposalBuildResult(
            exact_count=counts["exact_duplicate"],
            semantic_count=counts["semantic_duplicate"],
            continuation_count=counts["continuation"],
            hierarchy_count=counts["hierarchy"],
            uncertain_count=(
                counts["semantic_duplicate"] + counts["continuation"] + counts["hierarchy"]
            ),
            input_digest=input_digest,
            built_at=built_at,
        ).model_dump(mode="json")
        result["reviews_preserved"] = preserved_reviews
        result["reviews_dropped"] = len(saved_reviews) - preserved_reviews
        return result

    def build_exact_duplicate_groups(self) -> int:
        """Compatibility wrapper; all proposal kinds are rebuilt together in v2."""

        return int(self.build_dedup_proposals()["exact_count"])

    def record_review(self, decision: ReviewDecisionInput) -> None:
        self.record_reviews([decision])

    def record_reviews(self, decisions: Sequence[ReviewDecisionInput]) -> None:
        self._assert_mutable()
        if not decisions:
            raise ValidationError("At least one review decision is required")
        group_ids = [decision.group_id for decision in decisions]
        if len(group_ids) != len(set(group_ids)):
            raise ValidationError("A review decision batch cannot repeat a group_id")
        if not self.proposal_status()["fresh"]:
            raise ConflictError("Deduplication proposals are stale; rebuild them before review")
        for decision in decisions:
            ensure_no_secret_material(decision.model_dump(mode="json", exclude_none=True))
            self._validate_review_decision(decision)
        decided_at = utc_now()
        with self._connection:
            self._connection.executemany(
                """
                INSERT INTO review_decisions(group_id, action, rationale, reviewer, decided_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    action = excluded.action,
                    rationale = excluded.rationale,
                    reviewer = excluded.reviewer,
                    decided_at = excluded.decided_at
                """,
                [
                    (
                        decision.group_id,
                        decision.action,
                        decision.rationale,
                        decision.reviewer,
                        to_utc_text(decision.decided_at, default=decided_at),
                    )
                    for decision in decisions
                ],
            )

    def _validate_review_decision(self, decision: ReviewDecisionInput) -> None:
        proposal = self._connection.execute(
            "SELECT proposal_kind, requires_review FROM dedup_groups WHERE group_id = ?",
            (decision.group_id,),
        ).fetchone()
        if not proposal:
            raise NotFoundError(f"Deduplication group not found: {decision.group_id}")
        if not proposal["requires_review"]:
            raise ConflictError("Exact duplicate proposals are deterministic and do not accept reviews")
        if proposal["proposal_kind"] == "continuation" and decision.action not in {
            "relate",
            "create_separately",
            "skip",
            "needs_more",
        }:
            raise ValidationError("Continuation reviews must relate, separate, skip, or request more information")
        if proposal["proposal_kind"] == "hierarchy" and decision.action not in {
            "relate",
            "skip",
            "needs_more",
        }:
            raise ValidationError("Hierarchy reviews must relate, skip, or request more information")
        if proposal["proposal_kind"] == "semantic_duplicate" and decision.action == "relate":
            raise ValidationError("Semantic duplicate reviews cannot use the continuation relation action")
        if proposal["proposal_kind"] == "semantic_duplicate" and decision.action in {
            "attach_existing",
            "collapse_create",
        }:
            member_kinds = {
                str(row[0])
                for row in self._connection.execute(
                    "SELECT member_kind FROM dedup_members WHERE group_id = ?",
                    (decision.group_id,),
                )
            }
            if decision.action == "attach_existing" and "canonical" not in member_kinds:
                raise ValidationError("attach_existing requires a canonical proposal member")
            if decision.action == "collapse_create" and "canonical" in member_kinds:
                raise ValidationError("Canonical semantic matches must use attach_existing")

    def list_review_rows(
        self,
        *,
        limit: int = 10,
        offset: int = 0,
        unresolved_only: bool = True,
        proposal_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        if limit < 1 or limit > MAX_REVIEW_ROWS or offset < 0:
            raise ValidationError(
                f"Review pagination requires limit 1..{MAX_REVIEW_ROWS} and non-negative offset"
            )
        if proposal_kind not in {
            None,
            "exact_duplicate",
            "semantic_duplicate",
            "continuation",
            "hierarchy",
        }:
            raise ValidationError(
                "Review proposal kind must be exact_duplicate, semantic_duplicate, continuation, or hierarchy"
            )
        if not self.proposal_status()["fresh"]:
            raise ConflictError("Deduplication proposals are stale; rebuild them before review")

        clauses: list[str] = []
        parameters: list[Any] = []
        if unresolved_only:
            clauses.append("g.requires_review = 1")
            clauses.append("(d.group_id IS NULL OR d.action = 'needs_more')")
        if proposal_kind:
            clauses.append("g.proposal_kind = ?")
            parameters.append(proposal_kind)
        where = " AND ".join(clauses) if clauses else "1 = 1"
        parameters.extend((limit, offset))
        groups = self._connection.execute(
            f"""
            SELECT g.*, d.action AS reviewed_action, d.rationale
            FROM dedup_groups g
            LEFT JOIN review_decisions d ON d.group_id = g.group_id
            WHERE {where}
            ORDER BY g.proposal_kind, g.score DESC, g.group_id
            LIMIT ? OFFSET ?
            """,  # noqa: S608 - clauses use fixed fragments and bound values
            parameters,
        ).fetchall()
        output: list[dict[str, Any]] = []
        for group in groups:
            member_count = int(
                self._connection.execute(
                    "SELECT COUNT(*) FROM dedup_members WHERE group_id = ?", (group["group_id"],)
                ).fetchone()[0]
            )
            member_rows = self._connection.execute(
                """
                SELECT m.member_kind, m.member_id,
                       COALESCE(c.record_type, x.record_type) AS record_type,
                       COALESCE(c.title, x.title) AS title,
                       COALESCE(c.summary, x.summary) AS summary,
                       COALESCE(c.project_id, x.project_id) AS project_id,
                       x.workstream_id AS canonical_workstream_id,
                       COALESCE(c.type_status, x.type_status) AS type_status,
                       x.started_at AS canonical_started_at,
                       COALESCE(c.content_fingerprint, x.content_fingerprint) AS content_fingerprint,
                       c.parent_source_key, c.parent_ordinal, x.parent_record_id
                FROM dedup_members m
                LEFT JOIN candidates c
                    ON m.member_kind = 'candidate' AND c.candidate_id = m.member_id
                LEFT JOIN canonical_fingerprints x
                    ON m.member_kind = 'canonical' AND x.record_id = m.member_id
                WHERE m.group_id = ?
                ORDER BY m.member_kind, m.member_id
                LIMIT 10
                """,
                (group["group_id"],),
            ).fetchall()
            members: list[dict[str, Any]] = []
            for member in member_rows:
                item = dict(member)
                if item["member_kind"] == "candidate":
                    checkpoint_row = self._connection.execute(
                        "SELECT checkpoint_json FROM candidates WHERE candidate_id = ?",
                        (item["member_id"],),
                    ).fetchone()
                    checkpoint = CheckpointInput.model_validate(json.loads(checkpoint_row[0]))
                    item["workstream_id"] = checkpoint.workstream_id
                    item["started_at"] = to_utc_text(checkpoint.started_at)
                else:
                    item["workstream_id"] = item["canonical_workstream_id"]
                    item["started_at"] = item["canonical_started_at"]
                item.pop("canonical_workstream_id")
                item.pop("canonical_started_at")
                members.append(item)
            output.append(
                {
                    "group_id": group["group_id"],
                    "proposal_kind": group["proposal_kind"],
                    "score": group["score"],
                    "signals": json.loads(group["signals_json"]),
                    "proposed_action": group["proposed_action"],
                    "match_reason": group["match_reason"],
                    "relationship": group["relationship"],
                    "direction": (
                        {
                            "source": {
                                "member_kind": group["source_member_kind"],
                                "member_id": group["source_member_id"],
                            },
                            "target": {
                                "member_kind": group["target_member_kind"],
                                "member_id": group["target_member_id"],
                            },
                        }
                        if group["relationship"]
                        else None
                    ),
                    "reviewed_action": group["reviewed_action"],
                    "rationale": group["rationale"],
                    "member_count": member_count,
                    "members": members,
                }
            )
        return output

    def freeze_plan(self) -> str:
        unfinished = int(
            self._connection.execute(
                """
                SELECT COUNT(*) FROM source_conversations
                WHERE processing_status NOT IN ('candidates_staged', 'no_material')
                """
            ).fetchone()[0]
        )
        if unfinished:
            raise ConflictError(f"Cannot freeze while {unfinished} source conversations are unfinished")
        error_count = int(self._connection.execute("SELECT COUNT(*) FROM processing_errors").fetchone()[0])
        if error_count:
            raise ConflictError(f"Cannot freeze while {error_count} processing errors remain")
        snapshot_status = self.canonical_snapshot_status()
        if not snapshot_status["exists"]:
            raise ConflictError("Cannot freeze without a canonical snapshot")
        if not snapshot_status["fresh"]:
            raise ConflictError("Cannot freeze a canonical snapshot whose content has changed")
        proposal_status = self.proposal_status()
        if not proposal_status["built"]:
            raise ConflictError("Cannot freeze before deduplication proposals are built")
        if not proposal_status["fresh"]:
            raise ConflictError("Cannot freeze stale deduplication proposals")
        unresolved = int(proposal_status["unresolved_uncertain_count"])
        if unresolved:
            raise ConflictError(
                f"Cannot freeze while {unresolved} uncertain proposal reviews remain unresolved"
            )

        plan = self._plan_content()
        digest = _digest(plan)
        existing = self.plan_digest()
        if existing and existing != digest:
            raise ConflictError("Frozen plan content changed unexpectedly")
        with self._connection:
            self._set_metadata("plan_digest", digest)
            if self._metadata("frozen_at") is None:
                self._set_metadata("frozen_at", utc_now())
        return digest

    def plan_digest(self) -> str | None:
        row = self._connection.execute(
            "SELECT value FROM staging_metadata WHERE key = 'plan_digest'"
        ).fetchone()
        return str(row[0]) if row else None

    def frozen_plan(self, expected_digest: str) -> dict[str, Any]:
        """Return a validated immutable plan only when the caller names its exact digest."""

        frozen = self.plan_digest()
        if frozen is None:
            raise ConflictError("Backfill plan is not frozen")
        if expected_digest != frozen:
            raise ConflictError("Approved plan digest does not match the frozen plan")
        plan = self._plan_content()
        if _digest(plan) != frozen:
            raise ConflictError("Frozen plan content changed unexpectedly")
        return plan

    def _plan_content(self) -> dict[str, Any]:
        def rows(sql: str) -> list[dict[str, Any]]:
            return [dict(row) for row in self._connection.execute(sql)]

        return {
            "schema_version": STAGING_SCHEMA_VERSION,
            "snapshot": {
                "canonical_snapshot_digest": self._metadata("canonical_snapshot_digest"),
                "canonical_snapshot_at": self._metadata("canonical_snapshot_at"),
                "target_max_containment_depth": self._metadata("target_max_containment_depth"),
                "proposals_input_digest": self._metadata("proposals_input_digest"),
                "proposals_built_at": self._metadata("proposals_built_at"),
            },
            "sources": rows(
                "SELECT source_key, harness, conversation_id, started_at, updated_at, project_locator, "
                "content_digest, parser_version, batch_id, compressed, archived, parent_source_key, "
                "processing_status, no_material_reason "
                "FROM source_conversations ORDER BY source_key"
            ),
            "candidates": rows(
                "SELECT candidate_id, source_key, ordinal, record_type, title, summary, project_id, "
                "type_status, checkpoint_json, confidence, evidence_codes_json, fingerprint, "
                "content_fingerprint, parent_source_key, parent_ordinal, parent_confidence, "
                "parent_rationale "
                "FROM candidates ORDER BY candidate_id"
            ),
            "candidate_provenance": rows(
                "SELECT candidate_id, message_index, occurred_at, message_digest, evidence_code "
                "FROM candidate_provenance ORDER BY candidate_id, message_index, evidence_code"
            ),
            "canonical": rows(
                "SELECT record_id, record_type, title, summary, project_id, workstream_id, "
                "type_status, started_at, checkpoint_json, fingerprint, content_fingerprint, "
                "parent_record_id "
                "FROM canonical_fingerprints ORDER BY record_id"
            ),
            "groups": rows(
                "SELECT group_id, fingerprint, proposed_action, match_reason, proposal_kind, score, "
                "signals_json, requires_review, relationship, source_member_kind, source_member_id, "
                "target_member_kind, target_member_id, input_digest "
                "FROM dedup_groups ORDER BY group_id"
            ),
            "members": rows(
                "SELECT group_id, member_kind, member_id FROM dedup_members "
                "ORDER BY group_id, member_kind, member_id"
            ),
            "reviews": rows(
                "SELECT group_id, action, rationale, reviewer, decided_at FROM review_decisions ORDER BY group_id"
            ),
            "standalone_actions": rows(
                """
                SELECT c.candidate_id, 'create' AS action
                FROM candidates c
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM dedup_members m
                    JOIN dedup_groups g ON g.group_id = m.group_id
                    WHERE m.member_kind = 'candidate'
                      AND m.member_id = c.candidate_id
                      AND g.proposal_kind IN ('exact_duplicate', 'semantic_duplicate')
                )
                ORDER BY c.candidate_id
                """
            ),
        }

    def record_import_result(self, result: ImportResultInput) -> None:
        self.record_import_results([result])

    def record_import_results(self, results: Sequence[ImportResultInput]) -> None:
        if not results:
            return
        frozen = self.plan_digest()
        if not frozen or any(result.plan_digest != frozen for result in results):
            raise ConflictError("Import results do not belong to the frozen plan")
        keys = [result.import_key for result in results]
        if len(keys) != len(set(keys)):
            raise ValidationError("Import result batch cannot repeat an import_key")
        with self._connection:
            for result in results:
                serialized = result.model_dump(mode="json", exclude_none=False)
                existing = self._connection.execute(
                    "SELECT plan_digest, candidate_or_group_id, status, record_id, "
                    "response_digest, error_code FROM import_results WHERE import_key = ?",
                    (result.import_key,),
                ).fetchone()
                expected = (
                    result.plan_digest,
                    result.candidate_or_group_id,
                    result.status,
                    result.record_id,
                    result.response_digest,
                    result.error_code,
                )
                if existing:
                    if tuple(existing) == expected:
                        continue
                    raise ConflictError(
                        f"Import key was reused with different content: {result.import_key}"
                    )
                self._connection.execute(
                    "INSERT INTO import_results(import_key, plan_digest, candidate_or_group_id, "
                    "status, record_id, response_digest, error_code, imported_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        serialized["import_key"],
                        serialized["plan_digest"],
                        serialized["candidate_or_group_id"],
                        serialized["status"],
                        serialized["record_id"],
                        serialized["response_digest"],
                        serialized["error_code"],
                        utc_now(),
                    ),
                )

    def list_import_results(self, plan_digest: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._connection.execute(
                "SELECT * FROM import_results WHERE plan_digest = ? ORDER BY import_key",
                (plan_digest,),
            )
        ]

    def counts(self) -> dict[str, int]:
        return {
            name: int(self._connection.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
            for name in (
                "source_conversations",
                "candidates",
                "dedup_groups",
                "review_decisions",
                "import_results",
                "processing_errors",
            )
        }
