"""Canonical protocol metadata and bounded agent-facing guidance views."""

from __future__ import annotations

import hashlib
import json
from importlib.resources import files
from typing import Any

from .errors import ValidationError
from .operations import OPERATIONS, operation_spec
from .public_api import MAX_PAGE_SIZE, PROTOCOL_VERSION
from .query_fields import DEFAULT_QUERY_FIELDS, query_fields_text
from .record_types import default_registry
from .schemas import operation_input_schema


AGENT_PROTOCOL_VERSION = PROTOCOL_VERSION

GUIDANCE_VIEWS = (
    "core",
    "capture",
    "retrieval",
    "hierarchy",
    "delegation",
    "projects",
    "backfill",
)

GUIDANCE_OPERATIONS = tuple(operation.operation_id for operation in OPERATIONS)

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
    protocol = protocol_text() + "\n\n" + json.dumps(
        [operation.public_dict() for operation in OPERATIONS],
        sort_keys=True,
        separators=(",", ":"),
    )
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


def operation_guidance_text(operation: str) -> str:
    """Render one complete, bounded execution guide for a CLI operation."""

    normalized_operation = operation.strip().casefold()
    spec = operation_spec(normalized_operation)
    metadata = protocol_metadata()
    title = normalized_operation.replace("-", " ").title()
    return (
        f"# Agent Worklog Operation: {title}\n\n"
        f"Protocol v{metadata['version']} | SHA-256 `{metadata['sha256']}`\n\n"
        f"{_operation_guidance_body(spec.operation_id)}\n"
    )


def _operation_guidance_body(operation: str) -> str:
    if operation == "record.query":
        default_fields = ", ".join(DEFAULT_QUERY_FIELDS)
        return f"""## Query command

Use `record query` to browse a bounded result set. It is read-only. Search text is passed directly with `--text`; this command does not accept an input file.

Run `agent-worklog record query [filters] [--field <name> ...]`. Common example: `agent-worklog record query --text "coverage gap" --limit 5 --field id --field title --field summary`.

- Output: `--limit` 1-{MAX_PAGE_SIZE} (default 10), opaque `--cursor`, and repeatable `--field`. Default fields: {default_fields}.
- Supported fields: {query_fields_text()}.
- Record filters: `--type`, `--status`, repeatable `--project`, `--project-match any|all`, `--project-role primary|related`, repeatable `--workstream`, `--workstream-match any|all`, and `--workstream-role primary|related`.
- Metadata filters: repeatable `--facet`, `--facet-match any|all`, repeatable `--alias`, `--link-type`, `--link-role`, and `--link-target`.
- Relationship filters: `--parent-record-id` or `--ancestor-record-id`; `--related-record-id` with optional `--relationship` and `--relationship-direction outgoing|incoming|either`.
- Time filters: `--from`, `--to`, or `--day YYYY-MM-DD`; `--basis started|closed|updated` selects the timestamp. `--day` cannot be combined with `--from` or `--to`.

Results use the common page envelope with `items`, `has_more`, and `next_cursor`. Use `record retrieve` only after selecting one record that needs a role-oriented detail view."""
    if operation == "record.retrieve":
        return """## Retrieve command

Use `record retrieve` to resolve one record and return a bounded `summary`, `resume`, or `task` view. It is read-only. Use `record query` instead when browsing several records.

`--input` accepts a JSON object file path or `-` for JSON on stdin. It never accepts literal search text. Run `agent-worklog record retrieve --input <file>` or pass this minimal object to `agent-worklog record retrieve --input -`:

```json
{"hint":"coverage prompt comparison","view":"summary","max_events":10}
```

- Exact-first selectors: `record_id`, `external_reference`, `alias`, `cwd`, or `branch`; narrowing selectors are `record_type`, `project_id`, and `parent_record_id`; `hint` is the final text fallback.
- `view` is `summary` (default), `resume`, or `task`. `max_events` is 1-100 (default 10).
- Send only selectors actually known. Prefer `record_id` when available.

The result is `retrieved`, `ambiguous` with bounded candidates, or `unresolved`; retrieval never creates, resumes, or changes a record."""
    if operation == "record.route-capture":
        return """## Route capture command

Use `agent-worklog record route-capture --input <path|->` with only selectors you know. It is read-only and returns `resume`, `create`, or bounded `needs_input`. Exact IDs never fall through. It never creates pending state or binds a session."""
    if operation == "record.checkpoint":
        return """## Checkpoint command

Use `agent-worklog record checkpoint --input <path|-> --idempotency-key <key>`. The JSON input is a discriminated `create`, `update`, or `pending` checkpoint. Updates require the expected record revision. Project and workstream memberships are validated against the proposed final state. Reopening a completed work item or investigation requires an unchanged material scope, a reason, and interactive human confirmation."""
    spec = operation_spec(operation)
    effect_text = ", ".join(spec.effects)
    input_text = (
        "Pass structured JSON with `--input <path|->`."
        if spec.input_format == "json"
        else "Use the operation's named options; literal text never uses `--input`."
    )
    mutation_text = (
        " This operation mutates state; use an idempotency key when its contract requires one."
        if any(effect in {"CW", "SW", "EFW"} for effect in spec.effects)
        else " This operation must not initialise, migrate, or mutate storage."
    )
    return f"""## {spec.operation_id} command

{spec.summary} Run `agent-worklog {' '.join(spec.path)}`. Effects: `{effect_text}`; cardinality: `{spec.cardinality}`. {input_text}{mutation_text}

Use `agent-worklog protocol contract {spec.operation_id}` only when the exact machine contract is needed."""


