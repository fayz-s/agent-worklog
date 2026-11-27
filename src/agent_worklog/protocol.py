"""Canonical protocol metadata and bounded agent-facing guidance views."""

from __future__ import annotations

import hashlib
from importlib.resources import files
from typing import Any

from .errors import ValidationError
from .record_types import default_registry


AGENT_PROTOCOL_VERSION = 5

GUIDANCE_VIEWS = (
    "core",
    "capture",
    "retrieval",
    "hierarchy",
    "delegation",
    "projects",
    "backfill",
    "full",
)

_SECTION_VIEWS = {
    "core": ("Activation", "Record choice", "Content and safety"),
    "retrieval": ("Retrieval and continuation", "Content and safety"),
    "hierarchy": ("Hierarchies",),
    "delegation": ("Delegation and evidence", "Content and safety"),
    "projects": ("Projects and workstreams",),
    "backfill": ("Backfill", "Content and safety"),
}

_RECORD_TYPE_LABELS = {
    "decision": "Decision",
    "investigation": "Investigation",
    "work-item": "Work Item",
}

_RECORD_TYPE_PURPOSES = {
    "decision": "a choice, commitment, rejection, or deferral",
    "investigation": "a question or uncertainty that needs an evidence-based conclusion",
    "work-item": "substantive execution, delivery, or follow-up work",
}


def protocol_text() -> str:
    return files("agent_worklog").joinpath("resources", "agent-protocol.md").read_text(encoding="utf-8")


def protocol_metadata() -> dict[str, str | int]:
    protocol = protocol_text()
    return {
        "version": AGENT_PROTOCOL_VERSION,
        "sha256": hashlib.sha256(protocol.encode("utf-8")).hexdigest(),
    }


def guidance_text(view: str = "core", *, record_type: str | None = None) -> str:
    """Render one bounded protocol view without touching user storage."""

    normalized_view = view.strip().casefold()
    if normalized_view not in GUIDANCE_VIEWS:
        expected = ", ".join(GUIDANCE_VIEWS)
        raise ValidationError(f"Unknown guidance view {view!r}; expected one of: {expected}")
    if normalized_view == "full":
        if record_type is not None:
            raise ValidationError("--type is supported only with the capture guidance view")
        return protocol_text()
    if normalized_view == "capture":
        if not record_type:
            raise ValidationError("Capture guidance requires --type")
        return _capture_guidance(record_type)
    if record_type is not None:
        raise ValidationError("--type is supported only with the capture guidance view")
    sections = _markdown_sections(protocol_text())
    return _bounded_header(normalized_view) + "\n\n" + "\n\n".join(
        sections[heading] for heading in _SECTION_VIEWS[normalized_view]
    ) + "\n"


def _bounded_header(view: str) -> str:
    metadata = protocol_metadata()
    return (
        f"# Agent Worklog Guidance: {view.replace('-', ' ').title()}\n\n"
        f"Protocol v{metadata['version']} | SHA-256 `{metadata['sha256']}`"
    )


def _markdown_sections(markdown: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    heading: str | None = None
    for line in markdown.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
            sections[heading] = [line]
        elif heading is not None:
            sections[heading].append(line)
    return {name: "\n".join(lines).strip() for name, lines in sections.items()}


def _capture_guidance(record_type: str) -> str:
    registry = default_registry()
    handler = registry.get(record_type)
    payload_schema: dict[str, Any] = handler.payload_model.model_json_schema()
    required_payload = payload_schema.get("required", [])
    optional_payload = [
        name for name in payload_schema.get("properties", {}) if name not in required_payload
    ]
    label = _RECORD_TYPE_LABELS[record_type]
    required_fields = ", ".join(f"`payload.{name}`" for name in required_payload)
    optional_fields = ", ".join(f"`payload.{name}`" for name in optional_payload)
    statuses = ", ".join(f"`{status}`" for status in sorted(handler.statuses))
    metadata = protocol_metadata()
    return f"""# Agent Worklog Capture: {label}

Protocol v{metadata['version']} | SHA-256 `{metadata['sha256']}`

Use this record for {_RECORD_TYPE_PURPOSES[record_type]}. Load this view once per protocol digest. Routine capture must not call `capabilities`, command help, or a full JSON Schema.

## Route

1. Resolve with only known selectors: `agent-worklog resolve --type {record_type}` plus any of `--record-id`, `--session-id`, `--external-reference`, `--alias`, `--cwd`, `--branch`, `--project`, `--parent-record-id`, or `--hint`.
2. On `resume`, checkpoint the returned `record.id`. On `create`, create a {label}. On `needs_input`, ask the user when possible; otherwise checkpoint a pending capture with its reason and candidate IDs. Never merge automatically.
3. Write once with `agent-worklog checkpoint --input -` and JSON on stdin. Add `--session-id`, `--agent`, and `--idempotency-key` when known or retryable.

## Checkpoint contract

- Create: `record_type`, `title`, and `payload` are required. Set `record_type` to `{record_type}`. {required_fields} is required.
- Update: `record_id` is required; send only changed envelope fields and either `payload_patch` or a complete `payload`.
- Optional payload fields: {optional_fields or 'none'}.
- Status defaults to `{handler.default_status}`; allowed values: {statuses}.
- Common envelope fields: `summary`, `status`, `started_at`, `events`, `links`, `relationships`, `facets`, and `aliases`.
- Use `parent_record_id` only for true containment; load `guidance --view hierarchy` first. Load `--view projects` before project or workstream membership, and `--view delegation` before a delegation payload.
- Batch material events as `{{"type": "outcome", "summary": "..."}}`. Use `correction_reason` when correcting prior information. Never record transcripts, secrets, or large tool output.

If this bounded contract is insufficient for a genuinely unfamiliar field, inspect only `agent-worklog contract checkpoint --type {record_type}`.
"""
