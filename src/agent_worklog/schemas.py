"""Strict JSON Schemas generated from implemented structured-input contracts."""

from __future__ import annotations

from typing import Any

from pydantic import TypeAdapter

from .backfill import CandidateInput, CandidateParentAssignmentInput, ReviewDecisionInput
from .models import (
    CheckpointInput,
    PendingAttachInput,
    PendingCreateRecordInput,
    PendingDiscardInput,
    ResolveInput,
    RetrieveInput,
)
from .project_models import (
    ProjectApprovalInput,
    ProjectMergeInput,
    ProjectProposalInput,
    ProjectRegistrationInput,
    ProjectUpdateInput,
    ProposalRejectionInput,
    WorkstreamApprovalInput,
    WorkstreamMergeInput,
    WorkstreamProposalInput,
    WorkstreamRegistrationInput,
    WorkstreamUpdateInput,
)


_INPUT_TYPES: dict[str, Any] = {
    "record.retrieve": RetrieveInput,
    "record.route-capture": ResolveInput,
    "record.checkpoint": CheckpointInput,
    "project.register": ProjectRegistrationInput,
    "project.update": ProjectUpdateInput,
    "project.merge": ProjectMergeInput,
    "project.proposal.create": ProjectProposalInput,
    "project.proposal.approve": ProjectApprovalInput,
    "project.proposal.reject": ProposalRejectionInput,
    "workstream.register": WorkstreamRegistrationInput,
    "workstream.update": WorkstreamUpdateInput,
    "workstream.merge": WorkstreamMergeInput,
    "workstream.proposal.create": WorkstreamProposalInput,
    "workstream.proposal.approve": WorkstreamApprovalInput,
    "workstream.proposal.reject": ProposalRejectionInput,
    "pending-capture.attach": PendingAttachInput,
    "pending-capture.create-record": PendingCreateRecordInput,
    "pending-capture.discard": PendingDiscardInput,
    "backfill.add-candidate": CandidateInput,
    "backfill.assign-parents": CandidateParentAssignmentInput | list[CandidateParentAssignmentInput],
    "backfill.decide": ReviewDecisionInput | list[ReviewDecisionInput],
}


def operation_input_schema(operation: str, *, input_format: str) -> dict[str, Any]:
    """Return Draft 2020-12 input shape without speculative fields."""

    contract = _INPUT_TYPES.get(operation)
    if contract is None:
        return {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "description": "This operation uses named CLI arguments and options.",
            "additionalProperties": False,
        }
    schema = TypeAdapter(contract).json_schema(mode="validation")
    schema.setdefault("$schema", "https://json-schema.org/draft/2020-12/schema")
    schema["x-input-format"] = input_format
    return schema
