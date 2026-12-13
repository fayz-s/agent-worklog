"""Storage-free protocol commands."""

from __future__ import annotations

from typing import Any, Callable

import typer

from ..operations import OPERATIONS
from ..protocol import (
    guidance_text,
    operation_contract,
    operation_guidance_text,
    protocol_metadata,
)
from ..public_api import page_envelope
from .common import (
    bounded_limit,
    call,
    cursor_offset,
    next_offset_cursor,
    run,
)


def guidance(
    operation: str | None = typer.Argument(None, help="Canonical operation ID."),
    view: str | None = typer.Option(None, "--view", help="One conceptual guidance view."),
    record_type: str | None = typer.Option(None, "--type", help="Record type for capture guidance."),
    version: bool = typer.Option(False, "--version", help="Return only protocol version and digest."),
) -> None:
    """Return one concise package-owned guide."""

    if version:
        run("protocol.guidance", protocol_metadata)
        return
    if operation and view:
        from ..errors import ValidationError

        call(
            "protocol.guidance",
            lambda: (_ for _ in ()).throw(
                ValidationError("Choose an operation or a conceptual view, not both")
            ),
        )
        return
    text = call(
        "protocol.guidance",
        lambda: (
            operation_guidance_text(operation)
            if operation
            else guidance_text(view or "core", record_type=record_type)
        ),
    )
    typer.echo(text, nl=not text.endswith("\n"))


def capabilities(
    family: str | None = typer.Option(None, "--family", help="Filter by top-level family."),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    """Enumerate canonical leaves from the routing manifest."""

    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        selectors = {"family": family}
        offset, fingerprint = cursor_offset("protocol.capabilities", cursor, selectors)
        operations = [
            item
            for item in OPERATIONS
            if family is None or item.path[0] == family
        ]
        selected = operations[offset : offset + effective_limit]
        has_more = offset + len(selected) < len(operations)
        next_cursor = next_offset_cursor(
            "protocol.capabilities",
            offset,
            len(selected),
            has_more=has_more,
            fingerprint=fingerprint,
        )
        return page_envelope(
            [item.public_dict() for item in selected],
            limit=effective_limit,
            next_cursor=next_cursor,
        )

    run("protocol.capabilities", work)


def contract(operation: str = typer.Argument(..., help="Exact canonical operation ID.")) -> None:
    """Return one machine-readable operation contract."""

    run("protocol.contract", lambda: operation_contract(operation))


HANDLERS: dict[str, Callable[..., None]] = {
    "protocol.guidance": guidance,
    "protocol.capabilities": capabilities,
    "protocol.contract": contract,
}
