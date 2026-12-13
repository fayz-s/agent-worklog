"""Manifest-generated Target V3 command tree."""

from __future__ import annotations

from collections.abc import Callable

import typer

from ..operations import OPERATIONS
from ..version import VERSION
from . import backfill, maintenance, protocol, records, registries, resources
from .common import configure_runtime


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(VERSION)
        raise typer.Exit()


def _handlers() -> dict[str, Callable[..., None]]:
    maps = (
        protocol.HANDLERS,
        records.HANDLERS,
        registries.HANDLERS,
        resources.HANDLERS,
        backfill.HANDLERS,
        maintenance.HANDLERS,
    )
    handlers: dict[str, Callable[..., None]] = {}
    for mapping in maps:
        duplicates = set(handlers) & set(mapping)
        if duplicates:
            raise RuntimeError(f"Duplicate Target V3 handlers: {sorted(duplicates)}")
        handlers.update(mapping)
    expected = {operation.operation_id for operation in OPERATIONS}
    if set(handlers) != expected:
        raise RuntimeError(
            "Target V3 handlers must agree exactly with the operation manifest: "
            f"missing={sorted(expected - set(handlers))}, "
            f"unexpected={sorted(set(handlers) - expected)}"
        )
    return handlers


def _group_help(prefix: tuple[str, ...]) -> str:
    children = sorted({
        operation.path[len(prefix)]
        for operation in OPERATIONS
        if operation.path[: len(prefix)] == prefix and len(operation.path) > len(prefix)
    })
    label = " ".join(prefix).replace("-", " ").title()
    return f"{label} operations: {', '.join(children)}."


def build_app() -> typer.Typer:
    root = typer.Typer(
        name="agent-worklog",
        help="Record and query concise agent-assisted work history.",
        no_args_is_help=True,
        pretty_exceptions_enable=False,
    )

    @root.callback()
    def configure(
        ctx: typer.Context,
        data_dir: str | None = typer.Option(
            None,
            "--data-dir",
            envvar="AGENT_WORKLOG_DATA_DIR",
            help="Private data directory outside the source repository.",
        ),
        database: str | None = typer.Option(
            None,
            "--database",
            help="Explicit canonical SQLite database path.",
        ),
        verbose: bool = typer.Option(
            False,
            "--verbose",
            "-v",
            help="Enable stderr diagnostics.",
        ),
        version: bool = typer.Option(
            False,
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show the installed version without opening storage.",
        ),
    ) -> None:
        """Configure paths without opening storage until a leaf operation requires it."""

        configure_runtime(ctx, data_dir=data_dir, database=database, verbose=verbose)

    groups: dict[tuple[str, ...], typer.Typer] = {(): root}
    prefixes = {
        operation.path[:depth]
        for operation in OPERATIONS
        for depth in range(1, len(operation.path))
    }
    for prefix in sorted(prefixes, key=lambda item: (len(item), item)):
        group = typer.Typer(help=_group_help(prefix), no_args_is_help=True)
        groups[prefix] = group
        groups[prefix[:-1]].add_typer(group, name=prefix[-1])

    handlers = _handlers()
    for operation in OPERATIONS:
        groups[operation.path[:-1]].command(
            operation.path[-1],
            help=operation.summary,
        )(handlers[operation.operation_id])
    return root


app = build_app()


def main() -> None:
    """Console-script entry point."""

    app()
