"""CLI adapter for private, review-gated historical backfill staging."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

import typer
from pydantic import ValidationError as PydanticValidationError

from .backfill import (
    BackfillStore,
    CandidateInput,
    CandidateParentAssignmentInput,
    ReviewDecisionInput,
    SourceConversationInput,
)
from .backfill_snapshot import collect_existing_records
from .backfill_import import import_frozen_plan
from .database import connect
from .errors import ValidationError, WorklogError
from .history.codex import (
    CodexConversation,
    SemanticMessage as CodexMessage,
    inventory_codex_history,
    iter_semantic_items,
)
from .history.kiro import (
    KiroConversation,
    SemanticMessage as KiroMessage,
    extract_semantic_messages,
    inventory_kiro_sessions,
)
from .models import CheckpointInput
from .paths import load_or_create_device_id, resolve_paths
from .project_discovery import discover_project_clusters
from .repository import SQLiteRepository
from .service import ensure_no_secret_material


T = TypeVar("T")
backfill_app = typer.Typer(help="Stage and review historical conversation backfills.", no_args_is_help=True)


@dataclass(frozen=True)
class InventoryItem:
    source: SourceConversationInput
    semantic_bytes: int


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


def _read_object(source: str) -> dict[str, Any]:
    value = _read_json(source)
    if not isinstance(value, dict):
        raise ValidationError("JSON input must be an object")
    return value


def _read_json(source: str) -> Any:
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        value = json.loads(raw)
    except OSError as exc:
        raise ValidationError(f"Unable to read input {source!r}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValidationError(f"Input is not valid JSON: {exc}") from exc
    return value


def _files_digest(paths: Iterable[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(set(paths), key=str):
        digest.update(str(path).encode("utf-8"))
        try:
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise ValidationError(f"Unable to hash history source: {path}") from exc
    return digest.hexdigest()


def _safe_metadata(value: str | None) -> str | None:
    if not value:
        return None
    try:
        ensure_no_secret_material(value)
    except ValidationError:
        return None
    return value


def _assign_batches(
    items: list[tuple[dict[str, Any], int]],
    *,
    prefix: str,
    max_conversations: int,
    max_semantic_bytes: int,
) -> list[InventoryItem]:
    output: list[InventoryItem] = []
    batch_number = 0
    batch_count = 0
    batch_bytes = 0
    for raw, semantic_bytes in sorted(items, key=lambda item: (item[0]["started_at"], item[0]["source_key"])):
        if batch_count == 0 or batch_count >= max_conversations or batch_bytes + semantic_bytes > max_semantic_bytes:
            batch_number += 1
            batch_count = 0
            batch_bytes = 0
        raw["batch_id"] = f"{prefix}{batch_number:04d}"
        output.append(InventoryItem(SourceConversationInput.model_validate(raw), semantic_bytes))
        batch_count += 1
        batch_bytes += semantic_bytes
    return output


def _codex_items(codex_home: Path) -> tuple[list[tuple[dict[str, Any], int]], list[dict[str, str]]]:
    inventory = inventory_codex_history(codex_home / "sessions", codex_home / "archived_sessions")
    items: list[tuple[dict[str, Any], int]] = []
    for conversation in inventory.conversations:
        if not conversation.started_at:
            continue
        semantic_bytes = sum(
            len(item.text.encode("utf-8"))
            for item in iter_semantic_items(conversation)
            if isinstance(item, CodexMessage)
        )
        items.append(
            (
                {
                    "source_key": conversation.source_key,
                    "harness": "codex",
                    "conversation_id": conversation.session_id,
                    "source_path": str(conversation.path),
                    "started_at": conversation.started_at,
                    "updated_at": None,
                    "project_locator": _safe_metadata(conversation.cwd),
                    "title": None,
                    "content_digest": _files_digest((conversation.path, *conversation.child_paths)),
                    "parser_version": "codex-v1",
                    "batch_id": "pending",
                    "compressed": conversation.compressed,
                    "archived": conversation.archived,
                },
                semantic_bytes,
            )
        )
    issues = [{"path": str(issue.path), "reason": issue.reason} for issue in inventory.issues]
    return items, issues


def _kiro_items(kiro_home: Path) -> list[tuple[dict[str, Any], int]]:
    items: list[tuple[dict[str, Any], int]] = []
    for conversation in inventory_kiro_sessions(kiro_home):
        if not conversation.created_at:
            continue
        extraction = extract_semantic_messages(conversation)
        semantic_bytes = sum(len(message.text.encode("utf-8")) for message in extraction.messages)
        items.append(
            (
                {
                    "source_key": conversation.source_key,
                    "harness": "kiro",
                    "conversation_id": conversation.conversation_id,
                    "source_path": str(conversation.messages_path),
                    "started_at": conversation.created_at,
                    "updated_at": conversation.updated_at,
                    "project_locator": _safe_metadata(conversation.project_locator),
                    "title": _safe_metadata(conversation.title),
                    "content_digest": _files_digest((conversation.metadata_path, conversation.messages_path)),
                    "parser_version": "kiro-v1",
                    "batch_id": "pending",
                    "compressed": False,
                    "archived": False,
                },
                semantic_bytes,
            )
        )
    return items


@backfill_app.command("inventory")
def inventory_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    source: str = typer.Option("all", "--source", help="all, codex, or kiro."),
    codex_home: Path = typer.Option(Path.home() / ".codex", "--codex-home"),
    kiro_home: Path = typer.Option(Path.home() / ".kiro", "--kiro-home"),
    max_conversations: int = typer.Option(25, "--max-conversations", min=1, max=100),
    max_semantic_bytes: int = typer.Option(2 * 1024 * 1024, "--max-semantic-bytes", min=1024),
) -> None:
    """Inventory and batch conversations without persisting message text."""

    def operation() -> dict[str, Any]:
        if source not in {"all", "codex", "kiro"}:
            raise ValidationError("Source must be all, codex, or kiro")
        staged: list[InventoryItem] = []
        issues: list[dict[str, str]] = []
        if source in {"all", "codex"}:
            codex, issues = _codex_items(codex_home.expanduser().resolve())
            staged.extend(
                _assign_batches(
                    codex,
                    prefix="C",
                    max_conversations=max_conversations,
                    max_semantic_bytes=max_semantic_bytes,
                )
            )
        if source in {"all", "kiro"}:
            staged.extend(
                _assign_batches(
                    _kiro_items(kiro_home.expanduser().resolve()),
                    prefix="K",
                    max_conversations=max_conversations,
                    max_semantic_bytes=max_semantic_bytes,
                )
            )
        with BackfillStore(staging.expanduser().resolve()) as store:
            for item in staged:
                store.upsert_source(item.source)
            counts = store.counts()
            batches = store.list_batches()
        return {
            "result": "inventoried",
            "conversations": len(staged),
            "semantic_bytes": sum(item.semantic_bytes for item in staged),
            "issues": issues,
            "batches": len(batches),
            "counts": counts,
        }

    _write_json(_execute(operation))


@backfill_app.command("batches")
def batches_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
) -> None:
    """List bounded extraction batches."""

    def operation() -> dict[str, Any]:
        with BackfillStore(staging.expanduser().resolve()) as store:
            return {"batches": store.list_batches()}

    _write_json(_execute(operation))


@backfill_app.command("sources")
def sources_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    batch_id: str | None = typer.Option(None, "--batch"),
    status: str | None = typer.Option(None, "--status"),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
    offset: int = typer.Option(0, "--offset", min=0),
) -> None:
    """List conversation metadata without message content."""

    def operation() -> dict[str, Any]:
        with BackfillStore(staging.expanduser().resolve()) as store:
            sources = store.list_sources(batch_id=batch_id, status=status, limit=limit, offset=offset)
        return {"count": len(sources), "sources": sources}

    _write_json(_execute(operation))


def _chunk_messages(messages: list[dict[str, Any]], max_chars: int) -> list[list[dict[str, Any]]]:
    fragments: list[dict[str, Any]] = []
    for message in messages:
        text = message["text"]
        if len(text) <= max_chars:
            fragments.append(message)
            continue
        count = (len(text) + max_chars - 1) // max_chars
        for index in range(count):
            fragments.append(
                {
                    **message,
                    "text": text[index * max_chars : (index + 1) * max_chars],
                    "fragment_index": index,
                    "fragment_count": count,
                }
            )
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for fragment in fragments:
        length = len(fragment["text"])
        if current and size + length > max_chars:
            chunks.append(current)
            current = []
            size = 0
        current.append(fragment)
        size += length
    if current:
        chunks.append(current)
    return chunks


@backfill_app.command("extract")
def extract_command(
    source_key: str = typer.Argument(...),
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    chunk: int = typer.Option(0, "--chunk", min=0),
    max_chars: int = typer.Option(50_000, "--max-chars", min=1000, max=200_000),
    codex_home: Path = typer.Option(Path.home() / ".codex", "--codex-home"),
) -> None:
    """Print one safely filtered, bounded semantic chunk for agent analysis."""

    def operation() -> dict[str, Any]:
        with BackfillStore(staging.expanduser().resolve()) as store:
            source = store.get_source(source_key)
        messages: list[dict[str, Any]] = []
        skipped: dict[str, int] = {}
        if source["harness"] == "codex":
            inventory = inventory_codex_history(
                codex_home.expanduser().resolve() / "sessions",
                codex_home.expanduser().resolve() / "archived_sessions",
            )
            conversation = next((item for item in inventory.conversations if item.source_key == source_key), None)
            if not isinstance(conversation, CodexConversation):
                raise ValidationError(f"Codex conversation is no longer available: {source_key}")
            for item in iter_semantic_items(conversation):
                if isinstance(item, CodexMessage):
                    messages.append(
                        {
                            "role": item.role,
                            "text": item.text,
                            "message_digest": hashlib.sha256(item.text.encode("utf-8")).hexdigest(),
                            "message_index": item.ordinal,
                            "occurred_at": item.occurred_at,
                            "source_event": item.source_event,
                        }
                    )
                else:
                    skipped[item.reason] = skipped.get(item.reason, 0) + 1
        else:
            messages_path = Path(source["source_path"])
            is_cli = messages_path.parent.name == "cli"
            conversation = KiroConversation(
                source_key=source_key,
                conversation_id=source["conversation_id"],
                harness="kiro-cli" if is_cli else "kiro-ide",
                metadata_path=messages_path.with_suffix(".json") if is_cli else messages_path.parent / "session.json",
                messages_path=messages_path,
                created_at=source["started_at"],
                updated_at=source["updated_at"],
                project_locator=source["project_locator"],
                title=source["title"],
            )
            extraction = extract_semantic_messages(conversation)
            for item in extraction.messages:
                assert isinstance(item, KiroMessage)
                messages.append(
                    {
                        "role": item.role,
                        "text": item.text,
                        "message_digest": hashlib.sha256(item.text.encode("utf-8")).hexdigest(),
                        "message_index": item.event_index,
                        "occurred_at": item.occurred_at,
                        "fragment_index": item.fragment_index,
                        "fragment_count": item.fragment_count,
                    }
                )
            for item in extraction.skipped:
                skipped[item.reason] = skipped.get(item.reason, 0) + 1
        chunks = _chunk_messages(messages, max_chars)
        if chunk >= len(chunks):
            raise ValidationError(f"Chunk {chunk} is out of range; conversation has {len(chunks)} chunk(s)")
        return {
            "source": {
                key: source[key]
                for key in (
                    "source_key",
                    "harness",
                    "conversation_id",
                    "started_at",
                    "updated_at",
                    "project_locator",
                    "title",
                )
            },
            "chunk": chunk,
            "chunk_count": len(chunks),
            "messages": chunks[chunk],
            "skipped": skipped,
        }

    _write_json(_execute(operation))


@backfill_app.command("add-candidate")
def add_candidate_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
) -> None:
    """Validate and stage one conversation-scoped record candidate."""

    def operation() -> dict[str, Any]:
        candidate = CandidateInput.model_validate(_read_object(input_source))
        with BackfillStore(staging.expanduser().resolve()) as store:
            candidate_id = store.add_candidate(candidate)
        return {"result": "staged", "candidate_id": candidate_id}

    _write_json(_execute(operation))


@backfill_app.command("assign-parents")
def assign_parents_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    input_source: str = typer.Option(..., "--input", help="JSON object or array file, or '-' for stdin."),
    preserve_reviewed_plan: bool = typer.Option(
        False,
        "--preserve-reviewed-plan",
        help="Retain existing decisions for deterministic revalidation after rebuilding.",
    ),
) -> None:
    """Assign reviewed parent candidates without rewriting candidate content."""

    def operation() -> dict[str, Any]:
        raw = _read_json(input_source)
        values = raw if isinstance(raw, list) else [raw]
        if not values or not all(isinstance(value, dict) for value in values):
            raise ValidationError("Parent assignments must be an object or non-empty array")
        assignments = [CandidateParentAssignmentInput.model_validate(value) for value in values]
        with BackfillStore(staging.expanduser().resolve()) as store:
            store.assign_candidate_parents(
                assignments,
                preserve_reviewed_plan=preserve_reviewed_plan,
            )
        return {
            "result": "parents_assigned",
            "count": len(assignments),
            "child_candidate_ids": [item.child_candidate_id for item in assignments],
        }

    _write_json(_execute(operation))


@backfill_app.command("no-material")
def no_material_command(
    source_key: str = typer.Argument(...),
    reason: str = typer.Option(..., "--reason"),
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
) -> None:
    """Mark one fully reviewed conversation as having no material record."""

    def operation() -> dict[str, Any]:
        with BackfillStore(staging.expanduser().resolve()) as store:
            store.record_no_material(source_key, reason)
        return {"result": "no_material", "source_key": source_key, "reason": reason}

    _write_json(_execute(operation))


@backfill_app.command("status")
def status_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
) -> None:
    """Report bounded staging counts and batch progress."""

    def operation() -> dict[str, Any]:
        with BackfillStore(staging.expanduser().resolve()) as store:
            return {"counts": store.counts(), "batches": store.list_batches()}

    _write_json(_execute(operation))


@backfill_app.command("build-proposals")
def build_proposals_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    revalidate_reviews: bool = typer.Option(
        False,
        "--revalidate-reviews",
        help="Rebuild and retain only decisions whose deterministic group is unchanged.",
    ),
) -> None:
    """Build deterministic deduplication proposals for review."""

    def operation() -> dict[str, Any]:
        with BackfillStore(staging.expanduser().resolve()) as store:
            proposals = store.build_dedup_proposals(revalidate_reviews=revalidate_reviews)
        return {"result": "proposals_built", **proposals}

    _write_json(_execute(operation))


@backfill_app.command("review")
def review_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    limit: int = typer.Option(10, "--limit", min=1, max=10),
    offset: int = typer.Option(0, "--offset", min=0),
    include_all: bool = typer.Option(
        False,
        "--all",
        help="Include resolved and automatically handled proposals.",
    ),
    kind: str | None = typer.Option(None, "--kind", help="Restrict results to one proposal kind."),
    output_format: str = typer.Option("compact", "--format", help="compact or full."),
) -> None:
    """List a bounded page of uncertain, unresolved proposals by default."""

    def operation() -> dict[str, Any]:
        if output_format not in {"compact", "full"}:
            raise ValidationError("Review format must be 'compact' or 'full'")
        with BackfillStore(staging.expanduser().resolve()) as store:
            rows = store.list_review_rows(
                limit=limit,
                offset=offset,
                unresolved_only=not include_all,
                proposal_kind=kind,
            )
        if output_format == "compact":
            rows = [
                {
                    key: value
                    for key, value in row.items()
                    if key not in {"signals"}
                }
                | {
                    "members": [
                        {
                            key: value
                            for key, value in member.items()
                            if key != "content_fingerprint"
                        }
                        for member in row["members"]
                    ]
                }
                for row in rows
            ]
        return {"contract_version": 1, "format": output_format, "count": len(rows), "rows": rows}

    _write_json(_execute(operation))


@backfill_app.command("decide")
def decide_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    input_source: str = typer.Option(..., "--input", help="JSON object file, or '-' for stdin."),
) -> None:
    """Atomically record one reviewed decision or a JSON array of decisions."""

    def operation() -> dict[str, Any]:
        raw = _read_json(input_source)
        values = raw if isinstance(raw, list) else [raw]
        if not values or not all(isinstance(value, dict) for value in values):
            raise ValidationError("Decision input must be an object or a non-empty array of objects")
        decisions = [ReviewDecisionInput.model_validate(value) for value in values]
        with BackfillStore(staging.expanduser().resolve()) as store:
            store.record_reviews(decisions)
        result: dict[str, Any] = {
            "result": "decisions_recorded",
            "count": len(decisions),
            "group_ids": [decision.group_id for decision in decisions],
        }
        if len(decisions) == 1:
            result["group_id"] = decisions[0].group_id
        return result

    _write_json(_execute(operation))


@backfill_app.command("plan-status")
def plan_status_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
) -> None:
    """Report whether the reviewed backfill plan is ready to freeze."""

    def operation() -> dict[str, Any]:
        with BackfillStore(staging.expanduser().resolve()) as store:
            return store.proposal_status()

    _write_json(_execute(operation))


@backfill_app.command("freeze")
def freeze_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
) -> None:
    """Freeze the fully reviewed plan and return its digest."""

    def operation() -> dict[str, Any]:
        with BackfillStore(staging.expanduser().resolve()) as store:
            plan_digest = store.freeze_plan()
        return {"result": "frozen", "plan_digest": plan_digest}

    _write_json(_execute(operation))


@backfill_app.command("import")
def import_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    approved_plan_digest: str = typer.Option(
        ...,
        "--approved-plan-digest",
        help="Exact frozen plan digest explicitly approved for import.",
    ),
    database: Path | None = typer.Option(None, "--database", envvar="AGENT_WORKLOG_DATABASE"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Atomically and idempotently import one explicitly approved frozen plan."""

    def operation() -> dict[str, Any]:
        database_path = database.expanduser().resolve() if database else resolve_paths().database
        return import_frozen_plan(
            staging.expanduser().resolve(),
            database_path,
            approved_plan_digest=approved_plan_digest,
            agent=agent,
            session_id=session_id,
        )

    _write_json(_execute(operation))


