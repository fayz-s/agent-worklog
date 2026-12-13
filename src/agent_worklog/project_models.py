"""Typed contracts for the project registry and record memberships."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ProjectContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)


ProjectStatus = Literal["active", "inactive", "archived", "merged"]
MutableProjectStatus = Literal["active", "inactive", "archived"]
WorkstreamStatus = Literal["active", "inactive", "archived", "merged"]
MutableWorkstreamStatus = Literal["active", "inactive", "archived"]
ExistenceBasis = Literal[
    "creation_observed",
    "existing_observed",
    "user_confirmed",
    "historical_evidence",
]
ProjectRole = Literal["primary", "related"]
WorkstreamRole = Literal["primary", "related"]
AliasType = Literal["name", "acronym", "historical"]
LocatorType = Literal["repository_url", "workspace_root", "external_id", "ticket_namespace"]
LocatorScope = Literal["global", "device"]
EvidenceType = Literal[
    "conversation",
    "repository",
    "filesystem",
    "external_id",
    "user_confirmation",
]


class ProjectAliasInput(ProjectContractModel):
    alias: str = Field(min_length=1, max_length=300)
    alias_type: AliasType = "name"


class ProjectLocatorInput(ProjectContractModel):
    locator_type: LocatorType
    value: str = Field(min_length=1, max_length=4000)
    role: ProjectRole = "related"
    scope: LocatorScope = "global"
    device_id: str | None = Field(default=None, max_length=300)
    verified_at: datetime | None = None
    verification_basis: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_scope(self) -> "ProjectLocatorInput":
        if self.locator_type == "workspace_root" and self.scope != "device":
            raise ValueError("workspace_root locators must use device scope")
        if self.scope == "global" and self.device_id:
            raise ValueError("global locators cannot specify device_id")
        return self


class ProjectEvidenceInput(ProjectContractModel):
    evidence_type: EvidenceType
    target: str = Field(min_length=1, max_length=4000)
    role: str = Field(default="existence", pattern=r"^[a-z][a-z0-9_-]*$", max_length=100)
    version_or_digest: str | None = Field(default=None, max_length=500)
    observed_at: datetime | None = None


class ProjectMembershipInput(ProjectContractModel):
    project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,99}$")
    role: ProjectRole = "related"


class WorkstreamAliasInput(ProjectContractModel):
    alias: str = Field(min_length=1, max_length=300)
    alias_type: AliasType = "name"


class WorkstreamMembershipInput(ProjectContractModel):
    workstream_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,99}$")
    role: WorkstreamRole = "related"


class MembershipRepairInput(ProjectContractModel):
    record_id: str
    expected_revision: int = Field(ge=1)
    project_memberships: list[ProjectMembershipInput]
    workstream_memberships: list[WorkstreamMembershipInput]


class WorkstreamRegistrationInput(ProjectContractModel):
    workstream_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,99}$")
    project_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,99}$")
    project_ids: list[str] = Field(default_factory=list)
    display_name: str = Field(min_length=1, max_length=300)
    summary: str = ""
    status: Literal["active"] = "active"
    aliases: list[WorkstreamAliasInput | str] = Field(default_factory=list)
    registration_authority: str = Field(min_length=1, max_length=500)
    reason: str | None = None

    @model_validator(mode="after")
    def validate_projects(self) -> "WorkstreamRegistrationInput":
        project_ids = list(self.project_ids)
        if self.project_id:
            if project_ids and self.project_id not in project_ids:
                raise ValueError("project_id must agree with project_ids")
            if not project_ids:
                project_ids = [self.project_id]
        if not project_ids:
            raise ValueError("Workstream registration requires at least one project")
        if len(project_ids) != len(set(project_ids)):
            raise ValueError("project_ids cannot contain duplicates")
        self.project_ids = project_ids
        self.project_id = project_ids[0]
        return self


class ProjectRegistrationInput(ProjectContractModel):
    project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,99}$")
    display_name: str = Field(min_length=1, max_length=300)
    summary: str = ""
    status: Literal["active"] = "active"
    existence_basis: ExistenceBasis
    project_created_at: datetime | None = None
    aliases: list[ProjectAliasInput] = Field(default_factory=list)
    locators: list[ProjectLocatorInput] = Field(default_factory=list)
    evidence: list[ProjectEvidenceInput] = Field(default_factory=list)
    registration_authority: str = Field(min_length=1, max_length=500)
    reason: str | None = None

    @model_validator(mode="after")
    def validate_evidence(self) -> "ProjectRegistrationInput":
        if self.existence_basis != "user_confirmed" and (not self.locators or not self.evidence):
            raise ValueError(
                "Observed or historical project registration requires a stable locator and evidence"
            )
        return self


class ProjectProposalInput(ProjectContractModel):
    suggested_project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,99}$")
    display_name: str = Field(min_length=1, max_length=300)
    summary: str = ""
    existence_basis: ExistenceBasis
    confidence: float = Field(ge=0, le=1)
    rationale: str = Field(min_length=1)
    aliases: list[ProjectAliasInput] = Field(default_factory=list)
    locators: list[ProjectLocatorInput] = Field(default_factory=list)
    evidence: list[ProjectEvidenceInput] = Field(default_factory=list)
    affected_record_ids: list[str] = Field(default_factory=list)


class ProjectResolveInput(ProjectContractModel):
    project_id: str | None = Field(default=None, max_length=100)
    name_or_alias: str | None = Field(default=None, max_length=300)
    locator_type: LocatorType | None = None
    locator: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def validate_locator(self) -> "ProjectResolveInput":
        if bool(self.locator_type) != bool(self.locator):
            raise ValueError("locator_type and locator must be supplied together")
        if not any((self.project_id, self.name_or_alias, self.locator)):
            raise ValueError("Project resolution requires an ID, name or alias, or locator")
        return self


class ProjectApprovalInput(ProjectContractModel):
    project_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,99}$")
    display_name: str | None = Field(default=None, min_length=1, max_length=300)
    existence_basis: ExistenceBasis | None = None
    registration_authority: str = Field(min_length=1, max_length=500)
    expected_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_state: Literal["pending"]
    reason: str = Field(min_length=1)


class ProposalRejectionInput(ProjectContractModel):
    reason: str = Field(min_length=1)
    expected_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_state: Literal["pending"]


class ProjectUpdateInput(ProjectContractModel):
    expected_revision: int = Field(ge=1)
    display_name: str | None = Field(default=None, min_length=1, max_length=300)
    summary: str | None = None
    status: MutableProjectStatus | None = None
    aliases: list[ProjectAliasInput] | None = None
    correction_reason: str = Field(min_length=1)
    membership_repairs: list[MembershipRepairInput] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_changes(self) -> "ProjectUpdateInput":
        if not any(
            field in self.model_fields_set
            for field in ("display_name", "summary", "status", "aliases")
        ):
            raise ValueError("Project update requires at least one changed field")
        return self


class ProjectMergeInput(ProjectContractModel):
    target_project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,99}$")
    rationale: str = Field(min_length=1)
    merge_authority: str = Field(min_length=1, max_length=500)
    expected_source_revision: int = Field(ge=1)
    expected_target_revision: int = Field(ge=1)
    membership_repairs: list[MembershipRepairInput] = Field(default_factory=list)


class WorkstreamResolveInput(ProjectContractModel):
    workstream_id: str | None = Field(default=None, max_length=100)
    name_or_alias: str | None = Field(default=None, max_length=300)
    project_id: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def validate_selector(self) -> "WorkstreamResolveInput":
        if not any((self.workstream_id, self.name_or_alias)):
            raise ValueError("Workstream resolution requires an ID or name/alias")
        return self


class WorkstreamProposalInput(ProjectContractModel):
    suggested_workstream_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,99}$")
    project_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,99}$")
    project_ids: list[str] = Field(default_factory=list)
    display_name: str = Field(min_length=1, max_length=300)
    summary: str = ""
    confidence: float = Field(ge=0, le=1)
    rationale: str = Field(min_length=1)
    aliases: list[WorkstreamAliasInput | str] = Field(default_factory=list)
    affected_record_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_projects(self) -> "WorkstreamProposalInput":
        project_ids = list(self.project_ids)
        if self.project_id:
            if project_ids and self.project_id not in project_ids:
                raise ValueError("project_id must agree with project_ids")
            if not project_ids:
                project_ids = [self.project_id]
        if not project_ids:
            raise ValueError("Workstream proposals require at least one project")
        if len(project_ids) != len(set(project_ids)):
            raise ValueError("project_ids cannot contain duplicates")
        self.project_ids = project_ids
        self.project_id = project_ids[0]
        return self


class WorkstreamApprovalInput(ProjectContractModel):
    workstream_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,99}$")
    project_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,99}$")
    display_name: str | None = Field(default=None, min_length=1, max_length=300)
    registration_authority: str = Field(min_length=1, max_length=500)
    project_ids: list[str] | None = None
    expected_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_state: Literal["pending"]
    reason: str = Field(min_length=1)


class WorkstreamUpdateInput(ProjectContractModel):
    expected_revision: int = Field(ge=1)
    display_name: str | None = Field(default=None, min_length=1, max_length=300)
    summary: str | None = None
    status: MutableWorkstreamStatus | None = None
    aliases: list[WorkstreamAliasInput | str] | None = None
    project_ids: list[str] | None = None
    correction_reason: str = Field(min_length=1)
    membership_repairs: list[MembershipRepairInput] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_changes(self) -> "WorkstreamUpdateInput":
        if not any(
            field in self.model_fields_set
            for field in ("display_name", "summary", "status", "aliases", "project_ids")
        ):
            raise ValueError("Workstream update requires at least one changed field")
        return self


class WorkstreamMergeInput(ProjectContractModel):
    target_workstream_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,99}$")
    rationale: str = Field(min_length=1)
    merge_authority: str = Field(min_length=1, max_length=500)
    expected_source_revision: int = Field(ge=1)
    expected_target_revision: int = Field(ge=1)
    project_ids: list[str] | None = None
    membership_repairs: list[MembershipRepairInput] = Field(default_factory=list)
