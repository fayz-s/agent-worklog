"""Shared Target V3 CLI composition and output helpers."""

from __future__ import annotations

import json
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

import typer
from pydantic import ValidationError as PydanticValidationError

from ..confirmation import TerminalConfirmationProvider
from ..database import connect
from ..diagnostics import configure_diagnostics
from ..errors import (
    IntegrityError,
    LockedError,
    ValidationError,
    WorklogError,
)
from ..paths import ApplicationPaths, load_or_create_device_id, resolve_paths
from ..public_api import (
    MAX_PAGE_SIZE,
    decode_cursor,
    encode_cursor,
    error_envelope,
    selector_fingerprint,
    success_envelope,
)
from ..repository import SQLiteRepository
from ..service import WorklogService
from ..settings import ClientSettings, effective_client_settings


T = TypeVar("T")


@dataclass
class Runtime:
    paths: ApplicationPaths
    confirmation_provider: TerminalConfirmationProvider
    _connection: sqlite3.Connection | None = None
    _repository: SQLiteRepository | None = None
    _service: WorklogService | None = None
    _read_only: bool | None = None
    _settings: ClientSettings | None = None

    def settings(self) -> ClientSettings:
        if self._settings is None:
            self._settings = effective_client_settings(self.paths.config_file)[0]
        return self._settings

    def service(self, *, read_only: bool) -> WorklogService:
        if self._service is None:
            self._connection = connect(self.paths.database, read_only=read_only)
            self._read_only = read_only
            self._repository = SQLiteRepository(self._connection)
            settings = self.settings()
            device_id = (
                "unregistered-read-only-device"
                if read_only and not self.paths.device_file.is_file()
                else load_or_create_device_id(self.paths)
            )
            self._service = WorklogService(
                self._repository,
                device_id=device_id,
                timezone_name=settings.default_timezone,
                default_tree_depth=settings.default_tree_depth,
                max_tree_nodes=settings.max_tree_nodes,
                confirmation_provider=self.confirmation_provider,
            )
        elif self._read_only != read_only:
            raise IntegrityError("One invocation cannot mix read-only and writable canonical access")
        return self._service

    def repository(self, *, read_only: bool) -> SQLiteRepository:
        """Return the invocation-scoped repository without reaching through the service."""

        self.service(read_only=read_only)
        if self._repository is None:
            raise IntegrityError("CLI repository was not configured")
        return self._repository

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
        self._connection = None
        self._repository = None
        self._service = None
        self._read_only = None


def configure_runtime(
    ctx: typer.Context,
    *,
    data_dir: str | None,
    database: str | None,
    verbose: bool,
) -> None:
    configure_diagnostics(verbose=verbose)
    runtime = Runtime(
        resolve_paths(data_dir=data_dir, database=database),
        TerminalConfirmationProvider(),
    )
    ctx.obj = runtime
    ctx.call_on_close(runtime.close)


def runtime(ctx: typer.Context) -> Runtime:
    if not isinstance(ctx.obj, Runtime):
        raise IntegrityError("CLI runtime was not configured")
    return ctx.obj


def read_json(source: str) -> Any:
    if source != "-" and not Path(source).is_file():
        raise ValidationError(
            f"--input expects a JSON file path or '-'; it does not accept literal text: {source!r}",
            code="invalid_input_source",
        )
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        return json.loads(raw)
    except OSError as exc:
        raise ValidationError(f"Unable to read input {source!r}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValidationError(f"Input is not valid JSON: {exc}") from exc


def read_object(source: str) -> dict[str, Any]:
    value = read_json(source)
    if not isinstance(value, dict):
        raise ValidationError("Structured input must be a JSON object")
    return value


def write_json(value: Any, *, err: bool = False) -> None:
    typer.echo(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2), err=err)


def run(
    operation: str,
    work: Callable[[], T],
    *,
    result: str = "ok",
    next_actions: list[str] | None = None,
) -> T:
    value = call(operation, work)
    write_json(success_envelope(operation, value, result=result, next_actions=next_actions))
    return value


def call(operation: str, work: Callable[[], T]) -> T:
    try:
        value = work()
    except WorklogError as exc:
        write_json(error_envelope(operation, exc), err=True)
        raise typer.Exit(exc.exit_code) from exc
    except PydanticValidationError as exc:
        error = ValidationError(
            "Input failed schema validation",
            details={"errors": exc.errors(include_url=False)},
        )
        write_json(error_envelope(operation, error), err=True)
        raise typer.Exit(error.exit_code) from exc
    except sqlite3.OperationalError as exc:
        if any(term in str(exc).casefold() for term in ("locked", "busy")):
            error: WorklogError = LockedError(str(exc))
        else:
            error = IntegrityError(str(exc), code="sqlite_operation_failed")
        write_json(error_envelope(operation, error), err=True)
        raise typer.Exit(error.exit_code) from exc
    return value


def cursor_offset(
    operation: str,
    cursor: str | None,
    selectors: dict[str, Any],
) -> tuple[int, str]:
    fingerprint = selector_fingerprint(selectors)
    if cursor is None:
        return 0, fingerprint
    position = decode_cursor(cursor, operation, fingerprint=fingerprint)
    offset = position.get("offset")
    if not isinstance(offset, int) or offset < 0:
        raise ValidationError("Cursor offset is invalid", code="invalid_cursor")
    return offset, fingerprint


def next_offset_cursor(
    operation: str,
    offset: int,
    count: int,
    *,
    has_more: bool,
    fingerprint: str,
) -> str | None:
    if not has_more:
        return None
    return encode_cursor(
        operation,
        {"offset": offset + count},
        fingerprint=fingerprint,
    )


def bounded_limit(limit: int) -> int:
    if limit < 1 or limit > MAX_PAGE_SIZE:
        raise ValidationError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
    return limit
