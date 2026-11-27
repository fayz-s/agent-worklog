"""Conservative project discovery from bounded historical backfill metadata."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .backfill import BackfillStore
from .errors import ValidationError
from .project_models import ProjectLocatorInput
from .repository import SQLiteRepository
from .service import normalize_project_locator, normalize_project_name


def _locator_label(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme and parsed.netloc:
        value = Path(parsed.path.rstrip("/")).name
    elif Path(value).is_absolute():
        value = Path(value.rstrip("/")).name
    if value.casefold().endswith(".git"):
        value = value[:-4]
    return value


def _cluster_key(value: str) -> str:
    return normalize_project_name(re.sub(r"[-_]+", " ", _locator_label(value)))


def _locator(value: str, *, device_id: str) -> ProjectLocatorInput | None:
    parsed = urlsplit(value)
    if parsed.scheme and parsed.netloc:
        return ProjectLocatorInput(
            locator_type="repository_url",
            value=value,
            role="related",
            scope="global",
            verification_basis="historical backfill signal",
        )
    if Path(value).is_absolute():
        return ProjectLocatorInput(
            locator_type="workspace_root",
            value=value,
            role="related",
            scope="device",
            device_id=device_id,
            verification_basis="historical backfill signal",
        )
    return None


def _suggested_id(value: str) -> str:
    suggested = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    if not suggested or not suggested[0].isalpha():
        suggested = f"project-{suggested}" if suggested else "project"
    if len(suggested) < 2:
        suggested += "-project"
    return suggested[:100].rstrip("-")


def discover_project_clusters(
    store: BackfillStore,
    repository: SQLiteRepository,
    *,
    device_id: str,
    limit: int = 25,
    offset: int = 0,
    signal_limit: int = 1000,
) -> dict[str, Any]:
    """Resolve historical hints or emit reviewable proposals without writing projects."""

    if limit < 1 or limit > 100 or offset < 0:
        raise ValidationError(
            "Project discovery pagination requires limit 1..100 and non-negative offset"
        )
    signals = store.list_project_signals(limit=signal_limit)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for signal in signals:
        key = _cluster_key(str(signal["value"]))
        if key:
            grouped.setdefault(key, []).append(signal)

    clusters: list[dict[str, Any]] = []
    for key, members in sorted(grouped.items()):
        matches: dict[str, dict[str, Any]] = {}
        locators: list[ProjectLocatorInput] = []
        labels: list[str] = []
        for member in members:
            value = str(member["value"])
            candidate_locator = _locator(value, device_id=device_id)
            if candidate_locator:
                normalized, locator_device = normalize_project_locator(candidate_locator)
                for project in repository.find_project_by_locator(
                    candidate_locator.locator_type,
                    normalized,
                    device_id=locator_device,
                ):
                    matches[project["id"]] = project
                for project in repository.find_projects_by_name(
                    normalize_project_name(_locator_label(value))
                ):
                    matches[project["id"]] = project
                locators.append(candidate_locator)
            else:
                labels.append(value)
                direct = repository.get_project(value)
                if direct:
                    matches[direct["id"]] = direct
                for project in repository.find_projects_by_name(normalize_project_name(value)):
                    matches[project["id"]] = project

        compact_signals = [
            {
                "type": member["signal_type"],
                "value": member["value"],
                "occurrences": member["occurrences"],
                "sample_source_key": member["sample_source_key"],
            }
            for member in members
        ]
        matched_projects = [
            {
                "id": project["id"],
                "display_name": project["display_name"],
                "status": project["status"],
            }
            for project in sorted(matches.values(), key=lambda item: item["id"])
        ]
        if len(matched_projects) == 1:
            clusters.append(
                {
                    "cluster_key": key,
                    "resolution": "registered",
                    "project": matched_projects[0],
                    "signals": compact_signals,
                }
            )
            continue
        if matched_projects:
            clusters.append(
                {
                    "cluster_key": key,
                    "resolution": "ambiguous",
                    "candidates": matched_projects,
                    "signals": compact_signals,
                }
            )
            continue

        display_name = labels[0] if labels else key.title()
        aliases = [
            {"alias": label, "alias_type": "historical"}
            for label in dict.fromkeys(labels)
            if normalize_project_name(label) != normalize_project_name(display_name)
        ]
        unique_locators: dict[tuple[str, str, str | None], ProjectLocatorInput] = {}
        for locator in locators:
            normalized, locator_device = normalize_project_locator(locator)
            unique_locators[(locator.locator_type, normalized, locator_device)] = locator
        locator_values = []
        for index, locator in enumerate(unique_locators.values()):
            locator_values.append(
                locator.model_copy(update={"role": "primary" if index == 0 else "related"}).model_dump(
                    mode="json",
                    exclude_none=True,
                )
            )
        evidence = [
            {
                "evidence_type": "conversation",
                "target": source_key,
                "role": "historical_existence",
            }
            for source_key in dict.fromkeys(
                str(member["sample_source_key"])
                for member in members
                if member["sample_source_key"]
            )
        ]
        signal_kinds = {member["signal_type"] for member in members}
        clusters.append(
            {
                "cluster_key": key,
                "resolution": "proposal",
                "proposal": {
                    "suggested_project_id": _suggested_id(labels[0] if labels else key),
                    "display_name": display_name,
                    "summary": "Project inferred from bounded historical worklog metadata.",
                    "existence_basis": "historical_evidence",
                    "confidence": 0.75 if len(signal_kinds) > 1 else 0.55,
                    "rationale": (
                        f"Historical staging contains {sum(int(item['occurrences']) for item in members)} "
                        "project-labelled conversations or candidate records; explicit approval is required."
                    ),
                    "aliases": aliases,
                    "locators": locator_values,
                    "evidence": evidence,
                    "affected_record_ids": [],
                },
                "signals": compact_signals,
            }
        )

    page = clusters[offset : offset + limit]
    return {
        "count": len(page),
        "total": len(clusters),
        "limit": limit,
        "offset": offset,
        "signal_count": len(signals),
        "signal_scan_truncated": len(signals) == signal_limit,
        "clusters": page,
    }
