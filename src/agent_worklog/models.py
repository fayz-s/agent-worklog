"""Typed contracts at the CLI, storage, and record-type boundaries."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .project_models import (
    ProjectMembershipInput,
    ProjectRole,
    WorkstreamMembershipInput,
    WorkstreamRole,
)


RelationshipType = Literal[
    "part-of",
    "informs",
    "implements",
    "depends-on",
    "supersedes",
    "continues",
]
RelationshipDirection = Literal["outgoing", "incoming", "either"]
DelegationListItem = Annotated[str, Field(min_length=1)]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)


class DecisionAlternative(ContractModel):
    option: str = Field(min_length=1)
    rejection_rationale: str | None = None


class DecisionPayload(ContractModel):
    context: str | None = None
    decision: str = Field(min_length=1)
    rationale: str | None = None
    alternatives: list[DecisionAlternative | str] = Field(default_factory=list)
    consequences: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    decision_authority: str | None = None
    decided_at: datetime | None = None


class DelegationInput(ContractModel):
    task_id: str = Field(min_length=1)
    delegated_by: str = Field(min_length=1)
    assigned_to: str = Field(min_length=1)
    acceptance_conditions: list[DelegationListItem] = Field(default_factory=list)
    owned_resources: list[DelegationListItem] = Field(default_factory=list)
    allowed_actions: list[DelegationListItem] = Field(default_factory=list)
    forbidden_actions: list[DelegationListItem] = Field(default_factory=list)
    dependency_ids: list[DelegationListItem] = Field(default_factory=list)
    governing_decision_ids: list[DelegationListItem] = Field(default_factory=list)
    input_refs: list[DelegationListItem] = Field(default_factory=list)
    stop_conditions: list[DelegationListItem] = Field(default_factory=list)
    expected_result_contract: dict[str, Any] | str = Field(default_factory=dict)
    parent_handoff_at: datetime | None = None
    child_handoff_at: datetime | None = None

class InvestigationPayload(ContractModel):
    question: str = Field(min_length=1)
    scope_included: str | None = None
    scope_excluded: str | None = None
    method_summary: str | None = None
    conclusion: str | None = None
    confidence: str | None = None
    limitations: list[str] = Field(default_factory=list)
    unresolved_questions: list[str] = Field(default_factory=list)
    delegation: DelegationInput | None = None


class WorkItemPayload(ContractModel):
    objective: str = Field(min_length=1)
    scope_included: str | None = None
    scope_excluded: str | None = None
    actions_summary: str | None = None
    result: str | None = None
    remaining_work: str | None = None
    delegation: DelegationInput | None = None


class EventInput(ContractModel):
    event_type: str = Field(alias="type", pattern=r"^[a-z][a-z0-9_-]*$")
    occurred_at: datetime | None = None
    summary: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, max_length=300)


class LinkInput(ContractModel):
    link_type: str = Field(alias="type", pattern=r"^[a-z][a-z0-9_-]*$")
    target: str = Field(min_length=1)
    label: str | None = None
    version_or_digest: str | None = None
    role: str | None = None


class RelationshipInput(ContractModel):
    relationship: RelationshipType
    target_record_id: str
    direction: Literal["outgoing", "incoming"] = "outgoing"


class CheckpointInput(ContractModel):
    action: Literal["create", "update", "pending"] | None = None
    record_id: str | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    record_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]*$")
    title: str | None = Field(default=None, min_length=1)
    summary: str | None = None
    project_id: str | None = Field(default=None, max_length=200)
    project_memberships: list[ProjectMembershipInput] | None = None
    workstream_id: str | None = Field(default=None, max_length=200)
    workstream_memberships: list[WorkstreamMembershipInput] | None = None
    facets: list[str] | None = None
    aliases: list[str] | None = None
    status: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]*$")
    started_at: datetime | None = None
    parent_record_id: str | None = None
    payload: dict[str, Any] | None = None
    payload_patch: dict[str, Any] | None = None
    correction_reason: str | None = None
    reopen_reason: str | None = None
    events: list[EventInput] = Field(default_factory=list)
    links: list[LinkInput] = Field(default_factory=list)
    relationships: list[RelationshipInput] = Field(default_factory=list)
    pending: bool = False
    pending_reason: str | None = None
    candidates: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_payload_mode(self) -> "CheckpointInput":
        if self.payload is not None and self.payload_patch is not None:
            raise ValueError("payload and payload_patch are mutually exclusive")
        action = self.action or ("pending" if self.pending else "update" if self.record_id else "create")
        self.action = action
        self.pending = action == "pending"
        if action == "pending" and not self.pending_reason:
            raise ValueError("pending checkpoints require pending_reason")
        if action == "create" and self.record_id:
            raise ValueError("create checkpoints cannot provide record_id")
        if action == "update" and not self.record_id:
            raise ValueError("update checkpoints require record_id")
        if action == "update" and self.expected_revision is None:
            raise ValueError("update checkpoints require expected_revision")
        if self.project_id is not None and self.project_memberships is not None:
            raise ValueError("project_id and project_memberships are mutually exclusive")
        if self.project_memberships is not None:
            project_ids = [item.project_id for item in self.project_memberships]
            if len(project_ids) != len(set(project_ids)):
                raise ValueError("project_memberships cannot repeat a project")
            if sum(item.role == "primary" for item in self.project_memberships) > 1:
                raise ValueError("project_memberships allow at most one primary project")
        if self.workstream_id is not None and self.workstream_memberships is not None:
            raise ValueError("workstream_id and workstream_memberships are mutually exclusive")
        if self.workstream_memberships is not None:
            workstream_ids = [item.workstream_id for item in self.workstream_memberships]
            if len(workstream_ids) != len(set(workstream_ids)):
                raise ValueError("workstream_memberships cannot repeat a workstream")
            if sum(item.role == "primary" for item in self.workstream_memberships) > 1:
                raise ValueError("workstream_memberships allow at most one primary workstream")
        for field_name, values in (("facets", self.facets), ("aliases", self.aliases)):
            if values is not None and any(not value.strip() for value in values):
                raise ValueError(f"{field_name} cannot contain blank values")
        return self


class ResolveInput(ContractModel):
    session_id: str | None = Field(default=None, max_length=300)
    record_id: str | None = None
    record_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]*$")
    external_reference: str | None = Field(default=None, max_length=4000)
    alias: str | None = Field(default=None, min_length=1, max_length=300)
    cwd: str | None = Field(default=None, max_length=4000)
    branch: str | None = Field(default=None, max_length=1000)
    project_id: str | None = Field(default=None, max_length=200)
    parent_record_id: str | None = None
    hint: str | None = Field(default=None, max_length=1000)


class QueryInput(ContractModel):
    record_type: str | None = None
    status: str | None = None
    project_id: str | None = None
    project_ids: list[str] = Field(default_factory=list, max_length=100)
    project_match: Literal["any", "all"] = "any"
    project_role: ProjectRole | None = None
    workstream_id: str | None = None
    workstream_ids: list[str] = Field(default_factory=list, max_length=100)
    workstream_match: Literal["any", "all"] = "any"
    workstream_role: WorkstreamRole | None = None
    facets: list[str] = Field(default_factory=list, max_length=100)
    facet_match: Literal["any", "all"] = "any"
    aliases: list[str] = Field(default_factory=list, max_length=100)
    link_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]*$")
    link_role: str | None = Field(default=None, max_length=100)
    link_target: str | None = Field(default=None, max_length=4000)
    parent_record_id: str | None = None
    ancestor_record_id: str | None = None
    related_record_id: str | None = None
    relationship: RelationshipType | None = None
    relationship_direction: RelationshipDirection = "either"
    text: str | None = Field(default=None, max_length=1000)
    from_time: datetime | None = None
    to_time: datetime | None = None
    local_day: date | None = None
    basis: Literal["started", "closed", "updated"] = "updated"
    limit: int = Field(default=10, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    fields: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_time_range(self) -> "QueryInput":
        if self.local_day and (self.from_time or self.to_time):
            raise ValueError("local_day cannot be combined with from_time or to_time")
        if self.parent_record_id and self.ancestor_record_id:
            raise ValueError("parent_record_id and ancestor_record_id are mutually exclusive")
        if self.relationship and not self.related_record_id:
            raise ValueError("relationship requires related_record_id")
        if self.relationship_direction != "either" and not self.related_record_id:
            raise ValueError("relationship_direction requires related_record_id")
        return self


class RetrieveInput(ContractModel):
    record_id: str | None = None
    record_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]*$")
    external_reference: str | None = Field(default=None, max_length=4000)
    alias: str | None = Field(default=None, min_length=1, max_length=300)
    cwd: str | None = Field(default=None, max_length=4000)
    branch: str | None = Field(default=None, max_length=1000)
    project_id: str | None = Field(default=None, max_length=200)
    parent_record_id: str | None = None
    hint: str | None = Field(default=None, max_length=1000)
    view: Literal["summary", "resume", "task"] = "summary"
    max_events: int = Field(default=10, ge=1, le=100)


class ChangesInput(ContractModel):
    after_time: datetime | None = None
    after_change_id: str | None = Field(default=None, max_length=300)
    entity_types: list[str] = Field(default_factory=list, max_length=100)
    entity_ids: list[str] = Field(default_factory=list, max_length=1000)
    limit: int = Field(default=50, ge=1, le=100)

    @model_validator(mode="after")
    def validate_cursor(self) -> "ChangesInput":
        if self.after_change_id and not self.after_time:
            raise ValueError("after_change_id requires after_time")
        return self


class PortfolioInput(ContractModel):
    project_id: str | None = Field(default=None, max_length=200)
    workstream_id: str | None = Field(default=None, max_length=200)
    attention_limit: int = Field(default=20, ge=1, le=100)
    attention_offset: int = Field(default=0, ge=0)


class PendingResolutionInput(ContractModel):
    record_id: str | None = None
    record_type: str | None = None
    title: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_target(self) -> "PendingResolutionInput":
        if self.record_id and self.record_type:
            raise ValueError("Choose an existing record or a new record type, not both")
        if not self.record_id and not self.record_type:
            raise ValueError("Pending resolution requires record_id or record_type")
        if self.record_type and not self.title:
            raise ValueError("Creating a record from pending capture requires title")
        return self


class PendingAttachInput(ContractModel):
    record_id: str
    expected_pending_revision: int = Field(ge=1)
    expected_record_revision: int = Field(ge=1)
    project_memberships: list[ProjectMembershipInput] | None = None
    workstream_memberships: list[WorkstreamMembershipInput] | None = None


class PendingCreateRecordInput(ContractModel):
    expected_pending_revision: int = Field(ge=1)
    checkpoint: CheckpointInput

    @model_validator(mode="after")
    def validate_create(self) -> "PendingCreateRecordInput":
        if self.checkpoint.action != "create":
            raise ValueError("pending create-record requires a create checkpoint")
        return self


class PendingDiscardInput(ContractModel):
    expected_pending_revision: int = Field(ge=1)
    reason: str = Field(min_length=1)
    actor: str = Field(min_length=1)
