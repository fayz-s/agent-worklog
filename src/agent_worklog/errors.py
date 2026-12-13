"""Stable application errors for CLI and harness consumers."""

from __future__ import annotations

from typing import Any, ClassVar, Mapping


class WorklogError(RuntimeError):
    """Base class for expected failures at a public operation boundary."""

    exit_code: ClassVar[int] = 1
    category: ClassVar[str] = "internal"
    code: ClassVar[str] = "worklog_error"
    retryable: ClassVar[bool] = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
        next_actions: list[str] | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.machine_code = code or self.code
        self.details = dict(details or {})
        self.next_actions = list(next_actions or [])
        self.is_retryable = self.retryable if retryable is None else retryable


class ValidationError(WorklogError):
    """Input failed schema or policy validation."""

    exit_code = 2
    category = "validation"
    code = "validation_failed"


class AuthorityError(WorklogError):
    """A required human or filesystem authority boundary was not satisfied."""

    exit_code = 3
    category = "authority"
    code = "authority_required"


class NotFoundError(WorklogError):
    """A requested record or resource does not exist."""

    exit_code = 4
    category = "not_found"
    code = "not_found"


class ConflictError(WorklogError):
    """An operation conflicts with existing or stale state."""

    exit_code = 5
    category = "conflict"
    code = "conflict"


class LockedError(WorklogError):
    """SQLite could not acquire the requested lock within the busy timeout."""

    exit_code = 6
    category = "locked"
    code = "storage_locked"
    retryable = True


class IntegrityError(WorklogError):
    """Persisted data or schema is incompatible with required invariants."""

    exit_code = 7
    category = "integrity"
    code = "integrity_error"


class ExternalIOError(WorklogError):
    """An approved external source or destination could not be accessed."""

    exit_code = 8
    category = "external_io"
    code = "external_io_error"
