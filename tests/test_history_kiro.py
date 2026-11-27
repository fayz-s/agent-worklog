from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_worklog.history.kiro import (
    chunk_semantic_messages,
    extract_semantic_messages,
    inventory_kiro_sessions,
)


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def write_jsonl(path: Path, values: list[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(value) + "\n" for value in values), encoding="utf-8")


class KiroHistoryAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / ".kiro"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_inventory_discovers_cli_and_ide_conversations_only(self) -> None:
        cli_id = "11111111-1111-1111-1111-111111111111"
        cli_root = self.root / "sessions" / "cli"
        write_json(
            cli_root / f"{cli_id}.json",
            {
                "session_id": cli_id,
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T04:04:05Z",
                "cwd": "/workspace/example",
                "title": "CLI conversation",
            },
        )
        write_jsonl(cli_root / f"{cli_id}.jsonl", [])
        (cli_root / f"{cli_id}.history").write_text("ignored", encoding="utf-8")
        write_json(cli_root / cli_id / "tasks" / "task.json", {"ignored": True})

        ide_id = "sess_22222222-2222-2222-2222-222222222222"
        ide_root = self.root / "sessions" / "workspace-hash" / ide_id
        write_json(
            ide_root / "session.json",
            {
                "id": ide_id,
                "createdAt": "2026-02-03T03:04:05Z",
                "lastModifiedAt": "2026-02-03T04:04:05Z",
                "workspacePaths": ["/workspace/ide"],
                "title": "IDE conversation",
            },
        )
        write_jsonl(ide_root / "messages.jsonl", [])

        conversations = inventory_kiro_sessions(self.root)
        self.assertEqual([cli_id, ide_id], [item.conversation_id for item in conversations])
        self.assertEqual(["kiro-cli", "kiro-ide"], [item.harness for item in conversations])
        self.assertEqual("/workspace/example", conversations[0].project_locator)
        self.assertEqual("/workspace/ide", conversations[1].project_locator)

    def test_cli_filter_retains_only_safe_prompt_and_assistant_text(self) -> None:
        conversation_id = "33333333-3333-3333-3333-333333333333"
        cli_root = self.root / "sessions" / "cli"
        write_json(cli_root / f"{conversation_id}.json", {"session_id": conversation_id})
        sensitive = "password" + "=" + "synthetic-value"
        write_jsonl(
            cli_root / f"{conversation_id}.jsonl",
            [
                {
                    "kind": "Prompt",
                    "data": {
                        "content": [{"kind": "text", "data": "Investigate the timeout"}],
                        "meta": {"timestamp": "2026-03-01T10:00:00Z"},
                    },
                },
                {
                    "kind": "AssistantMessage",
                    "data": {
                        "content": [
                            {"kind": "text", "data": "The timeout is at the proxy"},
                            {"kind": "toolUse", "data": {"name": "shell", "input": "ignored"}},
                        ]
                    },
                },
                {"kind": "ToolResults", "data": {"content": [{"kind": "toolResult", "data": "ignored"}]}},
                {"kind": "Prompt", "data": {"content": [{"kind": "text", "data": sensitive}]}},
                {"kind": "Prompt", "data": {"content": [{"kind": "text", "data": "<environment_context>"}]}},
            ],
        )

        conversation = inventory_kiro_sessions(self.root)[0]
        extracted = extract_semantic_messages(conversation)
        self.assertEqual(["user", "assistant"], [message.role for message in extracted.messages])
        self.assertEqual("Investigate the timeout", extracted.messages[0].text)
        self.assertEqual("The timeout is at the proxy", extracted.messages[1].text)
        self.assertEqual({"sensitive_content", "generated_context"}, {item.reason for item in extracted.skipped})
        self.assertNotIn("synthetic-value", repr(extracted))

    def test_ide_filter_and_chunking_are_ordered_bounded_and_lossless(self) -> None:
        conversation_id = "sess_44444444-4444-4444-4444-444444444444"
        ide_root = self.root / "sessions" / "workspace-hash" / conversation_id
        write_json(ide_root / "session.json", {"id": conversation_id})
        write_jsonl(
            ide_root / "messages.jsonl",
            [
                {"payload": {"type": "user", "content": "abcdefgh"}, "timestamp": "2026-04-01T10:00:00Z"},
                {"payload": {"type": "tool_call", "content": "ignored"}},
                {"payload": {"type": "assistant", "content": "ijklmnop"}},
                {"payload": {"type": "steering_inclusion", "content": "ignored"}},
            ],
        )

        conversation = inventory_kiro_sessions(self.root)[0]
        extracted = extract_semantic_messages(conversation)
        chunks = chunk_semantic_messages(conversation_id, extracted.messages, max_characters=5)

        self.assertTrue(all(chunk.character_count <= 5 for chunk in chunks))
        reconstructed: dict[tuple[int, str], str] = {}
        for chunk in chunks:
            for message in chunk.messages:
                key = (message.event_index, message.role)
                reconstructed[key] = reconstructed.get(key, "") + message.text
        self.assertEqual("abcdefgh", reconstructed[(0, "user")])
        self.assertEqual("ijklmnop", reconstructed[(2, "assistant")])
        self.assertEqual(list(range(len(chunks))), [chunk.chunk_index for chunk in chunks])


if __name__ == "__main__":
    unittest.main()
