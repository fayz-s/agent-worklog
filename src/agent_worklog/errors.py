"""Application errors with user-actionable messages."""


class WorklogError(RuntimeError):
    """Base class for expected worklog errors."""

    exit_code = 1


class ValidationError(WorklogError):
    """Input failed schema or policy validation."""

    exit_code = 2


class NotFoundError(WorklogError):
    """A requested record or resource does not exist."""

    exit_code = 4


class ConflictError(WorklogError):
    """An operation conflicts with existing state."""

    exit_code = 5
