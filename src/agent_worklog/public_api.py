"""Versioned public envelopes and opaque collection cursors."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any, Mapping

from .errors import ValidationError, WorklogError


PROTOCOL_VERSION = 6
CURSOR_VERSION = 1
MAX_PAGE_SIZE = 100


def success_envelope(
    operation: str,
    data: Any,
    *,
    result: str = "ok",
    warnings: list[str] | None = None,
    next_actions: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "operation": operation,
        "result": result,
        "data": data,
        "warnings": list(warnings or []),
        "next_actions": list(next_actions or []),
    }


def error_envelope(operation: str, error: WorklogError) -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "operation": operation,
        "result": "error",
        "error": {
            "code": error.machine_code,
            "category": error.category,
            "message": str(error),
            "retryable": error.is_retryable,
            "details": error.details,
            "next_actions": error.next_actions,
        },
    }


def page_envelope(
    items: list[Any],
    *,
    limit: int,
    next_cursor: str | None,
    truncated: bool = False,
) -> dict[str, Any]:
    return {
        "items": items,
        "count": len(items),
        "limit": limit,
        "has_more": next_cursor is not None,
        "next_cursor": next_cursor,
        "truncated": truncated,
    }


def selector_fingerprint(selectors: Mapping[str, Any]) -> str:
    rendered = json.dumps(selectors, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def encode_cursor(operation: str, position: Mapping[str, Any], *, fingerprint: str) -> str:
    payload = {
        "v": CURSOR_VERSION,
        "op": operation,
        "fp": fingerprint,
        "pos": dict(position),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str, operation: str, *, fingerprint: str) -> dict[str, Any]:
    try:
        padding = "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(cursor + padding))
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValidationError("Cursor is malformed", code="invalid_cursor") from exc
    if not isinstance(payload, dict) or payload.get("v") != CURSOR_VERSION:
        raise ValidationError("Cursor version is unsupported", code="invalid_cursor")
    if payload.get("op") != operation or payload.get("fp") != fingerprint:
        raise ValidationError(
            "Cursor does not belong to this operation and selector set",
            code="cursor_mismatch",
        )
    position = payload.get("pos")
    if not isinstance(position, dict):
        raise ValidationError("Cursor position is invalid", code="invalid_cursor")
    return position
