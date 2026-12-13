from __future__ import annotations

from agent_worklog.confirmation import ActionPreview, ConfirmedAction


class ConfirmingProvider:
    """Test-only provider that represents an already-obtained human confirmation."""

    def confirm(self, preview: ActionPreview) -> ConfirmedAction:
        return ConfirmedAction(preview.digest, "test")
