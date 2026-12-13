from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from typer.testing import CliRunner

from agent_worklog.backfill import (
    BackfillStore,
    CandidateInput,
    CandidateParentInput,
    CandidateParentAssignmentInput,
    ExistingRecordInput,
    ImportResultInput,
    ProvenanceInput,
    ReviewDecisionInput,
    SourceConversationInput,
    checkpoint_content_fingerprint,
    checkpoint_fingerprint,
)
from agent_worklog.backfill_import import import_ready_plan
from agent_worklog.cli import app
from agent_worklog.database import connect
from agent_worklog.errors import ConflictError, IntegrityError, NotFoundError, ValidationError
from agent_worklog.models import CheckpointInput
from agent_worklog.project_models import ProjectRegistrationInput, WorkstreamRegistrationInput
from agent_worklog.record_types import default_registry
from agent_worklog.repository import SQLiteRepository
from agent_worklog.service import WorklogService
from tests.helpers import ConfirmingProvider


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class BackfillStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary.name) / "staging.sqlite3"
        self.store = BackfillStore(self.database)

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def source(self, number: int) -> SourceConversationInput:
        return SourceConversationInput(
            source_key=f"codex:session-{number}",
            harness="codex",
            conversation_id=f"session-{number}",
            source_path=f"/private/history/session-{number}.jsonl",
            started_at=datetime(2026, 1, number, tzinfo=timezone.utc),
            updated_at=datetime(2026, 1, number, 1, tzinfo=timezone.utc),
            project_locator="example-project",
            title=f"Synthetic conversation {number}",
            content_digest=digest(f"source-{number}"),
            parser_version="codex-v1",
            batch_id="C1",
        )

    @staticmethod
    def checkpoint(
        title: str = "Investigate retries",
        *,
        record_type: str = "investigation",
        summary: str = "A concise synthetic summary",
        status: str | None = None,
        started_at: datetime | None = None,
        workstream_id: str | None = None,
        payload: dict[str, object] | None = None,
        links: list[dict[str, str]] | None = None,
    ) -> CheckpointInput:
        default_payloads: dict[str, dict[str, object]] = {
            "investigation": {
                "question": "Why do retries fail?",
                "method_summary": "Compared bounded synthetic cases.",
                "conclusion": "The retry limit is too low.",
            },
            "decision": {
                "decision": "Increase the retry limit.",
                "rationale": "The bounded comparison showed the current limit is too low.",
                "decision_authority": "User",
            },
            "work-item": {
                "objective": "Increase retry resilience.",
                "actions_summary": "Adjusted the retry policy.",
                "result": "The synthetic retry scenario passed.",
            },
        }
        return CheckpointInput(
            record_type=record_type,
            title=title,
            summary=summary,
            project_id="example-project",
            workstream_id=workstream_id,
            status=status or {
                "investigation": "concluded",
                "decision": "accepted",
                "work-item": "completed",
            }[record_type],
            started_at=started_at or datetime(2026, 1, 1, tzinfo=timezone.utc),
            payload=payload or default_payloads[record_type],
            events=[{"type": "validated", "summary": "Synthetic validation passed"}],
            links=links or [],
        )

    def candidate(
        self,
        source_key: str,
        ordinal: int = 1,
        *,
        checkpoint: CheckpointInput | None = None,
        message_index: int = 3,
        parent: CandidateParentInput | None = None,
    ) -> CandidateInput:
        return CandidateInput(
            source_key=source_key,
            ordinal=ordinal,
            checkpoint=checkpoint or self.checkpoint(),
            confidence=0.9,
            evidence_codes=["explicit_conclusion"],
            provenance=[
                ProvenanceInput(
                    message_index=message_index,
                    occurred_at=datetime(2026, 1, 1, 1, tzinfo=timezone.utc),
                    message_digest=digest(f"message-{message_index}"),
                    evidence_code="explicit_conclusion",
                )
            ],
            parent=parent,
        )

    def test_hierarchy_proposals_are_reviewed_and_parent_aware(self) -> None:
        for number in (1, 2):
            self.store.upsert_source(self.source(number))
            self.store.add_candidate(
                self.candidate(
                    f"codex:session-{number}",
                    ordinal=1,
                    checkpoint=self.checkpoint(
                        f"Umbrella {number}",
                        record_type="work-item",
                        payload={"objective": f"Coordinate umbrella {number}"},
                    ),
                )
            )
            self.store.add_candidate(
                self.candidate(
                    f"codex:session-{number}",
                    ordinal=2,
                    checkpoint=self.checkpoint("Shared child investigation"),
                    parent=CandidateParentInput(
                        ordinal=1,
                        confidence=0.9,
                        rationale="The conversation explicitly introduced this as a sub-investigation.",
                    ),
                )
            )
        self.store.replace_existing_records([])

        result = self.store.build_dedup_proposals()
        self.assertEqual(2, result["hierarchy_count"])
        self.assertEqual(0, result["exact_count"])
        hierarchy = self.store.list_review_rows(proposal_kind="hierarchy")
        self.assertEqual(2, len(hierarchy))
        self.assertTrue(all(row["relationship"] == "part-of" for row in hierarchy))

        decisions = [
            ReviewDecisionInput(
                group_id=row["group_id"],
                expected_input_digest=row["input_digest"],
                expected_state="pending",
                action="relate",
                reviewer="user",
                rationale="Confirmed containment.",
            )
            for row in hierarchy
        ]
        self.store.record_reviews(decisions)
        self.assertEqual(0, len(self.store.list_review_rows(proposal_kind="hierarchy")))

    def test_review_batches_are_atomic_and_survive_unchanged_rebuilds(self) -> None:
        for number in (1, 2):
            self.store.upsert_source(self.source(number))
            checkpoint = self.checkpoint(
                summary=f"Variant {number}",
                payload={
                    "question": "Why do retries fail?",
                    "conclusion": f"Variant conclusion {number}",
                },
            )
            self.store.add_candidate(self.candidate(f"codex:session-{number}", checkpoint=checkpoint))
        self.store.replace_existing_records([])
        self.store.build_dedup_proposals()
        row = self.store.list_review_rows(proposal_kind="semantic_duplicate")[0]
        valid = ReviewDecisionInput(
            group_id=row["group_id"],
            expected_input_digest=row["input_digest"],
            expected_state="pending",
            action="collapse_create",
            reviewer="user",
        )
        invalid = ReviewDecisionInput(
            group_id="SEMID-MISSING",
            expected_input_digest=row["input_digest"],
            expected_state="pending",
            action="collapse_create",
            reviewer="user",
        )
        with self.assertRaisesRegex(NotFoundError, "not found"):
            self.store.record_reviews([valid, invalid])
        self.assertEqual(1, self.store.proposal_status()["unresolved_uncertain_count"])

        self.store.record_reviews([valid])
        self.store.replace_existing_records([], preserve_reviewed_plan=True)
        rebuilt = self.store.build_dedup_proposals(revalidate_reviews=True)
        self.assertEqual(1, rebuilt["reviews_preserved"])
        self.assertEqual(0, rebuilt["reviews_dropped"])
        self.assertEqual(0, self.store.proposal_status()["unresolved_uncertain_count"])

    def test_existing_candidates_can_gain_reviewed_parentage_before_revalidation(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.upsert_source(self.source(2))
        parent_id = self.store.add_candidate(
            self.candidate(
                "codex:session-1",
                ordinal=1,
                checkpoint=self.checkpoint(
                    "Umbrella",
                    record_type="work-item",
                    payload={"objective": "Coordinate the investigation"},
                ),
            )
        )
        first_child = self.store.add_candidate(
            self.candidate(
                "codex:session-1",
                ordinal=2,
                checkpoint=self.checkpoint(summary="First variant"),
            )
        )
        self.store.add_candidate(
            self.candidate(
                "codex:session-2",
                checkpoint=self.checkpoint(
                    summary="Second variant",
                    payload={
                        "question": "Why do retries fail?",
                        "conclusion": "A second bounded conclusion.",
                    },
                ),
            )
        )
        self.store.replace_existing_records([])
        self.store.build_dedup_proposals()
        duplicate = self.store.list_review_rows(proposal_kind="semantic_duplicate")[0]
        self.store.record_review(
            ReviewDecisionInput(
                group_id=duplicate["group_id"],
                expected_input_digest=duplicate["input_digest"],
                expected_state="pending",
                action="collapse_create",
                reviewer="user",
            )
        )
        assignment = CandidateParentAssignmentInput(
            child_candidate_id=first_child,
            parent_candidate_id=parent_id,
            confidence=0.95,
            rationale="The user introduced the child beneath the umbrella.",
        )
        with self.assertRaisesRegex(ConflictError, "preserve_reviewed_plan"):
            self.store.assign_candidate_parents([assignment])
        self.store.assign_candidate_parents([assignment], preserve_reviewed_plan=True)
        self.assertFalse(self.store.proposal_status()["fresh"])

        rebuilt = self.store.build_dedup_proposals(revalidate_reviews=True)
        self.assertEqual(1, rebuilt["hierarchy_count"])
        self.assertEqual(0, rebuilt["reviews_preserved"])
        self.assertEqual(1, rebuilt["reviews_dropped"])

    def test_backfill_hierarchy_respects_target_depth(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.add_candidate(
            self.candidate(
                "codex:session-1",
                ordinal=1,
                checkpoint=self.checkpoint("Root", record_type="work-item"),
            )
        )
        self.store.add_candidate(
            self.candidate(
                "codex:session-1",
                ordinal=2,
                checkpoint=self.checkpoint("Child"),
                parent=CandidateParentInput(
                    ordinal=1,
                    confidence=1,
                    rationale="Explicit child",
                ),
            )
        )
        self.store.add_candidate(
            self.candidate(
                "codex:session-1",
                ordinal=3,
                checkpoint=self.checkpoint("Grandchild"),
                parent=CandidateParentInput(
                    ordinal=2,
                    confidence=1,
                    rationale="Explicit grandchild",
                ),
            )
        )
        self.store.replace_existing_records([], max_containment_depth=1)
        with self.assertRaisesRegex(ValidationError, "exceeds target maximum"):
            self.store.build_dedup_proposals()

    def existing_record(
        self,
        checkpoint: CheckpointInput | None = None,
        *,
        record_id: str = "INV-EXISTING",
    ) -> ExistingRecordInput:
        value = checkpoint or self.checkpoint()
        record_type = value.record_type or "investigation"
        status = value.status or default_registry().get(record_type).default_status
        value = value.model_copy(
            update={
                "status": status,
                "payload": default_registry()
                .get(record_type)
                .validate(value.payload or {}, status),
            }
        )
        return ExistingRecordInput(
            record_id=record_id,
            record_type=record_type,
            title=value.title or "Synthetic record",
            summary=value.summary or "",
            project_id=value.project_id,
            workstream_id=value.workstream_id,
            type_status=status,
            started_at=value.started_at,
            checkpoint_json=value.model_dump(mode="json", exclude_none=True),
            fingerprint=checkpoint_fingerprint(value),
            content_fingerprint=checkpoint_content_fingerprint(value),
        )

    def test_stages_idempotent_candidates_without_transcript_columns(self) -> None:
        self.store.upsert_source(self.source(1))
        candidate = self.candidate("codex:session-1")
        candidate_id = self.store.add_candidate(candidate)
        self.assertEqual(candidate_id, self.store.add_candidate(candidate))
        self.assertEqual(1, self.store.counts()["candidates"])

        connection = sqlite3.connect(self.database)
        try:
            columns = {
                row[1]
                for table in ("source_conversations", "candidates", "candidate_provenance")
                for row in connection.execute(f"PRAGMA table_info({table})")
            }
        finally:
            connection.close()
        self.assertFalse({"transcript", "content", "excerpt", "message_text"} & columns)

        changed = candidate.model_copy(update={"confidence": 0.8})
        with self.assertRaises(ConflictError):
            self.store.add_candidate(changed)

    def test_validates_payload_and_rejects_secret_material(self) -> None:
        self.store.upsert_source(self.source(1))
        invalid = self.candidate("codex:session-1").model_copy(
            update={
                "checkpoint": self.checkpoint().model_copy(
                    update={"payload": {"question": ""}}
                )
            }
        )
        with self.assertRaises(ValidationError):
            self.store.add_candidate(invalid)

        secret = self.candidate("codex:session-1").model_copy(
            update={
                "checkpoint": self.checkpoint().model_copy(
                    update={"summary": "password" + "=" + "placeholder-value"}
                )
            }
        )
        with self.assertRaisesRegex(ValidationError, "secret material"):
            self.store.add_candidate(secret)

    def test_legacy_staging_requires_copy_migration_without_mutation(self) -> None:
        legacy = Path(self.temporary.name) / "legacy-v4.sqlite3"
        connection = sqlite3.connect(legacy)
        try:
            connection.execute(
                "CREATE TABLE staging_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO staging_metadata(key, value) VALUES ('schema_version', '4')"
            )
            connection.commit()
        finally:
            connection.close()
        legacy.chmod(0o600)
        before = legacy.read_bytes()

        with self.assertRaisesRegex(IntegrityError, "explicit copy migration"):
            BackfillStore(legacy)

        self.assertEqual(before, legacy.read_bytes())

    def test_snapshot_existing_includes_registered_memberships(self) -> None:
        canonical_database = Path(self.temporary.name) / "canonical.sqlite3"
        staging_database = Path(self.temporary.name) / "snapshot.sqlite3"
        connection = connect(canonical_database)
        try:
            service = WorklogService(
                SQLiteRepository(connection),
                device_id="device-test",
                confirmation_provider=ConfirmingProvider(),
            )
            for project_id in ("alpha-project", "shared-platform"):
                service.register_project(
                    ProjectRegistrationInput(
                        project_id=project_id,
                        display_name=project_id.replace("-", " ").title(),
                        existence_basis="user_confirmed",
                        registration_authority="test user",
                    ),
                    agent="test-agent",
                    session_id="test-session",
                )
            service.register_workstream(
                WorkstreamRegistrationInput(
                    workstream_id="retry-stream",
                    project_id="alpha-project",
                    display_name="Retry Stream",
                    registration_authority="test user",
                ),
                agent="test-agent",
                session_id="test-session",
            )
            service.register_workstream(
                WorkstreamRegistrationInput(
                    workstream_id="platform-stream",
                    project_id="shared-platform",
                    display_name="Platform Stream",
                    registration_authority="test user",
                ),
                agent="test-agent",
                session_id="test-session",
            )
            created = service.checkpoint(
                CheckpointInput(
                    record_type="work-item",
                    title="Scoped delivery",
                    project_memberships=[
                        {"project_id": "alpha-project", "role": "primary"},
                        {"project_id": "shared-platform", "role": "related"},
                    ],
                    workstream_memberships=[
                        {"workstream_id": "retry-stream", "role": "primary"},
                        {"workstream_id": "platform-stream", "role": "related"},
                    ],
                    payload={"objective": "Deliver scoped work"},
                ),
                idempotency_key=None,
                agent="test-agent",
                session_id="test-session",
            )
            record_id = created["record"]["id"]
        finally:
            connection.close()

        result = CliRunner().invoke(
            app,
            [
                "--database",
                str(canonical_database),
                "backfill",
                "snapshot-existing",
                "--staging",
                str(staging_database),
                "--idempotency-key",
                "snapshot-existing-test",
            ],
        )
        self.assertEqual(0, result.exit_code, result.output)

        connection = sqlite3.connect(staging_database)
        try:
            checkpoint_json = connection.execute(
                "SELECT checkpoint_json FROM canonical_fingerprints WHERE record_id = ?",
                (record_id,),
            ).fetchone()[0]
        finally:
            connection.close()
        snapshot = json.loads(checkpoint_json)
        self.assertEqual(
            [
                {"project_id": "alpha-project", "role": "primary"},
                {"project_id": "shared-platform", "role": "related"},
            ],
            snapshot["project_memberships"],
        )
        self.assertEqual(
            [
                {"role": "primary", "workstream_id": "retry-stream"},
                {"role": "related", "workstream_id": "platform-stream"},
            ],
            snapshot["workstream_memberships"],
        )
        self.assertNotIn("project_id", snapshot)
        self.assertNotIn("workstream_id", snapshot)

    def test_records_no_material_or_processing_error(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.upsert_source(self.source(2))
        self.store.record_no_material(
            "codex:session-1",
            "The conversation contains no durable work outcome.",
            reviewer="test-user",
            expected_status="inventoried",
        )
        self.store.record_processing_error("codex:session-2", "unsupported_event_shape")
        self.assertEqual(1, self.store.counts()["processing_errors"])
        self.assertEqual(
            "no_material", self.store.get_source("codex:session-1")["processing_status"]
        )
        self.assertEqual(2, len(self.store.list_sources(batch_id="C1")))
        self.assertEqual(2, self.store.list_batches()[0]["conversations"])

        with self.assertRaises(ConflictError):
            self.store.add_candidate(self.candidate("codex:session-1"))

    def test_groups_exact_candidates_against_existing_records(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.upsert_source(self.source(2))
        first_id = self.store.add_candidate(self.candidate("codex:session-1"))
        second_id = self.store.add_candidate(self.candidate("codex:session-2"))
        self.store.replace_existing_records(
            [self.existing_record()]
        )

        result = self.store.build_dedup_proposals()
        self.assertEqual(1, result["exact_count"])
        self.assertEqual(0, result["uncertain_count"])
        self.assertEqual([], self.store.list_review_rows())

        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        try:
            group = connection.execute(
                "SELECT group_id, proposed_action, proposal_kind, requires_review, input_digest "
                "FROM dedup_groups"
            ).fetchone()
            members = {
                row[0]
                for row in connection.execute(
                    "SELECT member_id FROM dedup_members WHERE group_id = ?", (group["group_id"],)
                )
            }
        finally:
            connection.close()

        self.assertEqual("exact_duplicate", group["proposal_kind"])
        self.assertEqual("attach_existing", group["proposed_action"])
        self.assertEqual(0, group["requires_review"])
        self.assertEqual({first_id, second_id, "INV-EXISTING"}, members)
        with self.assertRaisesRegex(ConflictError, "do not accept reviews"):
            self.store.record_review(
                ReviewDecisionInput(
                    group_id=group["group_id"],
                    expected_input_digest=group["input_digest"],
                    expected_state="pending",
                    action="attach_existing",
                    reviewer="user",
                    rationale="Exact validated fingerprint",
                )
            )

    def test_exact_content_is_distinct_from_same_identity_with_changed_content(self) -> None:
        for number in (1, 2, 3):
            self.store.upsert_source(self.source(number))
        unchanged = self.checkpoint()
        changed = self.checkpoint(
            payload={
                "question": "Why do retries fail?",
                "method_summary": "Compared bounded synthetic cases.",
                "conclusion": "The retry delay, rather than the limit, is too short.",
            }
        )
        first_id = self.store.add_candidate(
            self.candidate("codex:session-1", checkpoint=unchanged)
        )
        second_id = self.store.add_candidate(
            self.candidate("codex:session-2", checkpoint=unchanged)
        )
        changed_id = self.store.add_candidate(
            self.candidate("codex:session-3", checkpoint=changed)
        )
        self.store.replace_existing_records([])

        result = self.store.build_dedup_proposals()
        self.assertEqual(1, result["exact_count"])

        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        try:
            fingerprints = {
                row["candidate_id"]: (row["fingerprint"], row["content_fingerprint"])
                for row in connection.execute(
                    "SELECT candidate_id, fingerprint, content_fingerprint FROM candidates"
                )
            }
            exact_group = connection.execute(
                "SELECT group_id FROM dedup_groups WHERE proposal_kind = 'exact_duplicate'"
            ).fetchone()
            exact_members = {
                row[0]
                for row in connection.execute(
                    "SELECT member_id FROM dedup_members WHERE group_id = ?",
                    (exact_group["group_id"],),
                )
            }
        finally:
            connection.close()

        self.assertEqual(fingerprints[first_id][0], fingerprints[changed_id][0])
        self.assertNotEqual(fingerprints[first_id][1], fingerprints[changed_id][1])
        self.assertEqual({first_id, second_id}, exact_members)
        self.assertNotIn(changed_id, exact_members)

    def test_content_fingerprint_ignores_audit_events_but_keeps_stable_links(self) -> None:
        checkpoint = self.checkpoint()
        changed_event = CheckpointInput.model_validate(
            {
                **checkpoint.model_dump(mode="json"),
                "events": [{"type": "finding", "summary": "A later audit event."}],
            }
        )
        conversation_link = CheckpointInput.model_validate(
            {
                **checkpoint.model_dump(mode="json"),
                "links": [
                    {"type": "conversation", "target": "codex://different-session"}
                ],
            }
        )
        stable_link = CheckpointInput.model_validate(
            {
                **checkpoint.model_dump(mode="json"),
                "links": [
                    {"type": "file", "target": "/projects/example/retry-policy.py"}
                ],
            }
        )

        fingerprint = checkpoint_content_fingerprint(checkpoint)
        self.assertEqual(fingerprint, checkpoint_content_fingerprint(changed_event))
        self.assertEqual(fingerprint, checkpoint_content_fingerprint(conversation_link))
        self.assertNotEqual(fingerprint, checkpoint_content_fingerprint(stable_link))

    def test_fingerprints_include_sorted_memberships_but_not_facets_or_aliases(self) -> None:
        first = CheckpointInput(
            record_type="investigation",
            title="Scoped investigation",
            project_memberships=[
                {"project_id": "shared-platform", "role": "related"},
                {"project_id": "alpha-project", "role": "primary"},
            ],
            workstream_memberships=[
                {"workstream_id": "support-stream", "role": "related"},
                {"workstream_id": "retry-stream", "role": "primary"},
            ],
            facets=["Reliability"],
            aliases=["Retry investigation"],
            status="concluded",
            payload={"question": "Why do retries fail?", "conclusion": "The limit is too low."},
        )
        reordered = first.model_copy(
            update={
                "project_memberships": list(reversed(first.project_memberships or [])),
                "workstream_memberships": list(reversed(first.workstream_memberships or [])),
                "facets": ["Different facet"],
                "aliases": ["Different alias"],
            }
        )
        different_scope = CheckpointInput.model_validate(
            {
                **first.model_dump(mode="json"),
                "project_memberships": [
                    {"project_id": "shared-platform", "role": "primary"},
                    {"project_id": "alpha-project", "role": "related"},
                ],
            }
        )

        self.assertEqual(checkpoint_fingerprint(first), checkpoint_fingerprint(reordered))
        self.assertEqual(
            checkpoint_content_fingerprint(first),
            checkpoint_content_fingerprint(reordered),
        )
        self.assertNotEqual(checkpoint_fingerprint(first), checkpoint_fingerprint(different_scope))
        self.assertNotEqual(
            checkpoint_content_fingerprint(first),
            checkpoint_content_fingerprint(different_scope),
        )

    def test_explicit_project_scope_prevents_exact_automatic_collapse(self) -> None:
        for number in (1, 2):
            self.store.upsert_source(self.source(number))
        base = {
            "record_type": "investigation",
            "title": "Shared investigation title",
            "summary": "Same historical content",
            "status": "concluded",
            "payload": {
                "question": "Why do retries fail?",
                "conclusion": "The limit is too low.",
            },
        }
        self.store.add_candidate(
            self.candidate(
                "codex:session-1",
                checkpoint=CheckpointInput(
                    **base,
                    project_memberships=[{"project_id": "alpha-project", "role": "primary"}],
                ),
            )
        )
        self.store.add_candidate(
            self.candidate(
                "codex:session-2",
                checkpoint=CheckpointInput(
                    **base,
                    project_memberships=[{"project_id": "beta-project", "role": "primary"}],
                ),
            )
        )
        self.store.replace_existing_records([])

        result = self.store.build_dedup_proposals()

        self.assertEqual(0, result["exact_count"])

    def test_decision_content_fingerprint_ignores_decision_timing(self) -> None:
        first = self.checkpoint(
            record_type="decision",
            payload={
                "decision": "Keep tuning on the command line.",
                "rationale": "One configuration surface is sufficient.",
                "decision_authority": "Agent recommendation",
                "decided_at": "2026-01-01T10:00:00Z",
            },
        )
        later = first.model_copy(
            update={
                "payload": {
                    **(first.payload or {}),
                    "decided_at": "2026-01-01T17:00:00Z",
                }
            }
        )

        self.assertEqual(
            checkpoint_content_fingerprint(first),
            checkpoint_content_fingerprint(later),
        )

    def test_never_proposes_matches_across_record_types(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.upsert_source(self.source(2))
        shared_summary = "Retry resilience should be improved for queued scans."
        self.store.add_candidate(
            self.candidate(
                "codex:session-1",
                checkpoint=self.checkpoint(
                    title="Improve retry resilience",
                    summary=shared_summary,
                    payload={
                        "question": "How should retry resilience be improved?",
                        "conclusion": "Increase the retry limit.",
                    },
                ),
            )
        )
        self.store.add_candidate(
            self.candidate(
                "codex:session-2",
                checkpoint=self.checkpoint(
                    title="Improve retry resilience",
                    record_type="decision",
                    summary=shared_summary,
                    payload={
                        "decision": "Increase the retry limit.",
                        "rationale": "The queued scans need more resilience.",
                        "decision_authority": "User",
                    },
                ),
            )
        )
        self.store.replace_existing_records([])

        result = self.store.build_dedup_proposals()
        self.assertEqual(0, result["exact_count"])
        self.assertEqual(0, result["semantic_count"])
        self.assertEqual(0, result["continuation_count"])
        self.assertEqual([], self.store.list_review_rows())

    def test_identity_variants_form_one_deterministic_explainable_review_cluster(self) -> None:
        candidate_count = 12
        for number in range(1, candidate_count + 1):
            self.store.upsert_source(self.source(number))
            checkpoint = self.checkpoint(
                title="Investigate retry failures under load",
                summary="Retry attempts fail under sustained synthetic load.",
                payload={
                    "question": "Why do retry attempts fail under sustained load?",
                    "method_summary": "Compared bounded synthetic retry cases.",
                    "conclusion": (
                        f"Synthetic conclusion variant {number} identifies the retry policy."
                    ),
                },
            )
            self.store.add_candidate(
                self.candidate(
                    f"codex:session-{number}",
                    checkpoint=checkpoint,
                    message_index=number,
                )
            )
        self.store.replace_existing_records([])

        first = self.store.build_dedup_proposals()
        first_rows = self.store.list_review_rows(limit=10, proposal_kind="semantic_duplicate")
        self.assertEqual(1, first["semantic_count"])
        self.assertEqual(1, len(first_rows))
        for row in first_rows:
            self.assertEqual("semantic_duplicate", row["proposal_kind"])
            self.assertEqual("exact_identity_with_content_variants", row["match_reason"])
            self.assertIsNone(row["direction"])
            self.assertTrue(row["signals"]["exact_identity"])
            self.assertEqual(candidate_count, row["signals"]["content_variant_count"])
            self.assertEqual(candidate_count, row["member_count"])
            self.assertEqual(0.95, row["score"])

        first_identity = [
            (row["group_id"], row["score"], row["signals"], row["proposed_action"])
            for row in first_rows
        ]
        second = self.store.build_dedup_proposals()
        second_rows = self.store.list_review_rows(
            limit=10, proposal_kind="semantic_duplicate"
        )
        second_identity = [
            (row["group_id"], row["score"], row["signals"], row["proposed_action"])
            for row in second_rows
        ]
        self.assertEqual(first["input_digest"], second["input_digest"])
        self.assertEqual(first_identity, second_identity)

    def test_match_pool_is_ranked_before_the_comparison_cap(self) -> None:
        self.store.upsert_source(self.source(1))
        candidate_checkpoint = self.checkpoint(
            title="Investigate retry failures under load",
            summary="Retry attempts fail under sustained synthetic load.",
            payload={
                "question": "Why do retry attempts fail under sustained load?",
                "method_summary": "Compared bounded synthetic retry cases.",
                "conclusion": "The retry limit is too low.",
            },
        )
        self.store.add_candidate(
            self.candidate("codex:session-1", checkpoint=candidate_checkpoint)
        )
        records = [
            self.existing_record(
                self.checkpoint(
                    title=f"Retry unrelated case {number}",
                    summary=f"An unrelated retry scenario numbered {number}.",
                    payload={
                        "question": f"What causes unrelated retry case {number}?",
                        "method_summary": "Compared an unrelated synthetic case.",
                        "conclusion": f"Unrelated conclusion {number}.",
                    },
                ),
                record_id=f"INV-A{number:03d}",
            )
            for number in range(55)
        ]
        records.append(
            self.existing_record(
                self.checkpoint(
                    title="Investigate retry failures under load",
                    summary="Retry attempts fail under sustained synthetic load.",
                    payload={
                        "question": "Why do retry attempts fail under sustained load?",
                        "method_summary": "Compared bounded synthetic retry cases.",
                        "conclusion": "The retry delay, rather than the limit, is too short.",
                    },
                ),
                record_id="INV-ZZZ-TARGET",
            )
        )
        self.store.replace_existing_records(records)

        self.store.build_dedup_proposals()
        rows = self.store.list_review_rows(
            limit=10, proposal_kind="semantic_duplicate"
        )

        self.assertTrue(
            any(
                "INV-ZZZ-TARGET"
                in {member["member_id"] for member in row["members"]}
                for row in rows
            )
        )

    def test_continuation_proposal_has_explainable_temporal_direction(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.upsert_source(self.source(2))
        stable_link = [{"type": "file", "target": "/projects/example/retry-policy.py"}]
        earlier = self.checkpoint(
            title="Improve queued-scan recovery",
            record_type="work-item",
            summary="Implemented exponential backoff around service throttling.",
            status="partial",
            started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            workstream_id="retry-resilience",
            payload={
                "objective": "Implement exponential backoff around service throttling.",
                "actions_summary": "Added retry scheduling.",
                "result": "Backoff was implemented but recovery remained unverified.",
            },
            links=stable_link,
        )
        later = self.checkpoint(
            title="Improve queued-scan recovery",
            record_type="work-item",
            summary="Validated queue recovery after worker termination.",
            status="completed",
            started_at=datetime(2026, 1, 5, tzinfo=timezone.utc),
            workstream_id="retry-resilience",
            payload={
                "objective": "Validate queue recovery after worker termination.",
                "actions_summary": "Ran the worker recovery scenarios.",
                "result": "Recovery completed successfully.",
            },
            links=stable_link,
        )
        earlier_id = self.store.add_candidate(
            self.candidate("codex:session-1", checkpoint=earlier)
        )
        later_id = self.store.add_candidate(
            self.candidate("codex:session-2", checkpoint=later)
        )
        self.store.replace_existing_records([])

        result = self.store.build_dedup_proposals()
        rows = self.store.list_review_rows(proposal_kind="continuation")
        self.assertEqual(1, result["continuation_count"])
        self.assertEqual(1, len(rows))
        row = rows[0]
        self.assertEqual("continues", row["relationship"])
        self.assertEqual(
            {"member_kind": "candidate", "member_id": later_id},
            row["direction"]["source"],
        )
        self.assertEqual(
            {"member_kind": "candidate", "member_id": earlier_id},
            row["direction"]["target"],
        )
        self.assertEqual("source_started_after_target", row["signals"]["temporal_direction"])
        self.assertTrue(row["signals"]["same_workstream"])

    def test_review_listing_is_hard_bounded_and_filters_resolved_rows(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.upsert_source(self.source(2))
        first = self.checkpoint(
            title="Investigate retry failures",
            summary="Retry failures occur during queued scans.",
            payload={
                "question": "Why do queued scan retries fail?",
                "conclusion": "The retry limit is too low.",
            },
        )
        second = self.checkpoint(
            title="Investigate retry failures",
            summary="Retry failures occur during queued scans.",
            payload={
                "question": "Why do queued scan retries fail?",
                "conclusion": "The retry delay is too short.",
            },
        )
        self.store.add_candidate(self.candidate("codex:session-1", checkpoint=first))
        self.store.add_candidate(self.candidate("codex:session-2", checkpoint=second))
        self.store.replace_existing_records([])
        self.store.build_dedup_proposals()

        with self.assertRaisesRegex(ValidationError, "1..100"):
            self.store.list_review_rows(limit=101)
        rows = self.store.list_review_rows()
        self.assertEqual(1, len(rows))
        self.store.record_review(
            ReviewDecisionInput(
                group_id=rows[0]["group_id"],
                expected_input_digest=rows[0]["input_digest"],
                expected_state="pending",
                action="create_separately",
                reviewer="user",
                rationale="The conclusions materially differ.",
            )
        )
        self.assertEqual([], self.store.list_review_rows())
        resolved = self.store.list_review_rows(unresolved_only=False)
        self.assertEqual("create_separately", resolved[0]["reviewed_action"])

        self.store.record_review(
            ReviewDecisionInput(
                group_id=rows[0]["group_id"],
                expected_input_digest=rows[0]["input_digest"],
                expected_state="decided",
                action="needs_more",
                reviewer="user",
                rationale="Check the underlying retry evidence.",
            )
        )
        unresolved = self.store.list_review_rows()
        self.assertEqual(1, len(unresolved))
        self.assertEqual("needs_more", unresolved[0]["reviewed_action"])
        self.assertEqual(1, self.store.proposal_status()["unresolved_uncertain_count"])

    def test_canonical_snapshot_and_proposal_freshness_are_explicit(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.upsert_source(self.source(2))
        self.store.add_candidate(self.candidate("codex:session-1"))
        self.store.replace_existing_records([])
        snapshot = self.store.canonical_snapshot_status()
        self.assertTrue(snapshot["exists"])
        self.assertEqual(0, snapshot["record_count"])
        self.assertRegex(snapshot["digest"], r"^[0-9a-f]{64}$")
        self.assertIsNotNone(snapshot["captured_at"])

        self.store.build_dedup_proposals()
        self.assertTrue(self.store.proposal_status()["fresh"])
        self.store.add_candidate(self.candidate("codex:session-2"))
        self.assertFalse(self.store.proposal_status()["fresh"])
        with self.assertRaisesRegex(ConflictError, "stale"):
            self.store.list_review_rows()
        self.store.build_dedup_proposals()
        self.assertTrue(self.store.proposal_status()["fresh"])

    def test_plan_status_reports_unfinished_error_and_snapshot_blockers(self) -> None:
        self.store.upsert_source(self.source(1))
        status = self.store.plan_status()
        self.assertFalse(status["ready"])
        self.assertIn("unfinished_sources", {item["code"] for item in status["blockers"]})
        self.assertIn("canonical_snapshot_missing", {item["code"] for item in status["blockers"]})

        self.store.record_processing_error("codex:session-1", "synthetic_parser_failure")
        status = self.store.plan_status()
        self.assertIn("processing_errors", {item["code"] for item in status["blockers"]})

    def test_plan_digest_is_invalidated_by_changed_dependencies(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.add_candidate(self.candidate("codex:session-1"))
        self.store.replace_existing_records([])
        self.store.build_dedup_proposals()
        ready = self.store.plan_status()
        self.assertTrue(ready["ready"])
        approved_digest = ready["plan_digest"]

        connection = sqlite3.connect(self.database)
        try:
            connection.execute(
                "UPDATE candidate_provenance SET message_digest = ?",
                (digest("changed-after-review"),),
            )
            connection.commit()
        finally:
            connection.close()
        self.assertNotEqual(approved_digest, self.store.plan_status()["plan_digest"])
        with self.assertRaisesRegex(ConflictError, "no longer matches"):
            self.store.ready_plan(approved_digest)

    def test_ready_plan_includes_provenance_and_standalone_actions_and_detects_tampering(
        self,
    ) -> None:
        self.store.upsert_source(self.source(1))
        candidate_id = self.store.add_candidate(self.candidate("codex:session-1"))
        self.store.replace_existing_records([])
        self.store.build_dedup_proposals()

        plan = self.store._plan_content()
        self.assertEqual(
            [{"candidate_id": candidate_id, "action": "create"}],
            plan["standalone_actions"],
        )
        self.assertEqual(candidate_id, plan["candidate_provenance"][0]["candidate_id"])
        self.assertEqual("explicit_conclusion", plan["candidate_provenance"][0]["evidence_code"])
        self.assertEqual(digest("message-3"), plan["candidate_provenance"][0]["message_digest"])

        plan_digest = self.store.plan_status()["plan_digest"]
        self.assertRegex(plan_digest, r"^[0-9a-f]{64}$")
        self.assertEqual(plan_digest, self.store.plan_status()["plan_digest"])
        self.assertEqual(plan_digest, digest(json.dumps(self.store.ready_plan(plan_digest), sort_keys=True, separators=(",", ":"))))

        connection = sqlite3.connect(self.database)
        try:
            connection.execute(
                "UPDATE candidate_provenance SET message_digest = ? WHERE candidate_id = ?",
                (digest("tampered-message"), candidate_id),
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaisesRegex(ConflictError, "no longer matches"):
            self.store.ready_plan(plan_digest)

    def test_ready_plan_tracks_idempotent_import_results_without_freezing_staging(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.add_candidate(self.candidate("codex:session-1"))
        self.store.replace_existing_records([])
        self.store.build_dedup_proposals()
        plan_digest = self.store.plan_status()["plan_digest"]
        self.assertEqual(64, len(plan_digest))

        result = ImportResultInput(
            import_key="import:CAND-1",
            plan_digest=plan_digest,
            candidate_or_group_id="CAND-1",
            status="created",
            record_id="INV-IMPORTED",
            response_digest=digest("response"),
        )
        self.store.record_import_result(result)
        self.store.record_import_result(result)
        self.assertEqual(1, self.store.counts()["import_results"])

        with self.assertRaises(ConflictError):
            self.store.record_import_result(result.model_copy(update={"status": "failed"}))

        self.store.upsert_source(self.source(2))
        self.assertFalse(self.store.plan_status()["ready"])

    def test_imports_ready_plan_atomically_and_reconciles_idempotent_retry(self) -> None:
        self.store.upsert_source(self.source(1))
        self.store.add_candidate(self.candidate("codex:session-1"))
        self.store.replace_existing_records([])
        self.store.build_dedup_proposals()
        plan_digest = self.store.plan_status()["plan_digest"]
        canonical = Path(self.temporary.name) / "canonical.sqlite3"
        isolated_state = Path(self.temporary.name) / "state"
        isolated_config = Path(self.temporary.name) / "config"
        with mock.patch.dict(
            "os.environ",
            {
                "XDG_STATE_HOME": str(isolated_state),
                "XDG_CONFIG_HOME": str(isolated_config),
            },
        ):
            imported = import_ready_plan(
                self.database,
                canonical,
                approved_plan_digest=plan_digest,
                agent="test-agent",
                session_id="test-session",
                confirmation_provider=ConfirmingProvider(),
                reason="Import the reviewed test plan",
            )
            repeated = import_ready_plan(
                self.database,
                canonical,
                approved_plan_digest=plan_digest,
                agent="test-agent",
                session_id="test-session",
                confirmation_provider=ConfirmingProvider(),
                reason="Retry the exact reviewed test plan",
            )
        self.assertEqual("imported", imported["result"])
        self.assertEqual("already_imported", repeated["result"])
        connection = connect(canonical)
        try:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM records").fetchone()[0])
            self.assertEqual(
                1,
                connection.execute(
                    "SELECT COUNT(*) FROM idempotency_keys WHERE idempotency_key LIKE 'backfill-plan:%'"
                ).fetchone()[0],
            )
        finally:
            connection.close()
        self.assertEqual(1, self.store.counts()["import_results"])

    def test_import_rolls_back_all_live_writes_when_any_candidate_is_invalid(self) -> None:
        for number in (1, 2):
            self.store.upsert_source(self.source(number))
        self.store.add_candidate(
            self.candidate(
                "codex:session-1",
                checkpoint=self.checkpoint(
                    title="Valid standalone item",
                    record_type="work-item",
                    payload={"objective": "Create a valid standalone item"},
                ),
            )
        )
        invalid_membership = CheckpointInput(
            record_type="work-item",
            title="Invalid project membership",
            project_memberships=[{"project_id": "missing-project", "role": "primary"}],
            payload={"objective": "Exercise transactional rollback"},
        )
        self.store.add_candidate(
            self.candidate("codex:session-2", checkpoint=invalid_membership)
        )
        self.store.replace_existing_records([])
        self.store.build_dedup_proposals()
        plan_digest = self.store.plan_status()["plan_digest"]
        canonical = Path(self.temporary.name) / "rollback.sqlite3"
        with mock.patch.dict(
            "os.environ",
            {
                "XDG_STATE_HOME": str(Path(self.temporary.name) / "rollback-state"),
                "XDG_CONFIG_HOME": str(Path(self.temporary.name) / "rollback-config"),
            },
        ):
            with self.assertRaisesRegex(ValidationError, "not registered"):
                import_ready_plan(
                    self.database,
                    canonical,
                    approved_plan_digest=plan_digest,
                    agent="test-agent",
                    session_id="test-session",
                    confirmation_provider=ConfirmingProvider(),
                    reason="Exercise atomic rollback",
                )
        connection = connect(canonical)
        try:
            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM records").fetchone()[0])
            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0])
        finally:
            connection.close()
        self.assertEqual(0, self.store.counts()["import_results"])


if __name__ == "__main__":
    unittest.main()