def operation_contract(operation: str) -> dict[str, Any]:
    """Return one versioned contract generated from the operation manifest."""

    spec = operation_spec(operation.strip().casefold())
    mutates_database = any(effect in {"CW", "SW"} for effect in spec.effects)
    if spec.operation_id == "record.route-capture":
        result_variants = ["resume", "create", "needs_input"]
    elif spec.operation_id == "record.retrieve":
        result_variants = ["retrieved", "ambiguous", "unresolved"]
    elif spec.operation_id in {"project.resolve", "workstream.resolve"}:
        result_variants = ["resolved", "needs_input", "unresolved"]
    elif mutates_database:
        result_variants = [
            "created",
            "updated",
            "merged",
            "applied",
            "discarded",
            "replayed",
        ]
    else:
        result_variants = ["ok"]
    return {
        "protocol_version": AGENT_PROTOCOL_VERSION,
        "operation": spec.operation_id,
        "effects": list(spec.effects),
        "cardinality": spec.cardinality,
        "bounded": spec.bounded,
        "input_format": spec.input_format,
        "input_schema": operation_input_schema(
            spec.operation_id, input_format=spec.input_format
        ),
        "result_variants": result_variants,
        "success_envelope": {
            "required": [
                "protocol_version",
                "operation",
                "result",
                "data",
                "warnings",
                "next_actions",
            ]
        },
        "error_envelope": {
            "required": ["code", "category", "message", "retryable", "details", "next_actions"],
            "exit_categories": {
                "internal": 1,
                "validation": 2,
                "authority": 3,
                "not_found": 4,
                "conflict": 5,
                "locked": 6,
                "integrity": 7,
                "external_io": 8,
            },
        },
        "page": (
            {
                "maximum_limit": MAX_PAGE_SIZE,
                "continuation": "opaque cursor",
                "required": [
                    "items",
                    "count",
                    "limit",
                    "has_more",
                    "next_cursor",
                    "truncated",
                ],
            }
            if spec.bounded
            else None
        ),
        "atomicity": "single transaction" if any(e in {"CW", "SW"} for e in spec.effects) else "none",
        "idempotency": {
            "guard": spec.retry_guard,
            "same_intent": "replay prior result" if spec.retry_guard != "none" else "not applicable",
            "different_intent": (
                "conflict"
                if spec.retry_guard in {"idempotency-key", "plan-digest"}
                else "replacement refused"
                if spec.retry_guard == "replacement-digest"
                else "not applicable"
            ),
        },
        "common_failures": [
            "validation",
            "authority",
            "not_found",
            "conflict",
            "locked",
            "integrity",
            "external_io",
        ],
        "guidance_available": spec.guidance,
        "contract_available": spec.contract,
    }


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

1. Route with only known selectors: `agent-worklog record route-capture --input -` and a small JSON object containing `record_type: "{record_type}"` plus known selectors.
2. On `resume`, checkpoint the returned record ID. On `create`, create a {label}. On `needs_input`, ask the user when possible; otherwise create a `pending` checkpoint with its reason and candidate IDs. Never merge automatically.
3. Write once with `agent-worklog record checkpoint --input - --idempotency-key <stable-key>` and JSON on stdin. Add `--session-id` and `--agent` when known.

## Checkpoint contract

- Create: `action: "create"`, `record_type`, `title`, and `payload` are required. Set `record_type` to `{record_type}`. {required_fields} is required.
- Update: `action: "update"`, `record_id`, and `expected_revision` are required; send only changed envelope fields and either `payload_patch` or a complete `payload`.
- Optional payload fields: {optional_fields or 'none'}.
- Status defaults to `{handler.default_status}`; allowed values: {statuses}.
- Common envelope fields: `summary`, `status`, `started_at`, `events`, `links`, `relationships`, `facets`, and `aliases`.
- Use `parent_record_id` only for true containment; load `agent-worklog protocol guidance --view hierarchy` first. Load the `projects` view before project or workstream membership, and the `delegation` view before a delegation payload.
- Batch material events as `{{"type": "outcome", "summary": "..."}}`. Use `correction_reason` when correcting prior information. Never record transcripts, secrets, or large tool output.

If this bounded contract is insufficient for a genuinely unfamiliar field, inspect only `agent-worklog protocol contract record.checkpoint`.
"""
