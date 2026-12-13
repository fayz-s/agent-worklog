"""Owner-private, no-follow, atomic publication helpers."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from .errors import AuthorityError, ConflictError, ExternalIOError, ValidationError
from .paths import ensure_outside_source_repository


T = TypeVar("T")


def _reject_symlink_components(path: Path) -> None:
    current = path
    while True:
        if current.is_symlink():
            raise ValidationError(f"Destination path must not contain symlinks: {current}")
        if current.parent == current:
            return
        current = current.parent


def private_destination(
    path: Path,
    *,
    purpose: str,
    private_parent: bool = False,
) -> Path:
    unchecked = path.expanduser().absolute()
    if sys.platform == "darwin":
        parts = unchecked.parts
        if len(parts) > 1 and parts[1] in {"tmp", "var"}:
            unchecked = Path("/private") / Path(*parts[1:])
    _reject_symlink_components(unchecked)
    destination = ensure_outside_source_repository(path, purpose=purpose)
    _reject_symlink_components(destination)
    if destination.parent.exists():
        if private_parent and os.name != "nt":
            mode = stat.S_IMODE(destination.parent.stat().st_mode)
            if mode & 0o077:
                raise AuthorityError(
                    f"Destination directory permissions are not owner-private: {destination.parent}",
                    code="unsafe_storage_permissions",
                    details={
                        "path": str(destination.parent),
                        "observed": f"{mode:04o}",
                        "required": "0700",
                    },
                )
    else:
        destination.parent.mkdir(mode=0o700, parents=True)
    return destination


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ExternalIOError(f"Unable to read destination for replacement guard: {path}") from exc
    return digest.hexdigest()


def publish_private_file(
    destination: Path,
    *,
    purpose: str,
    writer: Callable[[Path], T],
    replacement_digest: str | None = None,
    private_parent: bool = False,
) -> tuple[T, str]:
    """Write privately to a sibling temporary file, verify guard, then replace atomically."""

    target = private_destination(
        destination,
        purpose=purpose,
        private_parent=private_parent,
    )
    if target.exists():
        observed_digest = file_digest(target)
        if replacement_digest is None or replacement_digest != observed_digest:
            raise ConflictError(
                "Destination exists and the exact replacement guard was not satisfied",
                code="destination_exists",
                details={"path": str(target), "observed_digest": observed_digest},
            )
    elif replacement_digest is not None:
        raise ConflictError(
            "Replacement digest was supplied but the destination does not exist",
            code="replacement_target_missing",
        )
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        result = writer(temporary)
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        digest = file_digest(temporary)
        os.replace(temporary, target)
        return result, digest
    except OSError as exc:
        raise ExternalIOError(f"Unable to publish private file: {target}") from exc
    finally:
        temporary.unlink(missing_ok=True)
