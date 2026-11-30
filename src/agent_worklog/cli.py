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

from .backfill import CandidateInput, CandidateParentAssignmentInput, ReviewDecisionInput
from .database import SCHEMA_VERSION, connect
from .backfill_cli import backfill_app
from .diagnostics import configure_diagnostics
from .errors import ValidationError, WorklogError
from .models import (
    CheckpointInput,
    ChangesInput,
    PendingResolutionInput,
    PortfolioInput,
    QueryInput,
    ResolveInput,
    RetrieveInput,
)
from .paths import ApplicationPaths, ensure_outside_source_repository, load_or_create_device_id, resolve_paths
from .protocol import (
    AGENT_PROTOCOL_VERSION,
    GUIDANCE_OPERATIONS,
    GUIDANCE_VIEWS,
    guidance_text,
    operation_guidance_text,
    protocol_metadata,
)
from .project_models import (
    ProjectApprovalInput,
    ProjectMergeInput,
    ProjectProposalInput,
    ProjectRegistrationInput,
    ProjectResolveInput,
    ProjectUpdateInput,
    WorkstreamApprovalInput,
    WorkstreamMergeInput,
    WorkstreamProposalInput,
    WorkstreamRegistrationInput,
    WorkstreamResolveInput,
    WorkstreamUpdateInput,
)
from .record_types import default_registry
from .query_fields import DEFAULT_QUERY_FIELDS, QUERY_FIELDS, query_fields_text
from .repository import SQLiteRepository
from .service import WorklogService
from .settings import ClientSettings, load_client_settings, save_client_settings, update_client_setting
from .version import VERSION


T = TypeVar("T")

app = typer.Typer(
    name="agent-worklog",
    help="Record and query concise agent-assisted work history.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)
pending_app = typer.Typer(help="Review ambiguous captures.", no_args_is_help=True)
config_app = typer.Typer(help="Inspect or update validated worklog settings.", no_args_is_help=True)
project_app = typer.Typer(help="Register, resolve, and review projects.", no_args_is_help=True)
workstream_app = typer.Typer(
    help="Register and review project-scoped workstreams.", no_args_is_help=True
)
app.add_typer(pending_app, name="pending")
app.add_typer(backfill_app, name="backfill")
app.add_typer(config_app, name="config")
app.add_typer(project_app, name="project")
app.add_typer(workstream_app, name="workstream")


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(VERSION)
        raise typer.Exit()


@dataclass
class Runtime:
    paths: ApplicationPaths
    _connection: sqlite3.Connection | None = None
    _service: WorklogService | None = None
    _client_settings: ClientSettings | None = None
    _read_only: bool | None = None

    def client_settings(self) -> ClientSettings:
        if self._client_settings is None:
            self._client_settings = load_client_settings(self.paths.config_file)
        return self._client_settings

    def service(self, *, read_only: bool = False) -> WorklogService:
        if self._service is None:
            logger.debug(
                "Opening worklog database at {} in {} mode",
                self.paths.database,
                "read-only" if read_only else "read-write",
            )
            self._connection = connect(self.paths.database, read_only=read_only)
            self._read_only = read_only
            settings = self.client_settings()
            device_id = (
                load_or_create_device_id(self.paths)
                if not read_only or self.paths.device_file.is_file()
                else "unregistered-read-only-device"
            )
            self._service = WorklogService(
                SQLiteRepository(self._connection),
                device_id=device_id,
                timezone_name=settings.default_timezone,
                default_tree_depth=settings.default_tree_depth,
                max_tree_nodes=settings.max_tree_nodes,
            )
        elif self._read_only != read_only:
            raise WorklogError("A runtime cannot mix read-only and read-write database access")
        return self._service

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None
            self._service = None
            self._read_only = None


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
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the installed version without opening storage.",
    ),
) -> None:
    """Configure private storage without opening it until a command runs."""

    configure_diagnostics(verbose=verbose)
    runtime = Runtime(resolve_paths(data_dir=data_dir, database=database))
    ctx.obj = runtime
    ctx.call_on_close(runtime.close)


