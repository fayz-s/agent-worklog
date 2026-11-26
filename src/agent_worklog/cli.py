"""Typer command-line interface for agents and maintenance tasks."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

import typer
from loguru import logger
from pydantic import ValidationError as PydanticValidationError

from .database import connect
from .diagnostics import configure_diagnostics
from .errors import ValidationError, WorklogError
from .models import CheckpointInput, PendingResolutionInput, QueryInput, ResolveInput
from .paths import ApplicationPaths, ensure_outside_source_repository, load_or_create_device_id, resolve_paths
from .repository import SQLiteRepository
from .service import WorklogService


T = TypeVar("T")

app = typer.Typer(
    name="agent-worklog",
    help="Record and query concise agent-assisted work history.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)
pending_app = typer.Typer(help="Review ambiguous captures.", no_args_is_help=True)
app.add_typer(pending_app, name="pending")


@dataclass
class Runtime:
    paths: ApplicationPaths
    _connection: sqlite3.Connection | None = None
    _service: WorklogService | None = None

    def service(self) -> WorklogService:
        if self._service is None:
            logger.debug("Opening worklog database at {}", self.paths.database)
            self._connection = connect(self.paths.database)
            self._service = WorklogService(
                SQLiteRepository(self._connection),
                device_id=load_or_create_device_id(self.paths),
            )
        return self._service


@app.callback()
def configure(
    ctx: typer.Context,
    data_dir: str | None = typer.Option(
        None,
        "--data-dir",
        envvar="AGENT_WORKLOG_DATA_DIR",
        help="Private data directory (never the source repository).",
    ),
    database: str | None = typer.Option(None, "--database", help="Explicit SQLite database path."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable stderr diagnostics."),
) -> None:
    """Configure private storage without opening it until a command runs."""

    configure_diagnostics(verbose=verbose)
    ctx.obj = Runtime(resolve_paths(data_dir=data_dir, database=database))


def _runtime(ctx: typer.Context) -> Runtime:
    runtime = ctx.find_root().obj
    if not isinstance(runtime, Runtime):
        raise RuntimeError("CLI runtime was not initialized")
    return runtime


def _read_object(source: str) -> dict[str, Any]:
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        value = json.loads(raw)
    except OSError as exc:
        raise ValidationError(f"Unable to read input {source!r}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValidationError(f"Input is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValidationError("JSON input must be an object")
    return value


def _write_json(value: Any) -> None:
    typer.echo(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))


def _execute(operation: Callable[[], T]) -> T:
    try:
        return operation()
    except WorklogError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    except PydanticValidationError as exc:
        typer.echo(f"error: invalid input: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@app.command("resolve")
def resolve_command(
    ctx: typer.Context,
    session_id: str | None = typer.Option(None, "--session-id"),
    record_id: str | None = typer.Option(None, "--record-id"),
    record_type: str | None = typer.Option(None, "--type"),
    external_reference: str | None = typer.Option(None, "--external-reference"),
    cwd: str | None = typer.Option(None, "--cwd"),
    branch: str | None = typer.Option(None, "--branch"),
    project_id: str | None = typer.Option(None, "--project"),
    hint: str | None = typer.Option(None, "--hint"),
) -> None:
    """Resolve context to one record, candidates, or a proposed new record."""

    result = _execute(
        lambda: _runtime(ctx).service().resolve(
            ResolveInput(
                session_id=session_id,
                record_id=record_id,
                record_type=record_type,
                external_reference=external_reference,
                cwd=cwd,
                branch=branch,
                project_id=project_id,
                hint=hint,
            )
        )
    )
    _write_json(result)


@app.command("checkpoint")
def checkpoint_command(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Create or update a record from one structured checkpoint."""

    result = _execute(
        lambda: _runtime(ctx).service().checkpoint(
            CheckpointInput.model_validate(_read_object(input_source)),
            idempotency_key=idempotency_key,
            agent=agent,
            session_id=session_id,
        )
    )
    _write_json(result)


