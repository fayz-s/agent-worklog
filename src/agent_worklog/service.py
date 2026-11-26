"""Domain service for recording and querying agent-assisted work."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ConflictError, NotFoundError, ValidationError
from .models import CheckpointInput, PendingResolutionInput, QueryInput, ResolveInput
from .record_types import RecordTypeRegistry, default_registry
from .repository import SQLiteRepository


PRIVATE_KEY_MARKERS = (
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN OPENSSH PRIVATE KEY-----",
)
SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|private[_-]?key|client[_-]?secret)"
    r"\s*[:=]\s*[\"']?[^\s,}]{4,}"
)
ID_PREFIXES = {
    "decision": "DEC",
    "investigation": "INV",
    "work-item": "WORK",
}
DEFAULT_FIELDS = ("id", "record_type", "title", "type_status", "summary", "project_id", "workstream_id", "updated_at")
QUERY_FIELDS = frozenset(
    {
        "id",
        "record_type",
        "schema_version",
        "title",
        "summary",
        "project_id",
        "workstream_id",
        "type_status",
        "started_at",
        "closed_at",
        "created_at",
        "updated_at",
    }
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def to_utc_text(value: datetime | str | None, *, default: str | None = None) -> str | None:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id(prefix: str, now: str | None = None) -> str:
    timestamp = now or utc_now()
    day = timestamp[:10].replace("-", "")
    return f"{prefix}-{day}-{uuid.uuid4().hex[:12].upper()}"


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def deep_merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def ensure_no_secret_material(value: Any) -> None:
    text = canonical_json(value)
    if any(marker in text for marker in PRIVATE_KEY_MARKERS) or SENSITIVE_ASSIGNMENT.search(text):
        raise ValidationError(
            "Input appears to contain secret material; record key names or evidence references instead"
        )


def fts_query(text: str) -> str:
    terms = re.findall(r"[\w.-]+", text, flags=re.UNICODE)
    if not terms:
        raise ValidationError("Search text contains no searchable terms")
    return " AND ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms[:20])


class WorklogService:
    def __init__(
        self,
        repository: SQLiteRepository,
        *,
        device_id: str,
        registry: RecordTypeRegistry | None = None,
        timezone_name: str = "Europe/London",
    ) -> None:
        self._repository = repository
        self._device_id = device_id
        self._registry = registry or default_registry()
        self._timezone_name = timezone_name

    @property
    def record_types(self) -> tuple[str, ...]:
        return self._registry.names()

    def checkpoint(
        self,
        checkpoint: CheckpointInput,
        *,
        idempotency_key: str | None,
        agent: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        ensure_no_secret_material(checkpoint.model_dump(mode="json", exclude_none=True))
        if checkpoint.pending:
            return self._create_pending(checkpoint, session_id=session_id)

        if idempotency_key:
            existing_response = self._repository.get_idempotent_response(idempotency_key)
            if existing_response is not None:
                return existing_response

        now = utc_now()
        fields_set = checkpoint.model_fields_set
        record_id = checkpoint.record_id

        if not record_id and not checkpoint.title and session_id:
            bindings = self._repository.get_session_bindings(session_id, checkpoint.record_type)
            if len(bindings) == 1:
                record_id = bindings[0]["id"]
            elif len(bindings) > 1:
                raise ConflictError("Session has several active records; provide record_id or record_type")

        existing = self._repository.get_record(record_id) if record_id else None
        if record_id and existing is None:
            raise NotFoundError(f"Record not found: {record_id}")

        created = existing is None
        if created:
            record_type = checkpoint.record_type
            if not record_type:
                raise ValidationError("Creating a record requires record_type")
            handler = self._registry.get(record_type)
            if not checkpoint.title:
                raise ValidationError("Creating a record requires title")
            record_id = new_id(ID_PREFIXES[record_type], now)
            current_payload: dict[str, Any] = {}
            title = checkpoint.title
            summary = checkpoint.summary or ""
            project_id = checkpoint.project_id
            workstream_id = checkpoint.workstream_id
            status = checkpoint.status or handler.default_status
            started_at = to_utc_text(checkpoint.started_at, default=now)
        else:
            assert existing is not None and record_id is not None
            record_type = str(existing["record_type"])
            if checkpoint.record_type and checkpoint.record_type != record_type:
                raise ValidationError("Record type cannot be changed after creation")
            handler = self._registry.get(record_type)
            current_payload = self._repository.get_current_payload(existing)
            title = checkpoint.title if "title" in fields_set else str(existing["title"])
            summary = checkpoint.summary if "summary" in fields_set else str(existing["summary"])
            project_id = checkpoint.project_id if "project_id" in fields_set else existing["project_id"]
            workstream_id = checkpoint.workstream_id if "workstream_id" in fields_set else existing["workstream_id"]
            status = checkpoint.status if "status" in fields_set else str(existing["type_status"])
            started_at = str(existing["started_at"])

        if checkpoint.payload is not None:
            proposed_payload = checkpoint.payload
        elif checkpoint.payload_patch is not None:
            proposed_payload = deep_merge(current_payload, checkpoint.payload_patch)
        else:
            proposed_payload = current_payload
        payload = handler.validate(proposed_payload, status)
        payload_json = canonical_json(payload)
        current_payload_json = canonical_json(current_payload)

        closed_at: str | None
        if status in handler.closed_statuses:
            closed_at = str(existing["closed_at"]) if existing and existing["closed_at"] else now
        else:
            closed_at = None

        metadata_changed = created or any(
            (
                title != (existing["title"] if existing else None),
                summary != (existing["summary"] if existing else None),
                project_id != (existing["project_id"] if existing else None),
                workstream_id != (existing["workstream_id"] if existing else None),
                status != (existing["type_status"] if existing else None),
                payload_json != current_payload_json,
                checkpoint.correction_reason is not None,
            )
        )

        revision_id: str | None = None
        inserted_events = 0
        inserted_links = 0
        inserted_relationships = 0

        with self._repository.transaction():
            if created:
                self._repository.insert_record(
                    {
                        "id": record_id,
                        "record_type": record_type,
                        "schema_version": handler.schema_version,
                        "title": title,
                        "summary": summary,
                        "project_id": project_id,
                        "workstream_id": workstream_id,
                        "type_status": status,
                        "started_at": started_at,
                        "closed_at": closed_at,
                        "created_at": now,
                        "updated_at": now,
                        "current_revision_id": None,
                        "created_by_agent": agent,
                        "created_by_session": session_id,
                        "created_on_device": self._device_id,
                        "deleted_at": None,
                    }
                )

            if metadata_changed:
                revision_id = new_id("REV", now)
                revision_number = self._repository.next_revision_number(record_id)
                self._repository.insert_revision(
                    {
                        "revision_id": revision_id,
                        "record_id": record_id,
                        "revision_number": revision_number,
                        "schema_version": handler.schema_version,
                        "payload_json": payload_json,
                        "correction_reason": checkpoint.correction_reason,
                        "created_at": now,
                        "agent": agent,
                        "session_id": session_id,
                        "device_id": self._device_id,
                    }
                )
                self._repository.update_record(
                    record_id,
                    {
                        "schema_version": handler.schema_version,
                        "title": title,
                        "summary": summary,
                        "project_id": project_id,
                        "workstream_id": workstream_id,
                        "type_status": status,
                        "closed_at": closed_at,
                        "updated_at": now,
                        "current_revision_id": revision_id,
                    },
                )
            else:
                self._repository.update_record(record_id, {"updated_at": now})

            for event in checkpoint.events:
                event_time = to_utc_text(event.occurred_at, default=now)
                inserted_events += int(
                    self._repository.insert_event(
                        {
                            "event_id": new_id("EVT", event_time),
                            "record_id": record_id,
                            "event_type": event.event_type,
                            "occurred_at": event_time,
                            "summary": event.summary,
                            "payload_json": canonical_json(event.payload),
                            "agent": agent,
                            "session_id": session_id,
                            "device_id": self._device_id,
                            "idempotency_key": event.idempotency_key,
                        }
                    )
                )

            for link in checkpoint.links:
                inserted_links += int(
                    self._repository.insert_link(
                        {
                            "link_id": new_id("LINK", now),
                            "record_id": record_id,
                            "link_type": link.link_type,
                            "label": link.label,
                            "target": link.target,
                            "version_or_digest": link.version_or_digest,
                            "role": link.role or "",
                            "created_at": now,
                        }
                    )
                )

            for relationship in checkpoint.relationships:
                if not self._repository.record_exists(relationship.target_record_id):
                    raise NotFoundError(f"Related record not found: {relationship.target_record_id}")
                source_id, target_id = (
                    (record_id, relationship.target_record_id)
                    if relationship.direction == "outgoing"
                    else (relationship.target_record_id, record_id)
                )
                inserted_relationships += int(
                    self._repository.insert_relationship(
                        {
                            "relationship_id": new_id("REL", now),
                            "source_record_id": source_id,
                            "relationship": relationship.relationship,
                            "target_record_id": target_id,
                            "created_at": now,
                            "agent": agent,
                            "session_id": session_id,
                            "device_id": self._device_id,
                        }
                    )
                )

            if session_id:
                self._repository.bind_session(session_id, record_type, record_id, now)

            self._repository.refresh_search(record_id, title, summary, handler.searchable_text(payload))
            change_id = new_id("CHG", now)
            change_payload = checkpoint.model_dump(mode="json", exclude_none=True)
            change_payload["record_id"] = record_id
            change_payload["record_type"] = record_type
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "record",
                    "entity_id": record_id,
                    "operation": "created" if created else "checkpointed",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(change_payload),
                }
            )

            response = {
                "result": "created" if created else "updated",
                "record": self._compact_record(self._repository.get_record(record_id)),
                "revision_id": revision_id,
                "change_id": change_id,
                "inserted": {
                    "events": inserted_events,
                    "links": inserted_links,
                    "relationships": inserted_relationships,
                },
            }
            if idempotency_key:
                self._repository.save_idempotent_response(idempotency_key, response, now)
        return response

    def resolve(self, request: ResolveInput) -> dict[str, Any]:
        if request.record_id:
            record = self._require_record(request.record_id)
            if request.session_id:
                with self._repository.transaction():
                    self._repository.bind_session(request.session_id, record["record_type"], record["id"], utc_now())
            return {"result": "resume", "reason": "explicit_record", "record": self._compact_record(record)}

        candidates: dict[str, dict[str, Any]] = {}
        reason = "no_match"
        if request.session_id:
            for record in self._repository.get_session_bindings(request.session_id, request.record_type):
                candidates[record["id"]] = record
            if candidates:
                reason = "session_binding"
        if not candidates and request.external_reference:
            for record in self._repository.find_by_link(request.external_reference):
                candidates[record["id"]] = record
            if candidates:
                reason = "external_reference"
        if not candidates:
            for record in self._repository.find_by_context(
                cwd=request.cwd, branch=request.branch, project_id=request.project_id
            ):
                candidates[record["id"]] = record
            if candidates:
                reason = "context_match"
        if not candidates and request.hint:
            try:
                for record in self._repository.search_records(fts_query(request.hint), limit=5):
                    candidates[record["id"]] = record
            except sqlite3.OperationalError as exc:
                raise ValidationError(f"Invalid search input: {exc}") from exc
            if candidates:
                reason = "text_match"

        records = [self._compact_record(record) for record in candidates.values()]
        if len(records) == 1 and reason != "text_match":
            record = records[0]
            if request.session_id:
                with self._repository.transaction():
                    self._repository.bind_session(request.session_id, record["record_type"], record["id"], utc_now())
            return {"result": "resume", "reason": reason, "record": record}
        if records:
            return {"result": "needs_input", "reason": reason, "candidates": records[:5]}
        return {
            "result": "create",
            "reason": "no_matching_record",
            "proposed_record_type": request.record_type or "work-item",
        }

    def query(self, request: QueryInput) -> dict[str, Any]:
        clauses: list[str] = []
        parameters: list[Any] = []
        for column, value in (
            ("record_type", request.record_type),
            ("type_status", request.status),
            ("project_id", request.project_id),
            ("workstream_id", request.workstream_id),
        ):
            if value is not None:
                clauses.append(f"r.{column} = ?")
                parameters.append(value)
        selected_fields = request.fields or list(DEFAULT_FIELDS)
        unknown_fields = set(selected_fields) - QUERY_FIELDS
        if unknown_fields:
            raise ValidationError(f"Unsupported query fields: {', '.join(sorted(unknown_fields))}")
        date_column = {"started": "started_at", "closed": "closed_at", "updated": "updated_at"}[request.basis]
        from_time = to_utc_text(request.from_time)
        to_time = to_utc_text(request.to_time)
        if request.local_day:
            try:
                local_zone = ZoneInfo(self._timezone_name)
            except ZoneInfoNotFoundError as exc:
                raise ValidationError(f"Unknown configured timezone: {self._timezone_name}") from exc
            local_start = datetime.combine(request.local_day, time.min, tzinfo=local_zone)
            from_time = to_utc_text(local_start)
            to_time = to_utc_text(local_start + timedelta(days=1))
        try:
            rows = self._repository.query_records(
                clauses=clauses,
                parameters=parameters,
                fts_query=fts_query(request.text) if request.text else None,
                date_column=date_column,
                from_time=from_time,
                to_time=to_time,
                limit=request.limit,
            )
        except sqlite3.OperationalError as exc:
            raise ValidationError(f"Invalid search input: {exc}") from exc

        results = []
        for row in rows:
            result = {field: row[field] for field in selected_fields}
            if "summary" in result and isinstance(result["summary"], str) and len(result["summary"]) > 500:
                result["summary"] = result["summary"][:497] + "..."
            results.append(result)
        return {"count": len(results), "limit": request.limit, "results": results}

    def get(self, record_id: str, *, section: str = "manifest", max_events: int = 50) -> dict[str, Any]:
        record = self._require_record(record_id)
        payload = self._repository.get_current_payload(record)
        if section == "summary":
            return {"record": self._compact_record(record)}
        if section == "payload":
            return {"record_id": record_id, "payload": payload}
        if section in payload:
            return {"record_id": record_id, "section": section, "value": payload[section]}
        if section == "timeline":
            return {"record_id": record_id, "events": self._decoded_events(record_id, max_events)}
        if section == "history":
            return {"record_id": record_id, "revisions": self._decoded_revisions(record_id)}
        if section == "relationships":
            return {"record_id": record_id, "relationships": self._repository.list_relationships(record_id)}
        if section != "manifest":
            raise ValidationError(f"Unknown record section: {section}")
        return {
            "record": self._compact_record(record, include_dates=True),
            "payload": payload,
            "events": self._decoded_events(record_id, max_events),
            "links": self._repository.list_links(record_id),
            "relationships": self._repository.list_relationships(record_id),
        }

    def list_pending(self) -> dict[str, Any]:
        captures = []
        for capture in self._repository.list_pending():
            captures.append(
                {
                    "pending_id": capture["pending_id"],
                    "session_id": capture["session_id"],
                    "proposed_record_type": capture["proposed_record_type"],
                    "reason": capture["reason"],
                    "candidates": json.loads(capture["candidates_json"]),
                    "created_at": capture["created_at"],
                }
            )
        return {"count": len(captures), "pending": captures}

    def resolve_pending(
        self,
        pending_id: str,
        resolution: PendingResolutionInput,
        *,
        agent: str | None,
    ) -> dict[str, Any]:
        capture = self._repository.get_pending(pending_id)
        if not capture or capture["status"] != "pending":
            raise NotFoundError(f"Pending capture not found: {pending_id}")
        raw = json.loads(capture["checkpoint_json"])
        raw["pending"] = False
        raw.pop("pending_reason", None)
        raw.pop("candidates", None)
        if resolution.record_id:
            raw["record_id"] = resolution.record_id
            raw.pop("record_type", None)
            raw.pop("title", None)
        else:
            raw.pop("record_id", None)
            raw["record_type"] = resolution.record_type
            raw["title"] = resolution.title
        checkpoint = CheckpointInput.model_validate(raw)
        response = self.checkpoint(
            checkpoint,
            idempotency_key=f"pending:{pending_id}",
            agent=agent,
            session_id=capture["session_id"],
        )
        with self._repository.transaction():
            self._repository.resolve_pending(pending_id, "resolved", utc_now())
        return {"result": "resolved", "pending_id": pending_id, "checkpoint": response}

    def discard_pending(self, pending_id: str) -> dict[str, Any]:
        capture = self._repository.get_pending(pending_id)
        if not capture or capture["status"] != "pending":
            raise NotFoundError(f"Pending capture not found: {pending_id}")
        with self._repository.transaction():
            self._repository.resolve_pending(pending_id, "discarded", utc_now())
        return {"result": "discarded", "pending_id": pending_id}

    def export_changes(self, since: str | None = None) -> list[dict[str, Any]]:
        changes = self._repository.export_changes(since)
        for change in changes:
            change["payload"] = json.loads(change.pop("payload_json"))
        return changes

    def backup(self, destination: Path) -> dict[str, Any]:
        self._repository.backup(destination)
        return {"result": "backed_up", "destination": str(destination)}

    def doctor(self) -> dict[str, Any]:
        return {
            "result": "ok",
            "device_id": self._device_id,
            "timezone": self._timezone_name,
            "record_types": list(self.record_types),
            "counts": self._repository.counts(),
        }

    def render_markdown(self, result: Mapping[str, Any]) -> str:
        record = result.get("record")
        if not isinstance(record, Mapping):
            return "```json\n" + json.dumps(result, indent=2, ensure_ascii=False) + "\n```\n"
        lines = [f"# {record['title']}", ""]
        lines.extend(
            [
                f"- ID: `{record['id']}`",
                f"- Type: `{record['record_type']}`",
                f"- Status: `{record['type_status']}`",
            ]
        )
        if record.get("project_id"):
            lines.append(f"- Project: `{record['project_id']}`")
        if record.get("workstream_id"):
            lines.append(f"- Workstream: `{record['workstream_id']}`")
        if record.get("summary"):
            lines.extend(["", "## Summary", "", str(record["summary"])])
        payload = result.get("payload")
        if isinstance(payload, Mapping):
            lines.extend(["", "## Details"])
            for key, value in payload.items():
                if value in (None, "", []):
                    continue
                heading = key.replace("_", " ").title()
                lines.extend(["", f"### {heading}", ""])
                if isinstance(value, list):
                    lines.extend(
                        f"- {item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)}"
                        for item in value
                    )
                else:
                    lines.append(str(value))
        events = result.get("events")
        if isinstance(events, list) and events:
            lines.extend(["", "## Timeline", ""])
            for event in events:
                lines.append(f"- **{event['occurred_at']} - {event['event_type']}**: {event['summary']}")
        return "\n".join(lines).rstrip() + "\n"

    def _create_pending(self, checkpoint: CheckpointInput, *, session_id: str | None) -> dict[str, Any]:
        now = utc_now()
        pending_id = new_id("PEND", now)
        with self._repository.transaction():
            self._repository.insert_pending(
                {
                    "pending_id": pending_id,
                    "session_id": session_id,
                    "proposed_record_type": checkpoint.record_type,
                    "candidates_json": canonical_json(checkpoint.candidates),
                    "checkpoint_json": canonical_json(checkpoint.model_dump(mode="json", exclude_none=True)),
                    "reason": checkpoint.pending_reason,
                    "status": "pending",
                    "created_at": now,
                    "resolved_at": None,
                }
            )
        return {"result": "pending", "pending_id": pending_id, "reason": checkpoint.pending_reason}

    def _require_record(self, record_id: str) -> dict[str, Any]:
        record = self._repository.get_record(record_id)
        if not record or record["deleted_at"]:
            raise NotFoundError(f"Record not found: {record_id}")
        return record

    @staticmethod
    def _compact_record(record: Mapping[str, Any] | None, *, include_dates: bool = False) -> dict[str, Any]:
        if record is None:
            raise NotFoundError("Record disappeared during operation")
        fields = list(DEFAULT_FIELDS)
        if include_dates:
            fields.extend(["started_at", "closed_at", "created_at"])
        result = {field: record[field] for field in fields}
        summary = result.get("summary")
        if isinstance(summary, str) and len(summary) > 500:
            result["summary"] = summary[:497] + "..."
        return result

    def _decoded_events(self, record_id: str, limit: int) -> list[dict[str, Any]]:
        events = self._repository.list_events(record_id, limit)
        for event in events:
            event["payload"] = json.loads(event.pop("payload_json"))
        return events

    def _decoded_revisions(self, record_id: str) -> list[dict[str, Any]]:
        revisions = self._repository.list_revisions(record_id)
        for revision in revisions:
            revision["payload"] = json.loads(revision.pop("payload_json"))
        return revisions
