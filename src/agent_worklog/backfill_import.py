"""Atomic, idempotent importer for one explicitly confirmed ready plan."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

from .backfill import BackfillStore, ImportResultInput
from .backfill_snapshot import collect_existing_records
from .database import connect
from .confirmation import ActionPreview, ConfirmationProvider, require_confirmation
from .errors import ConflictError, ValidationError
from .models import CheckpointInput
from .paths import load_or_create_device_id, resolve_paths
from .repository import SQLiteRepository
from .service import WorklogService, canonical_json, to_utc_text, utc_now
from .settings import load_client_settings


class _UnionFind:
    def __init__(self, members: Iterable[str]) -> None:
        self._parent = {member: member for member in members}

    def find(self, member: str) -> str:
        parent = self._parent[member]
        if parent != member:
            self._parent[member] = self.find(parent)
        return self._parent[member]

    def union(self, left: str, right: str) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root == right_root:
            return
        first, second = sorted((left_root, right_root))
        self._parent[second] = first


def import_ready_plan(
    staging: Path,
    database: Path,
    *,
    approved_plan_digest: str,
    agent: str | None,
    session_id: str | None,
    confirmation_provider: ConfirmationProvider,
    reason: str,
) -> dict[str, Any]:
    """Import one exact ready plan with one atomic canonical transaction."""

    if staging.resolve() == database.resolve():
        raise ValidationError("Backfill staging and live Worklog databases must be separate")
    with BackfillStore(staging, read_only=True) as store:
        plan = store.ready_plan(approved_plan_digest)
    require_confirmation(
        confirmation_provider,
        ActionPreview(
            action="import backfill plan",
            subject=approved_plan_digest,
            consequences=(
                f"Imports {len(plan['candidates'])} staged candidate(s) into canonical storage.",
                "The canonical import is all-or-nothing and journalled.",
                "Any changed staging content invalidates this confirmation.",
            ),
            reason=reason,
        ),
    )
    with BackfillStore(staging, read_only=True) as store:
        plan = store.ready_plan(approved_plan_digest)

    connection = connect(database)
    repository = SQLiteRepository(connection)
    completion_key = f"backfill-plan:{approved_plan_digest}"
    try:
        completed = repository.get_idempotent_response(
            completion_key, approved_plan_digest
        )
        if completed is None:
            current_records, current_max_depth = collect_existing_records(repository)
            _validate_canonical_snapshot(plan, current_records, current_max_depth)
            paths = resolve_paths(database=str(database))
            settings = load_client_settings(paths.config_file)
            service = WorklogService(
                repository,
                device_id=load_or_create_device_id(paths),
                timezone_name=settings.default_timezone,
                default_tree_depth=settings.default_tree_depth,
                max_tree_nodes=settings.max_tree_nodes,
            )
            connection.execute("BEGIN IMMEDIATE")
            try:
                results = _execute_plan(
                    plan,
                    approved_plan_digest,
                    service,
                    agent=agent,
                    session_id=session_id,
                )
                completed = {
                    "plan_digest": approved_plan_digest,
                    "results": [result.model_dump(mode="json") for result in results],
                }
                repository.save_idempotent_response(
                    completion_key, completed, utc_now(), approved_plan_digest
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            resumed = False
        else:
            if completed.get("plan_digest") != approved_plan_digest:
                raise ConflictError("Backfill completion key belongs to a different plan")
            results = [ImportResultInput.model_validate(item) for item in completed["results"]]
            resumed = True
    finally:
        connection.close()

    with BackfillStore(staging) as store:
        store.record_import_results(results)
    counts: dict[str, int] = defaultdict(int)
    for result in results:
        counts[result.status] += 1
    return {
        "result": "already_imported" if resumed else "imported",
        "plan_digest": approved_plan_digest,
        "resumed": resumed,
        "result_count": len(results),
        "status_counts": dict(sorted(counts.items())),
    }

def _validate_canonical_snapshot(
    plan: dict[str, Any],
    current_records: list[Any],
    current_max_depth: int,
) -> None:
    planned_depth = int(plan["snapshot"]["target_max_containment_depth"])
    if current_max_depth != planned_depth:
        raise ConflictError("Live containment settings changed after the reviewed snapshot")
    planned = {str(item["record_id"]): item for item in plan["canonical"]}
    current = {item.record_id: item for item in current_records}
    if set(planned) != set(current):
        raise ConflictError("Live records changed after the reviewed canonical snapshot")
    fields = (
        "record_type",
        "title",
        "summary",
        "project_id",
        "workstream_id",
        "type_status",
        "fingerprint",
        "content_fingerprint",
        "parent_record_id",
    )
    for record_id, expected in planned.items():
        observed = current[record_id].model_dump(mode="json", exclude_none=False)
        if any(observed[field] != expected[field] for field in fields):
            raise ConflictError(
                f"Live record changed after the reviewed canonical snapshot: {record_id}"
            )
        if to_utc_text(observed["started_at"]) != to_utc_text(expected["started_at"]):
            raise ConflictError(
                f"Live record timing changed after the reviewed canonical snapshot: {record_id}"
            )


def _execute_plan(
    plan: dict[str, Any],
    plan_digest: str,
    service: WorklogService,
    *,
    agent: str | None,
    session_id: str | None,
) -> list[ImportResultInput]:
    candidates: dict[str, dict[str, Any]] = {}
    for row in plan["candidates"]:
        candidates[str(row["candidate_id"])] = {
            **row,
            "checkpoint": CheckpointInput.model_validate(json.loads(row["checkpoint_json"])),
        }
    union = _UnionFind(candidates)
    members: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for member in plan["members"]:
        members[str(member["group_id"])].append(
            (str(member["member_kind"]), str(member["member_id"]))
        )
    reviews = {str(item["group_id"]): str(item["action"]) for item in plan["reviews"]}
    groups = {str(item["group_id"]): item for item in plan["groups"]}
    skipped: set[str] = set()
    candidate_anchors: dict[str, str] = {}

    for group_id, group in sorted(groups.items()):
        if group["proposal_kind"] not in {"exact_duplicate", "semantic_duplicate"}:
            continue
        action = (
            str(group["proposed_action"])
            if not group["requires_review"]
            else reviews.get(group_id)
        )
        if action is None or action == "needs_more":
            raise ConflictError(f"Reviewed duplicate proposal is unresolved: {group_id}")
        candidate_ids = sorted(
            member_id for kind, member_id in members[group_id] if kind == "candidate"
        )
        canonical_ids = sorted(
            member_id for kind, member_id in members[group_id] if kind == "canonical"
        )
        if action in {"attach_existing", "collapse_create"}:
            for candidate_id in candidate_ids[1:]:
                union.union(candidate_ids[0], candidate_id)
        if action == "attach_existing":
            if len(canonical_ids) != 1:
                raise ConflictError(
                    f"attach_existing requires exactly one canonical target: {group_id}"
                )
            for candidate_id in candidate_ids:
                candidate_anchors[candidate_id] = canonical_ids[0]
        elif action == "skip":
            skipped.update(candidate_ids)
        elif action not in {"collapse_create", "create_separately"}:
            raise ValidationError(f"Unsupported duplicate import action {action!r}: {group_id}")

    components: dict[str, list[str]] = defaultdict(list)
    for candidate_id in candidates:
        components[union.find(candidate_id)].append(candidate_id)
    component_anchors: dict[str, str] = {}
    skipped_components: set[str] = set()
    for component_id, candidate_ids in components.items():
        anchors = {candidate_anchors[item] for item in candidate_ids if item in candidate_anchors}
        if len(anchors) > 1:
            raise ConflictError("A collapsed candidate component has several canonical targets")
        if anchors:
            component_anchors[component_id] = next(iter(anchors))
        skipped_members = set(candidate_ids) & skipped
        if skipped_members:
            if skipped_members != set(candidate_ids):
                raise ConflictError("A candidate is both skipped and retained by reviewed duplicate actions")
            skipped_components.add(component_id)

    parent_targets: dict[str, tuple[str, str]] = {}
    relationship_groups: list[tuple[str, dict[str, Any], str]] = []
    for group_id, group in sorted(groups.items()):
        if group["proposal_kind"] not in {"hierarchy", "continuation"}:
            continue
        action = reviews.get(group_id)
        if action is None or action == "needs_more":
            raise ConflictError(f"Reviewed relationship proposal is unresolved: {group_id}")
        relationship_groups.append((group_id, group, action))
        if group["proposal_kind"] != "hierarchy" or action != "relate":
            continue
        if group["source_member_kind"] != "candidate":
            raise ValidationError(f"Hierarchy source must be a candidate: {group_id}")
        child_id = str(group["source_member_id"])
        child_component = union.find(child_id)
        target = (str(group["target_member_kind"]), str(group["target_member_id"]))
        existing = parent_targets.get(child_component)
        if existing and existing != target:
            raise ConflictError("A candidate component has several reviewed containment parents")
        parent_targets[child_component] = target

    record_by_candidate: dict[str, str] = {}
    for component_id, anchor in component_anchors.items():
        for candidate_id in components[component_id]:
            record_by_candidate[candidate_id] = anchor

    pending_components = {
        component_id
        for component_id in components
        if component_id not in skipped_components and component_id not in component_anchors
    }
    checkpoint_responses: dict[str, dict[str, Any]] = {}
    while pending_components:
        progressed = False
        for component_id in sorted(pending_components):
            parent_target = parent_targets.get(component_id)
            parent_record_id = _resolve_member_record(parent_target, record_by_candidate) if parent_target else None
            if parent_target and parent_record_id is None:
                continue
            candidate_ids = sorted(components[component_id])
            representative = sorted(
                candidate_ids,
                key=lambda item: (-float(candidates[item]["confidence"]), item),
            )[0]
            checkpoint = _collapsed_checkpoint(
                [candidates[item]["checkpoint"] for item in candidate_ids],
                representative_index=candidate_ids.index(representative),
                parent_record_id=parent_record_id,
            )
            idempotency_key = f"backfill:{plan_digest}:component:{component_id}"
            response = service.checkpoint(
                checkpoint,
                idempotency_key=idempotency_key,
                agent=agent,
                session_id=session_id,
            )
            record_id = str(response["record"]["id"])
            checkpoint_responses[component_id] = response
            for candidate_id in candidate_ids:
                record_by_candidate[candidate_id] = record_id
            pending_components.remove(component_id)
            progressed = True
            break
        if not progressed:
            raise ConflictError("Reviewed containment dependencies contain a cycle or skipped parent")

    results: list[ImportResultInput] = []
    for component_id, candidate_ids in sorted(components.items()):
        if component_id in skipped_components:
            for candidate_id in sorted(candidate_ids):
                results.append(_import_result(plan_digest, "candidate", candidate_id, "skipped"))
            continue
        record_id = record_by_candidate[sorted(candidate_ids)[0]]
        response = checkpoint_responses.get(component_id, {"record_id": record_id})
        status = "updated" if component_id in component_anchors else "created"
        for candidate_id in sorted(candidate_ids):
            results.append(
                _import_result(
                    plan_digest,
                    "candidate",
                    candidate_id,
                    status,
                    record_id=record_id,
                    response=response,
                )
            )

    for group_id, group in sorted(groups.items()):
        if group["proposal_kind"] in {"exact_duplicate", "semantic_duplicate"}:
            candidate_ids = [member_id for kind, member_id in members[group_id] if kind == "candidate"]
            mapped = [record_by_candidate[item] for item in candidate_ids if item in record_by_candidate]
            results.append(
                _import_result(
                    plan_digest,
                    "group",
                    group_id,
                    "updated" if mapped else "skipped",
                    record_id=mapped[0] if mapped else None,
                    response={"action": reviews.get(group_id) or group["proposed_action"]},
                )
            )

    for group_id, group, action in relationship_groups:
        if action != "relate":
            results.append(_import_result(plan_digest, "group", group_id, "skipped"))
            continue
        source = _resolve_member_record(
            (str(group["source_member_kind"]), str(group["source_member_id"])),
            record_by_candidate,
        )
        target = _resolve_member_record(
            (str(group["target_member_kind"]), str(group["target_member_id"])),
            record_by_candidate,
        )
        if source is None or target is None:
            results.append(_import_result(plan_digest, "group", group_id, "skipped"))
            continue
        if source == target:
            raise ConflictError(f"Reviewed relationship collapses to a self-reference: {group_id}")
        if group["proposal_kind"] == "hierarchy":
            response = {"relationship": "part-of", "applied_during_create": True}
        else:
            response = service.checkpoint(
                CheckpointInput(
                    action="update",
                    record_id=source,
                    expected_revision=service.current_record_revision(source),
                    relationships=[
                        {
                            "relationship": group["relationship"],
                            "target_record_id": target,
                        }
                    ],
                ),
                idempotency_key=f"backfill:{plan_digest}:group:{group_id}",
                agent=agent,
                session_id=session_id,
            )
        results.append(
            _import_result(
                plan_digest,
                "group",
                group_id,
                "updated",
                record_id=source,
                response=response,
            )
        )
    return results


def _collapsed_checkpoint(
    checkpoints: list[CheckpointInput],
    *,
    representative_index: int,
    parent_record_id: str | None,
) -> CheckpointInput:
    representative = checkpoints[representative_index]
    events = _unique_items(item for checkpoint in checkpoints for item in checkpoint.events)
    links = _unique_items(item for checkpoint in checkpoints for item in checkpoint.links)
    facets = sorted({item for checkpoint in checkpoints for item in checkpoint.facets or []}) or None
    aliases = sorted({item for checkpoint in checkpoints for item in checkpoint.aliases or []}) or None
    return representative.model_copy(
        update={
            "parent_record_id": parent_record_id,
            "events": events,
            "links": links,
            "facets": facets,
            "aliases": aliases,
        }
    )


def _unique_items(items: Iterable[Any]) -> list[Any]:
    output: list[Any] = []
    seen: set[str] = set()
    for item in items:
        key = canonical_json(item.model_dump(mode="json", by_alias=True, exclude_none=True))
        if key not in seen:
            seen.add(key)
            output.append(item)
    return output


def _resolve_member_record(
    member: tuple[str, str] | None,
    record_by_candidate: dict[str, str],
) -> str | None:
    if member is None:
        return None
    kind, member_id = member
    if kind == "canonical":
        return member_id
    if kind == "candidate":
        return record_by_candidate.get(member_id)
    raise ValidationError(f"Unknown backfill member kind: {kind}")


def _import_result(
    plan_digest: str,
    kind: str,
    item_id: str,
    status: str,
    *,
    record_id: str | None = None,
    response: dict[str, Any] | None = None,
) -> ImportResultInput:
    response_digest = None
    if response is not None:
        response_digest = hashlib.sha256(canonical_json(response).encode("utf-8")).hexdigest()
    return ImportResultInput(
        import_key=f"plan:{plan_digest}:{kind}:{item_id}",
        plan_digest=plan_digest,
        candidate_or_group_id=item_id,
        status=status,
        record_id=record_id,
        response_digest=response_digest,
    )
