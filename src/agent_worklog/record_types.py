"""Extensible record-type registry backed by typed payload contracts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from pydantic import BaseModel, ValidationError as PydanticValidationError

from .errors import ValidationError
from .models import DecisionPayload, InvestigationPayload, WorkItemPayload


IDENTIFIER = re.compile(r"^[a-z][a-z0-9-]*$")


def _collect_text(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        output: list[str] = []
        for nested in value.values():
            output.extend(_collect_text(nested))
        return output
    if isinstance(value, list):
        output = []
        for nested in value:
            output.extend(_collect_text(nested))
        return output
    return []


@dataclass(frozen=True)
class RecordTypeHandler:
    name: str
    schema_version: int
    default_status: str
    statuses: frozenset[str]
    closed_statuses: frozenset[str]
    payload_model: type[BaseModel]
    transitions: Mapping[str, frozenset[str]]

    def validate(self, payload: Mapping[str, Any], status: str) -> dict[str, Any]:
        if status not in self.statuses:
            allowed = ", ".join(sorted(self.statuses))
            raise ValidationError(f"Invalid {self.name} status {status!r}; expected one of: {allowed}")
        try:
            model = self.payload_model.model_validate(payload)
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid {self.name} payload: {exc}") from exc
        normalized = model.model_dump(mode="json")
        if self.name == "decision" and status == "accepted" and not normalized.get("decision_authority"):
            raise ValidationError("Accepted decisions require decision_authority")
        return normalized

    def searchable_text(self, payload: Mapping[str, Any]) -> str:
        return "\n".join(part.strip() for part in _collect_text(payload) if part.strip())

    def validate_transition(self, current: str, proposed: str) -> bool:
        """Validate a lifecycle edge and report whether it is a reopening."""

        if current == proposed:
            return False
        allowed = self.transitions.get(current, frozenset())
        if proposed not in allowed:
            raise ValidationError(
                f"Invalid {self.name} status transition: {current} -> {proposed}"
            )
        return current in self.closed_statuses and proposed not in self.closed_statuses


class RecordTypeRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, RecordTypeHandler] = {}

    def register(self, handler: RecordTypeHandler) -> None:
        if not IDENTIFIER.fullmatch(handler.name):
            raise ValidationError(f"Invalid record type name: {handler.name!r}")
        if handler.name in self._handlers:
            raise ValidationError(f"Duplicate record type: {handler.name}")
        self._handlers[handler.name] = handler

    def get(self, name: str) -> RecordTypeHandler:
        try:
            return self._handlers[name]
        except KeyError as exc:
            raise ValidationError(f"Unknown record type: {name!r}") from exc

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))


def default_registry() -> RecordTypeRegistry:
    registry = RecordTypeRegistry()
    registry.register(
        RecordTypeHandler(
            name="decision",
            schema_version=1,
            default_status="proposed",
            statuses=frozenset({"proposed", "accepted", "deferred", "rejected", "superseded", "reversed"}),
            closed_statuses=frozenset({"rejected", "superseded", "reversed"}),
            payload_model=DecisionPayload,
            transitions={
                "proposed": frozenset({"accepted", "deferred", "rejected"}),
                "deferred": frozenset({"accepted", "rejected"}),
                "accepted": frozenset({"superseded", "reversed"}),
                "rejected": frozenset(),
                "superseded": frozenset(),
                "reversed": frozenset(),
            },
        )
    )
    registry.register(
        RecordTypeHandler(
            name="investigation",
            schema_version=1,
            default_status="active",
            statuses=frozenset({"active", "blocked", "concluded", "inconclusive", "abandoned"}),
            closed_statuses=frozenset({"concluded", "inconclusive", "abandoned"}),
            payload_model=InvestigationPayload,
            transitions={
                "active": frozenset({"blocked", "concluded", "inconclusive", "abandoned"}),
                "blocked": frozenset({"active", "concluded", "inconclusive", "abandoned"}),
                "concluded": frozenset({"active"}),
                "inconclusive": frozenset({"active"}),
                "abandoned": frozenset({"active"}),
            },
        )
    )
    registry.register(
        RecordTypeHandler(
            name="work-item",
            schema_version=1,
            default_status="active",
            statuses=frozenset({"active", "blocked", "partial", "completed", "abandoned"}),
            closed_statuses=frozenset({"partial", "completed", "abandoned"}),
            payload_model=WorkItemPayload,
            transitions={
                "active": frozenset({"blocked", "partial", "completed", "abandoned"}),
                "blocked": frozenset({"active", "partial", "completed", "abandoned"}),
                "partial": frozenset({"active"}),
                "completed": frozenset({"active"}),
                "abandoned": frozenset({"active"}),
            },
        )
    )
    return registry
