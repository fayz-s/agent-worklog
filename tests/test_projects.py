from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError as PydanticValidationError

from agent_worklog.backfill import BackfillStore, CandidateInput, SourceConversationInput
from agent_worklog.database import MIGRATION_1, MIGRATION_2, MIGRATION_3, connect
from agent_worklog.errors import ConflictError, NotFoundError, ValidationError
from agent_worklog.models import CheckpointInput, QueryInput
from agent_worklog.project_discovery import discover_project_clusters
from agent_worklog.project_models import (
    ProjectApprovalInput,
    ProjectMergeInput,
    ProjectProposalInput,
    ProjectRegistrationInput,
    ProjectResolveInput,
    ProjectUpdateInput,
    WorkstreamApprovalInput,
    WorkstreamMergeInput,
    WorkstreamProposalInput,
    WorkstreamRegistrationInput,
    WorkstreamResolveInput,
    WorkstreamUpdateInput,
)
from agent_worklog.repository import SQLiteRepository
from agent_worklog.service import WorklogService
from tests.helpers import ConfirmingProvider


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class ProjectServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.connection = connect(self.root / "worklog.sqlite3")
        self.repository = SQLiteRepository(self.connection)
        self.service = WorklogService(
            self.repository,
            device_id="device-test",
            confirmation_provider=ConfirmingProvider(),
        )

    def tearDown(self) -> None:
        self.connection.close()
        self.temporary.cleanup()

    def register(
        self,
        project_id: str,
        *,
        display_name: str | None = None,
        aliases: list[dict[str, str]] | None = None,
        locators: list[dict[str, str]] | None = None,
    ) -> dict:
        return self.service.register_project(
            ProjectRegistrationInput.model_validate(
                {
                    "project_id": project_id,
                    "display_name": display_name or project_id.replace("-", " ").title(),
                    "existence_basis": "user_confirmed",
                    "registration_authority": "test user",
                    "aliases": aliases or [],
                    "locators": locators or [],
                }
            ),
            agent="test-agent",
            session_id="test-session",
        )

    def checkpoint(self, value: dict) -> dict:
        value = dict(value)
        if value.get("record_id") and "expected_revision" not in value:
            value["expected_revision"] = self.service.current_record_revision(value["record_id"])
        return self.service.checkpoint(
            CheckpointInput.model_validate(value),
            idempotency_key=None,
            agent="test-agent",
            session_id="test-session",
        )

    def work_item(self, title: str, **extra: object) -> dict:
        value: dict[str, object] = {
            "record_type": "work-item",
            "title": title,
            "payload": {"objective": title},
        }
        value.update(extra)
        return self.checkpoint(value)

    def create_v3_database(self, name: str) -> tuple[Path, sqlite3.Connection]:
        database = self.root / name
        connection = sqlite3.connect(database)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(MIGRATION_1)
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2026-01-01T00:00:00Z')"
        )
        connection.executescript(MIGRATION_2)
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (2, '2026-01-01T00:00:01Z')"
        )
        connection.executescript(MIGRATION_3)
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (3, '2026-01-01T00:00:02Z')"
        )
        connection.commit()
        return database, connection

    def test_observed_registration_requires_locator_and_evidence(self) -> None:
        with self.assertRaises(PydanticValidationError):
            ProjectRegistrationInput(
                project_id="observed-project",
                display_name="Observed project",
                existence_basis="existing_observed",
                registration_authority="agent observation",
            )

    def test_locator_normalization_uniqueness_and_alias_ambiguity(self) -> None:
        self.register(
            "alpha-project",
            aliases=[{"alias": "Shared", "alias_type": "name"}],
            locators=[
                {
                    "locator_type": "repository_url",
                    "value": "https://github.com/example/alpha.git",
                    "scope": "global",
                    "role": "primary",
                }
            ],
        )
        resolved = self.service.resolve_project(
            ProjectResolveInput(
                locator_type="repository_url",
                locator="https://github.com/example/alpha/",
            )
        )
        self.assertEqual("alpha-project", resolved["project"]["id"])

        with self.assertRaisesRegex(ConflictError, "already belongs"):
            self.register(
                "other-project",
                locators=[
                    {
                        "locator_type": "repository_url",
                        "value": "https://github.com/example/alpha.git",
                        "scope": "global",
                    }
                ],
            )
        with self.assertRaisesRegex(ValidationError, "credentials"):
            self.register(
                "secret-project",
                locators=[
                    {
                        "locator_type": "repository_url",
                        "value": "https://user:token@github.com/example/secret.git",
                        "scope": "global",
                    }
                ],
            )

        self.register(
            "shared-project",
            aliases=[{"alias": "Shared", "alias_type": "historical"}],
        )
        ambiguous = self.service.resolve_project(ProjectResolveInput(name_or_alias="shared"))
        self.assertEqual("needs_input", ambiguous["result"])
        self.assertEqual(2, len(ambiguous["candidates"]))

    def test_project_resolution_honours_exact_and_combined_selectors(self) -> None:
        self.register(
            "alpha-project",
            aliases=[{"alias": "Alpha Alias", "alias_type": "name"}],
        )
        self.register(
            "beta-project",
            aliases=[{"alias": "Beta Alias", "alias_type": "name"}],
        )

        resolved = self.service.resolve_project(
            ProjectResolveInput(
                project_id="alpha-project",
                name_or_alias="Alpha Alias",
            )
        )
        self.assertEqual("alpha-project", resolved["project"]["id"])

        with self.assertRaises(NotFoundError) as missing:
            self.service.resolve_project(
                ProjectResolveInput(
                    project_id="missing-project",
                    name_or_alias="Alpha Alias",
                )
            )
        self.assertEqual("project_not_found", missing.exception.machine_code)

        with self.assertRaises(ConflictError) as conflict:
            self.service.resolve_project(
                ProjectResolveInput(
                    project_id="alpha-project",
                    name_or_alias="Beta Alias",
                )
            )
        self.assertEqual("selector_conflict", conflict.exception.machine_code)

    def test_workstream_resolution_uses_all_projects_and_rejects_archived_assignment(self) -> None:
        for project_id in ("alpha-project", "beta-project", "gamma-project"):
            self.register(project_id)
        self.service.register_workstream(
            WorkstreamRegistrationInput(
                workstream_id="multi-project-stream",
                project_ids=["alpha-project", "beta-project"],
                display_name="Multi Project Stream",
                aliases=["Multi Stream"],
                registration_authority="test user",
            ),
            agent="test-agent",
            session_id="test-session",
        )
        self.service.register_workstream(
            WorkstreamRegistrationInput(
                workstream_id="other-stream",
                project_id="gamma-project",
                display_name="Other Stream",
                registration_authority="test user",
            ),
            agent="test-agent",
            session_id="test-session",
        )

        resolved = self.service.resolve_workstream(
            WorkstreamResolveInput(
                workstream_id="multi-project-stream",
                project_id="beta-project",
            )
        )
        self.assertEqual("multi-project-stream", resolved["workstream"]["id"])

        with self.assertRaises(NotFoundError) as missing:
            self.service.resolve_workstream(
                WorkstreamResolveInput(
                    workstream_id="missing-stream",
                    name_or_alias="Multi Stream",
                )
            )
        self.assertEqual("workstream_not_found", missing.exception.machine_code)

        with self.assertRaises(ConflictError) as conflict:
            self.service.resolve_workstream(
                WorkstreamResolveInput(
                    workstream_id="multi-project-stream",
                    name_or_alias="Other Stream",
                )
            )
        self.assertEqual("selector_conflict", conflict.exception.machine_code)

        current = self.service.get_workstream("multi-project-stream")
        self.service.update_workstream(
            "multi-project-stream",
            WorkstreamUpdateInput(
                expected_revision=current["revision"],
                status="archived",
                correction_reason="No longer accepts new record assignments",
            ),
        )
        with self.assertRaisesRegex(ValidationError, "not registered"):
            self.work_item(
                "Archived stream assignment",
                project_memberships=[
                    {"project_id": "beta-project", "role": "primary"}
                ],
                workstream_memberships=[
                    {"workstream_id": "multi-project-stream", "role": "primary"}
                ],
            )

    def test_project_proposals_require_explicit_approval_or_rejection(self) -> None:
        proposed = self.service.propose_project(
            ProjectProposalInput.model_validate(
                {
                    "suggested_project_id": "historical-project",
                    "display_name": "Historical project",
                    "existence_basis": "historical_evidence",
                    "confidence": 0.8,
                    "rationale": "Repeated bounded history metadata",
                    "locators": [
                        {
                            "locator_type": "repository_url",
                            "value": "https://github.com/example/historical.git",
                            "scope": "global",
                        }
                    ],
                    "evidence": [
                        {"evidence_type": "conversation", "target": "codex:historical"}
                    ],
                }
            ),
            agent="test-agent",
            session_id="test-session",
        )
        approved = self.service.approve_project_proposal(
            proposed["proposal_id"],
            ProjectApprovalInput(
                registration_authority="user approved the historical project",
                expected_digest=proposed["digest"],
                expected_state="pending",
                reason="The evidence identifies a durable project",
            ),
            agent="test-agent",
            session_id="test-session",
        )
        self.assertEqual("approved", approved["result"])
        self.assertEqual("historical-project", approved["project"]["id"])
        self.assertEqual(
            "user approved the historical project",
            approved["project"]["registration_authority"],
        )
        repeated_approval = ProjectApprovalInput(
            registration_authority="user approved the historical project",
            expected_digest=proposed["digest"],
            expected_state="pending",
            reason="The evidence identifies a durable project",
        )
        replayed = self.service.approve_project_proposal(
            proposed["proposal_id"],
            repeated_approval,
            agent="test-agent",
            session_id="test-session",
        )
        self.assertEqual("replayed", replayed["result"])
        with self.assertRaises(ConflictError) as changed_decision:
            self.service.approve_project_proposal(
                proposed["proposal_id"],
                repeated_approval.model_copy(
                    update={"reason": "Approve for a different stated reason"}
                ),
                agent="test-agent",
                session_id="test-session",
            )
        self.assertEqual(
            "terminal_proposal_conflict", changed_decision.exception.machine_code
        )

        second = self.service.propose_project(
            ProjectProposalInput(
                suggested_project_id="rejected-project",
                display_name="Rejected project",
                existence_basis="user_confirmed",
                confidence=0.4,
                rationale="Weak label-only match",
            ),
            agent=None,
            session_id=None,
        )
        rejected = self.service.reject_project_proposal(
            second["proposal_id"],
            reason="This label is a workstream, not a project",
            expected_digest=second["digest"],
        )
        self.assertEqual("rejected", rejected["result"])
        rejected_replay = self.service.reject_project_proposal(
            second["proposal_id"],
            reason="This label is a workstream, not a project",
            expected_digest=second["digest"],
        )
        self.assertEqual("replayed", rejected_replay["result"])
        with self.assertRaises(ConflictError) as rejected_conflict:
            self.service.reject_project_proposal(
                second["proposal_id"],
                reason="A different terminal decision",
                expected_digest=second["digest"],
            )
        self.assertEqual(
            "terminal_proposal_conflict", rejected_conflict.exception.machine_code
        )

    def test_multi_project_membership_parent_inheritance_and_ambiguity(self) -> None:
        for project_id in ("alpha-project", "beta-project", "gamma-project"):
            self.register(project_id)

        root = self.work_item(
            "Single project root",
            project_memberships=[{"project_id": "alpha-project", "role": "primary"}],
        )
        child = self.work_item("Inherited child", parent_record_id=root["record"]["id"])
        self.assertEqual(
            [{"project_id": "alpha-project", "role": "primary"}],
            [
                {"project_id": item["project_id"], "role": item["role"]}
                for item in child["record"]["projects"]
            ],
        )
        with self.assertRaisesRegex(ValidationError, "project_memberships"):
            self.checkpoint(
                {
                    "record_id": root["record"]["id"],
                    "project_id": "legacy-replacement",
                }
            )

        related_root = self.work_item(
            "Related-only root",
            project_memberships=[{"project_id": "gamma-project", "role": "related"}],
        )
        related_child = self.work_item(
            "Related-only child",
            parent_record_id=related_root["record"]["id"],
        )
        self.assertEqual("related", related_child["record"]["projects"][0]["role"])
        self.assertIsNone(related_child["record"]["project_id"])

        umbrella = self.work_item(
            "Multi project root",
            project_memberships=[
                {"project_id": "alpha-project", "role": "primary"},
                {"project_id": "beta-project", "role": "related"},
            ],
        )
        with self.assertRaisesRegex(ConflictError, "several projects"):
            self.work_item("Ambiguous child", parent_record_id=umbrella["record"]["id"])
        explicit = self.work_item(
            "Explicit child",
            parent_record_id=umbrella["record"]["id"],
            project_memberships=[{"project_id": "beta-project", "role": "primary"}],
        )
        self.assertEqual("beta-project", explicit["record"]["project_id"])

        with self.assertRaises(PydanticValidationError):
            CheckpointInput(
                record_type="work-item",
                title="Invalid primary projects",
                payload={"objective": "Invalid"},
                project_memberships=[
                    {"project_id": "alpha-project", "role": "primary"},
                    {"project_id": "beta-project", "role": "primary"},
                ],
            )

    def test_project_queries_support_any_all_roles_and_legacy_labels(self) -> None:
        for project_id in ("alpha-project", "beta-project", "gamma-project"):
            self.register(project_id)
        first = self.work_item(
            "Alpha and beta",
            project_memberships=[
                {"project_id": "alpha-project", "role": "primary"},
                {"project_id": "beta-project", "role": "related"},
            ],
        )
        self.work_item(
            "Alpha and gamma",
            project_memberships=[
                {"project_id": "alpha-project", "role": "primary"},
                {"project_id": "gamma-project", "role": "related"},
            ],
        )
        legacy = self.work_item("Legacy beta", project_id="beta-project")
        self.assertIsNone(self.repository.get_project("unregistered-label"))

        all_match = self.service.query(
            QueryInput(
                project_ids=["alpha-project", "beta-project"],
                project_match="all",
                fields=["id", "projects"],
            )
        )
        self.assertEqual([first["record"]["id"]], [item["id"] for item in all_match["results"]])
        related = self.service.query(
            QueryInput(project_ids=["beta-project"], project_role="related", fields=["id"])
        )
        self.assertEqual([first["record"]["id"]], [item["id"] for item in related["results"]])
        primary = self.service.query(
            QueryInput(project_ids=["beta-project"], project_role="primary", fields=["id"])
        )
        self.assertEqual([legacy["record"]["id"]], [item["id"] for item in primary["results"]])

    def test_legacy_project_label_remains_readable_without_registration(self) -> None:
        record = self.work_item("Legacy label", project_id="legacy-only")
        self.assertEqual("legacy-only", record["record"]["project_id"])
        self.assertEqual([], record["record"]["projects"])
        self.assertIsNone(self.repository.get_project("legacy-only"))
        result = self.service.query(QueryInput(project_id="legacy-only", fields=["id"]))
        self.assertEqual(record["record"]["id"], result["results"][0]["id"])

    def test_project_corrections_archival_and_merge_preserve_memberships(self) -> None:
        self.register("source-project", display_name="Source Project")
        self.register("target-project", display_name="Target Project")
        self.service.register_workstream(
            WorkstreamRegistrationInput(
                workstream_id="source-stream",
                project_id="source-project",
                display_name="Source Stream",
                registration_authority="test user",
            ),
            agent="test-agent",
            session_id="test-session",
        )
        record = self.work_item(
            "Move project membership",
            project_memberships=[{"project_id": "source-project", "role": "primary"}],
        )

        corrected = self.service.update_project(
            "source-project",
            ProjectUpdateInput(
                expected_revision=self.service.get_project("source-project")["revision"],
                display_name="Corrected Source",
                aliases=[{"alias": "Source Legacy", "alias_type": "historical"}],
                status="archived",
                correction_reason="The original name was imprecise",
            ),
        )
        self.assertEqual("archived", corrected["project"]["status"])
        self.assertEqual("Corrected Source", corrected["project"]["display_name"])

        merged = self.service.merge_project(
            "source-project",
            ProjectMergeInput(
                target_project_id="target-project",
                rationale="Both registrations describe one project",
                merge_authority="test user",
                expected_source_revision=self.service.get_project("source-project")["revision"],
                expected_target_revision=self.service.get_project("target-project")["revision"],
            ),
        )
        self.assertEqual("merged", merged["result"])
        source = self.service.get_project("source-project")
        self.assertEqual("target-project", source["merged_into_project_id"])
        redirected = self.service.resolve_project(
            ProjectResolveInput(project_id="source-project")
        )
        self.assertEqual("target-project", redirected["project"]["id"])
        self.assertEqual("source-project", redirected["redirected_from"])
        self.assertEqual(
            ["target-project"],
            [item["project_id"] for item in self.repository.list_record_projects(record["record"]["id"])],
        )
        self.assertEqual(
            "target-project",
            self.service.get_workstream("source-stream")["project_id"],
        )

    def test_project_membership_repairs_are_atomic_and_revision_guarded(self) -> None:
        self.register("source-project")
        self.register("target-project")
        self.service.register_workstream(
            WorkstreamRegistrationInput(
                workstream_id="source-stream",
                project_id="source-project",
                display_name="Source Stream",
                registration_authority="test user",
            ),
            agent="test-agent",
            session_id="test-session",
        )
        record = self.work_item(
            "Repair project membership",
            project_memberships=[{"project_id": "source-project", "role": "primary"}],
            workstream_memberships=[{"workstream_id": "source-stream", "role": "primary"}],
        )
        record_id = record["record"]["id"]
        stale_revision = record["revision"]
        updated = self.checkpoint(
            {
                "record_id": record_id,
                "summary": "Advance the record revision before repair",
            }
        )

        stale_update = ProjectUpdateInput(
            expected_revision=self.service.get_project("source-project")["revision"],
            status="archived",
            correction_reason="Move the active record to its actual project",
            membership_repairs=[
                {
                    "record_id": record_id,
                    "expected_revision": stale_revision,
                    "project_memberships": [
                        {"project_id": "target-project", "role": "primary"}
                    ],
                    "workstream_memberships": [],
                }
            ],
        )
        with self.assertRaises(ConflictError) as stale:
            self.service.update_project("source-project", stale_update)
        self.assertEqual("stale_revision", stale.exception.machine_code)
        self.assertEqual("active", self.service.get_project("source-project")["status"])
        self.assertEqual(
            ["source-project"],
            [
                item["project_id"]
                for item in self.repository.list_record_projects(record_id)
            ],
        )

        repaired = self.service.update_project(
            "source-project",
            ProjectUpdateInput.model_validate(
                {
                    **stale_update.model_dump(mode="json", exclude_unset=True),
                    "membership_repairs": [
                        {
                            "record_id": record_id,
                            "expected_revision": updated["revision"],
                            "project_memberships": [
                                {"project_id": "target-project", "role": "primary"}
                            ],
                            "workstream_memberships": [],
                        }
                    ],
                }
            ),
        )
        self.assertEqual("archived", repaired["project"]["status"])
        self.assertEqual(
            ["target-project"],
            [
                item["project_id"]
                for item in self.repository.list_record_projects(record_id)
            ],
        )
        self.assertEqual([], self.repository.list_record_workstreams(record_id))

    def test_workstream_resolution_proposals_updates_and_merge_have_project_parity(self) -> None:
        self.register("alpha-project")
        for workstream_id, display_name in (
            ("source-stream", "Source Stream"),
            ("target-stream", "Target Stream"),
        ):
            self.service.register_workstream(
                WorkstreamRegistrationInput(
                    workstream_id=workstream_id,
                    project_id="alpha-project",
                    display_name=display_name,
                    aliases=[f"{display_name} Alias"],
                    registration_authority="test user",
                ),
                agent="test-agent",
                session_id="test-session",
            )
        resolved = self.service.resolve_workstream(
            WorkstreamResolveInput(
                name_or_alias="Source Stream Alias",
                project_id="alpha-project",
            )
        )
        self.assertEqual("source-stream", resolved["workstream"]["id"])

        proposal = self.service.propose_workstream(
            WorkstreamProposalInput(
                suggested_workstream_id="reviewed-stream",
                project_id="alpha-project",
                display_name="Reviewed Stream",
                confidence=0.8,
                rationale="Repeated bounded evidence",
            ),
            agent="test-agent",
            session_id="test-session",
        )
        approved = self.service.approve_workstream_proposal(
            proposal["proposal_id"],
            WorkstreamApprovalInput(
                registration_authority="test user approved",
                expected_digest=proposal["digest"],
                expected_state="pending",
                reason="The evidence identifies a bounded workstream",
            ),
            agent="test-agent",
            session_id="test-session",
        )
        self.assertEqual("reviewed-stream", approved["workstream"]["id"])
        repeated_approval = WorkstreamApprovalInput(
            registration_authority="test user approved",
            expected_digest=proposal["digest"],
            expected_state="pending",
            reason="The evidence identifies a bounded workstream",
        )
        replayed = self.service.approve_workstream_proposal(
            proposal["proposal_id"],
            repeated_approval,
            agent="test-agent",
            session_id="test-session",
        )
        self.assertEqual("replayed", replayed["result"])
        with self.assertRaises(ConflictError) as changed_decision:
            self.service.approve_workstream_proposal(
                proposal["proposal_id"],
                repeated_approval.model_copy(
                    update={"reason": "Approve with a different terminal decision"}
                ),
                agent="test-agent",
                session_id="test-session",
            )
        self.assertEqual(
            "terminal_proposal_conflict", changed_decision.exception.machine_code
        )

        updated = self.service.update_workstream(
            "source-stream",
            WorkstreamUpdateInput(
                expected_revision=self.service.get_workstream("source-stream")["revision"],
                summary="Corrected scope",
                correction_reason="Clarify the Workstream boundary",
            ),
        )
        self.assertEqual("Corrected scope", updated["workstream"]["summary"])
        record = self.work_item(
            "Move Workstream membership",
            project_memberships=[{"project_id": "alpha-project", "role": "primary"}],
            workstream_memberships=[{"workstream_id": "source-stream", "role": "primary"}],
        )
        merged = self.service.merge_workstream(
            "source-stream",
            WorkstreamMergeInput(
                target_workstream_id="target-stream",
                rationale="Duplicate delivery streams",
                merge_authority="test user",
                expected_source_revision=self.service.get_workstream("source-stream")["revision"],
                expected_target_revision=self.service.get_workstream("target-stream")["revision"],
            ),
        )
        self.assertEqual("merged", merged["result"])
        source = self.service.get_workstream("source-stream")
        self.assertEqual("target-stream", source["merged_into_workstream_id"])
        redirected = self.service.resolve_workstream(
            WorkstreamResolveInput(workstream_id="source-stream")
        )
        self.assertEqual("target-stream", redirected["workstream"]["id"])
        self.assertEqual(
            ["target-stream"],
            [item["workstream_id"] for item in self.repository.list_record_workstreams(record["record"]["id"])],
        )

    def test_interrupted_v3_migration_is_idempotent(self) -> None:
        database = self.root / "partial.sqlite3"
        raw = sqlite3.connect(database)
        raw.executescript(MIGRATION_1)
        raw.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2026-01-01T00:00:00Z')"
        )
        raw.executescript(MIGRATION_2)
        raw.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (2, '2026-01-01T00:00:01Z')"
        )
        raw.execute("ALTER TABLE projects ADD COLUMN summary TEXT NOT NULL DEFAULT ''")
        raw.commit()
        raw.close()

        database.chmod(0o600)
        migrated = connect(database)
        try:
            columns = {
                row[1] for row in migrated.execute("PRAGMA table_info(project_proposals)")
            }
            self.assertIn("proposed_on_device", columns)
            version = migrated.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            self.assertEqual(6, version)
        finally:
            migrated.close()

    def test_v4_migration_preserves_conflicting_primary_workstream_memberships(self) -> None:
        database, raw = self.create_v3_database("multi-primary.sqlite3")
        try:
            raw.execute(
                "INSERT INTO records(id, record_type, schema_version, title, type_status, "
                "started_at, created_at, updated_at, created_on_device) "
                "VALUES ('WRK-LEGACY', 'work-item', 4, 'Legacy work', 'active', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', "
                "'2026-01-01T00:00:00Z', 'legacy-device')"
            )
            raw.executemany(
                "INSERT INTO workstreams(id, display_name, aliases_json, created_at, updated_at) "
                "VALUES (?, ?, '[]', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (("stream-one", "Stream One"), ("stream-two", "Stream Two")),
            )
            raw.executemany(
                "INSERT INTO record_workstreams(record_id, workstream_id, role, added_at, device_id) "
                "VALUES ('WRK-LEGACY', ?, 'primary', '2026-01-01T00:00:00Z', 'legacy-device')",
                (("stream-one",), ("stream-two",)),
            )
            raw.commit()
        finally:
            raw.close()

        database.chmod(0o600)
        migrated = connect(database)
        try:
            memberships = migrated.execute(
                "SELECT workstream_id, role FROM record_workstreams "
                "WHERE record_id = 'WRK-LEGACY' ORDER BY workstream_id"
            ).fetchall()
            primary_index = migrated.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' "
                "AND name = 'record_workstreams_one_primary'"
            ).fetchone()
        finally:
            migrated.close()

        self.assertEqual(
            [("stream-one", "primary"), ("stream-two", "primary")],
            [tuple(row) for row in memberships],
        )
        self.assertIsNone(primary_index)
        with self.assertRaises(PydanticValidationError):
            CheckpointInput(
                record_type="work-item",
                title="Invalid primary workstreams",
                payload={"objective": "Invalid"},
                workstream_memberships=[
                    {"workstream_id": "stream-one", "role": "primary"},
                    {"workstream_id": "stream-two", "role": "primary"},
                ],
            )

    def test_v4_migration_normalizes_tags_without_replacing_legacy_ids(self) -> None:
        database, raw = self.create_v3_database("legacy-tags.sqlite3")
        try:
            raw.executemany(
                "INSERT INTO tags(id, display_name) VALUES (?, ?)",
                (("TAG-LEGACY-42", "  \uff26\uff4f\uff4f   BAR "), ("another-id", "foo bar")),
            )
            raw.commit()
        finally:
            raw.close()

        database.chmod(0o600)
        migrated = connect(database)
        try:
            tags = migrated.execute(
                "SELECT id, normalized_name FROM tags ORDER BY id"
            ).fetchall()
            lookup_index = migrated.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' "
                "AND name = 'tags_normalized_name_lookup'"
            ).fetchone()
        finally:
            migrated.close()

        self.assertEqual(
            [("TAG-LEGACY-42", "foo bar"), ("another-id", "foo bar")],
            [tuple(row) for row in tags],
        )
        self.assertIsNotNone(lookup_index)

    def test_v4_migration_preserves_legacy_workstream_aliases(self) -> None:
        database, raw = self.create_v3_database("legacy-workstream-aliases.sqlite3")
        try:
            raw.execute(
                "INSERT INTO workstreams(id, display_name, aliases_json, created_at, updated_at) "
                "VALUES ('legacy-stream', 'Current Name', ?, '2026-01-01T00:00:00Z', "
                "'2026-01-01T00:00:00Z')",
                (json.dumps(["Former Name", "  \uff2f\uff4c\uff44   Name  "]),),
            )
            raw.commit()
        finally:
            raw.close()

        database.chmod(0o600)
        migrated = connect(database)
        try:
            aliases = migrated.execute(
                "SELECT alias, normalized_alias, alias_type FROM workstream_aliases "
                "WHERE workstream_id = 'legacy-stream' ORDER BY normalized_alias"
            ).fetchall()
            primary_index = migrated.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' "
                "AND name = 'record_workstreams_one_primary'"
            ).fetchone()
        finally:
            migrated.close()

        self.assertEqual(
            [
                ("Current Name", "current name", "name"),
                ("Former Name", "former name", "name"),
                ("\uff2f\uff4c\uff44   Name", "old name", "name"),
            ],
            [tuple(row) for row in aliases],
        )
        self.assertIsNotNone(primary_index)

    def test_v4_migration_ignores_non_list_legacy_workstream_aliases(self) -> None:
        database, raw = self.create_v3_database("malformed-workstream-aliases.sqlite3")
        try:
            raw.execute(
                "INSERT INTO workstreams(id, display_name, aliases_json, created_at, updated_at) "
                "VALUES ('legacy-stream', 'Current Name', '{\"alias\": \"not-a-list\"}', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
            raw.execute(
                "INSERT INTO workstreams(id, display_name, aliases_json, created_at, updated_at) "
                "VALUES ('malformed-stream', 'Malformed Name', 'not-json', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
            raw.commit()
        finally:
            raw.close()

        database.chmod(0o600)
        migrated = connect(database)
        try:
            aliases = migrated.execute(
                "SELECT workstream_id, alias, alias_type FROM workstream_aliases "
                "WHERE workstream_id IN ('legacy-stream', 'malformed-stream') "
                "ORDER BY workstream_id"
            ).fetchall()
        finally:
            migrated.close()
        self.assertEqual(
            [
                ("legacy-stream", "Current Name", "name"),
                ("malformed-stream", "Malformed Name", "name"),
            ],
            [tuple(row) for row in aliases],
        )

    def test_historical_discovery_resolves_known_projects_and_only_proposes_unknowns(self) -> None:
        staging = self.root / "staging.sqlite3"
        with BackfillStore(staging) as store:
            source = SourceConversationInput(
                source_key="codex:project-history",
                harness="codex",
                conversation_id="project-history",
                source_path="/private/history/project-history.jsonl",
                started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                updated_at=datetime(2026, 1, 1, 1, tzinfo=timezone.utc),
                project_locator="/workspace/alpha-project",
                title="Historical project work",
                content_digest=digest("source"),
                parser_version="codex-v1",
                batch_id="C1",
            )
            store.upsert_source(source)
            store.add_candidate(
                CandidateInput(
                    source_key=source.source_key,
                    ordinal=1,
                    checkpoint=CheckpointInput(
                        record_type="work-item",
                        title="Historical work",
                        project_id="alpha-project",
                        payload={"objective": "Recover project history"},
                    ),
                    confidence=0.8,
                )
            )
            unknown = discover_project_clusters(
                store,
                self.repository,
                device_id="device-test",
            )
            self.assertEqual("proposal", unknown["clusters"][0]["resolution"])
            self.assertEqual("historical_evidence", unknown["clusters"][0]["proposal"]["existence_basis"])

            self.register(
                "alpha-project",
                locators=[
                    {
                        "locator_type": "workspace_root",
                        "value": "/workspace/alpha-project",
                        "scope": "device",
                        "device_id": "device-test",
                    }
                ],
            )
            known = discover_project_clusters(
                store,
                self.repository,
                device_id="device-test",
            )
            self.assertEqual("registered", known["clusters"][0]["resolution"])


if __name__ == "__main__":
    unittest.main()