@app.command("guidance")
def guidance_command(
    version: bool = typer.Option(False, "--version", help="Print only the protocol version and digest."),
    view: str | None = typer.Option(
        None,
        "--view",
        help="Conceptual view; defaults to core.",
    ),
    operation: str | None = typer.Option(
        None,
        "--operation",
        help="Complete bounded execution guide: query or retrieve.",
    ),
    record_type: str | None = typer.Option(
        None,
        "--type",
        help="Record type for the capture view.",
    ),
) -> None:
    """Print bounded package-owned agent guidance without opening storage."""

    if version:
        _write_json(protocol_metadata())
        return
    if operation is not None:
        if view is not None or record_type is not None:
            raise typer.BadParameter("--operation cannot be combined with --view or --type")
        guidance = _execute(lambda: operation_guidance_text(operation))
    else:
        guidance = _execute(lambda: guidance_text(view or "core", record_type=record_type))
    typer.echo(guidance, nl=not guidance.endswith("\n"))


@app.command("capabilities")
def capabilities_command() -> None:
    """Describe supported contracts without opening or creating a database."""

    registry = default_registry()
    record_types: dict[str, Any] = {}
    for name in registry.names():
        handler = registry.get(name)
        record_types[name] = {
            "schema_version": handler.schema_version,
            "default_status": handler.default_status,
            "statuses": sorted(handler.statuses),
        }
    _write_json(
        {
            "application": "agent-worklog",
            "version": VERSION,
            "database_schema_version": SCHEMA_VERSION,
            "agent_protocol_version": AGENT_PROTOCOL_VERSION,
            "guidance_operations": list(GUIDANCE_OPERATIONS),
            "operations": [
                "guidance",
                "capabilities",
                "contract",
                "resolve",
                "retrieve",
                "checkpoint",
                "query",
                "get",
                "changes",
                "portfolio",
                "pending-list",
                "project-register",
                "project-resolve",
                "project-get",
                "project-list",
                "project-propose",
                "project-proposals",
                "project-approve",
                "project-reject",
                "project-update",
                "project-merge",
                "workstream-register",
                "workstream-resolve",
                "workstream-get",
                "workstream-list",
                "workstream-propose",
                "workstream-proposals",
                "workstream-approve",
                "workstream-reject",
                "workstream-update",
                "workstream-merge",
                "pending-attach",
                "pending-discard",
                "config-show",
                "config-set",
                "export",
                "backup",
                "doctor",
                "backfill-inventory",
                "backfill-batches",
                "backfill-sources",
                "backfill-extract",
                "backfill-add-candidate",
                "backfill-assign-parents",
                "backfill-no-material",
                "backfill-status",
                "backfill-build-proposals",
                "backfill-review",
                "backfill-decide",
                "backfill-plan-status",
                "backfill-freeze",
                "backfill-import",
                "backfill-snapshot-existing",
                "backfill-discover-projects",
            ],
            "guidance_views": list(GUIDANCE_VIEWS),
            "relationships": [
                "part-of",
                "informs",
                "implements",
                "depends-on",
                "supersedes",
                "continues",
            ],
            "settings": {
                "database": ["max_containment_depth"],
                "client": ["default_timezone", "default_tree_depth", "max_tree_nodes"],
            },
            "record_types": record_types,
            "get_sections": [
                "manifest", "summary", "payload", "timeline", "history",
                "relationships", "tree", "resume", "task", "graph",
            ],
            "pagination": {
                "query": "limit/offset with has_more and next_offset",
                "pending": "limit/offset with has_more and next_offset",
                "changes": "timestamp/change_id cursor",
            },
        }
    )