@backfill_app.command("snapshot-existing")
def snapshot_existing_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    database: Path | None = typer.Option(None, "--database", envvar="AGENT_WORKLOG_DATABASE"),
    preserve_reviewed_plan: bool = typer.Option(
        False,
        "--preserve-reviewed-plan",
        help="Refresh the snapshot while retaining reviewed proposals for later revalidation.",
    ),
) -> None:
    """Fingerprint every existing canonical record for later matching."""

    def operation() -> dict[str, Any]:
        database_path = database.expanduser().resolve() if database else resolve_paths().database
        connection = connect(database_path)
        try:
            repository = SQLiteRepository(connection)
            existing, max_containment_depth = collect_existing_records(repository)
        finally:
            connection.close()
        with BackfillStore(staging.expanduser().resolve()) as store:
            store.replace_existing_records(
                existing,
                preserve_reviewed_plan=preserve_reviewed_plan,
                max_containment_depth=max_containment_depth,
            )
            snapshot = store.canonical_snapshot_status()
        return {"result": "snapshotted", "records": len(existing), "snapshot": snapshot}

    _write_json(_execute(operation))


@backfill_app.command("discover-projects")
def discover_projects_command(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    database: Path | None = typer.Option(None, "--database", envvar="AGENT_WORKLOG_DATABASE"),
    limit: int = typer.Option(25, "--limit", min=1, max=100),
    offset: int = typer.Option(0, "--offset", min=0),
) -> None:
    """Match historical project hints or emit review-only registration proposals."""

    def operation() -> dict[str, Any]:
        paths = resolve_paths(database=str(database) if database else None)
        connection = connect(paths.database)
        try:
            repository = SQLiteRepository(connection)
            with BackfillStore(staging.expanduser().resolve()) as store:
                result = discover_project_clusters(
                    store,
                    repository,
                    device_id=load_or_create_device_id(paths),
                    limit=limit,
                    offset=offset,
                )
        finally:
            connection.close()
        return {"result": "project_discovery", **result}

    _write_json(_execute(operation))
