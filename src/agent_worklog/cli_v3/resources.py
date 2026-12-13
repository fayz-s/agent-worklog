"""Journal, pending-capture, and configuration CLI adapters."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, TextIO

import typer

from ..database import SCHEMA_VERSION
from ..errors import ValidationError
from ..files import publish_private_file
from ..models import PendingAttachInput, PendingCreateRecordInput, PendingDiscardInput
from ..public_api import (
    PROTOCOL_VERSION,
    decode_cursor,
    encode_cursor,
    page_envelope,
    selector_fingerprint,
)
from ..settings import (
    effective_client_settings,
    load_client_settings,
    update_client_setting,
)
from .common import (
    bounded_limit,
    call,
    cursor_offset,
    next_offset_cursor,
    read_object,
    run,
    runtime,
)


def journal_list(
    ctx: typer.Context,
    entity_types: list[str] | None = typer.Option(None, "--entity-type"),
    entity_ids: list[str] | None = typer.Option(None, "--entity-id"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        selectors = {
            "entity_types": entity_types or [],
            "entity_ids": entity_ids or [],
        }
        fingerprint = selector_fingerprint(selectors)
        after_time = after_change_id = None
        if cursor:
            position = decode_cursor("journal.list", cursor, fingerprint=fingerprint)
            after_time = position.get("after_time")
            after_change_id = position.get("after_change_id")
        rows = runtime(ctx).service(read_only=True).journal_page(
            after_time=after_time,
            after_change_id=after_change_id,
            before_time=None,
            before_change_id=None,
            entity_types=entity_types or [],
            entity_ids=entity_ids or [],
            limit=effective_limit + 1,
        )
        has_more = len(rows) > effective_limit
        items = rows[:effective_limit]
        next_cursor = None
        if has_more and items:
            next_cursor = encode_cursor(
                "journal.list",
                {
                    "after_time": items[-1]["occurred_at"],
                    "after_change_id": items[-1]["change_id"],
                },
                fingerprint=fingerprint,
            )
        return page_envelope(items, limit=effective_limit, next_cursor=next_cursor)

    run("journal.list", work)


def _export_stream(
    service: Any,
    stream: TextIO,
    *,
    cursor: str | None,
) -> dict[str, Any]:
    fingerprint = selector_fingerprint({})
    after_time = after_change_id = None
    watermark = service.journal_watermark()
    if cursor:
        position = decode_cursor("journal.export", cursor, fingerprint=fingerprint)
        after_time = position.get("after_time")
        after_change_id = position.get("after_change_id")
        watermark = position.get("watermark")
    stream.write(
        json.dumps(
            {
                "kind": "agent-worklog-journal-metadata",
                "protocol_version": PROTOCOL_VERSION,
                "database_schema_version": SCHEMA_VERSION,
                "watermark": watermark,
            },
            sort_keys=True,
        )
        + "\n"
    )
    count = 0
    final_cursor = cursor
    if watermark is None:
        return {"entries": 0, "watermark": None, "resume_cursor": final_cursor}
    while True:
        rows = service.journal_page(
            after_time=after_time,
            after_change_id=after_change_id,
            before_time=watermark["occurred_at"],
            before_change_id=watermark["change_id"],
            limit=100,
        )
        if not rows:
            break
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        count += len(rows)
        after_time = rows[-1]["occurred_at"]
        after_change_id = rows[-1]["change_id"]
        final_cursor = encode_cursor(
            "journal.export",
            {
                "after_time": after_time,
                "after_change_id": after_change_id,
                "watermark": watermark,
            },
            fingerprint=fingerprint,
        )
        if len(rows) < 100:
            break
    return {"entries": count, "watermark": watermark, "resume_cursor": final_cursor}


def journal_export(
    ctx: typer.Context,
    output: str = typer.Option(..., "--output", help="Destination path or explicit '-'."),
    cursor: str | None = typer.Option(None, "--cursor"),
    replacement_digest: str | None = typer.Option(None, "--replacement-digest"),
) -> None:
    """Stream a stable, resumable NDJSON audit snapshot."""

    service = runtime(ctx).service(read_only=True)
    if output == "-":
        call(
            "journal.export",
            lambda: _export_stream(service, typer.get_text_stream("stdout"), cursor=cursor),
        )
        return

    destination = Path(output)
    if destination.expanduser().resolve() == runtime(ctx).paths.database:
        run(
            "journal.export",
            lambda: (_ for _ in ()).throw(
                ValidationError("Journal destination cannot be the active database")
            ),
        )
        return

    def work() -> dict[str, Any]:
        def writer(temporary: Path) -> dict[str, Any]:
            with temporary.open("w", encoding="utf-8") as stream:
                return _export_stream(service, stream, cursor=cursor)

        metadata, digest = publish_private_file(
            destination,
            purpose="Worklog journal exports",
            writer=writer,
            replacement_digest=replacement_digest,
        )
        return {**metadata, "destination": str(destination.expanduser().resolve()), "sha256": digest}

    run("journal.export", work)


def pending_list(
    ctx: typer.Context,
    status: str = typer.Option("pending", "--status"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        offset, fingerprint = cursor_offset(
            "pending-capture.list", cursor, {"status": status}
        )
        result = runtime(ctx).service(read_only=True).list_pending(
            status=status, limit=effective_limit, offset=offset
        )
        items = result["pending"]
        return page_envelope(
            items,
            limit=effective_limit,
            next_cursor=next_offset_cursor(
                "pending-capture.list",
                offset,
                len(items),
                has_more=result["has_more"],
                fingerprint=fingerprint,
            ),
        )

    run("pending-capture.list", work)


def pending_attach(
    ctx: typer.Context,
    pending_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    run(
        "pending-capture.attach",
        lambda: runtime(ctx).service(read_only=False).attach_pending(
            pending_id,
            PendingAttachInput.model_validate(read_object(input_source)),
            idempotency_key=idempotency_key,
            agent=agent,
            session_id=session_id,
        ),
    )


def pending_create_record(
    ctx: typer.Context,
    pending_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    run(
        "pending-capture.create-record",
        lambda: runtime(ctx).service(read_only=False).create_record_from_pending(
            pending_id,
            PendingCreateRecordInput.model_validate(read_object(input_source)),
            idempotency_key=idempotency_key,
            agent=agent,
            session_id=session_id,
        ),
    )


def pending_discard(
    ctx: typer.Context,
    pending_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
) -> None:
    run(
        "pending-capture.discard",
        lambda: runtime(ctx).service(read_only=False).discard_pending_capture(
            pending_id,
            PendingDiscardInput.model_validate(read_object(input_source)),
            idempotency_key=idempotency_key,
        ),
    )


def config_show(ctx: typer.Context) -> None:
    def work() -> dict[str, Any]:
        settings, provenance = effective_client_settings(runtime(ctx).paths.config_file)
        return {
            "settings": settings.model_dump(mode="json"),
            "provenance": provenance,
            "precedence": ["cli", "environment", "config_file", "built_in"],
        }

    run("config.show", work)


def config_set(
    ctx: typer.Context,
    key: str = typer.Argument(...),
    value: str = typer.Argument(...),
    replacement_digest: str | None = typer.Option(None, "--replacement-digest"),
) -> None:
    def work() -> dict[str, Any]:
        try:
            parsed: Any = json.loads(value)
        except json.JSONDecodeError:
            parsed = value
        current = load_client_settings(runtime(ctx).paths.config_file)
        updated = update_client_setting(current, key, parsed)

        def writer(temporary: Path) -> None:
            temporary.write_text(
                json.dumps(updated.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        _, digest = publish_private_file(
            runtime(ctx).paths.config_file,
            purpose="Worklog configuration",
            writer=writer,
            replacement_digest=replacement_digest,
            private_parent=True,
        )
        effective, provenance = effective_client_settings(runtime(ctx).paths.config_file)
        return {
            "key": key,
            "value": effective.model_dump(mode="json")[key],
            "provenance": provenance[key],
            "sha256": digest,
        }

    run("config.set", work)


HANDLERS: dict[str, Callable[..., None]] = {
    "journal.list": journal_list,
    "journal.export": journal_export,
    "pending-capture.list": pending_list,
    "pending-capture.attach": pending_attach,
    "pending-capture.create-record": pending_create_record,
    "pending-capture.discard": pending_discard,
    "config.show": config_show,
    "config.set": config_set,
}