@app.command("contract")
def contract_command(
    operation: str = typer.Argument(
        ...,
        help=(
            "resolve, checkpoint, query, get, retrieve, changes, portfolio, pending-list, "
            "project-register, project-resolve, project-propose, project-approve, "
            "project-update, project-merge, workstream-register, workstream-resolve, "
            "workstream-get, workstream-list, workstream-propose, workstream-approve, "
            "workstream-update, workstream-merge, backfill-candidate, backfill-parent, "
            "backfill-review, or backfill-import."
        ),
    ),
    record_type: str | None = typer.Option(None, "--type", help="Required for checkpoint contracts."),
) -> None:
    """Print one bounded operation contract without opening storage."""

    def operation_contract() -> dict[str, Any]:
        if operation == "resolve":
            return {"operation": operation, "input_schema": ResolveInput.model_json_schema()}
        if operation == "retrieve":
            return {"operation": operation, "input_schema": RetrieveInput.model_json_schema()}
        if operation == "query":
            return {
                "operation": operation,
                "input_schema": QueryInput.model_json_schema(),
                "default_output_fields": list(DEFAULT_QUERY_FIELDS),
                "supported_output_fields": sorted(QUERY_FIELDS),
            }
        if operation == "project-register":
            return {"operation": operation, "input_schema": ProjectRegistrationInput.model_json_schema()}
        if operation == "project-resolve":
            return {"operation": operation, "input_schema": ProjectResolveInput.model_json_schema()}
        if operation == "project-propose":
            return {"operation": operation, "input_schema": ProjectProposalInput.model_json_schema()}
        if operation == "project-approve":
            return {"operation": operation, "input_schema": ProjectApprovalInput.model_json_schema()}
        if operation == "project-update":
            return {"operation": operation, "input_schema": ProjectUpdateInput.model_json_schema()}
        if operation == "project-merge":
            return {"operation": operation, "input_schema": ProjectMergeInput.model_json_schema()}
        if operation == "workstream-register":
            return {
                "operation": operation,
                "input_schema": WorkstreamRegistrationInput.model_json_schema(),
            }
        if operation == "workstream-resolve":
            return {"operation": operation, "input_schema": WorkstreamResolveInput.model_json_schema()}
        if operation == "workstream-propose":
            return {"operation": operation, "input_schema": WorkstreamProposalInput.model_json_schema()}
        if operation == "workstream-approve":
            return {"operation": operation, "input_schema": WorkstreamApprovalInput.model_json_schema()}
        if operation == "workstream-update":
            return {"operation": operation, "input_schema": WorkstreamUpdateInput.model_json_schema()}
        if operation == "workstream-merge":
            return {"operation": operation, "input_schema": WorkstreamMergeInput.model_json_schema()}
        if operation == "workstream-get":
            return {"operation": operation, "required": ["workstream_id"]}
        if operation == "workstream-list":
            return {
                "operation": operation,
                "optional": ["project_id", "status", "limit"],
            }
        if operation == "changes":
            return {
                "operation": operation,
                "input_schema": ChangesInput.model_json_schema(),
            }
        if operation == "portfolio":
            return {
                "operation": operation,
                "input_schema": PortfolioInput.model_json_schema(),
            }
        if operation == "pending-list":
            return {
                "operation": operation,
                "read_only": True,
                "pagination": {
                    "limit": {"default": 100, "minimum": 1, "maximum": 100},
                    "offset": {"default": 0, "minimum": 0},
                    "response_fields": [
                        "count",
                        "limit",
                        "offset",
                        "has_more",
                        "next_offset",
                        "pending",
                    ],
                },
                "candidate_enrichment": {
                    "candidate_ids_field": "candidates",
                    "candidate_records_field": "candidate_records",
                    "maximum_candidate_ids_returned_per_capture": 20,
                    "candidate_total_field": "candidates_total",
                    "candidate_truncation_field": "candidates_truncated",
                    "missing_candidate_ids": (
                        "Retained in the bounded candidates list and omitted from "
                        "candidate_records."
                    ),
                },
            }
        if operation == "get":
            return {
                "operation": operation,
                "required": ["record_id"],
                "sections": [
                    "manifest",
                    "summary",
                    "payload",
                    "timeline",
                    "history",
                    "relationships",
                    "tree",
                    "resume",
                    "task",
                    "graph",
                ],
                "formats": ["json", "markdown"],
                "section_options": {
                    "resume": {
                        "max_events": {"default": 50, "minimum": 1, "maximum": 500},
                    },
                    "task": {
                        "max_events": {"default": 50, "minimum": 1, "maximum": 500},
                    },
                    "graph": {
                        "graph_depth": {
                            "default": 2,
                            "minimum": 0,
                            "maximum_setting": "max_containment_depth",
                        },
                        "graph_max_nodes": {
                            "default": None,
                            "minimum": 1,
                            "maximum_setting": "max_tree_nodes",
                        },
                        "relationship_types": [
                            "part-of",
                            "informs",
                            "implements",
                            "depends-on",
                            "supersedes",
                            "continues",
                        ],
                        "record_types": default_registry().names(),
                    },
                },
            }
        if operation == "backfill-review":
            return {
                "operation": operation,
                "contract_version": 1,
                "page": {
                    "required": ["contract_version", "format", "count", "rows"],
                    "maximum_rows": 10,
                    "formats": ["compact", "full"],
                },
                "decision_input_schema": ReviewDecisionInput.model_json_schema(),
                "batch_input": "A decision object or a non-empty array of decision objects.",
            }
        if operation == "backfill-import":
            return {
                "operation": operation,
                "required": ["staging", "approved_plan_digest"],
                "optional": ["database", "agent", "session_id"],
                "safety": [
                    "The approved digest must exactly match the frozen plan.",
                    "Live writes commit in one transaction and are idempotent by plan digest.",
                    "A frozen plan does not itself authorise import.",
                ],
            }
        if operation == "backfill-candidate":
            return {
                "operation": operation,
                "input_schema": CandidateInput.model_json_schema(),
                "parent_note": (
                    "Use parent.source_key and parent.ordinal to propose reviewed containment; "
                    "omit parent.source_key for a parent in the same conversation."
                ),
            }
        if operation == "backfill-parent":
            return {
                "operation": operation,
                "input_schema": CandidateParentAssignmentInput.model_json_schema(),
                "batch_input": "An assignment object or a non-empty array of assignment objects.",
            }
        if operation != "checkpoint":
            raise ValidationError(f"Unknown operation: {operation!r}")
        if not record_type:
            raise ValidationError("Checkpoint contracts require --type")
        handler = default_registry().get(record_type)
        return {
            "operation": operation,
            "record_type": record_type,
            "create_requires": ["record_type", "title", "payload"],
            "default_status": handler.default_status,
            "statuses": sorted(handler.statuses),
            "payload_schema": handler.payload_model.model_json_schema(),
            "input_schema": CheckpointInput.model_json_schema(),
            "update_notes": [
                "Use record_id to update an existing record.",
                "payload and payload_patch are mutually exclusive.",
                "Events, links, and relationships may be batched with the update.",
                "Use parent_record_id for containment; changing an existing parent requires correction_reason.",
                "Use project_memberships for registered multi-project membership.",
                "Use workstream_memberships for registered multi-workstream membership.",
                "facets and aliases replace their complete sets when present.",
                "Legacy project_id values remain labels and never create projects.",
            ],
        }

    _write_json(_execute(operation_contract))


