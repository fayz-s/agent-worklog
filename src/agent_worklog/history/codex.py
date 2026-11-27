"""Read Codex rollout history without retaining raw transcripts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Iterator, Literal, Mapping


LineSource = Callable[[Path], Iterable[str]]


class CodexHistoryError(RuntimeError):
    """A Codex history file cannot be read safely."""


@dataclass(frozen=True)
class InventoryIssue:
    path: Path
    reason: str


@dataclass(frozen=True)
class CodexConversation:
    conversation_id: str
    session_id: str
    path: Path
    started_at: str | None
    cwd: str | None
    source: str | None
    originator: str | None
    forked_from_id: str | None
    archived: bool
    compressed: bool
    child_session_ids: tuple[str, ...] = ()
    child_paths: tuple[Path, ...] = ()

    @property
    def source_key(self) -> str:
        return f"codex:{self.session_id}"


@dataclass(frozen=True)
class CodexInventory:
    conversations: tuple[CodexConversation, ...]
    excluded_child_count: int
    issues: tuple[InventoryIssue, ...]


@dataclass(frozen=True)
class SemanticMessage:
    role: Literal["user", "assistant"]
    text: str
    occurred_at: str | None
    source_session_id: str
    source_event: str
    ordinal: int


@dataclass(frozen=True)
class SkippedMessage:
    role: Literal["user", "assistant"]
    reason: str
    occurred_at: str | None
    source_session_id: str
    source_event: str
    ordinal: int


SemanticItem = SemanticMessage | SkippedMessage


_WRAPPER_PATTERNS = (
    re.compile(
        r"(?:^|\n)# AGENTS\.md instructions\s*\n+<INSTRUCTIONS>.*?</INSTRUCTIONS>\s*",
        flags=re.DOTALL,
    ),
    re.compile(r"(?:^|\n)<environment_context>.*?</environment_context>\s*", flags=re.DOTALL),
)
_HANDOFF_PREFIX = "Another language model started to solve this problem and produced a summary"
_PRIVATE_KEY_MARKERS = (
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN OPENSSH PRIVATE KEY-----",
)
_SENSITIVE_PATTERNS = (
    re.compile(
        r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|private[_-]?key|"
        r"client[_-]?secret|authorization)\s*[:=]\s*[\"']?[^\s,}\]]{4,}"
    ),
    re.compile(r"(?i)\bauthorization\s*:\s*bearer\s+\S+"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{20,})\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
)


def _default_line_source(path: Path) -> Iterator[str]:
    if not path.name.endswith(".zst"):
        with path.open(encoding="utf-8") as stream:
            yield from stream
        return

    try:
        from compression import zstd  # type: ignore[attr-defined,import-not-found]
    except ImportError as exc:
        raise CodexHistoryError(
            f"Compressed Codex history requires a zstd line_source on this Python version: {path}"
        ) from exc
    with zstd.open(path, "rt", encoding="utf-8") as stream:
        yield from stream


def _json_rows(path: Path, line_source: LineSource | None = None) -> Iterator[tuple[int, dict]]:
    source = line_source or _default_line_source
    try:
        for line_number, line in enumerate(source(path), start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CodexHistoryError(f"Invalid Codex JSONL at {path}:{line_number}") from exc
            if not isinstance(value, dict):
                raise CodexHistoryError(f"Codex JSONL row is not an object at {path}:{line_number}")
            yield line_number, value
    except (OSError, UnicodeError) as exc:
        raise CodexHistoryError(f"Unable to read Codex history file: {path}") from exc


def _metadata(path: Path, line_source: LineSource | None = None) -> Mapping[str, object]:
    for _, row in _json_rows(path, line_source):
        if row.get("type") != "session_meta":
            continue
        payload = row.get("payload")
        if isinstance(payload, dict):
            return payload
        break
    raise CodexHistoryError(f"Codex history has no valid session_meta row: {path}")


def _is_internal_child(metadata: Mapping[str, object]) -> bool:
    source = metadata.get("source")
    return isinstance(source, dict) and isinstance(source.get("subagent"), dict)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _conversation(path: Path, metadata: Mapping[str, object], *, archived: bool) -> CodexConversation:
    identifier = _text(metadata.get("id"))
    session_id = _text(metadata.get("session_id")) or identifier
    if not identifier or not session_id:
        raise CodexHistoryError(f"Codex session metadata lacks a stable ID: {path}")
    source = metadata.get("source")
    return CodexConversation(
        conversation_id=identifier,
        session_id=session_id,
        path=path,
        started_at=_text(metadata.get("timestamp")),
        cwd=_text(metadata.get("cwd")),
        source=source if isinstance(source, str) else None,
        originator=_text(metadata.get("originator")),
        forked_from_id=_text(metadata.get("forked_from_id")),
        archived=archived,
        compressed=path.name.endswith(".zst"),
    )


def inventory_codex_history(
    sessions_root: Path,
    archived_root: Path,
    *,
    line_source: LineSource | None = None,
) -> CodexInventory:
    """Inventory top-level rollouts and attach internal child rollouts to their parent."""

    parents: dict[str, CodexConversation] = {}
    child_rows: list[tuple[str, str, Path]] = []
    issues: list[InventoryIssue] = []
    roots = ((sessions_root, False), (archived_root, True))
    for root, archived in roots:
        if not root.exists():
            continue
        paths = sorted((*root.rglob("*.jsonl"), *root.rglob("*.jsonl.zst")))
        for path in paths:
            try:
                metadata = _metadata(path, line_source)
                identifier = _text(metadata.get("id")) or _text(metadata.get("session_id"))
                if not identifier:
                    raise CodexHistoryError(f"Codex session metadata lacks a stable ID: {path}")
                if _is_internal_child(metadata):
                    parent_id = _text(metadata.get("parent_thread_id"))
                    if not parent_id:
                        issues.append(InventoryIssue(path, "subagent_missing_parent"))
                        continue
                    child_rows.append((parent_id, identifier, path))
                    continue
                conversation = _conversation(path, metadata, archived=archived)
                parents[conversation.session_id] = conversation
                parents.setdefault(conversation.conversation_id, conversation)
            except CodexHistoryError as exc:
                issues.append(InventoryIssue(path, str(exc).split(": ", 1)[0]))

    unique_parents = {conversation.session_id: conversation for conversation in parents.values()}
    attached: dict[str, list[tuple[str, Path]]] = {}
    child_parents = {child_id: parent_id for parent_id, child_id, _ in child_rows}
    for parent_id, child_id, child_path in child_rows:
        visited = {child_id}
        ancestor_id = parent_id
        while ancestor_id in child_parents and ancestor_id not in visited:
            visited.add(ancestor_id)
            ancestor_id = child_parents[ancestor_id]
        if ancestor_id in visited:
            issues.append(InventoryIssue(child_path, "subagent_parent_cycle"))
            continue
        parent = parents.get(ancestor_id)
        if parent is None:
            issues.append(InventoryIssue(child_path, "subagent_parent_not_found"))
            continue
        attached.setdefault(parent.session_id, []).append((child_id, child_path))

    conversations = []
    for session_id, conversation in unique_parents.items():
        children = sorted(attached.get(session_id, []), key=lambda item: (item[0], str(item[1])))
        conversations.append(
            replace(
                conversation,
                child_session_ids=tuple(item[0] for item in children),
                child_paths=tuple(item[1] for item in children),
            )
        )
    conversations.sort(key=lambda item: (item.started_at or "", item.session_id))
    return CodexInventory(tuple(conversations), len(child_rows), tuple(issues))


def _clean_text(raw: str) -> tuple[str | None, str | None]:
    if raw.startswith(_HANDOFF_PREFIX):
        return None, "summary_handoff"
    cleaned = raw
    for pattern in _WRAPPER_PATTERNS:
        cleaned = pattern.sub("\n", cleaned)
    cleaned = cleaned.strip()
    if not cleaned:
        return None, "wrapper_only"
    if any(marker in cleaned for marker in _PRIVATE_KEY_MARKERS):
        return None, "sensitive_content"
    if any(pattern.search(cleaned) for pattern in _SENSITIVE_PATTERNS):
        return None, "sensitive_content"
    return cleaned, None


def _semantic_items_for_path(
    path: Path,
    session_id: str,
    *,
    include_user: bool,
    line_source: LineSource | None,
) -> Iterator[SemanticItem]:
    ordinal = 0
    for _, row in _json_rows(path, line_source):
        outer_type = row.get("type")
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        role: Literal["user", "assistant"] | None = None
        raw: str | None = None
        event = ""
        occurred_at = _text(row.get("timestamp"))
        if outer_type == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
            if not include_user:
                continue
            content = payload.get("content")
            if isinstance(content, list):
                parts = [
                    item.get("text")
                    for item in content
                    if isinstance(item, dict)
                    and item.get("type") == "input_text"
                    and isinstance(item.get("text"), str)
                ]
                raw = "\n".join(parts)
            role = "user"
            event = "response_item.message.input_text"
        elif outer_type == "event_msg" and payload.get("type") == "task_complete":
            raw = _text(payload.get("last_agent_message"))
            role = "assistant"
            event = "event_msg.task_complete"
            occurred_at = _text(payload.get("completed_at")) or occurred_at
        if role is None or not raw:
            continue
        ordinal += 1
        cleaned, reason = _clean_text(raw)
        if reason:
            yield SkippedMessage(role, reason, occurred_at, session_id, event, ordinal)
        elif cleaned:
            yield SemanticMessage(role, cleaned, occurred_at, session_id, event, ordinal)


def iter_semantic_items(
    conversation: CodexConversation,
    *,
    include_child_outcomes: bool = True,
    line_source: LineSource | None = None,
) -> Iterator[SemanticItem]:
    """Yield safe semantic messages; internal children contribute final outcomes only."""

    yield from _semantic_items_for_path(
        conversation.path,
        conversation.session_id,
        include_user=True,
        line_source=line_source,
    )
    if include_child_outcomes:
        for child_id, child_path in zip(conversation.child_session_ids, conversation.child_paths, strict=True):
            yield from _semantic_items_for_path(
                child_path,
                child_id,
                include_user=False,
                line_source=line_source,
            )
