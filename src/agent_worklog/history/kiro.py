"""Read-only Kiro conversation discovery and semantic-message filtering."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Literal, Mapping


HarnessKind = Literal["kiro-cli", "kiro-ide"]
MessageRole = Literal["user", "assistant"]


PRIVATE_KEY_MARKERS = (
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN OPENSSH PRIVATE KEY-----",
)
SENSITIVE_ASSIGNMENT = re.compile(
    r"(?im)\b(api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|private[_-]?key|"
    r"client[_-]?secret|credential)\s*[:=]\s*[\"']?(?!<redacted>|redacted|placeholder|example|\$\{)"
    r"[^\s,;}]{4,}"
)
ENV_ASSIGNMENT = re.compile(
    r"(?m)^[A-Z][A-Z0-9_]{2,}\s*=\s*(?!<redacted>|redacted|placeholder|example|\$\{)\S{8,}"
)
BEARER_TOKEN = re.compile(r"(?i)\bauthorization\s*:\s*bearer\s+\S+")
JWT_TOKEN = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
TOKEN_PREFIX = re.compile(r"\b(?:gh[opusr]_|glpat-|sk-)[A-Za-z0-9_-]{12,}\b")
GENERATED_CONTEXT_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<INSTRUCTIONS>",
    "<system-reminder>",
)


@dataclass(frozen=True)
class KiroConversation:
    """Stable metadata for one Kiro CLI or IDE conversation."""

    source_key: str
    conversation_id: str
    harness: HarnessKind
    metadata_path: Path
    messages_path: Path
    created_at: str | None
    updated_at: str | None
    project_locator: str | None
    title: str | None


@dataclass(frozen=True)
class SemanticMessage:
    """One filtered user or assistant text fragment held only in memory."""

    role: MessageRole
    text: str
    event_index: int
    occurred_at: str | None
    fragment_index: int = 0
    fragment_count: int = 1


@dataclass(frozen=True)
class SkippedContent:
    """Non-content evidence explaining why a text block was omitted."""

    event_index: int
    role: MessageRole | None
    reason: str


@dataclass(frozen=True)
class SemanticExtraction:
    """Filtered in-memory content plus safe provenance and omission reasons."""

    conversation: KiroConversation
    messages: tuple[SemanticMessage, ...]
    skipped: tuple[SkippedContent, ...]
    semantic_sha256: str


@dataclass(frozen=True)
class SemanticChunk:
    """A bounded ordered slice of one conversation without content loss."""

    conversation_id: str
    chunk_index: int
    messages: tuple[SemanticMessage, ...]
    character_count: int


def _read_object(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def _optional_string(data: Mapping[str, object], *names: str) -> str | None:
    for name in names:
        value = data.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def inventory_kiro_sessions(kiro_root: Path) -> tuple[KiroConversation, ...]:
    """Discover complete CLI and IDE conversations without reading message bodies."""

    sessions_root = kiro_root.expanduser().resolve() / "sessions"
    conversations: list[KiroConversation] = []

    cli_root = sessions_root / "cli"
    if cli_root.is_dir():
        for messages_path in sorted(cli_root.glob("*.jsonl")):
            conversation_id = messages_path.stem
            metadata_path = messages_path.with_suffix(".json")
            if not metadata_path.is_file():
                continue
            metadata = _read_object(metadata_path)
            metadata_id = _optional_string(metadata, "session_id", "id")
            if metadata_id and metadata_id != conversation_id:
                raise ValueError(f"Kiro CLI session ID does not match its filename: {metadata_path}")
            conversations.append(
                KiroConversation(
                    source_key=f"kiro:{conversation_id}",
                    conversation_id=conversation_id,
                    harness="kiro-cli",
                    metadata_path=metadata_path,
                    messages_path=messages_path,
                    created_at=_optional_string(metadata, "created_at", "createdAt"),
                    updated_at=_optional_string(metadata, "updated_at", "lastModifiedAt"),
                    project_locator=_optional_string(metadata, "cwd"),
                    title=_optional_string(metadata, "title"),
                )
            )

    for metadata_path in sorted(sessions_root.glob("*/*/session.json")):
        if metadata_path.parent.parent.name == "cli":
            continue
        messages_path = metadata_path.with_name("messages.jsonl")
        if not messages_path.is_file():
            continue
        metadata = _read_object(metadata_path)
        conversation_id = metadata_path.parent.name
        metadata_id = _optional_string(metadata, "id", "session_id")
        if metadata_id and metadata_id != conversation_id:
            raise ValueError(f"Kiro IDE session ID does not match its directory: {metadata_path}")
        workspace_paths = metadata.get("workspacePaths") or metadata.get("rootPaths")
        project_locator = None
        if isinstance(workspace_paths, list):
            project_locator = next((item for item in workspace_paths if isinstance(item, str) and item.strip()), None)
        conversations.append(
            KiroConversation(
                source_key=f"kiro:{conversation_id}",
                conversation_id=conversation_id,
                harness="kiro-ide",
                metadata_path=metadata_path,
                messages_path=messages_path,
                created_at=_optional_string(metadata, "createdAt", "created_at"),
                updated_at=_optional_string(metadata, "lastModifiedAt", "updated_at"),
                project_locator=project_locator,
                title=_optional_string(metadata, "title"),
            )
        )

    return tuple(sorted(conversations, key=lambda item: ((item.created_at or ""), item.source_key)))


def _looks_sensitive(text: str) -> bool:
    return bool(
        any(marker in text for marker in PRIVATE_KEY_MARKERS)
        or SENSITIVE_ASSIGNMENT.search(text)
        or ENV_ASSIGNMENT.search(text)
        or BEARER_TOKEN.search(text)
        or JWT_TOKEN.search(text)
        or TOKEN_PREFIX.search(text)
    )


def _skip_reason(text: str) -> str | None:
    stripped = text.strip()
    if not stripped:
        return "empty_text"
    if stripped.startswith(GENERATED_CONTEXT_PREFIXES):
        return "generated_context"
    if _looks_sensitive(stripped):
        return "sensitive_content"
    return None


def _json_lines(path: Path) -> Iterator[tuple[int, dict[str, object] | None]]:
    with path.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                yield index, None
                continue
            yield index, value if isinstance(value, dict) else None


def _cli_texts(event: Mapping[str, object]) -> tuple[MessageRole | None, list[str], str | None]:
    kind = event.get("kind")
    if kind not in {"Prompt", "AssistantMessage"}:
        return None, [], None
    data = event.get("data")
    if not isinstance(data, dict):
        return None, [], None
    role: MessageRole = "user" if kind == "Prompt" else "assistant"
    texts: list[str] = []
    content = data.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("kind") == "text" and isinstance(item.get("data"), str):
                texts.append(item["data"])
    meta = data.get("meta")
    occurred_at = _optional_string(meta, "timestamp", "created_at", "createdAt") if isinstance(meta, dict) else None
    return role, texts, occurred_at


def _ide_texts(event: Mapping[str, object]) -> tuple[MessageRole | None, list[str], str | None]:
    payload = event.get("payload")
    if not isinstance(payload, dict) or payload.get("type") not in {"user", "assistant"}:
        return None, [], None
    role: MessageRole = payload["type"]  # type: ignore[assignment]
    content = payload.get("content")
    texts = [content] if isinstance(content, str) else []
    occurred_at = event.get("timestamp") if isinstance(event.get("timestamp"), str) else None
    return role, texts, occurred_at


def extract_semantic_messages(conversation: KiroConversation) -> SemanticExtraction:
    """Return safe semantic messages in memory, never tool events or secret-bearing text."""

    messages: list[SemanticMessage] = []
    skipped: list[SkippedContent] = []
    digest = hashlib.sha256()
    parser = _cli_texts if conversation.harness == "kiro-cli" else _ide_texts

    for event_index, event in _json_lines(conversation.messages_path):
        if event is None:
            skipped.append(SkippedContent(event_index=event_index, role=None, reason="invalid_json"))
            continue
        role, texts, occurred_at = parser(event)
        if role is None:
            continue
        for text in texts:
            reason = _skip_reason(text)
            if reason:
                skipped.append(SkippedContent(event_index=event_index, role=role, reason=reason))
                continue
            normalized = text.strip()
            digest.update(role.encode("ascii"))
            digest.update(b"\0")
            digest.update(normalized.encode("utf-8"))
            digest.update(b"\0")
            messages.append(
                SemanticMessage(
                    role=role,
                    text=normalized,
                    event_index=event_index,
                    occurred_at=occurred_at,
                )
            )

    return SemanticExtraction(
        conversation=conversation,
        messages=tuple(messages),
        skipped=tuple(skipped),
        semantic_sha256=digest.hexdigest(),
    )


def chunk_semantic_messages(
    conversation_id: str,
    messages: tuple[SemanticMessage, ...],
    *,
    max_characters: int = 2_000_000,
) -> tuple[SemanticChunk, ...]:
    """Split ordered content into bounded chunks without truncating any text."""

    if max_characters < 1:
        raise ValueError("max_characters must be positive")
    fragments: list[SemanticMessage] = []
    for message in messages:
        fragment_count = max(1, (len(message.text) + max_characters - 1) // max_characters)
        for fragment_index in range(fragment_count):
            start = fragment_index * max_characters
            fragments.append(
                SemanticMessage(
                    role=message.role,
                    text=message.text[start : start + max_characters],
                    event_index=message.event_index,
                    occurred_at=message.occurred_at,
                    fragment_index=fragment_index,
                    fragment_count=fragment_count,
                )
            )

    chunks: list[SemanticChunk] = []
    current: list[SemanticMessage] = []
    character_count = 0
    for fragment in fragments:
        if current and character_count + len(fragment.text) > max_characters:
            chunks.append(
                SemanticChunk(
                    conversation_id=conversation_id,
                    chunk_index=len(chunks),
                    messages=tuple(current),
                    character_count=character_count,
                )
            )
            current = []
            character_count = 0
        current.append(fragment)
        character_count += len(fragment.text)
    if current:
        chunks.append(
            SemanticChunk(
                conversation_id=conversation_id,
                chunk_index=len(chunks),
                messages=tuple(current),
                character_count=character_count,
            )
        )
    return tuple(chunks)