def _runtime(ctx: typer.Context) -> Runtime:
    runtime = ctx.find_root().obj
    if not isinstance(runtime, Runtime):
        raise RuntimeError("CLI runtime was not initialized")
    return runtime


@config_app.command("show")
def config_show_command(ctx: typer.Context) -> None:
    """Show effective database and client settings."""

    _write_json(_execute(lambda: _runtime(ctx).service(read_only=True).settings()))


@config_app.command("set")
def config_set_command(
    ctx: typer.Context,
    key: str = typer.Argument(...),
    value: str = typer.Argument(...),
) -> None:
    """Set one validated configuration value."""

    def operation() -> dict[str, Any]:
        runtime = _runtime(ctx)
        if key == "max_containment_depth":
            try:
                parsed_depth = int(value)
            except ValueError as exc:
                raise ValidationError("max_containment_depth must be an integer") from exc
            return runtime.service().set_max_containment_depth(parsed_depth)
        parsed_value: Any = value
        if key in {"default_tree_depth", "max_tree_nodes"}:
            try:
                parsed_value = int(value)
            except ValueError as exc:
                raise ValidationError(f"{key} must be an integer") from exc
        updated = update_client_setting(runtime.client_settings(), key, parsed_value)
        save_client_settings(runtime.paths.config_file, updated)
        runtime._client_settings = updated
        return {"result": "updated", "key": key, "value": getattr(updated, key)}

    _write_json(_execute(operation))