@app.command("query")
def query_command(
    ctx: typer.Context,
    record_type: str | None = typer.Option(None, "--type"),
    status: str | None = typer.Option(None, "--status"),
    project_id: str | None = typer.Option(None, "--project"),
    workstream_id: str | None = typer.Option(None, "--workstream"),
    text: str | None = typer.Option(None, "--text"),
    from_time: str | None = typer.Option(None, "--from"),
    to_time: str | None = typer.Option(None, "--to"),
    local_day: str | None = typer.Option(None, "--day", help="Local calendar day (YYYY-MM-DD)."),
    basis: str = typer.Option("updated", "--basis", help="started, closed, or updated."),
    limit: int = typer.Option(10, "--limit", min=1, max=100),
    fields: list[str] | None = typer.Option(None, "--field", help="Repeat to select output fields."),
) -> None:
    """Search records with bounded filters and output."""

    result = _execute(
        lambda: _runtime(ctx).service().query(
            QueryInput.model_validate(
                {
                    "record_type": record_type,
                    "status": status,
                    "project_id": project_id,
                    "workstream_id": workstream_id,
                    "text": text,
                    "from_time": from_time,
                    "to_time": to_time,
                    "local_day": local_day,
                    "basis": basis,
                    "limit": limit,
                    "fields": fields or [],
                }
            )
        )
    )
    _write_json(result)


@app.command("get")
def get_command(
    ctx: typer.Context,
    record_id: str = typer.Argument(...),
    section: str = typer.Option("manifest", "--section"),
    max_events: int = typer.Option(50, "--max-events", min=1, max=500),
    output_format: str = typer.Option("json", "--format", help="json or markdown."),
) -> None:
    """Retrieve one bounded section of a record."""

    def operation() -> tuple[WorklogService, dict[str, Any]]:
        if output_format not in {"json", "markdown"}:
            raise ValidationError("Output format must be 'json' or 'markdown'")
        service = _runtime(ctx).service()
        return service, service.get(record_id, section=section, max_events=max_events)

    service, result = _execute(operation)
    typer.echo(service.render_markdown(result), nl=False) if output_format == "markdown" else _write_json(result)


@pending_app.command("list")
def pending_list_command(ctx: typer.Context) -> None:
    """List captures waiting for user direction."""

    _write_json(_execute(lambda: _runtime(ctx).service().list_pending()))


@pending_app.command("attach")
def pending_attach_command(
    ctx: typer.Context,
    pending_id: str = typer.Argument(...),
    record_id: str | None = typer.Option(None, "--record-id"),
    record_type: str | None = typer.Option(None, "--type"),
    title: str | None = typer.Option(None, "--title"),
    agent: str | None = typer.Option(None, "--agent"),
) -> None:
    """Attach a pending capture to an existing or new record."""

    result = _execute(
        lambda: _runtime(ctx).service().resolve_pending(
            pending_id,
            PendingResolutionInput(record_id=record_id, record_type=record_type, title=title),
            agent=agent,
        )
    )
    _write_json(result)


@pending_app.command("discard")
def pending_discard_command(ctx: typer.Context, pending_id: str = typer.Argument(...)) -> None:
    """Discard a pending capture without changing any record."""

    _write_json(_execute(lambda: _runtime(ctx).service().discard_pending(pending_id)))


@app.command("export")
def export_command(
    ctx: typer.Context,
    output: str = typer.Option("-", "--output", help="NDJSON destination, or '-' for stdout."),
    since: str | None = typer.Option(None, "--since", help="Inclusive UTC timestamp."),
) -> None:
    """Export the append-only change journal as NDJSON."""

    def operation() -> tuple[list[dict[str, Any]], Path | None]:
        changes = _runtime(ctx).service().export_changes(since)
        rendered = "".join(json.dumps(change, ensure_ascii=False, sort_keys=True) + "\n" for change in changes)
        if output == "-":
            typer.echo(rendered, nl=False)
            return changes, None
        destination = ensure_outside_source_repository(Path(output), purpose="Worklog exports")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(rendered, encoding="utf-8")
        return changes, destination

    try:
        changes, destination = _execute(operation)
    except OSError as exc:
        typer.echo(f"error: unable to write export: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if destination is not None:
        _write_json({"result": "exported", "destination": str(destination), "changes": len(changes)})


@app.command("backup")
def backup_command(
    ctx: typer.Context,
    destination: Path = typer.Argument(...),
    force: bool = typer.Option(False, "--force", help="Replace an existing backup."),
) -> None:
    """Create a transactionally consistent SQLite backup."""

    def operation() -> dict[str, Any]:
        target = ensure_outside_source_repository(destination, purpose="Worklog backups")
        source = _runtime(ctx).paths.database
        if target == source:
            raise ValidationError("Backup destination cannot be the active database")
        if target.exists() and not force:
            raise ValidationError("Backup destination exists; choose another path or pass --force")
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            result = _runtime(ctx).service().backup(temporary)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        result["destination"] = str(target)
        return result

    _write_json(_execute(operation))


@app.command("doctor")
def doctor_command(ctx: typer.Context) -> None:
    """Check storage, schema, and built-in record types."""

    _write_json(_execute(lambda: _runtime(ctx).service().doctor()))


def main() -> None:
    """Console-script entry point."""

    app()
