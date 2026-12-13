"""History inventory helpers shared by the Target V3 backfill adapter."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .backfill import SourceConversationInput
from .errors import ValidationError
from .history.codex import SemanticMessage as CodexMessage
from .history.codex import inventory_codex_history, iter_semantic_items
from .history.kiro import extract_semantic_messages, inventory_kiro_sessions
from .service import ensure_no_secret_material


@dataclass(frozen=True)
class InventoryItem:
    source: SourceConversationInput
    semantic_bytes: int


def _files_digest(paths: Iterable[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(set(paths), key=str):
        digest.update(str(path).encode("utf-8"))
        try:
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise ValidationError(f"Unable to hash history source: {path}") from exc
    return digest.hexdigest()


def _safe_metadata(value: str | None) -> str | None:
    if not value:
        return None
    try:
        ensure_no_secret_material(value)
    except ValidationError:
        return None
    return value


def assign_batches(
    items: list[tuple[dict[str, Any], int]],
    *,
    prefix: str,
    max_conversations: int,
    max_semantic_bytes: int,
) -> list[InventoryItem]:
    output: list[InventoryItem] = []
    batch_number = 0
    batch_count = 0
    batch_bytes = 0
    for raw, semantic_bytes in sorted(
        items,
        key=lambda item: (item[0]["started_at"], item[0]["source_key"]),
    ):
        if (
            batch_count == 0
            or batch_count >= max_conversations
            or batch_bytes + semantic_bytes > max_semantic_bytes
        ):
            batch_number += 1
            batch_count = 0
            batch_bytes = 0
        raw["batch_id"] = f"{prefix}{batch_number:04d}"
        output.append(InventoryItem(SourceConversationInput.model_validate(raw), semantic_bytes))
        batch_count += 1
        batch_bytes += semantic_bytes
    return output


def codex_items(
    codex_home: Path,
) -> tuple[list[tuple[dict[str, Any], int]], list[dict[str, str]]]:
    inventory = inventory_codex_history(
        codex_home / "sessions", codex_home / "archived_sessions"
    )
    items: list[tuple[dict[str, Any], int]] = []
    for conversation in inventory.conversations:
        if not conversation.started_at:
            continue
        semantic_bytes = sum(
            len(item.text.encode("utf-8"))
            for item in iter_semantic_items(conversation)
            if isinstance(item, CodexMessage)
        )
        items.append(
            (
                {
                    "source_key": conversation.source_key,
                    "harness": "codex",
                    "conversation_id": conversation.session_id,
                    "source_path": str(conversation.path),
                    "started_at": conversation.started_at,
                    "updated_at": None,
                    "project_locator": _safe_metadata(conversation.cwd),
                    "title": None,
                    "content_digest": _files_digest(
                        (conversation.path, *conversation.child_paths)
                    ),
                    "parser_version": "codex-v1",
                    "batch_id": "pending",
                    "compressed": conversation.compressed,
                    "archived": conversation.archived,
                },
                semantic_bytes,
            )
        )
    issues = [{"path": str(issue.path), "reason": issue.reason} for issue in inventory.issues]
    return items, issues


def kiro_items(kiro_home: Path) -> list[tuple[dict[str, Any], int]]:
    items: list[tuple[dict[str, Any], int]] = []
    for conversation in inventory_kiro_sessions(kiro_home):
        if not conversation.created_at:
            continue
        extraction = extract_semantic_messages(conversation)
        semantic_bytes = sum(
            len(message.text.encode("utf-8")) for message in extraction.messages
        )
        items.append(
            (
                {
                    "source_key": conversation.source_key,
                    "harness": "kiro",
                    "conversation_id": conversation.conversation_id,
                    "source_path": str(conversation.messages_path),
                    "started_at": conversation.created_at,
                    "updated_at": conversation.updated_at,
                    "project_locator": _safe_metadata(conversation.project_locator),
                    "title": _safe_metadata(conversation.title),
                    "content_digest": _files_digest(
                        (conversation.metadata_path, conversation.messages_path)
                    ),
                    "parser_version": "kiro-v1",
                    "batch_id": "pending",
                    "compressed": False,
                    "archived": False,
                },
                semantic_bytes,
            )
        )
    return items