def _read_object(source: str) -> dict[str, Any]:
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        value = json.loads(raw)
    except OSError as exc:
        raise ValidationError(
            f"Unable to read input {source!r}: {exc}. --input expects a JSON object "
            "file path or '-' for JSON on stdin; it does not accept literal text"
        ) from exc
    except json.JSONDecodeError as exc:
        raise ValidationError(f"Input is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValidationError("JSON input must be an object")
    return value


def _write_json(value: Any) -> None:
    typer.echo(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))


@project_app.command("register")
def project_register_command(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Register a project from explicitly authorised metadata."""

    result = _execute(
        lambda: _runtime(ctx).service().register_project(
            ProjectRegistrationInput.model_validate(_read_object(input_source)),
            agent=agent,
            session_id=session_id,
        )
    )
    _write_json(result)


@project_app.command("resolve")
def project_resolve_command(
    ctx: typer.Context,
    project_id: str | None = typer.Option(None, "--project-id"),
    name_or_alias: str | None = typer.Option(None, "--name"),
    locator_type: str | None = typer.Option(None, "--locator-type"),
    locator: str | None = typer.Option(None, "--locator"),
) -> None:
    """Resolve an ID, alias, or stable locator against registered projects."""

    result = _execute(
        lambda: _runtime(ctx).service(read_only=True).resolve_project(
            ProjectResolveInput.model_validate(
                {
                    "project_id": project_id,
                    "name_or_alias": name_or_alias,
                    "locator_type": locator_type,
                    "locator": locator,
                }
            )
        )
    )
    _write_json(result)


@project_app.command("get")
def project_get_command(ctx: typer.Context, project_id: str = typer.Argument(...)) -> None:
    """Retrieve one registered project and its bounded metadata."""

    _write_json(_execute(lambda: _runtime(ctx).service(read_only=True).get_project(project_id)))


@project_app.command("list")
def project_list_command(
    ctx: typer.Context,
    status: str | None = typer.Option(None, "--status"),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
) -> None:
    """List registered projects."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).list_projects(
                status=status, limit=limit
            )
        )
    )


@project_app.command("update")
def project_update_command(
    ctx: typer.Context,
    project_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
) -> None:
    """Correct project metadata or change its active/archive state."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service().update_project(
                project_id,
                ProjectUpdateInput.model_validate(_read_object(input_source)),
            )
        )
    )


@project_app.command("merge")
def project_merge_command(
    ctx: typer.Context,
    source_project_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
) -> None:
    """Merge a duplicate project into an explicitly selected target."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service().merge_project(
                source_project_id,
                ProjectMergeInput.model_validate(_read_object(input_source)),
            )
        )
    )


@project_app.command("propose")
def project_propose_command(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Store an uncertain project discovery for explicit review."""

    result = _execute(
        lambda: _runtime(ctx).service().propose_project(
            ProjectProposalInput.model_validate(_read_object(input_source)),
            agent=agent,
            session_id=session_id,
        )
    )
    _write_json(result)


@project_app.command("proposals")
def project_proposals_command(
    ctx: typer.Context,
    status: str = typer.Option("pending", "--status"),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
) -> None:
    """List bounded project-registration proposals."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).list_project_proposals(
                status=status,
                limit=limit,
            )
        )
    )


