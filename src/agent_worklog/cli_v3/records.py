"""Record query, retrieval, routing, and checkpoint commands."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Callable

import typer

from ..errors import ValidationError
from ..models import CheckpointInput, QueryInput, ResolveInput, RetrieveInput
from ..public_api import page_envelope
from ..query_fields import DEFAULT_QUERY_FIELDS, query_fields_text
from .common import (
    bounded_limit,
    cursor_offset,
    next_offset_cursor,
    read_object,
    run,
    runtime,
)


def query(
    ctx: typer.Context,
    record_type: str | None = typer.Option(None, "--type"),
    status: str | None = typer.Option(None, "--status"),
    project_ids: list[str] | None = typer.Option(None, "--project"),
    project_match: str = typer.Option("any", "--project-match"),
    project_role: str | None = typer.Option(None, "--project-role"),
    workstream_ids: list[str] | None = typer.Option(None, "--workstream"),
    workstream_match: str = typer.Option("any", "--workstream-match"),
    workstream_role: str | None = typer.Option(None, "--workstream-role"),
    facets: list[str] | None = typer.Option(None, "--facet"),
    facet_match: str = typer.Option("any", "--facet-match"),
    aliases: list[str] | None = typer.Option(None, "--alias"),
    link_type: str | None = typer.Option(None, "--link-type"),
    link_role: str | None = typer.Option(None, "--link-role"),
    link_target: str | None = typer.Option(None, "--link-target"),
    parent_record_id: str | None = typer.Option(None, "--parent-record-id"),
    ancestor_record_id: str | None = typer.Option(None, "--ancestor-record-id"),
    related_record_id: str | None = typer.Option(None, "--related-record-id"),
    relationship: str | None = typer.Option(None, "--relationship"),
    relationship_direction: str = typer.Option("either", "--relationship-direction"),
    text: str | None = typer.Option(None, "--text"),
    from_time: datetime | None = typer.Option(None, "--from"),
    to_time: datetime | None = typer.Option(None, "--to"),
    local_day: date | None = typer.Option(None, "--day"),
    basis: str = typer.Option("updated", "--basis"),
    limit: int = typer.Option(10, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
    fields: list[str] | None = typer.Option(
        None,
        "--field",
        help=f"Repeatable projection. Supported: {query_fields_text()}.",
    ),
) -> None:
    """Search a bounded deterministic record collection."""

    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        selectors = {
            "record_type": record_type,
            "status": status,
            "project_ids": project_ids or [],
            "project_match": project_match,
            "project_role": project_role,
            "workstream_ids": workstream_ids or [],
            "workstream_match": workstream_match,
            "workstream_role": workstream_role,
            "facets": facets or [],
            "facet_match": facet_match,
            "aliases": aliases or [],
            "link_type": link_type,
            "link_role": link_role,
            "link_target": link_target,
            "parent_record_id": parent_record_id,
            "ancestor_record_id": ancestor_record_id,
            "related_record_id": related_record_id,
            "relationship": relationship,
            "relationship_direction": relationship_direction,
            "text": text,
            "from_time": from_time,
            "to_time": to_time,
            "local_day": local_day,
            "basis": basis,
            "fields": fields or list(DEFAULT_QUERY_FIELDS),
        }
        offset, fingerprint = cursor_offset("record.query", cursor, selectors)
        request = QueryInput.model_validate(
            {
                **selectors,
                "limit": effective_limit,
                "offset": offset,
            }
        )
        result = runtime(ctx).service(read_only=True).query(request)
        items = result["results"]
        next_cursor = next_offset_cursor(
            "record.query",
            offset,
            len(items),
            has_more=bool(result["has_more"]),
            fingerprint=fingerprint,
        )
        return page_envelope(items, limit=effective_limit, next_cursor=next_cursor)

    run("record.query", work)


def show(
    ctx: typer.Context,
    record_id: str = typer.Argument(...),
    view: str = typer.Option("manifest", "--view"),
    depth: int | None = typer.Option(None, "--depth"),
    node_limit: int | None = typer.Option(None, "--node-limit"),
) -> None:
    """Inspect one exact record without fuzzy fallback."""

    run(
        "record.show",
        lambda: runtime(ctx).service(read_only=True).get(
            record_id,
            section=view,
            tree_depth=depth,
            max_nodes=node_limit,
        ),
    )


def retrieve(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input", help="JSON object file or '-'."),
) -> None:
    """Resolve selectors and return one bounded role-oriented view."""

    def work() -> dict[str, Any]:
        result = runtime(ctx).service(read_only=True).retrieve(
            RetrieveInput.model_validate(read_object(input_source))
        )
        if result.get("result") == "needs_input":
            result = {**result, "result": "ambiguous"}
        return result

    run("record.retrieve", work)


def route_capture(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input", help="JSON object file or '-'."),
) -> None:
    """Choose resume, create, or needs-input without mutation."""

    run(
        "record.route-capture",
        lambda: runtime(ctx).service(read_only=True).resolve(
            ResolveInput.model_validate(read_object(input_source))
        ),
    )


def checkpoint(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input", help="JSON object file or '-'."),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Apply one discriminated create, update, or pending checkpoint."""

    def work() -> dict[str, Any]:
        raw = read_object(input_source)
        if raw.get("action") not in {"create", "update", "pending"}:
            raise ValidationError(
                "record checkpoint requires action: create, update, or pending"
            )
        if raw["action"] == "update" and "expected_revision" not in raw:
            raise ValidationError("update checkpoints require expected_revision")
        request = CheckpointInput.model_validate(raw)
        return runtime(ctx).service(read_only=False).checkpoint(
            request,
            idempotency_key=idempotency_key,
            agent=agent,
            session_id=session_id,
        )

    run("record.checkpoint", work)


HANDLERS: dict[str, Callable[..., None]] = {
    "record.query": query,
    "record.show": show,
    "record.retrieve": retrieve,
    "record.route-capture": route_capture,
    "record.checkpoint": checkpoint,
}
