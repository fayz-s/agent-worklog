from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_worklog.history.codex import (
    SemanticMessage,
    SkippedMessage,
    inventory_codex_history,
    iter_semantic_items,
)


def write_rows(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def metadata(identifier: str, *, source: object = "vscode", parent: str | None = None) -> dict:
    payload = {
        "id": identifier,
        "session_id": identifier,
        "timestamp": "2026-01-01T10:00:00Z",
        "cwd": "/workspace/project",
        "source": source,
        "originator": "codex",
        "forked_from_id": None,
    }
    if parent:
        payload["parent_thread_id"] = parent
    return {"type": "session_meta", "timestamp": payload["timestamp"], "payload": payload}


def user_message(text: str) -> dict:
    return {
        "type": "response_item",
        "timestamp": "2026-01-01T10:01:00Z",
        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
    }


def completed(text: str) -> dict:
    return {
        "type": "event_msg",
        "timestamp": "2026-01-01T10:02:00Z",
        "payload": {"type": "task_complete", "completed_at": "2026-01-01T10:02:00Z", "last_agent_message": text},
    }


class CodexHistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.sessions = self.root / "sessions"
        self.archived = self.root / "archived"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_inventory_excludes_children_and_attaches_them_to_parent(self) -> None:
        parent = self.sessions / "parent.jsonl"
        child = self.sessions / "child.jsonl"
        nested_child = self.sessions / "nested-child.jsonl"
        fork = self.archived / "fork.jsonl"
        write_rows(parent, [metadata("parent"), user_message("Investigate retries"), completed("Found the cause")])
        write_rows(
            child,
            [
                metadata("child", source={"subagent": {"thread_spawn": {}}}, parent="parent"),
                user_message("Delegated detail"),
                completed("Child finding"),
            ],
        )
        write_rows(
            nested_child,
            [
                metadata("nested-child", source={"subagent": {"thread_spawn": {}}}, parent="child"),
                completed("Nested child finding"),
            ],
        )
        fork_meta = metadata("fork")
        fork_meta["payload"]["forked_from_id"] = "parent"
        write_rows(fork, [fork_meta, completed("Fork result")])

        inventory = inventory_codex_history(self.sessions, self.archived)

        self.assertEqual(2, len(inventory.conversations))
        self.assertEqual(2, inventory.excluded_child_count)
        self.assertEqual((), inventory.issues)
        parent_record = next(item for item in inventory.conversations if item.session_id == "parent")
        self.assertEqual(("child", "nested-child"), parent_record.child_session_ids)
        self.assertEqual((child, nested_child), parent_record.child_paths)
        fork_record = next(item for item in inventory.conversations if item.session_id == "fork")
        self.assertTrue(fork_record.archived)
        self.assertEqual("parent", fork_record.forked_from_id)

    def test_semantic_filter_keeps_parent_messages_and_child_outcomes_only(self) -> None:
        parent = self.sessions / "parent.jsonl"
        child = self.sessions / "child.jsonl"
        wrapped = (
            "# AGENTS.md instructions\n\n<INSTRUCTIONS>rules</INSTRUCTIONS>\n"
            "<environment_context>generated</environment_context>\nInvestigate retries"
        )
        write_rows(
            parent,
            [
                metadata("parent"),
                user_message(wrapped),
                {"type": "response_item", "payload": {"type": "function_call_output", "output": "ignored"}},
                user_message("password=placeholder-value"),
                completed("Found the cause"),
            ],
        )
        write_rows(
            child,
            [
                metadata("child", source={"subagent": {"thread_spawn": {}}}, parent="parent"),
                user_message("Delegated detail"),
                completed("Child finding"),
            ],
        )
        conversation = inventory_codex_history(self.sessions, self.archived).conversations[0]

        items = list(iter_semantic_items(conversation))

        messages = [item for item in items if isinstance(item, SemanticMessage)]
        skipped = [item for item in items if isinstance(item, SkippedMessage)]
        self.assertEqual(
            [("user", "Investigate retries"), ("assistant", "Found the cause"), ("assistant", "Child finding")],
            [(item.role, item.text) for item in messages],
        )
        self.assertEqual(["sensitive_content"], [item.reason for item in skipped])
        self.assertNotIn("Delegated detail", [item.text for item in messages])

    def test_compressed_line_source_is_injectable(self) -> None:
        compressed = self.sessions / "rollout.jsonl.zst"
        compressed.parent.mkdir(parents=True)
        compressed.touch()
        rows = [metadata("compressed"), completed("Done")]

        def fake_source(path: Path):
            self.assertEqual(compressed, path)
            return [json.dumps(row) + "\n" for row in rows]

        inventory = inventory_codex_history(self.sessions, self.archived, line_source=fake_source)
        self.assertEqual("compressed", inventory.conversations[0].session_id)
        self.assertTrue(inventory.conversations[0].compressed)


if __name__ == "__main__":
    unittest.main()
