"""Harness-agnostic, per-invocation human confirmation boundary."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from typing import Protocol, TextIO

from .errors import AuthorityError


@dataclass(frozen=True)
class ActionPreview:
    action: str
    subject: str
    consequences: tuple[str, ...]
    reason: str

    @property
    def digest(self) -> str:
        value = {
            "action": self.action,
            "subject": self.subject,
            "consequences": list(self.consequences),
            "reason": self.reason,
        }
        rendered = json.dumps(value, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(rendered.encode("utf-8")).hexdigest()

    def text(self) -> str:
        consequences = "\n".join(f"- {item}" for item in self.consequences)
        return (
            f"Action: {self.action}\n"
            f"Subject: {self.subject}\n"
            f"Reason: {self.reason}\n"
            f"Consequences:\n{consequences}\n"
            f"Action digest: {self.digest}"
        )


@dataclass(frozen=True)
class ConfirmedAction:
    digest: str
    provider: str


class ConfirmationProvider(Protocol):
    def confirm(self, preview: ActionPreview) -> ConfirmedAction:
        """Return invocation-bound confirmation or raise AuthorityError."""


class TerminalConfirmationProvider:
    """Accept confirmation only from an interactive terminal."""

    def __init__(self, *, input_stream: TextIO | None = None, output_stream: TextIO | None = None):
        self._input = input_stream or sys.stdin
        self._output = output_stream or sys.stderr

    def confirm(self, preview: ActionPreview) -> ConfirmedAction:
        if not self._input.isatty():
            raise AuthorityError(
                "Human confirmation requires an interactive terminal",
                code="interactive_confirmation_required",
            )
        self._output.write(preview.text() + "\nConfirm [y/yes]: ")
        self._output.flush()
        response = self._input.readline().strip().casefold()
        if response not in {"y", "yes"}:
            raise AuthorityError("Action was not confirmed", code="confirmation_declined")
        return ConfirmedAction(preview.digest, "terminal")


def require_confirmation(
    provider: ConfirmationProvider,
    preview: ActionPreview,
) -> ConfirmedAction:
    confirmation = provider.confirm(preview)
    if confirmation.digest != preview.digest:
        raise AuthorityError(
            "Confirmation does not match the displayed action",
            code="confirmation_digest_mismatch",
        )
    return confirmation
