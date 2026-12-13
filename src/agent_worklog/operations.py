"""Canonical Target V3 operation inventory.

Routing, help, capabilities, contract lookup, effects, bounds, and guidance
availability all consume this manifest. Operation IDs are dot-joined CLI paths.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from .errors import ValidationError


Effect = Literal["SF", "CR", "SR", "ER", "SW", "CW", "EFW"]
RetryGuard = Literal["none", "idempotency-key", "replacement-digest", "plan-digest"]


@dataclass(frozen=True)
class OperationSpec:
    operation_id: str
    effects: tuple[Effect, ...]
    cardinality: str
    summary: str
    bounded: bool = False
    guidance: bool = True
    contract: bool = True
    input_format: str = "options"
    retry_guard: RetryGuard = "none"

    @property
    def path(self) -> tuple[str, ...]:
        return tuple(self.operation_id.split("."))

    def public_dict(self) -> dict[str, object]:
        value = asdict(self)
        value["path"] = list(self.path)
        return value


def _op(
    operation_id: str,
    effects: tuple[Effect, ...],
    cardinality: str,
    summary: str,
    *,
    bounded: bool = False,
    input_format: str = "options",
    retry_guard: RetryGuard | None = None,
) -> OperationSpec:
    if retry_guard is None:
        if any(effect in {"CW", "SW"} for effect in effects):
            retry_guard = "idempotency-key"
        elif "EFW" in effects:
            retry_guard = "replacement-digest"
        else:
            retry_guard = "none"
    return OperationSpec(
        operation_id,
        effects,
        cardinality,
        summary,
        bounded,
        True,
        True,
        input_format,
        retry_guard,
    )


OPERATIONS: tuple[OperationSpec, ...] = (
    _op("protocol.guidance", ("SF",), "one", "Show one bounded operation or concept guide."),
    _op("protocol.capabilities", ("SF",), "page", "List canonical public operations.", bounded=True),
    _op("protocol.contract", ("SF",), "one", "Show one machine-readable operation contract."),
    _op("record.query", ("CR",), "page", "Search and project records.", bounded=True),
    _op("record.show", ("CR",), "zero-or-one", "Show one exact record and bounded view."),
    _op("record.retrieve", ("CR",), "resolution", "Resolve selectors to one bounded record view.", input_format="json"),
    _op("record.route-capture", ("CR",), "resolution", "Choose resume, create, or needs-input without mutation.", input_format="json"),
    _op("record.checkpoint", ("CW",), "one", "Create, update, or stage one typed checkpoint.", input_format="json"),
    _op("project.show", ("CR",), "zero-or-one", "Show one exact project."),
    _op("project.resolve", ("CR",), "resolution", "Resolve a project selector."),
    _op("project.list", ("CR",), "page", "List projects deterministically.", bounded=True),
    _op("project.register", ("CW",), "one", "Register an authoritative project.", input_format="json"),
    _op("project.update", ("CW",), "one", "Correct metadata or change project lifecycle.", input_format="json"),
    _op("project.merge", ("CW",), "one", "Merge one project into another.", input_format="json"),
    _op("project.proposal.create", ("CW",), "one", "Stage an uncertain project identity.", input_format="json"),
    _op("project.proposal.show", ("CR",), "zero-or-one", "Show one project proposal."),
    _op("project.proposal.list", ("CR",), "page", "List project proposals.", bounded=True),
    _op("project.proposal.approve", ("CW",), "one", "Approve and register a project proposal.", input_format="json"),
    _op("project.proposal.reject", ("CW",), "one", "Reject a project proposal.", input_format="json"),
    _op("workstream.show", ("CR",), "zero-or-one", "Show one exact workstream."),
    _op("workstream.resolve", ("CR",), "resolution", "Resolve a workstream selector."),
    _op("workstream.list", ("CR",), "page", "List workstreams deterministically.", bounded=True),
    _op("workstream.register", ("CW",), "one", "Register an authorised workstream.", input_format="json"),
    _op("workstream.update", ("CW",), "one", "Correct metadata, projects, or lifecycle.", input_format="json"),
    _op("workstream.merge", ("CW",), "one", "Merge one workstream into another.", input_format="json"),
    _op("workstream.proposal.create", ("CW",), "one", "Stage an uncertain workstream identity.", input_format="json"),
    _op("workstream.proposal.show", ("CR",), "zero-or-one", "Show one workstream proposal."),
    _op("workstream.proposal.list", ("CR",), "page", "List workstream proposals.", bounded=True),
    _op("workstream.proposal.approve", ("CW",), "one", "Approve and register a workstream proposal.", input_format="json"),
    _op("workstream.proposal.reject", ("CW",), "one", "Reject a workstream proposal.", input_format="json"),
    _op("journal.list", ("CR",), "page", "List canonical journal entries.", bounded=True),
    _op("journal.export", ("CR", "EFW"), "stream", "Export a stable journal snapshot."),
    _op("pending-capture.list", ("CR",), "page", "List pending captures.", bounded=True),
    _op("pending-capture.attach", ("CW",), "one", "Attach a pending capture to a record.", input_format="json"),
    _op("pending-capture.create-record", ("CW",), "one", "Create a record from a pending capture.", input_format="json"),
    _op("pending-capture.discard", ("CW",), "one", "Discard a pending capture with audit evidence.", input_format="json"),
    _op("config.show", ("SF",), "one", "Show effective allowlisted settings."),
    _op("config.set", ("EFW",), "one", "Set one allowlisted non-secret setting."),
    _op("backfill.inventory", ("ER", "SW"), "batch", "Inventory approved history sources."),
    _op("backfill.batches", ("SR",), "page", "List staged backfill batches.", bounded=True),
    _op("backfill.sources", ("SR",), "page", "List staged source metadata.", bounded=True),
    _op("backfill.extract", ("SR", "ER"), "window", "Extract one caller-selected semantic window.", bounded=True),
    _op("backfill.add-candidate", ("SW",), "one", "Stage one record candidate.", input_format="json"),
    _op("backfill.assign-parents", ("SW",), "batch", "Assign reviewed candidate parents.", input_format="json"),
    _op("backfill.no-material", ("SW",), "one", "Mark one source as having no material record."),
    _op("backfill.status", ("SR",), "one", "Show phase, progress, blockers, and next actions."),
    _op("backfill.snapshot-existing", ("CR", "SW"), "snapshot", "Stage canonical fingerprints for matching."),
    _op("backfill.discover-projects", ("CR", "SR", "SW"), "page", "Stage project and workstream discovery candidates.", bounded=True),
    _op("backfill.build-proposals", ("SW",), "batch", "Build deterministic reconciliation proposals."),
    _op("backfill.review", ("SR",), "page", "List unresolved reconciliation proposals.", bounded=True),
    _op("backfill.decide", ("SW",), "batch", "Record confirmed review decisions.", input_format="json"),
    _op("backfill.plan-status", ("SR",), "one", "Show readiness and the current plan digest."),
    _op(
        "backfill.import",
        ("SR", "CW"),
        "batch",
        "Confirm and atomically import one ready plan.",
        retry_guard="plan-digest",
    ),
    _op("portfolio", ("CR",), "aggregate", "Show grouped status and bounded attention items.", bounded=True),
    _op("backup", ("CR", "EFW"), "one", "Create and verify a private SQLite backup."),
    _op("doctor", ("SF", "CR"), "one", "Inspect configuration and storage without mutation."),
)


OPERATION_BY_ID = {operation.operation_id: operation for operation in OPERATIONS}

if len(OPERATIONS) != 56 or len(OPERATION_BY_ID) != len(OPERATIONS):
    raise RuntimeError("The canonical operation manifest must contain 56 unique leaves")


def operation_spec(operation_id: str) -> OperationSpec:
    try:
        return OPERATION_BY_ID[operation_id]
    except KeyError as exc:
        close = sorted(
            item for item in OPERATION_BY_ID if operation_id in item or item.startswith(operation_id)
        )[:10]
        raise ValidationError(
            f"Unknown operation: {operation_id}",
            code="unknown_operation",
            details={"operation": operation_id, "valid_matches": close},
        ) from exc
