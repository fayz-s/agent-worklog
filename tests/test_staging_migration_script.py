from __future__ import annotations

import hashlib
import importlib.util
import sqlite3
import stat
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from agent_worklog.backfill import (
    BackfillStore,
    CandidateInput,
    ReviewDecisionInput,
    SourceConversationInput,
)
from agent_worklog.models import CheckpointInput


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_v4_staging_to_v5.py"


def load_migration_module():
    spec = importlib.util.spec_from_file_location("migrate_v4_staging_to_v5", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load migration script: {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StagingMigrationScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "staging-v4.sqlite3"
        self.destination = self.root / "staging-v5.sqlite3"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def source_input(number: int) -> SourceConversationInput:
        return SourceConversationInput(
            source_key=f"codex:session-{number}",
            harness="codex",
            conversation_id=f"session-{number}",
            source_path=f"/private/history/session-{number}.jsonl",
            started_at=datetime(2026, 1, number, tzinfo=UTC),
            content_digest=hashlib.sha256(f"session-{number}".encode()).hexdigest(),
            parser_version="test",
            batch_id="migration-test",
        )

    @staticmethod
    def candidate(number: int) -> CandidateInput:
        checkpoint = CheckpointInput(
            action="create",
            record_type="investigation",
            title="Investigate retry failures under load",
            summary="Retry attempts fail under sustained synthetic load.",
            payload={
                "question": "Why do retry attempts fail under sustained load?",
                "conclusion": f"Conclusion variant {number}",
            },
        )
        return CandidateInput(
            source_key=f"codex:session-{number}",
            ordinal=1,
            checkpoint=checkpoint,
            confidence=0.9,
        )

    def create_reviewed_v4_fixture(self) -> None:
        with BackfillStore(self.source) as store:
            for number in (1, 2):
                store.upsert_source(self.source_input(number))
                store.add_candidate(self.candidate(number))
            store.replace_existing_records([])
            built = store.build_dedup_proposals()
            proposal = store.list_review_rows(proposal_kind="semantic_duplicate")[0]
            store.record_review(
                ReviewDecisionInput(
                    group_id=proposal["group_id"],
                    expected_input_digest=built["input_digest"],
                    expected_state="pending",
                    action="create_separately",
                    rationale="The conclusions represent distinct outcomes",
                    reviewer="test user",
                )
            )
            original_group_id = proposal["group_id"]

        connection = sqlite3.connect(self.source)
        try:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute(
                "UPDATE dedup_groups SET group_id = 'LEGACY-GROUP' WHERE group_id = ?",
                (original_group_id,),
            )
            connection.execute(
                "UPDATE dedup_members SET group_id = 'LEGACY-GROUP' WHERE group_id = ?",
                (original_group_id,),
            )
            connection.execute(
                "UPDATE review_decisions SET group_id = 'LEGACY-GROUP' WHERE group_id = ?",
                (original_group_id,),
            )
            connection.execute("UPDATE candidates SET fingerprint = lower(hex(randomblob(32)))")
            connection.execute(
                "UPDATE staging_metadata SET value = '4' WHERE key = 'schema_version'"
            )
            connection.execute("DROP TABLE review_decision_history")
            connection.execute("DROP TABLE source_disposition_history")
            connection.execute("DROP TABLE staging_idempotency_keys")
            connection.commit()
        finally:
            connection.close()
        self.source.chmod(0o600)

    def test_copy_migration_preserves_source_and_remaps_review(self) -> None:
        self.create_reviewed_v4_fixture()
        source_before = self.source.read_bytes()
        module = load_migration_module()

        report = module.migrate(self.source, self.destination)

        self.assertEqual(source_before, self.source.read_bytes())
        self.assertEqual(1, report["reviews_preserved_in_history"])
        self.assertEqual(1, report["reviews_mapped"])
        self.assertEqual(0, report["reviews_unmapped"])
        self.assertEqual("ok", report["validation"]["integrity"])
        self.assertEqual(0o600, stat.S_IMODE(self.destination.stat().st_mode))

        source = sqlite3.connect(self.source)
        target = sqlite3.connect(self.destination)
        try:
            self.assertEqual(
                "4",
                source.execute(
                    "SELECT value FROM staging_metadata WHERE key = 'schema_version'"
                ).fetchone()[0],
            )
            self.assertEqual(
                "5",
                target.execute(
                    "SELECT value FROM staging_metadata WHERE key = 'schema_version'"
                ).fetchone()[0],
            )
            remapped = target.execute(
                "SELECT group_id, action FROM review_decisions"
            ).fetchone()
            self.assertNotEqual("LEGACY-GROUP", remapped[0])
            self.assertEqual("create_separately", remapped[1])
            preserved = target.execute(
                "SELECT action FROM review_decision_history WHERE group_id = 'LEGACY-GROUP'"
            ).fetchone()
            self.assertEqual("create_separately", preserved[0])
        finally:
            target.close()
            source.close()

        with BackfillStore(self.destination, read_only=True):
            pass


if __name__ == "__main__":
    unittest.main()