@project_app.command("approve")
def project_approve_command(
    ctx: typer.Context,
    proposal_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Approve a proposal and register the resulting project atomically."""

    result = _execute(
        lambda: _runtime(ctx).service().approve_project_proposal(
            proposal_id,
            ProjectApprovalInput.model_validate(_read_object(input_source)),
            agent=agent,
            session_id=session_id,
        )
    )
    _write_json(result)


@project_app.command("reject")
def project_reject_command(
    ctx: typer.Context,
    proposal_id: str = typer.Argument(...),
    reason: str = typer.Option(..., "--reason"),
) -> None:
    """Reject a pending project proposal with an audit reason."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service().reject_project_proposal(
                proposal_id,
                reason=reason,
            )
        )
    )


@workstream_app.command("register")
def workstream_register_command(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Register an explicitly authorised project-scoped workstream."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service().register_workstream(
                WorkstreamRegistrationInput.model_validate(_read_object(input_source)),
                agent=agent,
                session_id=session_id,
            )
        )
    )


@workstream_app.command("resolve")
def workstream_resolve_command(
    ctx: typer.Context,
    workstream_id: str | None = typer.Option(None, "--workstream-id"),
    name_or_alias: str | None = typer.Option(None, "--name"),
    project_id: str | None = typer.Option(None, "--project"),
) -> None:
    """Resolve a registered Workstream by ID or project-scoped name/alias."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).resolve_workstream(
                WorkstreamResolveInput(
                    workstream_id=workstream_id,
                    name_or_alias=name_or_alias,
                    project_id=project_id,
                )
            )
        )
    )


@workstream_app.command("get")
def workstream_get_command(
    ctx: typer.Context,
    workstream_id: str = typer.Argument(...),
) -> None:
    """Retrieve one registered workstream."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).get_workstream(workstream_id)
        )
    )


@workstream_app.command("list")
def workstream_list_command(
    ctx: typer.Context,
    project_id: str | None = typer.Option(None, "--project"),
    status: str | None = typer.Option(None, "--status"),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
) -> None:
    """List registered workstreams with optional exact filters."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).list_workstreams(
                project_id=project_id, status=status, limit=limit
            )
        )
    )


@workstream_app.command("update")
def workstream_update_command(
    ctx: typer.Context,
    workstream_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
) -> None:
    """Correct Workstream metadata or change its active/archive state."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service().update_workstream(
                workstream_id,
                WorkstreamUpdateInput.model_validate(_read_object(input_source)),
            )
        )
    )


@workstream_app.command("merge")
def workstream_merge_command(
    ctx: typer.Context,
    source_workstream_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
) -> None:
    """Merge a duplicate Workstream into a target in the same project."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service().merge_workstream(
                source_workstream_id,
                WorkstreamMergeInput.model_validate(_read_object(input_source)),
            )
        )
    )


@workstream_app.command("propose")
def workstream_propose_command(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Store an uncertain Workstream discovery for explicit review."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service().propose_workstream(
                WorkstreamProposalInput.model_validate(_read_object(input_source)),
                agent=agent,
                session_id=session_id,
            )
        )
    )


@workstream_app.command("proposals")
def workstream_proposals_command(
    ctx: typer.Context,
    status: str = typer.Option("pending", "--status"),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
) -> None:
    """List bounded Workstream-registration proposals."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).list_workstream_proposals(
                status=status,
                limit=limit,
            )
        )
    )


@workstream_app.command("approve")
def workstream_approve_command(
    ctx: typer.Context,
    proposal_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Approve a proposal and register its Workstream atomically."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service().approve_workstream_proposal(
                proposal_id,
                WorkstreamApprovalInput.model_validate(_read_object(input_source)),
                agent=agent,
                session_id=session_id,
            )
        )
    )


