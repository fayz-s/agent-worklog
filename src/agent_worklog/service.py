"""Domain service for recording and querying agent-assisted work."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
import uuid
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ConflictError, NotFoundError, ValidationError
from .models import (
    CheckpointInput,
    ChangesInput,
    PendingResolutionInput,
    PortfolioInput,
    QueryInput,
    ResolveInput,
    RetrieveInput,
)
from .record_types import RecordTypeRegistry, default_registry
from .project_models import (
    ProjectApprovalInput,
    ProjectLocatorInput,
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
from .repository import SQLiteRepository
from .settings import (
    DEFAULT_MAX_CONTAINMENT_DEPTH,
    DEFAULT_MAX_TREE_NODES,
    DEFAULT_TREE_DEPTH,
    DEFAULT_TREE_NODE_LIMIT,
    MAX_CONFIGURABLE_DEPTH,
)
from .version import VERSION


PRIVATE_KEY_MARKER = re.compile(
    r"-----BEGIN(?: [A-Z0-9]+)* PRIVATE KEY-----",
    flags=re.IGNORECASE,
)
SENSITIVE_KEY = re.compile(
    r"(?:[\w.-]+[_-])?"
    r"(?:api[ _-]?key|(?:access|auth|refresh|bearer|api)?[ _-]?token|authorization|"
    r"password|passwd|private[ _-]?key|client[ _-]?secret|secret(?:[ _-]?key)?|credentials?)",
    flags=re.IGNORECASE,
)
SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)\b(?:[\w.-]+[_-])?"
    r"(api[_-]?key|(?:access|auth|refresh|bearer|api)?[_-]?token|password|passwd|"
    r"private[_-]?key|client[_-]?secret)"
    r"\s*[:=]\s*[\"']?[^\s,;}]+"
)
ID_PREFIXES = {
    "decision": "DEC",
    "investigation": "INV",
    "work-item": "WORK",
}
DEFAULT_FIELDS = ("id", "record_type", "title", "type_status", "summary", "project_id", "workstream_id", "updated_at")
QUERY_FIELDS = frozenset(
    {
        "id",
        "record_type",
        "schema_version",
        "title",
        "summary",
        "project_id",
        "workstream_id",
        "type_status",
        "started_at",
        "closed_at",
        "created_at",
        "updated_at",
        "projects",
        "workstreams",
        "facets",
        "aliases",
    }
)
CONTAINMENT_RELATIONSHIP = "part-of"
CONTAINMENT_PARENT_TYPES = frozenset({"investigation", "work-item"})
ROLE_VIEW_COLLECTION_LIMIT = 20
PENDING_CANDIDATE_LIMIT = 20
GRAPH_EDGE_LIMIT_MULTIPLIER = 4


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def to_utc_text(value: datetime | str | None, *, default: str | None = None) -> str | None:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id(prefix: str, now: str | None = None) -> str:
    timestamp = now or utc_now()
    day = timestamp[:10].replace("-", "")
    return f"{prefix}-{day}-{uuid.uuid4().hex[:12].upper()}"


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def deep_merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def ensure_no_secret_material(value: Any) -> None:
    contains_secret_material = False
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if isinstance(key, str) and SENSITIVE_KEY.fullmatch(key.strip()):
                contains_secret_material = True
                break
            try:
                ensure_no_secret_material(nested)
            except ValidationError:
                contains_secret_material = True
                break
    elif isinstance(value, (list, tuple, set, frozenset)):
        for nested in value:
            try:
                ensure_no_secret_material(nested)
            except ValidationError:
                contains_secret_material = True
                break
    elif isinstance(value, str):
        contains_secret_material = bool(
            PRIVATE_KEY_MARKER.search(value) or SENSITIVE_ASSIGNMENT.search(value)
        )
    if contains_secret_material:
        raise ValidationError(
            "Input appears to contain secret material; record key names or evidence references instead"
        )


def fts_query(text: str) -> str:
    terms = re.findall(r"[\w.-]+", text, flags=re.UNICODE)
    if not terms:
        raise ValidationError("Search text contains no searchable terms")
    return " AND ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms[:20])


def normalize_project_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(normalized.split())


def normalize_exact_label(value: str) -> str:
    """Normalize labels for exact comparison without deriving semantic identity."""

    return normalize_project_name(value)


def normalize_project_locator(locator: ProjectLocatorInput) -> tuple[str, str | None]:
    value = locator.value.strip()
    device_id = locator.device_id
    if locator.locator_type == "repository_url":
        parsed = urlsplit(value)
        if parsed.username or parsed.password:
            raise ValidationError("Repository locators must not contain credentials")
        if parsed.query or parsed.fragment or not parsed.scheme or not parsed.netloc:
            raise ValidationError("Repository locators require a credential-free absolute URL")
        path = parsed.path.rstrip("/")
        if path.endswith(".git"):
            path = path[:-4]
        value = urlunsplit((parsed.scheme.casefold(), parsed.netloc.casefold(), path, "", ""))
    elif locator.locator_type == "workspace_root":
        value = str(Path(value).expanduser().resolve())
    else:
        value = normalize_project_name(value)
    return value, device_id


class WorklogService:
    def __init__(
        self,
        repository: SQLiteRepository,
        *,
        device_id: str,
        registry: RecordTypeRegistry | None = None,
        timezone_name: str = "Europe/London",
        default_tree_depth: int = DEFAULT_TREE_DEPTH,
        max_tree_nodes: int = DEFAULT_MAX_TREE_NODES,
    ) -> None:
        self._repository = repository
        self._device_id = device_id
        self._registry = registry or default_registry()
        self._timezone_name = timezone_name
        self._default_tree_depth = default_tree_depth
        self._max_tree_nodes = max_tree_nodes

    @property
    def record_types(self) -> tuple[str, ...]:
        return self._registry.names()

    @property
    def max_containment_depth(self) -> int:
        value = self._repository.get_setting("max_containment_depth")
        return int(value) if value is not None else DEFAULT_MAX_CONTAINMENT_DEPTH

    def settings(self) -> dict[str, Any]:
        return {
            "max_containment_depth": self.max_containment_depth,
            "default_timezone": self._timezone_name,
            "default_tree_depth": self._default_tree_depth,
            "max_tree_nodes": self._max_tree_nodes,
        }

    def set_max_containment_depth(self, value: int) -> dict[str, Any]:
        if value < 1 or value > MAX_CONFIGURABLE_DEPTH:
            raise ValidationError(f"max_containment_depth must be between 1 and {MAX_CONFIGURABLE_DEPTH}")
        current_depth = self._repository.max_hierarchy_depth()
        if value < current_depth:
            raise ConflictError(
                f"Cannot reduce max_containment_depth to {value}; existing hierarchy depth is {current_depth}"
            )
        with self._repository.transaction():
            self._repository.set_setting("max_containment_depth", value, utc_now())
        return {"result": "updated", "key": "max_containment_depth", "value": value}

    def register_project(
        self,
        registration: ProjectRegistrationInput,
        *,
        agent: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        ensure_no_secret_material(registration.model_dump(mode="json", exclude_none=True))
        with self._repository.transaction():
            return self._insert_project(
                registration,
                agent=agent,
                session_id=session_id,
            )

    def _insert_project(
        self,
        registration: ProjectRegistrationInput,
        *,
        agent: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        if self._repository.get_project(registration.project_id):
            raise ConflictError(f"Project already exists: {registration.project_id}")
        if sum(locator.role == "primary" for locator in registration.locators) > 1:
            raise ValidationError("A project may have at most one primary locator")
        now = utc_now()
        normalized_locators: list[tuple[ProjectLocatorInput, str, str | None]] = []
        seen_locators: set[tuple[str, str, str | None]] = set()
        for original in registration.locators:
            locator = original
            if locator.scope == "device" and not locator.device_id:
                locator = locator.model_copy(update={"device_id": self._device_id})
            normalized_value, locator_device = normalize_project_locator(locator)
            key = (locator.locator_type, normalized_value, locator_device)
            if key in seen_locators:
                raise ValidationError("Project registration repeats a normalized locator")
            matches = self._repository.find_project_by_locator(
                locator.locator_type,
                normalized_value,
                device_id=locator_device,
            )
            if matches:
                raise ConflictError(
                    f"Project locator already belongs to registered project: {matches[0]['id']}"
                )
            seen_locators.add(key)
            normalized_locators.append((locator, normalized_value, locator_device))
        self._repository.insert_project(
            {
                "id": registration.project_id,
                "display_name": registration.display_name,
                "aliases_json": "[]",
                "created_at": now,
                "updated_at": now,
                "summary": registration.summary,
                "status": registration.status,
                "existence_basis": registration.existence_basis,
                "project_created_at": to_utc_text(registration.project_created_at),
                "registered_at": now,
                "archived_at": now if registration.status == "archived" else None,
                "merged_into_project_id": None,
                "registration_authority": registration.registration_authority,
                "registered_by_agent": agent,
                "registered_by_session": session_id,
                "registered_on_device": self._device_id,
            }
        )
        aliases = [
            (registration.display_name, "name"),
            *((alias.alias, alias.alias_type) for alias in registration.aliases),
        ]
        for alias, alias_type in aliases:
            self._repository.insert_project_alias(
                {
                    "project_id": registration.project_id,
                    "alias": alias,
                    "normalized_alias": normalize_project_name(alias),
                    "alias_type": alias_type,
                    "created_at": now,
                }
            )
        for locator, normalized_value, locator_device in normalized_locators:
            self._repository.insert_project_locator(
                {
                    "locator_id": new_id("PLOC", now),
                    "project_id": registration.project_id,
                    "locator_type": locator.locator_type,
                    "value": locator.value,
                    "normalized_value": normalized_value,
                    "role": locator.role,
                    "scope": locator.scope,
                    "device_id": locator_device,
                    "verified_at": to_utc_text(locator.verified_at, default=now),
                    "verification_basis": locator.verification_basis,
                    "created_at": now,
                }
            )
        for evidence in registration.evidence:
            self._repository.insert_project_evidence(
                {
                    "evidence_id": new_id("PEV", now),
                    "project_id": registration.project_id,
                    "evidence_type": evidence.evidence_type,
                    "target": evidence.target,
                    "role": evidence.role,
                    "version_or_digest": evidence.version_or_digest,
                    "observed_at": to_utc_text(evidence.observed_at, default=now),
                    "created_at": now,
                }
            )
        change_id = new_id("CHG", now)
        self._repository.insert_change(
            {
                "change_id": change_id,
                "entity_type": "project",
                "entity_id": registration.project_id,
                "operation": "registered",
                "occurred_at": now,
                "device_id": self._device_id,
                "payload_json": canonical_json(
                    {
                        "project_id": registration.project_id,
                        "display_name": registration.display_name,
                        "existence_basis": registration.existence_basis,
                        "registration_authority": registration.registration_authority,
                    }
                ),
            }
        )
        return {
            "result": "registered",
            "project": self._project_detail(registration.project_id),
            "change_id": change_id,
        }

    def get_project(self, project_id: str) -> dict[str, Any]:
        return self._project_detail(project_id)

    def list_projects(self, *, status: str | None = None, limit: int = 100) -> dict[str, Any]:
        projects = [
            self._compact_project(project)
            for project in self._repository.list_projects(status=status, limit=limit)
        ]
        return {"count": len(projects), "limit": limit, "projects": projects}

    def update_project(self, project_id: str, update: ProjectUpdateInput) -> dict[str, Any]:
        ensure_no_secret_material(update.model_dump(mode="json", exclude_none=True))
        project = self._repository.get_project(project_id)
        if not project:
            raise NotFoundError(f"Project not found: {project_id}")
        if project["status"] == "merged":
            raise ConflictError("Merged projects cannot be updated")
        now = utc_now()
        values: dict[str, Any] = {"updated_at": now}
        for field in ("display_name", "summary", "status"):
            if field in update.model_fields_set:
                values[field] = getattr(update, field)
        if "status" in update.model_fields_set:
            values["archived_at"] = now if update.status == "archived" else None
        aliases = update.aliases
        display_name = update.display_name or str(project["display_name"])
        if aliases is not None:
            alias_values = [(display_name, "name"), *((item.alias, item.alias_type) for item in aliases)]
            normalized = [normalize_project_name(alias) for alias, _ in alias_values]
            if len(normalized) != len(set(normalized)):
                raise ValidationError("Project update repeats a normalized alias")
        change_id = new_id("CHG", now)
        with self._repository.transaction():
            self._repository.update_project(project_id, values)
            if aliases is not None:
                self._repository.replace_project_aliases(
                    project_id,
                    [
                        {
                            "project_id": project_id,
                            "alias": alias,
                            "normalized_alias": normalize_project_name(alias),
                            "alias_type": alias_type,
                            "created_at": now,
                        }
                        for alias, alias_type in alias_values
                    ],
                )
            elif "display_name" in update.model_fields_set:
                self._repository.insert_project_alias(
                    {
                        "project_id": project_id,
                        "alias": display_name,
                        "normalized_alias": normalize_project_name(display_name),
                        "alias_type": "name",
                        "created_at": now,
                    }
                )
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "project",
                    "entity_id": project_id,
                    "operation": "corrected" if "display_name" in update.model_fields_set or aliases is not None else "updated",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(
                        {
                            "fields": sorted(update.model_fields_set - {"correction_reason"}),
                            "correction_reason": update.correction_reason,
                        }
                    ),
                }
            )
        return {"result": "updated", "project": self._project_detail(project_id), "change_id": change_id}

    def merge_project(
        self,
        source_project_id: str,
        request: ProjectMergeInput,
    ) -> dict[str, Any]:
        ensure_no_secret_material(request.model_dump(mode="json"))
        if source_project_id == request.target_project_id:
            raise ValidationError("A project cannot be merged into itself")
        source = self._repository.get_project(source_project_id)
        target = self._repository.get_project(request.target_project_id)
        if not source:
            raise NotFoundError(f"Project not found: {source_project_id}")
        if not target:
            raise NotFoundError(f"Project not found: {request.target_project_id}")
        if source["status"] == "merged":
            raise ConflictError("Source project is already merged")
        if target["status"] == "merged":
            raise ConflictError("Target project is merged; resolve its active successor")
        now = utc_now()
        change_id = new_id("CHG", now)
        with self._repository.transaction():
            self._repository.merge_project(source_project_id, request.target_project_id, now=now)
            self._repository.update_project(
                source_project_id,
                {
                    "status": "merged",
                    "merged_into_project_id": request.target_project_id,
                    "archived_at": now,
                    "updated_at": now,
                },
            )
            self._repository.update_project(request.target_project_id, {"updated_at": now})
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "project",
                    "entity_id": source_project_id,
                    "operation": "merged",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(
                        {
                            "target_project_id": request.target_project_id,
                            "rationale": request.rationale,
                            "merge_authority": request.merge_authority,
                        }
                    ),
                }
            )
        return {
            "result": "merged",
            "source_project_id": source_project_id,
            "target": self._project_detail(request.target_project_id),
            "change_id": change_id,
        }

    def register_workstream(
        self,
        registration: WorkstreamRegistrationInput,
        *,
        agent: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        ensure_no_secret_material(registration.model_dump(mode="json", exclude_none=True))
        if not self._repository.project_exists(registration.project_id):
            raise ValidationError(f"Project is not registered: {registration.project_id}")
        if self._repository.get_workstream(registration.workstream_id):
            raise ConflictError(f"Workstream already exists: {registration.workstream_id}")
        aliases: list[tuple[str, str]] = [(registration.display_name, "name")]
        for alias in registration.aliases:
            if isinstance(alias, str):
                aliases.append((alias, "name"))
            else:
                aliases.append((alias.alias, alias.alias_type))
        normalized_aliases = [normalize_exact_label(alias) for alias, _ in aliases]
        if len(normalized_aliases) != len(set(normalized_aliases)):
            raise ValidationError("Workstream registration repeats a normalized alias")
        now = utc_now()
        change_id = new_id("CHG", now)
        with self._repository.transaction():
            self._repository.insert_workstream(
                {
                    "id": registration.workstream_id,
                    "project_id": registration.project_id,
                    "display_name": registration.display_name,
                    "aliases_json": "[]",
                    "created_at": now,
                    "updated_at": now,
                    "summary": registration.summary,
                    "status": registration.status,
                    "registered_at": now,
                    "archived_at": now if registration.status == "archived" else None,
                    "registration_authority": registration.registration_authority,
                    "registered_by_agent": agent,
                    "registered_by_session": session_id,
                    "registered_on_device": self._device_id,
                }
            )
            for alias, alias_type in aliases:
                self._repository.insert_workstream_alias(
                    {
                        "workstream_id": registration.workstream_id,
                        "alias": alias,
                        "normalized_alias": normalize_exact_label(alias),
                        "alias_type": alias_type,
                        "created_at": now,
                    }
                )
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "workstream",
                    "entity_id": registration.workstream_id,
                    "operation": "registered",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(
                        {
                            "project_id": registration.project_id,
                            "display_name": registration.display_name,
                            "registration_authority": registration.registration_authority,
                        }
                    ),
                }
            )
        return {
            "result": "registered",
            "workstream": self.get_workstream(registration.workstream_id),
            "change_id": change_id,
        }

    def get_workstream(self, workstream_id: str) -> dict[str, Any]:
        workstream = self._repository.get_workstream(workstream_id)
        if not workstream:
            raise NotFoundError(f"Workstream not found: {workstream_id}")
        return {
            **self._compact_workstream(workstream),
            "registration_authority": workstream["registration_authority"],
            "registered_by_agent": workstream["registered_by_agent"],
            "registered_by_session": workstream["registered_by_session"],
            "registered_on_device": workstream["registered_on_device"],
            "aliases": self._repository.list_workstream_aliases(workstream_id),
        }

    def list_workstreams(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        workstreams = [
            self._compact_workstream(item)
            for item in self._repository.list_workstreams(
                project_id=project_id, status=status, limit=limit
            )
        ]
        return {"count": len(workstreams), "limit": limit, "workstreams": workstreams}

    def resolve_workstream(self, request: WorkstreamResolveInput) -> dict[str, Any]:
        if request.workstream_id:
            workstream = self._repository.get_workstream(request.workstream_id)
            if workstream and (not request.project_id or workstream["project_id"] == request.project_id):
                redirected_from = None
                if workstream["status"] == "merged" and workstream["merged_into_workstream_id"]:
                    redirected_from = workstream["id"]
                    workstream = self._repository.get_workstream(
                        workstream["merged_into_workstream_id"]
                    )
                    if not workstream:
                        raise ConflictError("Merged Workstream successor is missing")
                return {
                    "result": "resolved",
                    "reason": "merged_successor" if redirected_from else "explicit_id",
                    "workstream": self._compact_workstream(workstream),
                    **({"redirected_from": redirected_from} if redirected_from else {}),
                }
        candidates: list[dict[str, Any]] = []
        if request.name_or_alias:
            candidates = self._repository.find_workstreams_by_name(
                normalize_exact_label(request.name_or_alias),
                project_id=request.project_id,
            )
            resolved_candidates: dict[str, dict[str, Any]] = {}
            for item in candidates:
                if item["status"] == "merged" and item["merged_into_workstream_id"]:
                    successor = self._repository.get_workstream(item["merged_into_workstream_id"])
                    if successor:
                        item = successor
                resolved_candidates[item["id"]] = item
            candidates = list(resolved_candidates.values())
        compact = [self._compact_workstream(item) for item in candidates]
        if len(compact) == 1:
            return {"result": "resolved", "reason": "name_or_alias", "workstream": compact[0]}
        if compact:
            return {"result": "needs_input", "reason": "name_or_alias", "candidates": compact}
        return {"result": "unresolved", "reason": "no_registered_workstream"}

    def update_workstream(
        self,
        workstream_id: str,
        update: WorkstreamUpdateInput,
    ) -> dict[str, Any]:
        ensure_no_secret_material(update.model_dump(mode="json", exclude_none=True))
        workstream = self._repository.get_workstream(workstream_id)
        if not workstream:
            raise NotFoundError(f"Workstream not found: {workstream_id}")
        if workstream["status"] == "merged":
            raise ConflictError("Merged workstreams cannot be updated")
        now = utc_now()
        values: dict[str, Any] = {"updated_at": now}
        for field in ("display_name", "summary", "status"):
            if field in update.model_fields_set:
                values[field] = getattr(update, field)
        if "status" in update.model_fields_set:
            values["archived_at"] = now if update.status == "archived" else None
        display_name = update.display_name or str(workstream["display_name"])
        aliases: list[tuple[str, str]] | None = None
        if update.aliases is not None:
            aliases = [(display_name, "name")]
            aliases.extend(
                (item, "name") if isinstance(item, str) else (item.alias, item.alias_type)
                for item in update.aliases
            )
            normalized = [normalize_exact_label(alias) for alias, _ in aliases]
            if len(normalized) != len(set(normalized)):
                raise ValidationError("Workstream update repeats a normalized alias")
        change_id = new_id("CHG", now)
        with self._repository.transaction():
            self._repository.update_workstream(workstream_id, values)
            if aliases is not None:
                self._repository.replace_workstream_aliases(
                    workstream_id,
                    [
                        {
                            "workstream_id": workstream_id,
                            "alias": alias,
                            "normalized_alias": normalize_exact_label(alias),
                            "alias_type": alias_type,
                            "created_at": now,
                        }
                        for alias, alias_type in aliases
                    ],
                )
            elif "display_name" in update.model_fields_set:
                self._repository.insert_workstream_alias(
                    {
                        "workstream_id": workstream_id,
                        "alias": display_name,
                        "normalized_alias": normalize_exact_label(display_name),
                        "alias_type": "name",
                        "created_at": now,
                    }
                )
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "workstream",
                    "entity_id": workstream_id,
                    "operation": "corrected" if "display_name" in update.model_fields_set or aliases is not None else "updated",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(
                        {
                            "fields": sorted(update.model_fields_set - {"correction_reason"}),
                            "correction_reason": update.correction_reason,
                        }
                    ),
                }
            )
        return {"result": "updated", "workstream": self.get_workstream(workstream_id), "change_id": change_id}

    def merge_workstream(
        self,
        source_workstream_id: str,
        request: WorkstreamMergeInput,
    ) -> dict[str, Any]:
        ensure_no_secret_material(request.model_dump(mode="json"))
        if source_workstream_id == request.target_workstream_id:
            raise ValidationError("A workstream cannot be merged into itself")
        source = self._repository.get_workstream(source_workstream_id)
        target = self._repository.get_workstream(request.target_workstream_id)
        if not source:
            raise NotFoundError(f"Workstream not found: {source_workstream_id}")
        if not target:
            raise NotFoundError(f"Workstream not found: {request.target_workstream_id}")
        if source["status"] == "merged":
            raise ConflictError("Source workstream is already merged")
        if target["status"] == "merged":
            raise ConflictError("Target workstream is merged; resolve its active successor")
        if source["project_id"] != target["project_id"]:
            raise ConflictError("Workstreams can be merged only within the same project")
        now = utc_now()
        change_id = new_id("CHG", now)
        with self._repository.transaction():
            self._repository.merge_workstream(
                source_workstream_id,
                request.target_workstream_id,
                now=now,
            )
            self._repository.update_workstream(
                source_workstream_id,
                {
                    "status": "merged",
                    "merged_into_workstream_id": request.target_workstream_id,
                    "archived_at": now,
                    "updated_at": now,
                },
            )
            self._repository.update_workstream(request.target_workstream_id, {"updated_at": now})
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "workstream",
                    "entity_id": source_workstream_id,
                    "operation": "merged",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(
                        {
                            "target_workstream_id": request.target_workstream_id,
                            "rationale": request.rationale,
                            "merge_authority": request.merge_authority,
                        }
                    ),
                }
            )
        return {
            "result": "merged",
            "source_workstream_id": source_workstream_id,
            "target": self.get_workstream(request.target_workstream_id),
            "change_id": change_id,
        }

    def resolve_project(self, request: ProjectResolveInput) -> dict[str, Any]:
        if request.project_id:
            project = self._repository.get_project(request.project_id)
            if project:
                redirected_from = None
                if project["status"] == "merged" and project["merged_into_project_id"]:
                    redirected_from = project["id"]
                    project = self._repository.get_project(project["merged_into_project_id"])
                    if not project:
                        raise ConflictError("Merged project successor is missing")
                return {
                    "result": "resolved",
                    "reason": "merged_successor" if redirected_from else "explicit_id",
                    "project": self._compact_project(project),
                    **({"redirected_from": redirected_from} if redirected_from else {}),
                }
        candidates: dict[str, dict[str, Any]] = {}
        reason = "unresolved"
        if request.locator_type and request.locator:
            probe = ProjectLocatorInput(
                locator_type=request.locator_type,
                value=request.locator,
                scope="device" if request.locator_type == "workspace_root" else "global",
                device_id=self._device_id if request.locator_type == "workspace_root" else None,
            )
            normalized, device_id = normalize_project_locator(probe)
            for project in self._repository.find_project_by_locator(
                request.locator_type, normalized, device_id=device_id
            ):
                if project["status"] == "merged" and project["merged_into_project_id"]:
                    successor = self._repository.get_project(project["merged_into_project_id"])
                    if successor:
                        project = successor
                candidates[project["id"]] = project
            if candidates:
                reason = "locator"
        if not candidates and request.name_or_alias:
            normalized = normalize_project_name(request.name_or_alias)
            for project in self._repository.find_projects_by_name(normalized):
                if project["status"] == "merged" and project["merged_into_project_id"]:
                    successor = self._repository.get_project(project["merged_into_project_id"])
                    if successor:
                        project = successor
                candidates[project["id"]] = project
            if candidates:
                reason = "name_or_alias"
        projects = [self._compact_project(project) for project in candidates.values()]
        if len(projects) == 1:
            return {"result": "resolved", "reason": reason, "project": projects[0]}
        if projects:
            return {"result": "needs_input", "reason": reason, "candidates": projects}
        return {"result": "unresolved", "reason": "no_registered_project"}

    def propose_project(
        self,
        proposal: ProjectProposalInput,
        *,
        agent: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        ensure_no_secret_material(proposal.model_dump(mode="json", exclude_none=True))
        if self._repository.get_project(proposal.suggested_project_id):
            raise ConflictError(f"Project already exists: {proposal.suggested_project_id}")
        for record_id in proposal.affected_record_ids:
            self._require_record(record_id)
        for locator in proposal.locators:
            candidate = locator
            if candidate.scope == "device" and not candidate.device_id:
                candidate = candidate.model_copy(update={"device_id": self._device_id})
            normalized, locator_device = normalize_project_locator(candidate)
            matches = self._repository.find_project_by_locator(
                candidate.locator_type, normalized, device_id=locator_device
            )
            if matches:
                raise ConflictError(
                    f"Locator already resolves to registered project: {matches[0]['id']}"
                )
        now = utc_now()
        proposal_id = new_id("PROJPROP", now)
        change_id = new_id("CHG", now)
        value = proposal.model_dump(mode="json", exclude_none=True)
        with self._repository.transaction():
            self._repository.insert_project_proposal(
                {
                    "proposal_id": proposal_id,
                    "suggested_project_id": proposal.suggested_project_id,
                    "display_name": proposal.display_name,
                    "normalized_display_name": normalize_project_name(proposal.display_name),
                    "confidence": proposal.confidence,
                    "existence_basis": proposal.existence_basis,
                    "proposal_json": canonical_json(value),
                    "status": "pending",
                    "created_at": now,
                    "proposed_by_agent": agent,
                    "proposed_by_session": session_id,
                    "proposed_on_device": self._device_id,
                    "reviewed_at": None,
                    "resolved_project_id": None,
                    "rejection_reason": None,
                }
            )
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "project-proposal",
                    "entity_id": proposal_id,
                    "operation": "proposed",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(
                        {
                            "suggested_project_id": proposal.suggested_project_id,
                            "confidence": proposal.confidence,
                        }
                    ),
                }
            )
        return {"result": "proposed", "proposal_id": proposal_id, "change_id": change_id}

    def list_project_proposals(self, *, status: str = "pending", limit: int = 100) -> dict[str, Any]:
        proposals = []
        for row in self._repository.list_project_proposals(status=status, limit=limit):
            proposal = json.loads(row["proposal_json"])
            proposals.append(
                {
                    "proposal_id": row["proposal_id"],
                    "status": row["status"],
                    "suggested_project_id": row["suggested_project_id"],
                    "display_name": row["display_name"],
                    "confidence": row["confidence"],
                    "existence_basis": row["existence_basis"],
                    "rationale": proposal["rationale"],
                    "affected_record_count": len(proposal.get("affected_record_ids", [])),
                    "locator_count": len(proposal.get("locators", [])),
                    "evidence_count": len(proposal.get("evidence", [])),
                    "created_at": row["created_at"],
                    "proposed_by_agent": row["proposed_by_agent"],
                    "proposed_by_session": row["proposed_by_session"],
                }
            )
        return {"count": len(proposals), "limit": limit, "proposals": proposals}

    def approve_project_proposal(
        self,
        proposal_id: str,
        approval: ProjectApprovalInput,
        *,
        agent: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        row = self._repository.get_project_proposal(proposal_id)
        if not row or row["status"] != "pending":
            raise NotFoundError(f"Pending project proposal not found: {proposal_id}")
        proposal = ProjectProposalInput.model_validate(json.loads(row["proposal_json"]))
        registration = ProjectRegistrationInput(
            project_id=approval.project_id or proposal.suggested_project_id,
            display_name=approval.display_name or proposal.display_name,
            summary=proposal.summary,
            existence_basis=approval.existence_basis or proposal.existence_basis,
            aliases=proposal.aliases,
            locators=proposal.locators,
            evidence=proposal.evidence,
            registration_authority=approval.registration_authority,
        )
        with self._repository.transaction():
            response = self._insert_project(registration, agent=agent, session_id=session_id)
            proposal_change_id = new_id("CHG")
            self._repository.resolve_project_proposal(
                proposal_id,
                status="approved",
                reviewed_at=utc_now(),
                resolved_project_id=response["project"]["id"],
            )
            self._repository.insert_change(
                {
                    "change_id": proposal_change_id,
                    "entity_type": "project-proposal",
                    "entity_id": proposal_id,
                    "operation": "approved",
                    "occurred_at": utc_now(),
                    "device_id": self._device_id,
                    "payload_json": canonical_json(
                        {"resolved_project_id": response["project"]["id"]}
                    ),
                }
            )
        return {
            **response,
            "result": "approved",
            "proposal_id": proposal_id,
            "proposal_change_id": proposal_change_id,
        }

    def reject_project_proposal(self, proposal_id: str, *, reason: str) -> dict[str, Any]:
        row = self._repository.get_project_proposal(proposal_id)
        if not row or row["status"] != "pending":
            raise NotFoundError(f"Pending project proposal not found: {proposal_id}")
        if not reason.strip():
            raise ValidationError("Project proposal rejection requires a reason")
        now = utc_now()
        change_id = new_id("CHG", now)
        with self._repository.transaction():
            self._repository.resolve_project_proposal(
                proposal_id,
                status="rejected",
                reviewed_at=now,
                rejection_reason=reason,
            )
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "project-proposal",
                    "entity_id": proposal_id,
                    "operation": "rejected",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json({"reason": reason}),
                }
            )
        return {"result": "rejected", "proposal_id": proposal_id, "change_id": change_id}

    def propose_workstream(
        self,
        proposal: WorkstreamProposalInput,
        *,
        agent: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        ensure_no_secret_material(proposal.model_dump(mode="json", exclude_none=True))
        if not self._repository.project_exists(proposal.project_id):
            raise ValidationError(f"Project is not registered: {proposal.project_id}")
        if self._repository.get_workstream(proposal.suggested_workstream_id):
            raise ConflictError(f"Workstream already exists: {proposal.suggested_workstream_id}")
        for record_id in proposal.affected_record_ids:
            self._require_record(record_id)
        now = utc_now()
        proposal_id = new_id("WSPROP", now)
        change_id = new_id("CHG", now)
        with self._repository.transaction():
            self._repository.insert_workstream_proposal(
                {
                    "proposal_id": proposal_id,
                    "suggested_workstream_id": proposal.suggested_workstream_id,
                    "project_id": proposal.project_id,
                    "display_name": proposal.display_name,
                    "normalized_display_name": normalize_exact_label(proposal.display_name),
                    "confidence": proposal.confidence,
                    "proposal_json": canonical_json(
                        proposal.model_dump(mode="json", exclude_none=True)
                    ),
                    "status": "pending",
                    "created_at": now,
                    "proposed_by_agent": agent,
                    "proposed_by_session": session_id,
                    "proposed_on_device": self._device_id,
                    "reviewed_at": None,
                    "resolved_workstream_id": None,
                    "rejection_reason": None,
                }
            )
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "workstream-proposal",
                    "entity_id": proposal_id,
                    "operation": "proposed",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(
                        {
                            "suggested_workstream_id": proposal.suggested_workstream_id,
                            "project_id": proposal.project_id,
                            "confidence": proposal.confidence,
                        }
                    ),
                }
            )
        return {"result": "proposed", "proposal_id": proposal_id, "change_id": change_id}

    def list_workstream_proposals(
        self,
        *,
        status: str = "pending",
        limit: int = 100,
    ) -> dict[str, Any]:
        proposals = []
        for row in self._repository.list_workstream_proposals(status=status, limit=limit):
            proposal = json.loads(row["proposal_json"])
            proposals.append(
                {
                    "proposal_id": row["proposal_id"],
                    "status": row["status"],
                    "suggested_workstream_id": row["suggested_workstream_id"],
                    "project_id": row["project_id"],
                    "display_name": row["display_name"],
                    "confidence": row["confidence"],
                    "rationale": proposal["rationale"],
                    "affected_record_count": len(proposal.get("affected_record_ids", [])),
                    "created_at": row["created_at"],
                    "proposed_by_agent": row["proposed_by_agent"],
                    "proposed_by_session": row["proposed_by_session"],
                }
            )
        return {"count": len(proposals), "limit": limit, "proposals": proposals}

    def approve_workstream_proposal(
        self,
        proposal_id: str,
        approval: WorkstreamApprovalInput,
        *,
        agent: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        row = self._repository.get_workstream_proposal(proposal_id)
        if not row or row["status"] != "pending":
            raise NotFoundError(f"Pending workstream proposal not found: {proposal_id}")
        proposal = WorkstreamProposalInput.model_validate(json.loads(row["proposal_json"]))
        registration = WorkstreamRegistrationInput(
            workstream_id=approval.workstream_id or proposal.suggested_workstream_id,
            project_id=approval.project_id or proposal.project_id,
            display_name=approval.display_name or proposal.display_name,
            summary=proposal.summary,
            aliases=proposal.aliases,
            registration_authority=approval.registration_authority,
        )
        with self._repository.transaction():
            response = self.register_workstream(
                registration,
                agent=agent,
                session_id=session_id,
            )
            proposal_change_id = new_id("CHG")
            now = utc_now()
            self._repository.resolve_workstream_proposal(
                proposal_id,
                status="approved",
                reviewed_at=now,
                resolved_workstream_id=response["workstream"]["id"],
            )
            self._repository.insert_change(
                {
                    "change_id": proposal_change_id,
                    "entity_type": "workstream-proposal",
                    "entity_id": proposal_id,
                    "operation": "approved",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(
                        {"resolved_workstream_id": response["workstream"]["id"]}
                    ),
                }
            )
        return {
            **response,
            "result": "approved",
            "proposal_id": proposal_id,
            "proposal_change_id": proposal_change_id,
        }

    def reject_workstream_proposal(self, proposal_id: str, *, reason: str) -> dict[str, Any]:
        row = self._repository.get_workstream_proposal(proposal_id)
        if not row or row["status"] != "pending":
            raise NotFoundError(f"Pending workstream proposal not found: {proposal_id}")
        if not reason.strip():
            raise ValidationError("Workstream proposal rejection requires a reason")
        now = utc_now()
        change_id = new_id("CHG", now)
        with self._repository.transaction():
            self._repository.resolve_workstream_proposal(
                proposal_id,
                status="rejected",
                reviewed_at=now,
                rejection_reason=reason,
            )
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "workstream-proposal",
                    "entity_id": proposal_id,
                    "operation": "rejected",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json({"reason": reason}),
                }
            )
        return {"result": "rejected", "proposal_id": proposal_id, "change_id": change_id}

    def checkpoint(
        self,
        checkpoint: CheckpointInput,
        *,
        idempotency_key: str | None,
        agent: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        ensure_no_secret_material(checkpoint.model_dump(mode="json", exclude_none=True))
        if checkpoint.pending:
            return self._create_pending(checkpoint, session_id=session_id)

        if idempotency_key:
            existing_response = self._repository.get_idempotent_response(idempotency_key)
            if existing_response is not None:
                return existing_response

        now = utc_now()
        fields_set = checkpoint.model_fields_set
        record_id = checkpoint.record_id
        if any(item.relationship == CONTAINMENT_RELATIONSHIP for item in checkpoint.relationships):
            raise ValidationError("Use parent_record_id instead of a raw part-of relationship")

        if not record_id and not checkpoint.title and session_id:
            bindings = self._repository.get_session_bindings(session_id, checkpoint.record_type)
            if len(bindings) == 1:
                record_id = bindings[0]["id"]
            elif len(bindings) > 1:
                raise ConflictError("Session has several active records; provide record_id or record_type")

        existing = self._repository.get_record(record_id) if record_id else None
        if record_id and existing is None:
            raise NotFoundError(f"Record not found: {record_id}")

        created = existing is None
        if created:
            record_type = checkpoint.record_type
            if not record_type:
                raise ValidationError("Creating a record requires record_type")
            handler = self._registry.get(record_type)
            if not checkpoint.title:
                raise ValidationError("Creating a record requires title")
            record_id = new_id(ID_PREFIXES[record_type], now)
            current_payload: dict[str, Any] = {}
            title = checkpoint.title
            summary = checkpoint.summary or ""
            project_id = checkpoint.project_id
            workstream_id = checkpoint.workstream_id
            status = checkpoint.status or handler.default_status
            started_at = to_utc_text(checkpoint.started_at, default=now)
        else:
            assert existing is not None and record_id is not None
            record_type = str(existing["record_type"])
            if checkpoint.record_type and checkpoint.record_type != record_type:
                raise ValidationError("Record type cannot be changed after creation")
            handler = self._registry.get(record_type)
            current_payload = self._repository.get_current_payload(existing)
            title = checkpoint.title if "title" in fields_set else str(existing["title"])
            summary = checkpoint.summary if "summary" in fields_set else str(existing["summary"])
            project_id = checkpoint.project_id if "project_id" in fields_set else existing["project_id"]
            workstream_id = checkpoint.workstream_id if "workstream_id" in fields_set else existing["workstream_id"]
            status = checkpoint.status if "status" in fields_set else str(existing["type_status"])
            started_at = str(existing["started_at"])

        requested_memberships: list[dict[str, str]] | None = None
        if checkpoint.project_memberships is not None:
            requested_memberships = [
                membership.model_dump(mode="python")
                for membership in checkpoint.project_memberships
            ]
        elif created and checkpoint.parent_record_id:
            inherited = self._repository.list_record_projects(checkpoint.parent_record_id)
            if len(inherited) > 1:
                raise ConflictError(
                    "Parent belongs to several projects; specify project_memberships for the child"
                )
            if inherited:
                requested_memberships = [
                    {
                        "project_id": inherited[0]["project_id"],
                        "role": inherited[0]["role"],
                    }
                ]
        elif "project_id" in fields_set and existing:
            if self._repository.list_record_projects(record_id):
                raise ValidationError(
                    "Record uses registered project memberships; update project_memberships instead"
                )
        if requested_memberships is not None:
            for membership in requested_memberships:
                if not self._repository.project_exists(membership["project_id"]):
                    raise ValidationError(
                        f"Project is not registered: {membership['project_id']}"
                    )
            project_id = next(
                (
                    membership["project_id"]
                    for membership in requested_memberships
                    if membership["role"] == "primary"
                ),
                None,
            )

        requested_workstreams: list[dict[str, str]] | None = None
        if checkpoint.workstream_memberships is not None:
            requested_workstreams = [
                membership.model_dump(mode="python")
                for membership in checkpoint.workstream_memberships
            ]
        elif created and checkpoint.parent_record_id:
            inherited_workstreams = self._repository.list_record_workstreams(
                checkpoint.parent_record_id
            )
            if len(inherited_workstreams) > 1:
                raise ConflictError(
                    "Parent belongs to several workstreams; specify "
                    "workstream_memberships for the child"
                )
            if inherited_workstreams:
                requested_workstreams = [
                    {
                        "workstream_id": inherited_workstreams[0]["workstream_id"],
                        "role": inherited_workstreams[0]["role"],
                    }
                ]
        elif "workstream_id" in fields_set and existing:
            if self._repository.list_record_workstreams(record_id):
                raise ValidationError(
                    "Record uses registered workstream memberships; update "
                    "workstream_memberships instead"
                )
        if requested_workstreams is not None:
            for membership in requested_workstreams:
                if not self._repository.workstream_exists(membership["workstream_id"]):
                    raise ValidationError(
                        f"Workstream is not registered: {membership['workstream_id']}"
                    )
            workstream_id = next(
                (
                    membership["workstream_id"]
                    for membership in requested_workstreams
                    if membership["role"] == "primary"
                ),
                None,
            )

        requested_facets = (
            self._normalized_labels(checkpoint.facets, field_name="facets")
            if checkpoint.facets is not None
            else None
        )
        requested_aliases = (
            self._normalized_labels(checkpoint.aliases, field_name="aliases")
            if checkpoint.aliases is not None
            else None
        )

        if checkpoint.payload is not None:
            proposed_payload = checkpoint.payload
        elif checkpoint.payload_patch is not None:
            proposed_payload = deep_merge(current_payload, checkpoint.payload_patch)
        else:
            proposed_payload = current_payload
        payload = handler.validate(proposed_payload, status)
        payload_json = canonical_json(payload)
        current_payload_json = canonical_json(current_payload)

        closed_at: str | None
        if status in handler.closed_statuses:
            closed_at = str(existing["closed_at"]) if existing and existing["closed_at"] else now
        else:
            closed_at = None

        metadata_changed = created or any(
            (
                title != (existing["title"] if existing else None),
                summary != (existing["summary"] if existing else None),
                project_id != (existing["project_id"] if existing else None),
                workstream_id != (existing["workstream_id"] if existing else None),
                status != (existing["type_status"] if existing else None),
                payload_json != current_payload_json,
                checkpoint.correction_reason is not None,
            )
        )

        revision_id: str | None = None
        inserted_events = 0
        inserted_links = 0
        inserted_relationships = 0
        removed_relationships = 0
        added_project_memberships = 0
        removed_project_memberships = 0
        added_workstream_memberships = 0
        removed_workstream_memberships = 0
        added_facets = 0
        removed_facets = 0
        added_aliases = 0
        removed_aliases = 0

        with self._repository.transaction():
            if created:
                self._repository.insert_record(
                    {
                        "id": record_id,
                        "record_type": record_type,
                        "schema_version": handler.schema_version,
                        "title": title,
                        "summary": summary,
                        "project_id": project_id,
                        "workstream_id": workstream_id,
                        "type_status": status,
                        "started_at": started_at,
                        "closed_at": closed_at,
                        "created_at": now,
                        "updated_at": now,
                        "current_revision_id": None,
                        "created_by_agent": agent,
                        "created_by_session": session_id,
                        "created_on_device": self._device_id,
                        "deleted_at": None,
                    }
                )

            current_parent = self._repository.get_parent(record_id)
            current_parent_id = str(current_parent["id"]) if current_parent else None
            if "parent_record_id" in fields_set and checkpoint.parent_record_id != current_parent_id:
                if not created and not checkpoint.correction_reason:
                    raise ValidationError("Changing parent_record_id requires correction_reason")
                if checkpoint.parent_record_id is not None:
                    self._validate_parent(record_id, checkpoint.parent_record_id)
                if current_parent_id is not None:
                    removed_relationships += int(
                        self._repository.delete_relationship(
                            record_id, CONTAINMENT_RELATIONSHIP, current_parent_id
                        )
                    )

            if requested_memberships is not None:
                current_memberships = self._repository.list_record_projects(record_id)
                current_pairs = {
                    (item["project_id"], item["role"]) for item in current_memberships
                }
                requested_pairs = {
                    (item["project_id"], item["role"]) for item in requested_memberships
                }
                added_project_memberships = len(requested_pairs - current_pairs)
                removed_project_memberships = len(current_pairs - requested_pairs)
                self._repository.replace_record_projects(
                    record_id,
                    [
                        {
                            "record_id": record_id,
                            "project_id": item["project_id"],
                            "role": item["role"],
                            "added_at": now,
                            "agent": agent,
                            "session_id": session_id,
                            "device_id": self._device_id,
                        }
                        for item in requested_memberships
                    ],
                )

            if requested_workstreams is not None:
                current_workstreams = self._repository.list_record_workstreams(record_id)
                current_pairs = {
                    (item["workstream_id"], item["role"])
                    for item in current_workstreams
                }
                requested_pairs = {
                    (item["workstream_id"], item["role"])
                    for item in requested_workstreams
                }
                added_workstream_memberships = len(requested_pairs - current_pairs)
                removed_workstream_memberships = len(current_pairs - requested_pairs)
                self._repository.replace_record_workstreams(
                    record_id,
                    [
                        {
                            "record_id": record_id,
                            "workstream_id": item["workstream_id"],
                            "role": item["role"],
                            "added_at": now,
                            "agent": agent,
                            "session_id": session_id,
                            "device_id": self._device_id,
                        }
                        for item in requested_workstreams
                    ],
                )

            if requested_facets is not None:
                current_facets = self._repository.list_record_facets(record_id)
                current_normalized = {normalize_exact_label(item) for item in current_facets}
                requested_normalized = {item[0] for item in requested_facets}
                added_facets = len(requested_normalized - current_normalized)
                removed_facets = len(current_normalized - requested_normalized)
                self._repository.replace_record_facets(record_id, requested_facets)

            if requested_aliases is not None:
                current_aliases = self._repository.list_record_aliases(record_id)
                current_normalized = {normalize_exact_label(item) for item in current_aliases}
                requested_normalized = {item[0] for item in requested_aliases}
                added_aliases = len(requested_normalized - current_normalized)
                removed_aliases = len(current_normalized - requested_normalized)
                self._repository.replace_record_aliases(
                    record_id, requested_aliases, added_at=now
                )

            if (
                "parent_record_id" in fields_set
                and checkpoint.parent_record_id is not None
                and checkpoint.parent_record_id != current_parent_id
            ):
                inserted_relationships += int(
                    self._repository.insert_relationship(
                        {
                            "relationship_id": new_id("REL", now),
                            "source_record_id": record_id,
                            "relationship": CONTAINMENT_RELATIONSHIP,
                            "target_record_id": checkpoint.parent_record_id,
                            "created_at": now,
                            "agent": agent,
                            "session_id": session_id,
                            "device_id": self._device_id,
                        }
                    )
                )

            if metadata_changed:
                revision_id = new_id("REV", now)
                revision_number = self._repository.next_revision_number(record_id)
                self._repository.insert_revision(
                    {
                        "revision_id": revision_id,
                        "record_id": record_id,
                        "revision_number": revision_number,
                        "schema_version": handler.schema_version,
                        "payload_json": payload_json,
                        "correction_reason": checkpoint.correction_reason,
                        "created_at": now,
                        "agent": agent,
                        "session_id": session_id,
                        "device_id": self._device_id,
                    }
                )
                self._repository.update_record(
                    record_id,
                    {
                        "schema_version": handler.schema_version,
                        "title": title,
                        "summary": summary,
                        "project_id": project_id,
                        "workstream_id": workstream_id,
                        "type_status": status,
                        "closed_at": closed_at,
                        "updated_at": now,
                        "current_revision_id": revision_id,
                    },
                )
            else:
                self._repository.update_record(record_id, {"updated_at": now})

            for event in checkpoint.events:
                event_time = to_utc_text(event.occurred_at, default=now)
                inserted_events += int(
                    self._repository.insert_event(
                        {
                            "event_id": new_id("EVT", event_time),
                            "record_id": record_id,
                            "event_type": event.event_type,
                            "occurred_at": event_time,
                            "summary": event.summary,
                            "payload_json": canonical_json(event.payload),
                            "agent": agent,
                            "session_id": session_id,
                            "device_id": self._device_id,
                            "idempotency_key": event.idempotency_key,
                        }
                    )
                )

            for link in checkpoint.links:
                inserted_links += int(
                    self._repository.insert_link(
                        {
                            "link_id": new_id("LINK", now),
                            "record_id": record_id,
                            "link_type": link.link_type,
                            "label": link.label,
                            "target": link.target,
                            "version_or_digest": link.version_or_digest,
                            "role": link.role or "",
                            "created_at": now,
                        }
                    )
                )

            for relationship in checkpoint.relationships:
                if not self._repository.record_exists(relationship.target_record_id):
                    raise NotFoundError(f"Related record not found: {relationship.target_record_id}")
                source_id, target_id = (
                    (record_id, relationship.target_record_id)
                    if relationship.direction == "outgoing"
                    else (relationship.target_record_id, record_id)
                )
                inserted_relationships += int(
                    self._repository.insert_relationship(
                        {
                            "relationship_id": new_id("REL", now),
                            "source_record_id": source_id,
                            "relationship": relationship.relationship,
                            "target_record_id": target_id,
                            "created_at": now,
                            "agent": agent,
                            "session_id": session_id,
                            "device_id": self._device_id,
                        }
                    )
                )

            if session_id:
                self._repository.bind_session(session_id, record_type, record_id, now)

            self._repository.refresh_search(record_id, title, summary, handler.searchable_text(payload))
            change_id = new_id("CHG", now)
            change_payload = checkpoint.model_dump(mode="json", exclude_none=True)
            if "parent_record_id" in fields_set:
                change_payload["parent_record_id"] = checkpoint.parent_record_id
            change_payload["record_id"] = record_id
            change_payload["record_type"] = record_type
            self._repository.insert_change(
                {
                    "change_id": change_id,
                    "entity_type": "record",
                    "entity_id": record_id,
                    "operation": "created" if created else "checkpointed",
                    "occurred_at": now,
                    "device_id": self._device_id,
                    "payload_json": canonical_json(change_payload),
                }
            )

            response = {
                "result": "created" if created else "updated",
                "record": self._compact_record(self._repository.get_record(record_id)),
                "revision_id": revision_id,
                "change_id": change_id,
                "inserted": {
                    "events": inserted_events,
                    "links": inserted_links,
                    "relationships": inserted_relationships,
                    "project_memberships": added_project_memberships,
                    "workstream_memberships": added_workstream_memberships,
                    "facets": added_facets,
                    "aliases": added_aliases,
                },
                "removed": {
                    "relationships": removed_relationships,
                    "project_memberships": removed_project_memberships,
                    "workstream_memberships": removed_workstream_memberships,
                    "facets": removed_facets,
                    "aliases": removed_aliases,
                },
            }
            response_parent = self._repository.get_parent(record_id)
            response["record"]["parent_record_id"] = (
                response_parent["id"] if response_parent else None
            )
            if idempotency_key:
                self._repository.save_idempotent_response(idempotency_key, response, now)
        return response

    @staticmethod
    def _has_exact_selector(request: ResolveInput | RetrieveInput) -> bool:
        return any(
            (
                request.external_reference,
                request.alias,
                request.cwd,
                request.branch,
                request.project_id,
            )
        )

    def _parent_scoped_records(
        self,
        request: ResolveInput | RetrieveInput,
    ) -> tuple[list[dict[str, Any]], str]:
        children = self._repository.find_children(
            str(request.parent_record_id), request.record_type
        )
        exact_matches: list[set[str]] = []
        if request.external_reference:
            exact_matches.append(
                {
                    str(record["id"])
                    for record in self._repository.find_by_link(request.external_reference)
                }
            )
        if request.alias:
            exact_matches.append(
                {
                    str(record["id"])
                    for record in self._repository.find_by_alias(
                        normalize_exact_label(request.alias)
                    )
                }
            )
        if any((request.cwd, request.branch, request.project_id)):
            exact_matches.append(
                {
                    str(record["id"])
                    for record in self._repository.find_by_context(
                        cwd=request.cwd,
                        branch=request.branch,
                        project_id=request.project_id,
                        parent_record_id=request.parent_record_id,
                    )
                }
            )
        if exact_matches:
            allowed_ids = {str(record["id"]) for record in children}
            for matching_ids in exact_matches:
                allowed_ids.intersection_update(matching_ids)
            return (
                [record for record in children if str(record["id"]) in allowed_ids],
                "parent_scope",
            )
        if request.hint and children:
            try:
                matching_ids = {
                    str(row["id"])
                    for row in self._repository.search_records(
                        fts_query(request.hint), limit=100
                    )
                }
            except sqlite3.OperationalError as exc:
                raise ValidationError(f"Invalid search input: {exc}") from exc
            return (
                [record for record in children if str(record["id"]) in matching_ids],
                "text_match",
            )
        return children, "parent_scope"

    def resolve(self, request: ResolveInput) -> dict[str, Any]:
        if request.record_id:
            record = self._require_record(request.record_id)
            if request.parent_record_id:
                parent = self._repository.get_parent(record["id"])
                if not parent or parent["id"] != request.parent_record_id:
                    raise ConflictError("Explicit record is not contained by parent_record_id")
            if request.session_id:
                with self._repository.transaction():
                    self._repository.bind_session(request.session_id, record["record_type"], record["id"], utc_now())
            return {"result": "resume", "reason": "explicit_record", "record": self._compact_record(record)}

        candidates: dict[str, dict[str, Any]] = {}
        reason = "no_match"
        parent_scope_miss = False
        if request.parent_record_id:
            self._require_record(request.parent_record_id)
            children, parent_reason = self._parent_scoped_records(request)
            candidates.update((record["id"], record) for record in children)
            if candidates:
                reason = parent_reason
            else:
                parent_scope_miss = True
        if (
            request.session_id
            and not candidates
            and not (request.parent_record_id and self._has_exact_selector(request))
        ):
            for record in self._repository.get_session_bindings(request.session_id, request.record_type):
                candidates[record["id"]] = record
            if candidates and reason == "no_match":
                reason = "session_binding"
        if not candidates and request.external_reference:
            for record in self._repository.find_by_link(request.external_reference):
                if request.record_type is None or record["record_type"] == request.record_type:
                    candidates[record["id"]] = record
            if candidates:
                reason = "external_reference"
        if not candidates and request.alias:
            for record in self._repository.find_by_alias(
                normalize_exact_label(request.alias)
            ):
                if request.record_type is None or record["record_type"] == request.record_type:
                    candidates[record["id"]] = record
            if candidates:
                reason = "alias"
        if not candidates:
            for record in self._repository.find_by_context(
                cwd=request.cwd, branch=request.branch, project_id=request.project_id
            ):
                if request.record_type is None or record["record_type"] == request.record_type:
                    candidates[record["id"]] = record
            if candidates:
                reason = "context_match"
        if not candidates and request.hint:
            try:
                for record in self._repository.search_records(fts_query(request.hint), limit=5):
                    if request.record_type is None or record["record_type"] == request.record_type:
                        candidates[record["id"]] = record
            except sqlite3.OperationalError as exc:
                raise ValidationError(f"Invalid search input: {exc}") from exc
            if candidates:
                reason = "text_match"

        records = [self._compact_record(record) for record in candidates.values()]
        if len(records) == 1 and reason != "text_match" and not parent_scope_miss:
            record = records[0]
            if request.session_id:
                with self._repository.transaction():
                    self._repository.bind_session(request.session_id, record["record_type"], record["id"], utc_now())
            return {"result": "resume", "reason": reason, "record": record}
        if records:
            resolved_reason = "global_match_outside_parent" if parent_scope_miss else reason
            return {"result": "needs_input", "reason": resolved_reason, "candidates": records[:5]}
        result = {
            "result": "create",
            "reason": "no_matching_record",
            "proposed_record_type": request.record_type or "work-item",
        }
        if request.parent_record_id:
            result["parent_record_id"] = request.parent_record_id
        return result

    def retrieve(self, request: RetrieveInput) -> dict[str, Any]:
        """Resolve and read a record without binding sessions or mutating storage."""

        if request.record_id:
            record = self._require_record(request.record_id)
            if request.record_type and record["record_type"] != request.record_type:
                raise ConflictError("Explicit record does not match record_type")
            if request.parent_record_id:
                parent = self._repository.get_parent(record["id"])
                if not parent or parent["id"] != request.parent_record_id:
                    raise ConflictError("Explicit record is not contained by parent_record_id")
            return self._retrieved_view(record, request, tier=1, reason="explicit_record")

        candidates: dict[str, dict[str, Any]] = {}
        tier = 0
        reason = "no_match"
        parent_scope_miss = False
        if request.parent_record_id:
            self._require_record(request.parent_record_id)
            children, parent_reason = self._parent_scoped_records(request)
            candidates.update((record["id"], record) for record in children)
            if candidates:
                tier, reason = 2, parent_reason
            else:
                parent_scope_miss = True
        if not candidates and request.external_reference:
            for record in self._repository.find_by_link(request.external_reference):
                if request.record_type is None or record["record_type"] == request.record_type:
                    candidates[record["id"]] = record
            if candidates:
                tier, reason = 3, "external_reference"
        if not candidates and request.alias:
            for record in self._repository.find_by_alias(
                normalize_exact_label(request.alias)
            ):
                if request.record_type is None or record["record_type"] == request.record_type:
                    candidates[record["id"]] = record
            if candidates:
                tier, reason = 4, "alias"
        if not candidates:
            for record in self._repository.find_by_context(
                cwd=request.cwd, branch=request.branch, project_id=request.project_id
            ):
                if request.record_type is None or record["record_type"] == request.record_type:
                    candidates[record["id"]] = record
            if candidates:
                tier, reason = 5, "context_match"
        if not candidates and request.hint:
            try:
                for record in self._repository.search_records(
                    fts_query(request.hint), limit=5
                ):
                    if request.record_type is None or record["record_type"] == request.record_type:
                        candidates[record["id"]] = record
            except sqlite3.OperationalError as exc:
                raise ValidationError(f"Invalid search input: {exc}") from exc
            if candidates:
                tier, reason = 6, "text_match"

        records = list(candidates.values())
        if len(records) == 1 and reason != "text_match" and not parent_scope_miss:
            return self._retrieved_view(records[0], request, tier=tier, reason=reason)
        if records:
            return {
                "result": "needs_input",
                "tier": tier,
                "tier_name": reason,
                "reason": "global_match_outside_parent" if parent_scope_miss else reason,
                "candidates": [self._compact_record(item) for item in records[:5]],
            }
        return {
            "result": "unresolved",
            "tier": None,
            "tier_name": None,
            "reason": "no_matching_record",
        }

    def query(self, request: QueryInput) -> dict[str, Any]:
        clauses: list[str] = []
        parameters: list[Any] = []
        for column, value in (
            ("record_type", request.record_type),
            ("type_status", request.status),
        ):
            if value is not None:
                clauses.append(f"r.{column} = ?")
                parameters.append(value)
        project_ids = list(
            dict.fromkeys(
                [
                    project_id
                    for project_id in [request.project_id, *request.project_ids]
                    if project_id
                ]
            )
        )
        if project_ids:
            role_clause = " AND rp.role = ?" if request.project_role else ""
            legacy_fallback = request.project_role in {None, "primary"}
            if request.project_match == "any":
                placeholders = ", ".join("?" for _ in project_ids)
                membership = (
                    "EXISTS (SELECT 1 FROM record_projects rp WHERE rp.record_id = r.id "
                    f"AND rp.project_id IN ({placeholders}){role_clause})"
                )
                project_parameters: list[Any] = [*project_ids]
                if request.project_role:
                    project_parameters.append(request.project_role)
                if legacy_fallback:
                    membership += f" OR r.project_id IN ({placeholders})"
                    project_parameters.extend(project_ids)
                clauses.append(f"({membership})")
                parameters.extend(project_parameters)
            else:
                for project_id in project_ids:
                    membership = (
                        "EXISTS (SELECT 1 FROM record_projects rp WHERE rp.record_id = r.id "
                        f"AND rp.project_id = ?{role_clause})"
                    )
                    project_parameters = [project_id]
                    if request.project_role:
                        project_parameters.append(request.project_role)
                    if legacy_fallback:
                        membership += " OR r.project_id = ?"
                        project_parameters.append(project_id)
                    clauses.append(f"({membership})")
                    parameters.extend(project_parameters)
        workstream_ids = list(
            dict.fromkeys(
                [
                    workstream_id
                    for workstream_id in [request.workstream_id, *request.workstream_ids]
                    if workstream_id
                ]
            )
        )
        if workstream_ids:
            role_clause = " AND rw.role = ?" if request.workstream_role else ""
            legacy_fallback = request.workstream_role in {None, "primary"}
            if request.workstream_match == "any":
                placeholders = ", ".join("?" for _ in workstream_ids)
                membership = (
                    "EXISTS (SELECT 1 FROM record_workstreams rw WHERE rw.record_id = r.id "
                    f"AND rw.workstream_id IN ({placeholders}){role_clause})"
                )
                workstream_parameters: list[Any] = [*workstream_ids]
                if request.workstream_role:
                    workstream_parameters.append(request.workstream_role)
                if legacy_fallback:
                    membership += f" OR r.workstream_id IN ({placeholders})"
                    workstream_parameters.extend(workstream_ids)
                clauses.append(f"({membership})")
                parameters.extend(workstream_parameters)
            else:
                for workstream_id in workstream_ids:
                    membership = (
                        "EXISTS (SELECT 1 FROM record_workstreams rw WHERE rw.record_id = r.id "
                        f"AND rw.workstream_id = ?{role_clause})"
                    )
                    workstream_parameters = [workstream_id]
                    if request.workstream_role:
                        workstream_parameters.append(request.workstream_role)
                    if legacy_fallback:
                        membership += " OR r.workstream_id = ?"
                        workstream_parameters.append(workstream_id)
                    clauses.append(f"({membership})")
                    parameters.extend(workstream_parameters)
        normalized_facets = list(
            dict.fromkeys(normalize_exact_label(value) for value in request.facets)
        )
        if normalized_facets:
            if request.facet_match == "any":
                placeholders = ", ".join("?" for _ in normalized_facets)
                clauses.append(
                    "EXISTS (SELECT 1 FROM record_tags rt "
                    "JOIN tags t ON t.id = rt.tag_id WHERE rt.record_id = r.id "
                    f"AND t.normalized_name IN ({placeholders}))"
                )
                parameters.extend(normalized_facets)
            else:
                for facet in normalized_facets:
                    clauses.append(
                        "EXISTS (SELECT 1 FROM record_tags rt "
                        "JOIN tags t ON t.id = rt.tag_id WHERE rt.record_id = r.id "
                        "AND t.normalized_name = ?)"
                    )
                    parameters.append(facet)
        normalized_aliases = list(
            dict.fromkeys(normalize_exact_label(value) for value in request.aliases)
        )
        if normalized_aliases:
            placeholders = ", ".join("?" for _ in normalized_aliases)
            clauses.append(
                "EXISTS (SELECT 1 FROM record_aliases ra WHERE ra.record_id = r.id "
                f"AND ra.normalized_alias IN ({placeholders}))"
            )
            parameters.extend(normalized_aliases)
        if any((request.link_type, request.link_role, request.link_target)):
            link_clauses = ["rl.record_id = r.id"]
            if request.link_type:
                link_clauses.append("rl.link_type = ?")
                parameters.append(request.link_type)
            if request.link_role is not None:
                link_clauses.append("rl.role = ?")
                parameters.append(request.link_role)
            if request.link_target:
                link_clauses.append("rl.target = ?")
                parameters.append(request.link_target)
            clauses.append(
                "EXISTS (SELECT 1 FROM record_links rl WHERE "
                + " AND ".join(link_clauses)
                + ")"
            )
        if request.parent_record_id:
            self._require_record(request.parent_record_id)
            clauses.append(
                "EXISTS (SELECT 1 FROM record_relationships parent_rel "
                "WHERE parent_rel.source_record_id = r.id "
                "AND parent_rel.relationship = 'part-of' AND parent_rel.target_record_id = ?)"
            )
            parameters.append(request.parent_record_id)
        if request.ancestor_record_id:
            self._require_record(request.ancestor_record_id)
        if request.related_record_id:
            self._require_record(request.related_record_id)
            relation_clause = ""
            relation_parameters: list[Any] = []
            type_clause = " AND related_rel.relationship = ?" if request.relationship else ""
            if request.relationship_direction in {"outgoing", "either"}:
                relation_clause = (
                    "(related_rel.source_record_id = r.id AND related_rel.target_record_id = ?"
                    + type_clause
                    + ")"
                )
                relation_parameters.append(request.related_record_id)
                if request.relationship:
                    relation_parameters.append(request.relationship)
            if request.relationship_direction in {"incoming", "either"}:
                incoming = (
                    "(related_rel.target_record_id = r.id AND related_rel.source_record_id = ?"
                    + type_clause
                    + ")"
                )
                relation_clause = f"{relation_clause} OR {incoming}" if relation_clause else incoming
                relation_parameters.append(request.related_record_id)
                if request.relationship:
                    relation_parameters.append(request.relationship)
            clauses.append(
                "EXISTS (SELECT 1 FROM record_relationships related_rel WHERE "
                + relation_clause
                + ")"
            )
            parameters.extend(relation_parameters)
        selected_fields = request.fields or list(DEFAULT_FIELDS)
        unknown_fields = set(selected_fields) - QUERY_FIELDS
        if unknown_fields:
            raise ValidationError(f"Unsupported query fields: {', '.join(sorted(unknown_fields))}")
        date_column = {"started": "started_at", "closed": "closed_at", "updated": "updated_at"}[request.basis]
        from_time = to_utc_text(request.from_time)
        to_time = to_utc_text(request.to_time)
        if request.local_day:
            try:
                local_zone = ZoneInfo(self._timezone_name)
            except ZoneInfoNotFoundError as exc:
                raise ValidationError(f"Unknown configured timezone: {self._timezone_name}") from exc
            local_start = datetime.combine(request.local_day, time.min, tzinfo=local_zone)
            from_time = to_utc_text(local_start)
            to_time = to_utc_text(local_start + timedelta(days=1))
        try:
            rows = self._repository.query_records(
                clauses=clauses,
                parameters=parameters,
                fts_query=fts_query(request.text) if request.text else None,
                date_column=date_column,
                from_time=from_time,
                to_time=to_time,
                limit=request.limit + 1,
                offset=request.offset,
                ancestor_record_id=request.ancestor_record_id,
                hierarchy_depth=self.max_containment_depth,
            )
        except sqlite3.OperationalError as exc:
            raise ValidationError(f"Invalid search input: {exc}") from exc

        has_more = len(rows) > request.limit
        results = []
        for row in rows[: request.limit]:
            result = {
                field: (
                    self._record_projects(str(row["id"]))
                    if field == "projects"
                    else self._record_workstreams(str(row["id"]))
                    if field == "workstreams"
                    else self._repository.list_record_facets(str(row["id"]))
                    if field == "facets"
                    else self._repository.list_record_aliases(str(row["id"]))
                    if field == "aliases"
                    else row[field]
                )
                for field in selected_fields
            }
            if "summary" in result and isinstance(result["summary"], str) and len(result["summary"]) > 500:
                result["summary"] = result["summary"][:497] + "..."
            results.append(result)
        response = {
            "count": len(results),
            "limit": request.limit,
            "offset": request.offset,
            "has_more": has_more,
            "next_offset": request.offset + len(results) if has_more else None,
            "results": results,
        }
        return self._apply_budget(response, request.max_chars, collection_key="results")

    def get(
        self,
        record_id: str,
        *,
        section: str = "manifest",
        max_events: int = 50,
        tree_depth: int | None = None,
        max_nodes: int | None = None,
        tree_offset: int = 0,
        graph_depth: int = 2,
        graph_max_nodes: int | None = None,
        relationship_types: Sequence[str] | None = None,
        record_types: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        record = self._require_record(record_id)
        payload = self._repository.get_current_payload(record)
        if section == "summary":
            return {"record": self._compact_record(record)}
        if section == "payload":
            return {"record_id": record_id, "payload": payload}
        if section in payload:
            return {"record_id": record_id, "section": section, "value": payload[section]}
        if section == "timeline":
            return {"record_id": record_id, "events": self._decoded_events(record_id, max_events)}
        if section == "history":
            return {"record_id": record_id, "revisions": self._decoded_revisions(record_id)}
        if section == "relationships":
            return {"record_id": record_id, "relationships": self._repository.list_relationships(record_id)}
        if section in {"resume", "task"}:
            return self._role_view(
                record,
                payload,
                view=section,
                max_events=max_events,
            )
        if section == "graph":
            return self._relationship_graph(
                record_id,
                depth=graph_depth,
                max_nodes=graph_max_nodes,
                relationship_types=relationship_types,
                record_types=record_types,
            )
        if section == "tree":
            return self._hierarchy_tree(
                record_id,
                requested_depth=tree_depth,
                requested_nodes=max_nodes,
                offset=tree_offset,
            )
        if section != "manifest":
            raise ValidationError(f"Unknown record section: {section}")
        return {
            "record": self._compact_record(record, include_dates=True),
            "payload": payload,
            "events": self._decoded_events(record_id, max_events),
            "links": self._repository.list_links(record_id),
            "relationships": self._repository.list_relationships(record_id),
        }

    def _role_view(
        self,
        record: Mapping[str, Any],
        payload: Mapping[str, Any],
        *,
        view: str,
        max_events: int,
    ) -> dict[str, Any]:
        record_id = str(record["id"])
        record_type = str(record["record_type"])
        outcome_fields = {
            "decision": (
                "decision",
                "rationale",
                "consequences",
                "decision_authority",
            ),
            "investigation": ("conclusion", "confidence"),
            "work-item": ("actions_summary", "result"),
        }[record_type]
        remaining_fields = {
            "decision": ("constraints",),
            "investigation": ("limitations", "unresolved_questions"),
            "work-item": ("remaining_work",),
        }[record_type]
        parent = self._repository.get_parent(record_id)
        children = self._repository.find_children(record_id)
        relationships = self._repository.list_relationships(record_id)
        result: dict[str, Any] = {
            "view": view,
            "record": self._compact_record(record, include_dates=True),
            "outcome": {
                key: payload[key]
                for key in outcome_fields
                if payload.get(key) not in (None, "", [])
            },
            "remaining": {
                key: payload[key]
                for key in remaining_fields
                if payload.get(key) not in (None, "", [])
            },
            "events": self._decoded_events(record_id, max_events),
            "parent": self._compact_record(parent) if parent else None,
            "children": [
                self._compact_record(child)
                for child in children[:ROLE_VIEW_COLLECTION_LIMIT]
            ],
            "children_total": len(children),
            "children_truncated": len(children) > ROLE_VIEW_COLLECTION_LIMIT,
            "relationships": self._relationship_synopses(
                record_id,
                limit=ROLE_VIEW_COLLECTION_LIMIT,
                relationships=relationships,
            ),
            "relationships_total": len(relationships),
            "relationships_truncated": len(relationships)
            > ROLE_VIEW_COLLECTION_LIMIT,
        }
        if view == "task":
            delegation = payload.get("delegation")
            result["delegation"] = delegation
            result["parent_synopsis"] = result["parent"]
            dependency_ids: list[str] = []
            for relationship in relationships:
                if (
                    relationship["source_record_id"] == record_id
                    and relationship["relationship"] == "depends-on"
                ):
                    dependency_ids.append(relationship["target_record_id"])
            if isinstance(delegation, Mapping):
                dependency_ids.extend(
                    str(value) for value in delegation.get("dependency_ids", [])
                )
            result["dependencies"] = self._compact_existing_records(dependency_ids)
            governing_ids = (
                [str(value) for value in delegation.get("governing_decision_ids", [])]
                if isinstance(delegation, Mapping)
                else []
            )
            result["governing_decisions"] = [
                item
                for item in self._compact_existing_records(governing_ids)
                if item["record_type"] == "decision"
            ]
        return result

    def _relationship_graph(
        self,
        record_id: str,
        *,
        depth: int,
        max_nodes: int | None,
        relationship_types: Sequence[str] | None,
        record_types: Sequence[str] | None,
    ) -> dict[str, Any]:
        if depth < 0 or depth > self.max_containment_depth:
            raise ValidationError(
                f"Graph depth must be between 0 and {self.max_containment_depth}"
            )
        node_limit = DEFAULT_TREE_NODE_LIMIT if max_nodes is None else max_nodes
        if node_limit < 1 or node_limit > self._max_tree_nodes:
            raise ValidationError(
                f"Graph node limit must be between 1 and configured maximum {self._max_tree_nodes}"
            )
        allowed_relationships = set(relationship_types or ())
        unknown_relationships = allowed_relationships - {
            "part-of", "informs", "implements", "depends-on", "supersedes", "continues"
        }
        if unknown_relationships:
            raise ValidationError(
                "Unknown relationship types: " + ", ".join(sorted(unknown_relationships))
            )
        allowed_record_types = set(record_types or ())
        unknown_record_types = allowed_record_types - set(self.record_types)
        if unknown_record_types:
            raise ValidationError(
                "Unknown record types: " + ", ".join(sorted(unknown_record_types))
            )
        root = self._require_record(record_id)
        seen = {record_id}
        queue: list[tuple[str, int]] = [(record_id, 0)]
        nodes = [{**self._compact_record(root), "depth": 0}]
        edges: list[dict[str, Any]] = []
        edge_limit = GRAPH_EDGE_LIMIT_MULTIPLIER * node_limit
        seen_edges: set[str] = set()
        nodes_truncated = False
        edges_truncated = False
        while queue and not edges_truncated:
            current_id, current_depth = queue.pop(0)
            if current_depth >= depth:
                continue
            for relationship in self._repository.list_relationships(current_id):
                if allowed_relationships and relationship["relationship"] not in allowed_relationships:
                    continue
                neighbor_id = (
                    relationship["target_record_id"]
                    if relationship["source_record_id"] == current_id
                    else relationship["source_record_id"]
                )
                neighbor = self._repository.get_record(neighbor_id)
                if not neighbor or neighbor["deleted_at"]:
                    continue
                if allowed_record_types and neighbor["record_type"] not in allowed_record_types:
                    continue
                if neighbor_id not in seen and len(nodes) >= node_limit:
                    nodes_truncated = True
                    continue
                edge_id = str(relationship["relationship_id"])
                if edge_id not in seen_edges:
                    if len(edges) >= edge_limit:
                        edges_truncated = True
                        break
                    edges.append(dict(relationship))
                    seen_edges.add(edge_id)
                if neighbor_id in seen:
                    continue
                seen.add(neighbor_id)
                nodes.append(
                    {**self._compact_record(neighbor), "depth": current_depth + 1}
                )
                queue.append((neighbor_id, current_depth + 1))
        return {
            "root_record_id": record_id,
            "depth": depth,
            "node_limit": node_limit,
            "relationship_types": sorted(allowed_relationships),
            "record_types": sorted(allowed_record_types),
            "truncated": nodes_truncated or edges_truncated,
            "nodes_truncated": nodes_truncated,
            "edge_limit": edge_limit,
            "edges_truncated": edges_truncated,
            "nodes": nodes,
            "edges": edges,
        }

    def _hierarchy_tree(
        self,
        record_id: str,
        *,
        requested_depth: int | None,
        requested_nodes: int | None,
        offset: int,
    ) -> dict[str, Any]:
        configured_depth = self.max_containment_depth
        depth = min(self._default_tree_depth, configured_depth) if requested_depth is None else requested_depth
        if depth < 0 or depth > configured_depth:
            raise ValidationError(
                f"Tree depth must be between 0 and configured maximum {configured_depth}"
            )
        node_limit = DEFAULT_TREE_NODE_LIMIT if requested_nodes is None else requested_nodes
        if node_limit < 1 or node_limit > self._max_tree_nodes:
            raise ValidationError(
                f"Tree node limit must be between 1 and configured maximum {self._max_tree_nodes}"
            )
        if offset < 0:
            raise ValidationError("Tree offset must be non-negative")
        rows = self._repository.hierarchy_rows(
            record_id, depth=depth, limit=node_limit + 1, offset=offset
        )
        truncated = len(rows) > node_limit
        rows = rows[:node_limit]
        nodes: list[dict[str, Any]] = []
        for row in rows:
            node = self._compact_record(row)
            node["parent_record_id"] = row["parent_id"]
            node["depth"] = row["depth"]
            nodes.append(node)
        rollup_rows = self._repository.hierarchy_rollup(record_id, depth=depth)
        statuses: dict[str, int] = {}
        record_types: dict[str, int] = {}
        direct_children = 0
        descendants = 0
        for row in rollup_rows:
            count = int(row["count"])
            direct_children += int(row["direct_count"])
            descendants += count
            statuses[row["type_status"]] = statuses.get(row["type_status"], 0) + count
            record_types[row["record_type"]] = record_types.get(row["record_type"], 0) + count
        return {
            "root_record_id": record_id,
            "requested_depth": depth,
            "node_limit": node_limit,
            "offset": offset,
            "next_offset": offset + node_limit if truncated else None,
            "truncated": truncated,
            "rollup": {
                "direct_children": direct_children,
                "descendants": descendants,
                "statuses": dict(sorted(statuses.items())),
                "record_types": dict(sorted(record_types.items())),
            },
            "nodes": nodes,
        }

    def list_pending(self, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        if limit < 1 or limit > 100:
            raise ValidationError("Pending limit must be between 1 and 100")
        if offset < 0:
            raise ValidationError("Pending offset must be non-negative")
        rows = self._repository.list_pending(limit=limit + 1, offset=offset)
        has_more = len(rows) > limit
        captures = []
        for capture in rows[:limit]:
            candidate_ids = json.loads(capture["candidates_json"])
            exposed_candidate_ids = candidate_ids[:PENDING_CANDIDATE_LIMIT]
            captures.append(
                {
                    "pending_id": capture["pending_id"],
                    "session_id": capture["session_id"],
                    "proposed_record_type": capture["proposed_record_type"],
                    "reason": capture["reason"],
                    "candidates": exposed_candidate_ids,
                    "candidate_records": self._pending_candidates(
                        exposed_candidate_ids
                    ),
                    "candidates_total": len(candidate_ids),
                    "candidates_truncated": len(candidate_ids)
                    > PENDING_CANDIDATE_LIMIT,
                    "created_at": capture["created_at"],
                }
            )
        return {
            "count": len(captures),
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": offset + len(captures) if has_more else None,
            "pending": captures,
        }

    def resolve_pending(
        self,
        pending_id: str,
        resolution: PendingResolutionInput,
        *,
        agent: str | None,
    ) -> dict[str, Any]:
        capture = self._repository.get_pending(pending_id)
        if not capture or capture["status"] != "pending":
            raise NotFoundError(f"Pending capture not found: {pending_id}")
        raw = json.loads(capture["checkpoint_json"])
        raw["pending"] = False
        raw.pop("pending_reason", None)
        raw.pop("candidates", None)
        if resolution.record_id:
            raw["record_id"] = resolution.record_id
            raw.pop("record_type", None)
            raw.pop("title", None)
        else:
            raw.pop("record_id", None)
            raw["record_type"] = resolution.record_type
            raw["title"] = resolution.title
        checkpoint = CheckpointInput.model_validate(raw)
        response = self.checkpoint(
            checkpoint,
            idempotency_key=f"pending:{pending_id}",
            agent=agent,
            session_id=capture["session_id"],
        )
        with self._repository.transaction():
            self._repository.resolve_pending(pending_id, "resolved", utc_now())
        return {"result": "resolved", "pending_id": pending_id, "checkpoint": response}

    def discard_pending(self, pending_id: str) -> dict[str, Any]:
        capture = self._repository.get_pending(pending_id)
        if not capture or capture["status"] != "pending":
            raise NotFoundError(f"Pending capture not found: {pending_id}")
        with self._repository.transaction():
            self._repository.resolve_pending(pending_id, "discarded", utc_now())
        return {"result": "discarded", "pending_id": pending_id}

    def export_changes(self, since: str | None = None) -> list[dict[str, Any]]:
        changes = self._repository.export_changes(since)
        for change in changes:
            change["payload"] = json.loads(change.pop("payload_json"))
        return changes

    def changes(self, request: ChangesInput) -> dict[str, Any]:
        after_time = to_utc_text(request.after_time)
        rows = self._repository.list_changes(
            after_time=after_time,
            after_change_id=request.after_change_id,
            entity_types=request.entity_types,
            entity_ids=request.entity_ids,
            limit=request.limit + 1,
        )
        has_more = len(rows) > request.limit
        changes = []
        for row in rows[: request.limit]:
            row["payload"] = json.loads(row.pop("payload_json"))
            changes.append(row)
        next_cursor = None
        if has_more and changes:
            next_cursor = {
                "after_time": changes[-1]["occurred_at"],
                "after_change_id": changes[-1]["change_id"],
            }
        response = {
            "count": len(changes),
            "limit": request.limit,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "changes": changes,
        }
        return self._apply_budget(response, request.max_chars, collection_key="changes")

    def portfolio(self, request: PortfolioInput) -> dict[str, Any]:
        if request.project_id and not self._repository.get_project(request.project_id):
            raise NotFoundError(f"Project not found: {request.project_id}")
        if request.workstream_id and not self._repository.get_workstream(request.workstream_id):
            raise NotFoundError(f"Workstream not found: {request.workstream_id}")
        data = self._repository.portfolio(
            project_id=request.project_id,
            workstream_id=request.workstream_id,
            attention_limit=request.attention_limit,
        )
        return {
            "project_id": request.project_id,
            "workstream_id": request.workstream_id,
            "record_count": sum(int(group["count"]) for group in data["groups"]),
            "grouped_counts": data["groups"],
            "attention": [self._compact_record(row) for row in data["attention"]],
            "attention_limit": request.attention_limit,
            "pending_count": data["pending_count"],
        }

    def backup(self, destination: Path) -> dict[str, Any]:
        self._repository.backup(destination)
        return {"result": "backed_up", "destination": str(destination)}

    def doctor(self) -> dict[str, Any]:
        return {
            "result": "ok",
            "version": VERSION,
            "device_id": self._device_id,
            "timezone": self._timezone_name,
            "settings": self.settings(),
            "record_types": list(self.record_types),
            "counts": self._repository.counts(),
        }

    def render_markdown(self, result: Mapping[str, Any]) -> str:
        record = result.get("record")
        if not isinstance(record, Mapping):
            return "```json\n" + json.dumps(result, indent=2, ensure_ascii=False) + "\n```\n"
        lines = [f"# {record['title']}", ""]
        lines.extend(
            [
                f"- ID: `{record['id']}`",
                f"- Type: `{record['record_type']}`",
                f"- Status: `{record['type_status']}`",
            ]
        )
        projects = record.get("projects")
        if isinstance(projects, list) and projects:
            rendered_projects = ", ".join(
                f"`{item['project_id']}` ({item['role']})" for item in projects
            )
            lines.append(f"- Projects: {rendered_projects}")
        elif record.get("project_id"):
            lines.append(f"- Project: `{record['project_id']}`")
        if record.get("workstream_id"):
            lines.append(f"- Workstream: `{record['workstream_id']}`")
        if record.get("summary"):
            lines.extend(["", "## Summary", "", str(record["summary"])])
        payload = result.get("payload")
        if isinstance(payload, Mapping):
            lines.extend(["", "## Details"])
            for key, value in payload.items():
                if value in (None, "", []):
                    continue
                heading = key.replace("_", " ").title()
                lines.extend(["", f"### {heading}", ""])
                if isinstance(value, list):
                    lines.extend(
                        f"- {item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)}"
                        for item in value
                    )
                else:
                    lines.append(str(value))
        events = result.get("events")
        if isinstance(events, list) and events:
            lines.extend(["", "## Timeline", ""])
            for event in events:
                lines.append(f"- **{event['occurred_at']} - {event['event_type']}**: {event['summary']}")
        return "\n".join(lines).rstrip() + "\n"

    def _create_pending(self, checkpoint: CheckpointInput, *, session_id: str | None) -> dict[str, Any]:
        now = utc_now()
        pending_id = new_id("PEND", now)
        with self._repository.transaction():
            self._repository.insert_pending(
                {
                    "pending_id": pending_id,
                    "session_id": session_id,
                    "proposed_record_type": checkpoint.record_type,
                    "candidates_json": canonical_json(checkpoint.candidates),
                    "checkpoint_json": canonical_json(checkpoint.model_dump(mode="json", exclude_none=True)),
                    "reason": checkpoint.pending_reason,
                    "status": "pending",
                    "created_at": now,
                    "resolved_at": None,
                }
            )
        return {"result": "pending", "pending_id": pending_id, "reason": checkpoint.pending_reason}

    def _require_record(self, record_id: str) -> dict[str, Any]:
        record = self._repository.get_record(record_id)
        if not record or record["deleted_at"]:
            raise NotFoundError(f"Record not found: {record_id}")
        return record

    @staticmethod
    def _compact_project(project: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": project["id"],
            "display_name": project["display_name"],
            "summary": project["summary"],
            "status": project["status"],
            "existence_basis": project["existence_basis"],
            "project_created_at": project["project_created_at"],
            "registered_at": project["registered_at"],
            "archived_at": project["archived_at"],
            "updated_at": project["updated_at"],
            "merged_into_project_id": project["merged_into_project_id"],
        }

    @staticmethod
    def _compact_workstream(workstream: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": workstream["id"],
            "project_id": workstream["project_id"],
            "display_name": workstream["display_name"],
            "summary": workstream["summary"],
            "status": workstream["status"],
            "registered_at": workstream["registered_at"],
            "archived_at": workstream["archived_at"],
            "created_at": workstream["created_at"],
            "updated_at": workstream["updated_at"],
            "merged_into_workstream_id": workstream["merged_into_workstream_id"],
        }

    def _project_detail(self, project_id: str) -> dict[str, Any]:
        project = self._repository.get_project(project_id)
        if not project:
            raise NotFoundError(f"Project not found: {project_id}")
        return {
            **self._compact_project(project),
            "registration_authority": project["registration_authority"],
            "registered_by_agent": project["registered_by_agent"],
            "registered_by_session": project["registered_by_session"],
            "registered_on_device": project["registered_on_device"],
            "aliases": self._repository.list_project_aliases(project_id),
            "locators": self._repository.list_project_locators(project_id),
            "evidence": self._repository.list_project_evidence(project_id),
        }

    def _validate_parent(self, record_id: str, parent_record_id: str) -> None:
        if record_id == parent_record_id:
            raise ValidationError("A record cannot contain itself")
        parent = self._require_record(parent_record_id)
        if parent["record_type"] not in CONTAINMENT_PARENT_TYPES:
            raise ValidationError("Decisions cannot be containment parents")
        ancestors = self._repository.ancestor_chain(
            parent_record_id, limit=self.max_containment_depth + 1
        )
        if any(item["id"] == record_id for item in ancestors):
            raise ValidationError("Containment relationship would create a cycle")
        proposed_depth = len(ancestors) + 1
        deepest_descendant = proposed_depth + self._repository.subtree_height(record_id)
        if deepest_descendant > self.max_containment_depth:
            raise ValidationError(
                f"Containment depth {deepest_descendant} exceeds configured maximum "
                f"{self.max_containment_depth}"
            )

    def _compact_record(
        self,
        record: Mapping[str, Any] | None,
        *,
        include_dates: bool = False,
    ) -> dict[str, Any]:
        if record is None:
            raise NotFoundError("Record disappeared during operation")
        fields = list(DEFAULT_FIELDS)
        if include_dates:
            fields.extend(["started_at", "closed_at", "created_at"])
        result = {field: record[field] for field in fields}
        summary = result.get("summary")
        if isinstance(summary, str) and len(summary) > 500:
            result["summary"] = summary[:497] + "..."
        result["projects"] = self._record_projects(str(record["id"]))
        result["workstreams"] = self._record_workstreams(str(record["id"]))
        result["facets"] = self._repository.list_record_facets(str(record["id"]))
        result["aliases"] = self._repository.list_record_aliases(str(record["id"]))
        return result

    def _record_projects(self, record_id: str) -> list[dict[str, Any]]:
        return [
            {
                "project_id": item["project_id"],
                "display_name": item["display_name"],
                "role": item["role"],
                "status": item["project_status"],
                "added_at": item["added_at"],
            }
            for item in self._repository.list_record_projects(record_id)
        ]

    def _record_workstreams(self, record_id: str) -> list[dict[str, Any]]:
        return [
            {
                "workstream_id": item["workstream_id"],
                "project_id": item["project_id"],
                "display_name": item["display_name"],
                "role": item["role"],
                "status": item["workstream_status"],
                "added_at": item["added_at"],
            }
            for item in self._repository.list_record_workstreams(record_id)
        ]

    @staticmethod
    def _normalized_labels(
        values: Sequence[str], *, field_name: str
    ) -> list[tuple[str, str]]:
        normalized: list[tuple[str, str]] = []
        seen: set[str] = set()
        for value in values:
            display = value.strip()
            key = normalize_exact_label(display)
            if not key:
                raise ValidationError(f"{field_name} cannot contain blank values")
            if key in seen:
                raise ValidationError(f"{field_name} cannot repeat a normalized value")
            seen.add(key)
            normalized.append((key, display))
        return normalized

    def _relationship_synopses(
        self,
        record_id: str,
        *,
        limit: int,
        relationships: Sequence[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        results = []
        source = (
            list(relationships)
            if relationships is not None
            else self._repository.list_relationships(record_id)
        )
        for relationship in source[:limit]:
            outgoing = relationship["source_record_id"] == record_id
            related_id = (
                relationship["target_record_id"]
                if outgoing
                else relationship["source_record_id"]
            )
            related = self._repository.get_record(related_id)
            results.append(
                {
                    "relationship_id": relationship["relationship_id"],
                    "relationship": relationship["relationship"],
                    "direction": "outgoing" if outgoing else "incoming",
                    "related_record": self._compact_record(related)
                    if related and not related["deleted_at"]
                    else {"id": related_id, "missing": True},
                }
            )
        return results

    def _compact_existing_records(self, record_ids: Sequence[str]) -> list[dict[str, Any]]:
        results = []
        for record_id in dict.fromkeys(record_ids):
            record = self._repository.get_record(record_id)
            if record and not record["deleted_at"]:
                results.append(self._compact_record(record))
        return results

    def _pending_candidates(self, candidate_ids: Sequence[str]) -> list[dict[str, Any]]:
        return self._compact_existing_records([str(value) for value in candidate_ids])

    def _retrieved_view(
        self,
        record: Mapping[str, Any],
        request: RetrieveInput,
        *,
        tier: int,
        reason: str,
    ) -> dict[str, Any]:
        return {
            "result": "retrieved",
            "tier": tier,
            "tier_name": reason,
            "reason": reason,
            "record": self._compact_record(record),
            "view": self.get(
                str(record["id"]),
                section=request.view,
                max_events=request.max_events,
            ),
        }

    @staticmethod
    def _apply_budget(
        response: dict[str, Any],
        max_chars: int | None,
        *,
        collection_key: str,
    ) -> dict[str, Any]:
        if max_chars is None:
            return response
        items = list(response.get(collection_key, []))
        original_count = len(items)

        def render(item_count: int) -> tuple[dict[str, Any], int]:
            rendered = dict(response)
            selected = items[:item_count]
            truncated = item_count < original_count
            rendered[collection_key] = selected
            rendered["count"] = item_count
            rendered["budget"] = {
                "max_chars": max_chars,
                "used_chars": 0,
                "truncated": truncated,
                "omitted_items": original_count - item_count,
            }
            if truncated:
                rendered["has_more"] = True
                if "offset" in rendered:
                    rendered["next_offset"] = rendered["offset"] + item_count
                if collection_key == "changes":
                    rendered["next_cursor"] = {
                        "after_time": selected[-1]["occurred_at"],
                        "after_change_id": selected[-1]["change_id"],
                    }
            while True:
                used_chars = len(canonical_json(rendered))
                if rendered["budget"]["used_chars"] == used_chars:
                    return rendered, used_chars
                rendered["budget"]["used_chars"] = used_chars

        minimum_items = 1 if original_count else 0
        for item_count in range(original_count, minimum_items - 1, -1):
            rendered, used_chars = render(item_count)
            if used_chars <= max_chars:
                return rendered
        raise ValidationError(
            "max_chars is too small for the response envelope and one result item"
        )

    def _decoded_events(self, record_id: str, limit: int) -> list[dict[str, Any]]:
        events = self._repository.list_events(record_id, limit)
        for event in events:
            event["payload"] = json.loads(event.pop("payload_json"))
        return events

    def _decoded_revisions(self, record_id: str) -> list[dict[str, Any]]:
        revisions = self._repository.list_revisions(record_id)
        for revision in revisions:
            revision["payload"] = json.loads(revision.pop("payload_json"))
        return revisions
