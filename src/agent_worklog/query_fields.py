"""Shared query-output field definitions for validation and guidance."""

from __future__ import annotations


DEFAULT_QUERY_FIELDS = (
    "id",
    "record_type",
    "title",
    "type_status",
    "summary",
    "project_id",
    "workstream_id",
    "updated_at",
)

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
        "projects",
        "workstreams",
        "facets",
        "aliases",
    }
)


def query_fields_text() -> str:
    """Return the supported output fields in a stable, human-readable order."""

    return ", ".join(sorted(QUERY_FIELDS))