@workstream_app.command("reject")
def workstream_reject_command(
    ctx: typer.Context,
    proposal_id: str = typer.Argument(...),
    reason: str = typer.Option(..., "--reason"),
) -> None:
    """Reject a pending Workstream proposal with an audit reason."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service().reject_workstream_proposal(
                proposal_id,
                reason=reason,
            )
        )
    )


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
    alias: str | None = typer.Option(None, "--alias"),
    cwd: str | None = typer.Option(None, "--cwd"),
    branch: str | None = typer.Option(None, "--branch"),
    project_id: str | None = typer.Option(None, "--project"),
    parent_record_id: str | None = typer.Option(None, "--parent-record-id"),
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
                alias=alias,
                cwd=cwd,
                branch=branch,
                project_id=project_id,
                parent_record_id=parent_record_id,
                hint=hint,
            )
        )
    )
    _write_json(result)


@app.command("retrieve")
def retrieve_command(
    ctx: typer.Context,
    input_source: str = typer.Option(
        ...,
        "--input",
        help="JSON object file, or '-' for JSON stdin; not literal search text.",
    ),
) -> None:
    """Resolve and retrieve one role-oriented view without mutating storage."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).retrieve(
                RetrieveInput.model_validate(_read_object(input_source))
            )
        )
    )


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
    project_ids: list[str] | None = typer.Option(
        None,
        "--project",
        help="Repeat to match several projects.",
    ),
    project_match: str = typer.Option("any", "--project-match", help="any or all."),
    project_role: str | None = typer.Option(None, "--project-role", help="primary or related."),
    workstream_ids: list[str] | None = typer.Option(
        None, "--workstream", help="Repeat to match several workstreams."
    ),
    workstream_match: str = typer.Option("any", "--workstream-match", help="any or all."),
    workstream_role: str | None = typer.Option(
        None, "--workstream-role", help="primary or related."
    ),
    facets: list[str] | None = typer.Option(None, "--facet", help="Repeat for exact facets."),
    facet_match: str = typer.Option("any", "--facet-match", help="any or all."),
    aliases: list[str] | None = typer.Option(None, "--alias", help="Repeat for exact aliases."),
    link_type: str | None = typer.Option(None, "--link-type"),
    link_role: str | None = typer.Option(None, "--link-role"),
    link_target: str | None = typer.Option(None, "--link-target"),
    parent_record_id: str | None = typer.Option(None, "--parent-record-id"),
    ancestor_record_id: str | None = typer.Option(None, "--ancestor-record-id"),
    related_record_id: str | None = typer.Option(None, "--related-record-id"),
    relationship: str | None = typer.Option(None, "--relationship"),
    relationship_direction: str = typer.Option("either", "--relationship-direction"),
    text: str | None = typer.Option(None, "--text"),
    from_time: str | None = typer.Option(None, "--from"),
    to_time: str | None = typer.Option(None, "--to"),
    local_day: str | None = typer.Option(None, "--day", help="Local calendar day (YYYY-MM-DD)."),
    basis: str = typer.Option("updated", "--basis", help="started, closed, or updated."),
    limit: int = typer.Option(10, "--limit", min=1, max=100),
    offset: int = typer.Option(0, "--offset", min=0),
    max_chars: int | None = typer.Option(None, "--max-chars", min=1),
    fields: list[str] | None = typer.Option(
        None,
        "--field",
        help=f"Repeat to select output fields. Supported: {query_fields_text()}.",
    ),
) -> None:
    """Search records with bounded filters and output."""

    result = _execute(
        lambda: _runtime(ctx).service(read_only=True).query(
            QueryInput.model_validate(
                {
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
                    "limit": limit,
                    "offset": offset,
                    "max_chars": max_chars,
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
    tree_depth: int | None = typer.Option(None, "--tree-depth", min=0),
    max_nodes: int | None = typer.Option(None, "--max-nodes", min=1),
    tree_offset: int = typer.Option(0, "--tree-offset", min=0),
    graph_depth: int = typer.Option(2, "--graph-depth", min=0),
    graph_max_nodes: int | None = typer.Option(None, "--graph-max-nodes", min=1),
    relationship_types: list[str] | None = typer.Option(
        None, "--relationship-type", help="Repeat to restrict graph edge types."
    ),
    graph_record_types: list[str] | None = typer.Option(
        None, "--record-type", help="Repeat to restrict graph node types."
    ),
    output_format: str = typer.Option("json", "--format", help="json or markdown."),
) -> None:
    """Retrieve one bounded section of a record."""

    def operation() -> tuple[WorklogService, dict[str, Any]]:
        if output_format not in {"json", "markdown"}:
            raise ValidationError("Output format must be 'json' or 'markdown'")
        service = _runtime(ctx).service(read_only=True)
        return service, service.get(
            record_id,
            section=section,
            max_events=max_events,
            tree_depth=tree_depth,
            max_nodes=max_nodes,
            tree_offset=tree_offset,
            graph_depth=graph_depth,
            graph_max_nodes=graph_max_nodes,
            relationship_types=relationship_types,
            record_types=graph_record_types,
        )

    service, result = _execute(operation)
    typer.echo(service.render_markdown(result), nl=False) if output_format == "markdown" else _write_json(result)


@pending_app.command("list")
def pending_list_command(
    ctx: typer.Context,
    limit: int = typer.Option(100, "--limit", min=1, max=100),
    offset: int = typer.Option(0, "--offset", min=0),
) -> None:
    """List captures waiting for user direction."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).list_pending(
                limit=limit, offset=offset
            )
        )
    )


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


@app.command("changes")
def changes_command(
    ctx: typer.Context,
    after_time: str | None = typer.Option(None, "--after-time"),
    after_change_id: str | None = typer.Option(None, "--after-change-id"),
    entity_types: list[str] | None = typer.Option(None, "--entity-type"),
    entity_ids: list[str] | None = typer.Option(None, "--entity-id"),
    limit: int = typer.Option(50, "--limit", min=1, max=100),
    max_chars: int | None = typer.Option(None, "--max-chars", min=1),
) -> None:
    """Read a bounded page from the change journal."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).changes(
                ChangesInput.model_validate(
                    {
                        "after_time": after_time,
                        "after_change_id": after_change_id,
                        "entity_types": entity_types or [],
                        "entity_ids": entity_ids or [],
                        "limit": limit,
                        "max_chars": max_chars,
                    }
                )
            )
        )
    )


