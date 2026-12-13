from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path

from agent_worklog.database import connect
from agent_worklog.errors import ConflictError, ValidationError
from agent_worklog.models import (
    CheckpointInput,
    PendingCreateRecordInput,
    PendingResolutionInput,
    QueryInput,
    ResolveInput,
)
from agent_worklog.paths import resolve_paths
from agent_worklog.repository import SQLiteRepository
from agent_worklog.service import WorklogService
from tests.helpers import ConfirmingProvider


class WorklogServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = self.root / "worklog.sqlite3"
        self.connection = connect(self.database)
        self.service = WorklogService(
            SQLiteRepository(self.connection),
            device_id="device-test",
            confirmation_provider=ConfirmingProvider(),
        )

    def tearDown(self) -> None:
        self.connection.close()
        self.temporary.cleanup()

    def checkpoint(self, raw: dict, *, key: str | None = None, session: str | None = "session-1") -> dict:
        raw = dict(raw)
        if raw.get("record_id") and "expected_revision" not in raw:
            raw["expected_revision"] = self.service.current_record_revision(raw["record_id"])
        return self.service.checkpoint(
            CheckpointInput.model_validate(raw),
            idempotency_key=key,
            agent="test-agent",
            session_id=session,
        )

    def create_work_item(self, title: str = "Trace timeout", **extra: object) -> dict:
        raw = {
            "record_type": "work-item",
            "title": title,
            "summary": "Investigate the intermittent timeout",
            "project_id": "alpha",
            "payload": {"objective": "Understand and resolve the timeout"},
        }
        raw.update(extra)
        return self.checkpoint(raw)

    def test_create_update_revision_and_correction(self) -> None:
        created = self.create_work_item()
        record_id = created["record"]["id"]
        self.assertEqual("created", created["result"])

        updated = self.checkpoint(
            {
                "record_id": record_id,
                "status": "completed",
                "payload_patch": {"result": "Retry policy corrected the timeout"},
                "correction_reason": "Confirmed after replay",
                "events": [{"type": "verified", "summary": "Replay passed"}],
            }
        )
        self.assertEqual("updated", updated["result"])
        self.assertEqual("completed", updated["record"]["type_status"])
        self.assertEqual(1, updated["inserted"]["events"])

        history = self.service.get(record_id, section="history")
        self.assertEqual(2, len(history["revisions"]))
        self.assertEqual("Confirmed after replay", history["revisions"][0]["correction_reason"])

    def test_accepted_decision_requires_authority(self) -> None:
        with self.assertRaisesRegex(ValidationError, "decision_authority"):
            self.checkpoint(
                {
                    "record_type": "decision",
                    "title": "Choose a store",
                    "status": "accepted",
                    "payload": {"decision": "Use SQLite"},
                }
            )

        result = self.checkpoint(
            {
                "record_type": "decision",
                "title": "Choose a store",
                "status": "accepted",
                "payload": {"decision": "Use SQLite", "decision_authority": "user"},
            }
        )
        self.assertEqual("accepted", result["record"]["type_status"])

    def test_idempotent_retry_returns_original_response(self) -> None:
        raw = {
            "record_type": "investigation",
            "title": "Inspect cache misses",
            "payload": {"question": "Why are cache misses increasing?"},
        }
        first = self.checkpoint(raw, key="checkpoint-123")
        second = self.checkpoint(raw, key="checkpoint-123")
        self.assertFalse(first["idempotency_replayed"])
        self.assertTrue(second["idempotency_replayed"])
        self.assertEqual(first["record"], second["record"])
        self.assertEqual(first["change_id"], second["change_id"])
        self.assertEqual(1, self.service.doctor()["counts"]["records"])

    def test_fts_query_and_time_bounded_query(self) -> None:
        self.create_work_item(payload={"objective": "Diagnose aardvark latency"})
        result = self.service.query(QueryInput(text="aardvark", project_id="alpha"))
        self.assertEqual(1, result["count"])
        self.assertEqual("Trace timeout", result["results"][0]["title"])

        no_match = self.service.query(QueryInput(text="unrelated"))
        self.assertEqual(0, no_match["count"])

    def test_local_calendar_day_query_uses_configured_timezone(self) -> None:
        self.create_work_item(started_at="2026-06-15T22:30:00Z")
        matching = self.service.query(QueryInput(local_day=date(2026, 6, 15), basis="started"))
        adjacent = self.service.query(QueryInput(local_day=date(2026, 6, 16), basis="started"))
        self.assertEqual(1, matching["count"])
        self.assertEqual(0, adjacent["count"])

    def test_session_resolution_and_ambiguity(self) -> None:
        work = self.create_work_item()
        decision = self.checkpoint(
            {
                "record_type": "decision",
                "title": "Select retry policy",
                "payload": {"decision": "Use bounded exponential backoff"},
            }
        )

        ambiguous = self.service.resolve(ResolveInput(session_id="session-1"))
        self.assertEqual("needs_input", ambiguous["result"])
        self.assertEqual(2, len(ambiguous["candidates"]))

        resolved = self.service.resolve(ResolveInput(session_id="session-1", record_type="work-item"))
        self.assertEqual("resume", resolved["result"])
        self.assertEqual(work["record"]["id"], resolved["record"]["id"])
        self.assertNotEqual(decision["record"]["id"], resolved["record"]["id"])

        with self.assertRaises(ConflictError):
            self.checkpoint({"events": [{"type": "note", "summary": "Ambiguous"}]})

    def test_pending_capture_can_resolve_or_discard(self) -> None:
        pending = self.checkpoint(
            {
                "record_type": "work-item",
                "payload": {"objective": "Capture unassigned work"},
                "pending": True,
                "pending_reason": "Two plausible work items",
                "candidates": ["WORK-ONE", "WORK-TWO"],
            }
        )
        pending_id = pending["pending_id"]
        self.assertEqual(1, self.service.list_pending()["count"])

        resolved = self.service.resolve_pending(
            pending_id,
            PendingResolutionInput(record_type="work-item", title="Recovered work"),
            agent="test-agent",
        )
        self.assertEqual("resolved", resolved["result"])
        self.assertEqual(0, self.service.list_pending()["count"])

        other = self.checkpoint(
            {
                "record_type": "investigation",
                "payload": {"question": "Keep this?"},
                "pending": True,
                "pending_reason": "No clear owner",
            }
        )
        self.assertEqual("discarded", self.service.discard_pending(other["pending_id"])["result"])

    def test_terminal_pending_capture_replays_only_the_identical_resolution(self) -> None:
        pending = self.checkpoint(
            {
                "action": "pending",
                "record_type": "investigation",
                "payload": {"question": "Which record owns this finding?"},
                "pending_reason": "No unambiguous existing record",
            }
        )
        request = PendingCreateRecordInput(
            expected_pending_revision=1,
            checkpoint=CheckpointInput(
                action="create",
                record_type="investigation",
                title="Resolve finding ownership",
                payload={"question": "Which record owns this finding?"},
            ),
        )
        created = self.service.create_record_from_pending(
            pending["pending_id"],
            request,
            idempotency_key="pending-create-first",
            agent="test-agent",
        )
        replay = self.service.create_record_from_pending(
            pending["pending_id"],
            request,
            idempotency_key="pending-create-retry",
            agent="test-agent",
        )
        self.assertEqual(created["record_id"], replay["record_id"])
        self.assertTrue(replay["idempotency_replayed"])

        changed = request.model_copy(
            update={
                "checkpoint": request.checkpoint.model_copy(
                    update={"title": "Different ownership investigation"}
                )
            }
        )
        with self.assertRaises(ConflictError) as conflict:
            self.service.create_record_from_pending(
                pending["pending_id"],
                changed,
                idempotency_key="pending-create-conflict",
                agent="test-agent",
            )
        self.assertEqual("terminal_pending_conflict", conflict.exception.machine_code)

    def test_closed_work_item_reopens_only_with_unchanged_material_scope(self) -> None:
        created = self.create_work_item(
            payload={
                "objective": "Recover failed requests",
                "scope_included": "Proxy retry behaviour",
                "scope_excluded": "Client-side retries",
            }
        )
        record_id = created["record"]["id"]
        completed = self.checkpoint(
            {
                "record_id": record_id,
                "status": "completed",
                "payload_patch": {"result": "Proxy retries are bounded"},
            }
        )
        reopened = self.checkpoint(
            {
                "record_id": record_id,
                "expected_revision": completed["revision"],
                "status": "active",
                "reopen_reason": "A production regression needs the same scope revisited",
            }
        )
        self.assertEqual("active", reopened["record"]["type_status"])
        self.assertEqual(3, reopened["revision"])

        closed_again = self.checkpoint(
            {
                "record_id": record_id,
                "status": "completed",
                "payload_patch": {"result": "Regression confirmed"},
            }
        )
        with self.assertRaises(ConflictError) as conflict:
            self.checkpoint(
                {
                    "record_id": record_id,
                    "expected_revision": closed_again["revision"],
                    "status": "active",
                    "payload_patch": {"scope_included": "Proxy and client retries"},
                    "reopen_reason": "Expand the investigation",
                }
            )
        self.assertEqual("reopen_scope_changed", conflict.exception.machine_code)

    def test_large_checkpoint_is_not_silently_truncated(self) -> None:
        event_count = 250
        result = self.checkpoint(
            {
                "record_type": "investigation",
                "title": "Exercise a large atomic checkpoint",
                "payload": {"question": "Are all supplied events persisted?"},
                "events": [
                    {"type": "observation", "summary": f"Observation {index}"}
                    for index in range(event_count)
                ],
            }
        )
        self.assertEqual(event_count, result["inserted"]["events"])
        record_id = result["record"]["id"]
        persisted = self.connection.execute(
            "SELECT COUNT(*) FROM record_events WHERE record_id = ?", (record_id,)
        ).fetchone()[0]
        self.assertEqual(event_count, persisted)

    def test_links_relationships_backup_and_change_export(self) -> None:
        first = self.create_work_item(
            links=[{"type": "ticket", "target": "PROJECT-123", "role": "source"}]
        )
        second = self.create_work_item("Follow-up task")
        first_id = first["record"]["id"]
        second_id = second["record"]["id"]
        self.checkpoint(
            {
                "record_id": first_id,
                "relationships": [{"relationship": "depends-on", "target_record_id": second_id}],
            }
        )

        manifest = self.service.get(first_id)
        self.assertEqual("PROJECT-123", manifest["links"][0]["target"])
        self.assertEqual(second_id, manifest["relationships"][0]["target_record_id"])
        related = self.service.query(
            QueryInput(
                related_record_id=second_id,
                relationship="depends-on",
                relationship_direction="outgoing",
            )
        )
        self.assertEqual([first_id], [item["id"] for item in related["results"]])
        self.assertGreaterEqual(len(self.service.export_changes()), 3)

        destination = self.root / "backups" / "snapshot.sqlite3"
        self.service.backup(destination)
        backup = sqlite3.connect(destination)
        try:
            self.assertEqual(2, backup.execute("SELECT COUNT(*) FROM records").fetchone()[0])
        finally:
            backup.close()

    def test_nested_hierarchy_query_tree_and_scoped_resolution(self) -> None:
        root = self.create_work_item("Evaluate agent harnesses")
        root_id = root["record"]["id"]
        child = self.checkpoint(
            {
                "record_type": "investigation",
                "title": "Evaluate Codex app-server",
                "parent_record_id": root_id,
                "payload": {"question": "Can app-server replace the current harness?"},
            },
            session="child-session",
        )
        child_id = child["record"]["id"]
        grandchild = self.checkpoint(
            {
                "record_type": "investigation",
                "title": "Inspect interruption support",
                "parent_record_id": child_id,
                "status": "concluded",
                "payload": {
                    "question": "Can app-server interrupt one worker?",
                    "conclusion": "Yes, by thread identifier.",
                },
            },
            session="grandchild-session",
        )

        direct = self.service.query(QueryInput(parent_record_id=root_id))
        self.assertEqual([child_id], [item["id"] for item in direct["results"]])
        descendants = self.service.query(QueryInput(ancestor_record_id=root_id))
        self.assertEqual(
            {child_id, grandchild["record"]["id"]},
            {item["id"] for item in descendants["results"]},
        )
        tree = self.service.get(root_id, section="tree", tree_depth=2)
        self.assertEqual(3, len(tree["nodes"]))
        self.assertEqual(2, tree["rollup"]["descendants"])
        self.assertEqual(1, tree["rollup"]["statuses"]["concluded"])

        resolved = self.service.resolve(
            ResolveInput(parent_record_id=root_id, record_type="investigation")
        )
        self.assertEqual("resume", resolved["result"])
        self.assertEqual(child_id, resolved["record"]["id"])

    def test_hierarchy_integrity_depth_and_audited_reparenting(self) -> None:
        root = self.create_work_item("Root")
        other_root = self.checkpoint(
            {
                "record_type": "work-item",
                "title": "Other root",
                "payload": {"objective": "Hold another investigation tree"},
            },
            session="other-root",
        )
        child = self.checkpoint(
            {
                "record_type": "investigation",
                "title": "Child",
                "parent_record_id": root["record"]["id"],
                "payload": {"question": "Child question"},
            },
            session="child",
        )
        child_id = child["record"]["id"]

        with self.assertRaisesRegex(ValidationError, "correction_reason"):
            self.checkpoint(
                {"record_id": child_id, "parent_record_id": other_root["record"]["id"]},
                session="child",
            )
        moved = self.checkpoint(
            {
                "record_id": child_id,
                "parent_record_id": other_root["record"]["id"],
                "correction_reason": "The investigation belongs to the other umbrella",
            },
            session="child",
        )
        self.assertEqual(1, moved["inserted"]["relationships"])
        self.assertEqual(1, moved["removed"]["relationships"])

        self.service.set_max_containment_depth(1)
        with self.assertRaisesRegex(ValidationError, "exceeds configured maximum"):
            self.checkpoint(
                {
                    "record_type": "investigation",
                    "title": "Too deep",
                    "parent_record_id": child_id,
                    "payload": {"question": "Nested too deeply?"},
                },
                session="too-deep",
            )
        with self.assertRaisesRegex(ValidationError, "cycle"):
            self.checkpoint(
                {
                    "record_id": other_root["record"]["id"],
                    "parent_record_id": child_id,
                    "correction_reason": "Invalid cycle test",
                },
                session="other-root",
            )
        decision = self.checkpoint(
            {
                "record_type": "decision",
                "title": "Choose a harness",
                "payload": {"decision": "Continue evaluating"},
            },
            session="decision-parent",
        )
        with self.assertRaisesRegex(ValidationError, "Decisions cannot"):
            self.checkpoint(
                {
                    "record_type": "investigation",
                    "title": "Invalid decision child",
                    "parent_record_id": decision["record"]["id"],
                    "payload": {"question": "Can a decision contain this?"},
                },
                session="invalid-decision-child",
            )

    def test_rejects_likely_secret_material(self) -> None:
        with self.assertRaisesRegex(ValidationError, "secret material"):
            self.create_work_item(summary="password" + "=" + "placeholder-value")

    def test_source_tree_storage_is_rejected(self) -> None:
        source_root = Path(__file__).resolve().parents[1]
        with self.assertRaisesRegex(ValidationError, "source repository"):
            resolve_paths(data_dir=str(source_root / "personal-data"))

    def test_multiple_writer_connections(self) -> None:
        errors: list[BaseException] = []
        barrier = threading.Barrier(4)

        def write(index: int) -> None:
            connection = connect(self.database)
            try:
                barrier.wait()
                service = WorklogService(SQLiteRepository(connection), device_id=f"device-{index}")
                service.checkpoint(
                    CheckpointInput(
                        record_type="work-item",
                        title=f"Concurrent item {index}",
                        payload={"objective": f"Write item {index}"},
                    ),
                    idempotency_key=f"writer-{index}",
                    agent="concurrency-test",
                    session_id=f"session-{index}",
                )
            except BaseException as exc:  # surfaced in the parent test thread
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=write, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertFalse(errors, errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(4, self.service.doctor()["counts"]["records"])

    def test_repository_lists_active_records(self) -> None:
        created = self.create_work_item()
        records = SQLiteRepository(self.connection).list_records()
        self.assertEqual([created["record"]["id"]], [record["id"] for record in records])


if __name__ == "__main__":
    unittest.main()
