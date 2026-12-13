"""Backfill staging and confirmed import CLI adapters."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable

import typer

from ..backfill import (
    BackfillStore,
    CandidateInput,
    CandidateParentAssignmentInput,
    ReviewDecisionInput,
)
from ..backfill_inventory import assign_batches, codex_items, kiro_items
from ..backfill_import import import_ready_plan
from ..backfill_snapshot import collect_existing_records
from ..confirmation import ActionPreview, require_confirmation
from ..errors import ValidationError
from ..history.codex import (
    CodexConversation,
    SemanticMessage as CodexMessage,
    inventory_codex_history,
    iter_semantic_items,
)
from ..history.kiro import (
    KiroConversation,
    SemanticMessage as KiroMessage,
    extract_semantic_messages,
)
from ..project_discovery import discover_project_clusters
from ..public_api import (
    decode_cursor,
    page_envelope,
    selector_fingerprint,
)
from .common import (
    bounded_limit,
    cursor_offset,
    next_offset_cursor,
    read_json,
    read_object,
    run,
    runtime,
)


def _fingerprint(operation: str, value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            {"operation": operation, "request": value},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()


def _staging_mutation(
    staging: Path,
    *,
    operation: str,
    idempotency_key: str,
    intent: Any,
    mutate: Callable[[BackfillStore], dict[str, Any]],
) -> dict[str, Any]:
    fingerprint = _fingerprint(operation, intent)
    with BackfillStore(staging) as store:
        with store.transaction():
            replay = store.idempotent_response(idempotency_key, fingerprint)
            if replay is not None:
                return {**replay, "idempotency_replayed": True}
            result = {**mutate(store), "idempotency_replayed": False}
            store.save_idempotent_response(idempotency_key, fingerprint, result)
            return result


def inventory(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    source: str = typer.Option("all", "--source"),
    codex_home: Path = typer.Option(Path.home() / ".codex", "--codex-home"),
    kiro_home: Path = typer.Option(Path.home() / ".kiro", "--kiro-home"),
    batch_size: int = typer.Option(25, "--batch-size", min=1),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
) -> None:
    def work() -> dict[str, Any]:
        if source not in {"all", "codex", "kiro"}:
            raise ValidationError("source must be all, codex, or kiro")
        staged = []
        issues: list[dict[str, str]] = []
        if source in {"all", "codex"}:
            codex, issues = codex_items(codex_home.expanduser().resolve())
            staged.extend(
                assign_batches(
                    codex,
                    prefix="C",
                    max_conversations=batch_size,
                    max_semantic_bytes=2**63 - 1,
                )
            )
        if source in {"all", "kiro"}:
            staged.extend(
                assign_batches(
                    kiro_items(kiro_home.expanduser().resolve()),
                    prefix="K",
                    max_conversations=batch_size,
                    max_semantic_bytes=2**63 - 1,
                )
            )

        def mutate(store: BackfillStore) -> dict[str, Any]:
            for item in staged:
                store.upsert_source(item.source)
            return {
                "result": "inventoried",
                "conversations": len(staged),
                "issues": issues,
                "counts": store.counts(),
            }

        intent = {
            "source": source,
            "batch_size": batch_size,
            "sources": [item.source.content_digest for item in staged],
        }
        return _staging_mutation(
            staging.expanduser().resolve(),
            operation="backfill.inventory",
            idempotency_key=idempotency_key,
            intent=intent,
            mutate=mutate,
        )

    run("backfill.inventory", work)


def batches(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        offset, fingerprint = cursor_offset("backfill.batches", cursor, {})
        with BackfillStore(staging, read_only=True) as store:
            rows = store.list_batches()
        items = rows[offset : offset + effective_limit]
        has_more = offset + len(items) < len(rows)
        return page_envelope(
            items,
            limit=effective_limit,
            next_cursor=next_offset_cursor(
                "backfill.batches",
                offset,
                len(items),
                has_more=has_more,
                fingerprint=fingerprint,
            ),
        )

    run("backfill.batches", work)


def sources(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    batch_id: str | None = typer.Option(None, "--batch"),
    status: str | None = typer.Option(None, "--status"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        selectors = {"batch_id": batch_id, "status": status}
        offset, fingerprint = cursor_offset("backfill.sources", cursor, selectors)
        with BackfillStore(staging, read_only=True) as store:
            rows = store.list_sources(
                batch_id=batch_id,
                status=status,
                limit=effective_limit + 1,
                offset=offset,
            )
        has_more = len(rows) > effective_limit
        items = rows[:effective_limit]
        return page_envelope(
            items,
            limit=effective_limit,
            next_cursor=next_offset_cursor(
                "backfill.sources",
                offset,
                len(items),
                has_more=has_more,
                fingerprint=fingerprint,
            ),
        )

    run("backfill.sources", work)


def _semantic_messages(source: dict[str, Any], codex_home: Path) -> tuple[list[dict[str, Any]], dict[str, int]]:
    source_key = str(source["source_key"])
    messages: list[dict[str, Any]] = []
    skipped: dict[str, int] = {}
    if source["harness"] == "codex":
        inventory = inventory_codex_history(
            codex_home.expanduser().resolve() / "sessions",
            codex_home.expanduser().resolve() / "archived_sessions",
        )
        conversation = next(
            (item for item in inventory.conversations if item.source_key == source_key), None
        )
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
            metadata_path=(
                messages_path.with_suffix(".json")
                if is_cli
                else messages_path.parent / "session.json"
            ),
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
    return messages, skipped


def extract(
    source_key: str = typer.Argument(...),
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
    codex_home: Path = typer.Option(Path.home() / ".codex", "--codex-home"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        fingerprint = selector_fingerprint({"source_key": source_key})
        offset = 0
        if cursor:
            position = decode_cursor("backfill.extract", cursor, fingerprint=fingerprint)
            offset = int(position.get("offset", -1))
            if offset < 0:
                raise ValidationError("Extraction cursor is invalid")
        with BackfillStore(staging, read_only=True) as store:
            source = store.get_source(source_key)
        messages, skipped = _semantic_messages(source, codex_home)
        items = messages[offset : offset + effective_limit]
        has_more = offset + len(items) < len(messages)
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
            "window": page_envelope(
                items,
                limit=effective_limit,
                next_cursor=next_offset_cursor(
                    "backfill.extract",
                    offset,
                    len(items),
                    has_more=has_more,
                    fingerprint=fingerprint,
                ),
            ),
            "skipped": skipped,
        }

    run("backfill.extract", work)


def add_candidate(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
) -> None:
    def work() -> dict[str, Any]:
        raw = read_object(input_source)
        candidate = CandidateInput.model_validate(raw)
        return _staging_mutation(
            staging,
            operation="backfill.add-candidate",
            idempotency_key=idempotency_key,
            intent=raw,
            mutate=lambda store: {
                "result": "staged",
                "candidate_id": store.add_candidate(candidate),
            },
        )

    run("backfill.add-candidate", work)


def assign_parents(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
) -> None:
    def work() -> dict[str, Any]:
        raw = read_json(input_source)
        values = raw if isinstance(raw, list) else [raw]
        if not values or not all(isinstance(value, dict) for value in values):
            raise ValidationError("Parent assignments must be an object or non-empty array")
        assignments = [CandidateParentAssignmentInput.model_validate(value) for value in values]

        def mutate(store: BackfillStore) -> dict[str, Any]:
            store.assign_candidate_parents(assignments, preserve_reviewed_plan=False)
            return {
                "result": "parents_assigned",
                "count": len(assignments),
                "child_candidate_ids": [item.child_candidate_id for item in assignments],
            }

        return _staging_mutation(
            staging,
            operation="backfill.assign-parents",
            idempotency_key=idempotency_key,
            intent=values,
            mutate=mutate,
        )

    run("backfill.assign-parents", work)


def no_material(
    source_key: str = typer.Argument(...),
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    reason: str = typer.Option(..., "--reason"),
    reviewer: str = typer.Option(..., "--reviewer"),
    expected_status: str = typer.Option(..., "--expected-status"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
) -> None:
    def mutate(store: BackfillStore) -> dict[str, Any]:
        store.record_no_material(
            source_key,
            reason,
            reviewer=reviewer,
            expected_status=expected_status,
        )
        return {
            "result": "no_material",
            "source_key": source_key,
            "reason": reason,
            "reviewer": reviewer,
        }

    run(
        "backfill.no-material",
        lambda: _staging_mutation(
            staging,
            operation="backfill.no-material",
            idempotency_key=idempotency_key,
            intent={
                "source_key": source_key,
                "reason": reason,
                "reviewer": reviewer,
                "expected_status": expected_status,
            },
            mutate=mutate,
        ),
    )


def status(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
) -> None:
    def work() -> dict[str, Any]:
        with BackfillStore(staging, read_only=True) as store:
            counts = store.counts()
            proposal = store.proposal_status()
            snapshot = store.canonical_snapshot_status()
            plan = store.plan_status()
        if plan["ready"]:
            phase = "ready"
        elif not snapshot["exists"]:
            phase = "candidates"
        elif not proposal["built"]:
            phase = "proposals"
        else:
            phase = "review"
        return {
            "phase": phase,
            "counts": counts,
            "proposal_status": proposal,
            "snapshot_status": snapshot,
            "plan_status": plan,
            "legal_next_operations": plan["next_actions"],
        }

    run("backfill.status", work)


def snapshot_existing(
    ctx: typer.Context,
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
) -> None:
    def work() -> dict[str, Any]:
        repository = runtime(ctx).repository(read_only=True)
        existing, max_depth = collect_existing_records(repository)

        def mutate(store: BackfillStore) -> dict[str, Any]:
            store.replace_existing_records(
                existing,
                preserve_reviewed_plan=False,
                max_containment_depth=max_depth,
            )
            return {
                "result": "snapshotted",
                "records": len(existing),
                "snapshot": store.canonical_snapshot_status(),
            }

        return _staging_mutation(
            staging,
            operation="backfill.snapshot-existing",
            idempotency_key=idempotency_key,
            intent={"records": [item.fingerprint for item in existing], "max_depth": max_depth},
            mutate=mutate,
        )

    run("backfill.snapshot-existing", work)


def discover_projects(
    ctx: typer.Context,
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        offset, _ = cursor_offset("backfill.discover-projects", cursor, {})
        repository = runtime(ctx).repository(read_only=True)

        def mutate(store: BackfillStore) -> dict[str, Any]:
            return discover_project_clusters(
                store,
                repository,
                device_id="unregistered-read-only-device",
                limit=effective_limit,
                offset=offset,
            )

        return _staging_mutation(
            staging,
            operation="backfill.discover-projects",
            idempotency_key=idempotency_key,
            intent={"limit": effective_limit, "offset": offset},
            mutate=mutate,
        )

    run("backfill.discover-projects", work)


def build_proposals(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
) -> None:
    run(
        "backfill.build-proposals",
        lambda: _staging_mutation(
            staging,
            operation="backfill.build-proposals",
            idempotency_key=idempotency_key,
            intent={},
            mutate=lambda store: {
                "result": "proposals_built",
                **store.build_dedup_proposals(revalidate_reviews=False),
            },
        ),
    )


def review(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    kind: str | None = typer.Option(None, "--kind"),
    include_resolved: bool = typer.Option(False, "--include-resolved"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        selectors = {"kind": kind, "include_resolved": include_resolved}
        offset, fingerprint = cursor_offset("backfill.review", cursor, selectors)
        with BackfillStore(staging, read_only=True) as store:
            rows = store.list_review_rows(
                limit=effective_limit + 1,
                offset=offset,
                unresolved_only=not include_resolved,
                proposal_kind=kind,
            )
        has_more = len(rows) > effective_limit
        items = rows[:effective_limit]
        return page_envelope(
            items,
            limit=effective_limit,
            next_cursor=next_offset_cursor(
                "backfill.review",
                offset,
                len(items),
                has_more=has_more,
                fingerprint=fingerprint,
            ),
        )

    run("backfill.review", work)


def decide(
    ctx: typer.Context,
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
) -> None:
    def work() -> dict[str, Any]:
        raw = read_json(input_source)
        values = raw if isinstance(raw, list) else [raw]
        if not values or not all(isinstance(value, dict) for value in values):
            raise ValidationError("Decisions must be an object or non-empty array")
        decisions = [ReviewDecisionInput.model_validate(item) for item in values]
        with BackfillStore(staging, read_only=True) as store:
            proposal_digest = store.proposal_status().get("current_digest")
        require_confirmation(
            runtime(ctx).confirmation_provider,
            ActionPreview(
                action="record backfill review decisions",
                subject=f"{proposal_digest}:{','.join(item.group_id for item in decisions)}",
                consequences=(
                    f"Records {len(decisions)} reviewed reconciliation decision(s).",
                    "Later corrections append decision history rather than erase it.",
                ),
                reason="Human review of the named reconciliation proposals",
            ),
        )

        def mutate(store: BackfillStore) -> dict[str, Any]:
            store.record_reviews(decisions)
            return {
                "result": "decisions_recorded",
                "count": len(decisions),
                "group_ids": [item.group_id for item in decisions],
            }

        return _staging_mutation(
            staging,
            operation="backfill.decide",
            idempotency_key=idempotency_key,
            intent=values,
            mutate=mutate,
        )

    run("backfill.decide", work)


def _plan_status_value(staging: Path) -> dict[str, Any]:
    with BackfillStore(staging, read_only=True) as store:
        return store.plan_status()


def plan_status(
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
) -> None:
    run("backfill.plan-status", lambda: _plan_status_value(staging))


def import_plan(
    ctx: typer.Context,
    staging: Path = typer.Option(..., "--staging", envvar="AGENT_WORKLOG_BACKFILL_DB"),
    plan_digest: str = typer.Option(..., "--plan-digest"),
    reason: str = typer.Option(..., "--reason"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    run(
        "backfill.import",
        lambda: import_ready_plan(
            staging.expanduser().resolve(),
            runtime(ctx).paths.database,
            approved_plan_digest=plan_digest,
            agent=agent,
            session_id=session_id,
            confirmation_provider=runtime(ctx).confirmation_provider,
            reason=reason,
        ),
    )


HANDLERS: dict[str, Callable[..., None]] = {
    "backfill.inventory": inventory,
    "backfill.batches": batches,
    "backfill.sources": sources,
    "backfill.extract": extract,
    "backfill.add-candidate": add_candidate,
    "backfill.assign-parents": assign_parents,
    "backfill.no-material": no_material,
    "backfill.status": status,
    "backfill.snapshot-existing": snapshot_existing,
    "backfill.discover-projects": discover_projects,
    "backfill.build-proposals": build_proposals,
    "backfill.review": review,
    "backfill.decide": decide,
    "backfill.plan-status": plan_status,
    "backfill.import": import_plan,
}
