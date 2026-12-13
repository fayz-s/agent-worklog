"""Portfolio, backup, and bootstrap-safe diagnostic commands."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Callable

import typer

from ..database import SCHEMA_VERSION
from ..doctor import diagnose
from ..errors import ValidationError
from ..files import publish_private_file
from ..models import PortfolioInput
from ..public_api import PROTOCOL_VERSION, page_envelope
from .common import (
    bounded_limit,
    cursor_offset,
    next_offset_cursor,
    run,
    runtime,
)


def portfolio(
    ctx: typer.Context,
    project_id: str | None = typer.Option(None, "--project"),
    workstream_id: str | None = typer.Option(None, "--workstream"),
    attention_limit: int = typer.Option(20, "--attention-limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    """Show grouped status and a bounded page of records needing attention."""

    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(attention_limit)
        selectors = {"project_id": project_id, "workstream_id": workstream_id}
        offset, fingerprint = cursor_offset("portfolio", cursor, selectors)
        result = runtime(ctx).service(read_only=True).portfolio(
            PortfolioInput(
                project_id=project_id,
                workstream_id=workstream_id,
                attention_limit=effective_limit,
                attention_offset=offset,
            )
        )
        attention = result.pop("attention")
        has_more = bool(result.pop("attention_has_more"))
        result.pop("attention_limit", None)
        result.pop("attention_offset", None)
        return {
            **result,
            "attention": page_envelope(
                attention,
                limit=effective_limit,
                next_cursor=next_offset_cursor(
                    "portfolio",
                    offset,
                    len(attention),
                    has_more=has_more,
                    fingerprint=fingerprint,
                ),
            ),
        }

    run("portfolio", work)


def _verify_backup(path: Path) -> dict[str, Any]:
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True, timeout=0)
    try:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_key_violations = len(list(connection.execute("PRAGMA foreign_key_check")))
        schema_version = int(
            connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()[0]
        )
        watermark = connection.execute(
            "SELECT occurred_at, change_id FROM changes "
            "ORDER BY occurred_at DESC, change_id DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()
    if integrity != "ok" or foreign_key_violations or schema_version != SCHEMA_VERSION:
        raise ValidationError(
            "Backup verification failed",
            code="backup_verification_failed",
            details={
                "integrity": integrity,
                "foreign_key_violations": foreign_key_violations,
                "schema_version": schema_version,
                "expected_schema_version": SCHEMA_VERSION,
            },
        )
    return {
        "integrity": integrity,
        "foreign_key_violations": foreign_key_violations,
        "schema_version": schema_version,
        "protocol_version": PROTOCOL_VERSION,
        "source_watermark": (
            {"occurred_at": str(watermark[0]), "change_id": str(watermark[1])}
            if watermark
            else None
        ),
    }


def backup(
    ctx: typer.Context,
    destination: Path = typer.Argument(...),
    replacement_digest: str | None = typer.Option(None, "--replacement-digest"),
) -> None:
    """Create, verify, and atomically publish one private SQLite backup."""

    def work() -> dict[str, Any]:
        source = runtime(ctx).paths.database.expanduser().resolve()
        target = destination.expanduser().resolve()
        if target == source:
            raise ValidationError("Backup destination cannot be the active database")
        service = runtime(ctx).service(read_only=True)

        def writer(temporary: Path) -> dict[str, Any]:
            service.backup(temporary)
            return _verify_backup(temporary)

        verification, digest = publish_private_file(
            target,
            purpose="Worklog backups",
            writer=writer,
            replacement_digest=replacement_digest,
        )
        return {
            "destination": str(target),
            "sha256": digest,
            "source_identity": {
                "database": str(source),
                "watermark": verification["source_watermark"],
            },
            "verification": verification,
        }

    run("backup", work, result="created")


def doctor(ctx: typer.Context) -> None:
    """Inspect configuration and storage without normal repository construction."""

    result = run("doctor", lambda: diagnose(runtime(ctx).paths))
    exit_category = int(result["exit_category"])
    if exit_category:
        raise typer.Exit(exit_category)


HANDLERS: dict[str, Callable[..., None]] = {
    "portfolio": portfolio,
    "backup": backup,
    "doctor": doctor,
}
