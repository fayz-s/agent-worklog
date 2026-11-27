"""Build canonical record snapshots for reviewed backfill planning and import checks."""

from __future__ import annotations

from .backfill import ExistingRecordInput, checkpoint_content_fingerprint, checkpoint_fingerprint
from .models import CheckpointInput
from .repository import SQLiteRepository
from .settings import DEFAULT_MAX_CONTAINMENT_DEPTH


def collect_existing_records(
    repository: SQLiteRepository,
) -> tuple[list[ExistingRecordInput], int]:
    max_containment_depth = int(
        repository.get_setting("max_containment_depth") or DEFAULT_MAX_CONTAINMENT_DEPTH
    )
    existing: list[ExistingRecordInput] = []
    for record in repository.list_records():
        parent = repository.get_parent(record["id"])
        project_memberships = [
            {"project_id": item["project_id"], "role": item["role"]}
            for item in repository.list_record_projects(record["id"])
        ]
        workstream_memberships = [
            {"workstream_id": item["workstream_id"], "role": item["role"]}
            for item in repository.list_record_workstreams(record["id"])
        ]
        checkpoint = CheckpointInput(
            record_type=record["record_type"],
            title=record["title"],
            summary=record["summary"],
            project_id=None if project_memberships else record["project_id"],
            project_memberships=project_memberships or None,
            workstream_id=None if workstream_memberships else record["workstream_id"],
            workstream_memberships=workstream_memberships or None,
            status=record["type_status"],
            started_at=record["started_at"],
            parent_record_id=parent["id"] if parent else None,
            payload=repository.get_current_payload(record),
            links=[
                {
                    "type": link["link_type"],
                    "target": link["target"],
                    "label": link["label"],
                    "version_or_digest": link["version_or_digest"],
                    "role": link["role"],
                }
                for link in repository.list_links(record["id"])
            ],
        )
        existing.append(
            ExistingRecordInput(
                record_id=record["id"],
                record_type=record["record_type"],
                title=record["title"],
                summary=record["summary"],
                project_id=record["project_id"],
                workstream_id=record["workstream_id"],
                type_status=record["type_status"],
                started_at=record["started_at"],
                checkpoint_json=checkpoint.model_dump(mode="json", exclude_none=True),
                fingerprint=checkpoint_fingerprint(checkpoint),
                content_fingerprint=checkpoint_content_fingerprint(checkpoint),
                parent_record_id=parent["id"] if parent else None,
            )
        )
    return existing, max_containment_depth