@app.command("portfolio")
def portfolio_command(
    ctx: typer.Context,
    project_id: str | None = typer.Option(None, "--project"),
    workstream_id: str | None = typer.Option(None, "--workstream"),
    attention_limit: int = typer.Option(20, "--attention-limit", min=1, max=100),
) -> None:
    """Show compact grouped status counts and records needing attention."""

    _write_json(
        _execute(
            lambda: _runtime(ctx).service(read_only=True).portfolio(
                PortfolioInput(
                    project_id=project_id,
                    workstream_id=workstream_id,
                    attention_limit=attention_limit,
                )
            )
        )
    )


@app.command("export")
def export_command(
    ctx: typer.Context,
    output: str = typer.Option("-", "--output", help="NDJSON destination, or '-' for stdout."),
    since: str | None = typer.Option(None, "--since", help="Inclusive UTC timestamp."),
) -> None:
    """Export the append-only change journal as NDJSON."""

    def operation() -> tuple[list[dict[str, Any]], Path | None]:
        changes = _runtime(ctx).service(read_only=True).export_changes(since)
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
            result = _runtime(ctx).service(read_only=True).backup(temporary)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        result["destination"] = str(target)
        return result

    _write_json(_execute(operation))


@app.command("doctor")
def doctor_command(ctx: typer.Context) -> None:
    """Check storage, schema, and built-in record types."""

    _write_json(_execute(lambda: _runtime(ctx).service(read_only=True).doctor()))


def main() -> None:
    """Console-script entry point."""

    app()
