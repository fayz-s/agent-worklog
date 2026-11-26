"""Typed contracts at the CLI, storage, and record-type boundaries."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)


class DecisionAlternative(ContractModel):
    option: str = Field(min_length=1, max_length=1000)
    rejection_rationale: str | None = Field(default=None, max_length=2000)


class DecisionPayload(ContractModel):
    context: str | None = Field(default=None, max_length=4000)
    decision: str = Field(min_length=1, max_length=4000)
    rationale: str | None = Field(default=None, max_length=4000)
    alternatives: list[DecisionAlternative | str] = Field(default_factory=list)
    consequences: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    decision_authority: str | None = Field(default=None, max_length=500)
    decided_at: datetime | None = None


class InvestigationPayload(ContractModel):
    question: str = Field(min_length=1, max_length=4000)
    scope_included: str | None = Field(default=None, max_length=4000)
    scope_excluded: str | None = Field(default=None, max_length=4000)
    method_summary: str | None = Field(default=None, max_length=4000)
    conclusion: str | None = Field(default=None, max_length=4000)
    confidence: str | None = Field(default=None, max_length=200)
    limitations: list[str] = Field(default_factory=list)
    unresolved_questions: list[str] = Field(default_factory=list)


class WorkItemPayload(ContractModel):
    objective: str = Field(min_length=1, max_length=4000)
    scope_included: str | None = Field(default=None, max_length=4000)
    scope_excluded: str | None = Field(default=None, max_length=4000)
    actions_summary: str | None = Field(default=None, max_length=4000)
    result: str | None = Field(default=None, max_length=4000)
    remaining_work: str | None = Field(default=None, max_length=4000)


class EventInput(ContractModel):
    event_type: str = Field(alias="type", pattern=r"^[a-z][a-z0-9_-]*$")
    occurred_at: datetime | None = None
    summary: str = Field(min_length=1, max_length=2000)
    payload: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, max_length=300)


class LinkInput(ContractModel):
    link_type: str = Field(alias="type", pattern=r"^[a-z][a-z0-9_-]*$")
    target: str = Field(min_length=1, max_length=4000)
    label: str | None = Field(default=None, max_length=500)
    version_or_digest: str | None = Field(default=None, max_length=500)
    role: str | None = Field(default=None, max_length=100)


class RelationshipInput(ContractModel):
    relationship: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    target_record_id: str
    direction: Literal["outgoing", "incoming"] = "outgoing"


class CheckpointInput(ContractModel):
    record_id: str | None = None
    record_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]*$")
    title: str | None = Field(default=None, min_length=1, max_length=300)
    summary: str | None = Field(default=None, max_length=2000)
    project_id: str | None = Field(default=None, max_length=200)
    workstream_id: str | None = Field(default=None, max_length=200)
    status: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]*$")
    started_at: datetime | None = None
    payload: dict[str, Any] | None = None
    payload_patch: dict[str, Any] | None = None
    correction_reason: str | None = Field(default=None, max_length=1000)
    events: list[EventInput] = Field(default_factory=list)
    links: list[LinkInput] = Field(default_factory=list)
    relationships: list[RelationshipInput] = Field(default_factory=list)
    pending: bool = False
    pending_reason: str | None = Field(default=None, max_length=1000)
    candidates: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_payload_mode(self) -> "CheckpointInput":
        if self.payload is not None and self.payload_patch is not None:
            raise ValueError("payload and payload_patch are mutually exclusive")
        if self.pending and not self.pending_reason:
            raise ValueError("pending checkpoints require pending_reason")
        return self


class ResolveInput(ContractModel):
    session_id: str | None = Field(default=None, max_length=300)
    record_id: str | None = None
    record_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]*$")
    external_reference: str | None = Field(default=None, max_length=4000)
    cwd: str | None = Field(default=None, max_length=4000)
    branch: str | None = Field(default=None, max_length=1000)
    project_id: str | None = Field(default=None, max_length=200)
    hint: str | None = Field(default=None, max_length=1000)


class QueryInput(ContractModel):
    record_type: str | None = None
    status: str | None = None
    project_id: str | None = None
    workstream_id: str | None = None
    text: str | None = Field(default=None, max_length=1000)
    from_time: datetime | None = None
    to_time: datetime | None = None
    local_day: date | None = None
    basis: Literal["started", "closed", "updated"] = "updated"
    limit: int = Field(default=10, ge=1, le=100)
    fields: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_time_range(self) -> "QueryInput":
        if self.local_day and (self.from_time or self.to_time):
            raise ValueError("local_day cannot be combined with from_time or to_time")
        return self


class PendingResolutionInput(ContractModel):
    record_id: str | None = None
    record_type: str | None = None
    title: str | None = Field(default=None, min_length=1, max_length=300)

    @model_validator(mode="after")
    def validate_target(self) -> "PendingResolutionInput":
        if self.record_id and self.record_type:
            raise ValueError("Choose an existing record or a new record type, not both")
        if not self.record_id and not self.record_type:
            raise ValueError("Pending resolution requires record_id or record_type")
        if self.record_type and not self.title:
            raise ValueError("Creating a record from pending capture requires title")
        return self
