from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from agent_worklog.backfill import BackfillStore, CandidateInput, SourceConversationInput
from agent_worklog.cli import app
from agent_worklog.database import connect
from agent_worklog.models import CheckpointInput


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        self.state = self.root / "state"
        self.config = self.root / "config"
        self.runner = CliRunner(
            env={"XDG_STATE_HOME": str(self.state), "XDG_CONFIG_HOME": str(self.config)}
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def invoke(self, arguments: list[str], input_text: str | None = None):
        return self.runner.invoke(
            app,
            ["--data-dir", str(self.data), *arguments],
            input=input_text,
        )

    def test_primary_cli_flow_and_maintenance_commands(self) -> None:
        checkpoint = {
            "record_type": "investigation",
            "title": "Trace request failures",
            "summary": "A concise investigation",
            "payload": {"question": "Where do requests fail?", "conclusion": "At the proxy"},
        }
        created = self.invoke(
            ["checkpoint", "--input", "-", "--session-id", "cli-session"],
            json.dumps(checkpoint),
        )
        self.assertEqual(0, created.exit_code, created.output)
        record_id = json.loads(created.stdout)["record"]["id"]

        resolved = self.invoke(["resolve", "--session-id", "cli-session", "--type", "investigation"])
        self.assertEqual(record_id, json.loads(resolved.stdout)["record"]["id"])

        queried = self.invoke(["query", "--text", "proxy", "--field", "id", "--field", "title"])
        query_result = json.loads(queried.stdout)
        self.assertEqual(1, query_result["count"])
        self.assertEqual({"id", "title"}, set(query_result["results"][0]))

        fetched = self.invoke(["get", record_id, "--format", "markdown"])
        self.assertIn("# Trace request failures", fetched.stdout)

        export_path = self.root / "changes.ndjson"
        exported = self.invoke(["export", "--output", str(export_path)])
        self.assertEqual(0, exported.exit_code, exported.output)
        self.assertEqual(1, len(export_path.read_text(encoding="utf-8").splitlines()))

        backup_path = self.root / "backup.sqlite3"
        backed_up = self.invoke(["backup", str(backup_path)])
        self.assertEqual(0, backed_up.exit_code, backed_up.output)
        self.assertTrue(backup_path.is_file())

        doctor = self.invoke(["doctor"])
        self.assertEqual("ok", json.loads(doctor.stdout)["result"])

    def test_validation_error_is_stderr_and_nonzero(self) -> None:
        result = self.invoke(["checkpoint", "--input", "-"], "not-json")
        self.assertEqual(2, result.exit_code)
        self.assertIn("not valid JSON", result.stderr)
        self.assertEqual("", result.stdout)

    def test_read_commands_use_read_only_storage_and_explain_invalid_inputs(self) -> None:
        created = self.invoke(
            ["checkpoint", "--input", "-"],
            json.dumps(
                {
                    "record_type": "investigation",
                    "title": "Coverage prompt comparison",
                    "payload": {"question": "Where is the coverage gap?"},
                }
            ),
        )
        self.assertEqual(0, created.exit_code, created.output)
        record_id = json.loads(created.stdout)["record"]["id"]

        with patch("agent_worklog.cli.connect", wraps=connect) as open_database:
            queried = self.invoke(
                ["query", "--text", "coverage", "--field", "id", "--field", "title"]
            )
        self.assertEqual(0, queried.exit_code, queried.output)
        self.assertTrue(open_database.call_args.kwargs["read_only"])

        if os.name != "nt":
            database = self.data / "worklog.sqlite3"
            data_mode = stat.S_IMODE(self.data.stat().st_mode)
            database_mode = stat.S_IMODE(database.stat().st_mode)
            try:
                database.chmod(0o400)
                self.data.chmod(0o500)
                permission_bounded_query = self.invoke(
                    ["query", "--text", "coverage", "--field", "id"]
                )
                self.assertEqual(
                    0,
                    permission_bounded_query.exit_code,
                    permission_bounded_query.output,
                )
            finally:
                self.data.chmod(data_mode)
                database.chmod(database_mode)

        with patch("agent_worklog.cli.connect", wraps=connect) as open_database:
            retrieved = self.invoke(
                ["retrieve", "--input", "-"],
                json.dumps({"record_id": record_id, "view": "summary"}),
            )
        self.assertEqual(0, retrieved.exit_code, retrieved.output)
        self.assertTrue(open_database.call_args.kwargs["read_only"])

        reader = connect(self.data / "worklog.sqlite3", read_only=True)
        try:
            self.assertEqual(1, reader.execute("PRAGMA query_only").fetchone()[0])
            with self.assertRaises(sqlite3.OperationalError):
                reader.execute("DELETE FROM records")
        finally:
            reader.close()

        unsupported = self.invoke(["query", "--field", "evidence"])
        self.assertEqual(2, unsupported.exit_code)
        self.assertIn("Unsupported query fields: evidence", unsupported.stderr)
        self.assertIn("Supported fields: aliases", unsupported.stderr)

        literal_input = self.invoke(["retrieve", "--input", "coverage prompt comparison"])
        self.assertEqual(2, literal_input.exit_code)
        self.assertIn("expects a JSON object file path", literal_input.stderr)
        self.assertIn("does not accept literal text", literal_input.stderr)

        query_help = self.invoke(["query", "--help"])
        self.assertEqual(0, query_help.exit_code, query_help.output)
        self.assertIn("Supported:", query_help.stdout)
        self.assertIn("aliases, closed_at", query_help.stdout)

    def test_project_registry_cli(self) -> None:
        registration = {
            "project_id": "alpha-project",
            "display_name": "Alpha project",
            "existence_basis": "user_confirmed",
            "registration_authority": "test user",
            "aliases": [{"alias": "Alpha", "alias_type": "name"}],
        }
        registered = self.invoke(
            ["project", "register", "--input", "-", "--agent", "codex"],
            json.dumps(registration),
        )
        self.assertEqual(0, registered.exit_code, registered.output)
        self.assertEqual("alpha-project", json.loads(registered.stdout)["project"]["id"])

        resolved = self.invoke(["project", "resolve", "--name", "alpha"])
        self.assertEqual("resolved", json.loads(resolved.stdout)["result"])
        fetched = self.invoke(["project", "get", "alpha-project"])
        self.assertEqual("Alpha project", json.loads(fetched.stdout)["display_name"])
        listed = self.invoke(["project", "list"])
        self.assertEqual(1, json.loads(listed.stdout)["count"])

        proposal = {
            "suggested_project_id": "beta-project",
            "display_name": "Beta project",
            "existence_basis": "user_confirmed",
            "confidence": 0.6,
            "rationale": "Repeated bounded project label",
        }
        proposed = self.invoke(
            ["project", "propose", "--input", "-", "--agent", "codex"],
            json.dumps(proposal),
        )
        proposal_id = json.loads(proposed.stdout)["proposal_id"]
        proposals = self.invoke(["project", "proposals"])
        self.assertEqual(1, json.loads(proposals.stdout)["count"])
        approved = self.invoke(
            ["project", "approve", proposal_id, "--input", "-"],
            json.dumps({"registration_authority": "test user approved"}),
        )
        self.assertEqual("approved", json.loads(approved.stdout)["result"])

        rejected_proposal = self.invoke(
            ["project", "propose", "--input", "-"],
            json.dumps(proposal | {"suggested_project_id": "gamma-project"}),
        )
        rejected_id = json.loads(rejected_proposal.stdout)["proposal_id"]
        rejected = self.invoke(
            ["project", "reject", rejected_id, "--reason", "Not a distinct project"],
        )
        self.assertEqual("rejected", json.loads(rejected.stdout)["result"])

    def test_guidance_capabilities_and_contract_do_not_create_storage(self) -> None:
        guidance = self.invoke(["guidance"])
        self.assertEqual(0, guidance.exit_code, guidance.output)
        self.assertIn("# Agent Worklog Guidance: Core", guidance.stdout)
        self.assertIn("## Activation", guidance.stdout)
        self.assertNotIn("## Hierarchies", guidance.stdout)

        full_guidance = self.invoke(["guidance", "--view", "full"])
        self.assertEqual(0, full_guidance.exit_code, full_guidance.output)
        self.assertIn("# Agent Worklog Protocol", full_guidance.stdout)

        guidance_version = self.invoke(["guidance", "--version"])
        version_payload = json.loads(guidance_version.stdout)
        self.assertEqual(5, version_payload["version"])
        self.assertRegex(version_payload["sha256"], r"^[0-9a-f]{64}$")

        query_guidance = self.invoke(["guidance", "--operation", "query"])
        self.assertEqual(0, query_guidance.exit_code, query_guidance.output)
        self.assertIn("# Agent Worklog Operation: Query", query_guidance.stdout)
        self.assertIn("Supported fields:", query_guidance.stdout)
        self.assertIn("aliases, closed_at, created_at", query_guidance.stdout)
        self.assertIn("--text \"coverage gap\"", query_guidance.stdout)

        retrieve_guidance = self.invoke(["guidance", "--operation", "retrieve"])
        self.assertEqual(0, retrieve_guidance.exit_code, retrieve_guidance.output)
        self.assertIn("never accepts literal search text", retrieve_guidance.stdout)
        self.assertIn("agent-worklog retrieve --input -", retrieve_guidance.stdout)
        self.assertIn('"hint":"coverage prompt comparison"', retrieve_guidance.stdout)

        capabilities = self.invoke(["capabilities"])
        self.assertEqual(0, capabilities.exit_code, capabilities.output)
        capabilities_payload = json.loads(capabilities.stdout)
        self.assertEqual(5, capabilities_payload["agent_protocol_version"])
        self.assertEqual(["query", "retrieve"], capabilities_payload["guidance_operations"])
        self.assertTrue(
            {
                "guidance",
                "retrieve",
                "query",
                "get",
                "changes",
                "portfolio",
                "workstream-register",
                "workstream-get",
                "workstream-list",
                "pending-list",
                "pending-attach",
                "pending-discard",
                "config-show",
                "config-set",
                "export",
                "backup",
                "doctor",
                "backfill-freeze",
            }.issubset(capabilities_payload["operations"])
        )
        self.assertEqual(
            len(capabilities_payload["operations"]),
            len(set(capabilities_payload["operations"])),
        )
        self.assertEqual(
            {
                "core",
                "capture",
                "retrieval",
                "hierarchy",
                "delegation",
                "projects",
                "backfill",
                "full",
            },
            set(capabilities_payload["guidance_views"]),
        )

        contract = self.invoke(["contract", "checkpoint", "--type", "decision"])
        self.assertEqual(0, contract.exit_code, contract.output)
        self.assertIn("decision_authority", json.loads(contract.stdout)["payload_schema"]["properties"])

        query_contract = json.loads(self.invoke(["contract", "query"]).stdout)
        self.assertIn("summary", query_contract["default_output_fields"])
        self.assertIn("aliases", query_contract["supported_output_fields"])
        self.assertNotIn("evidence", query_contract["supported_output_fields"])

        review_contract = self.invoke(["contract", "backfill-review"])
        self.assertEqual(1, json.loads(review_contract.stdout)["contract_version"])

        pending_contract = self.invoke(["contract", "pending-list"])
        pending_contract_payload = json.loads(pending_contract.stdout)
        self.assertEqual(100, pending_contract_payload["pagination"]["limit"]["maximum"])
        self.assertEqual(
            "candidate_records",
            pending_contract_payload["candidate_enrichment"]["candidate_records_field"],
        )
        self.assertEqual(
            20,
            pending_contract_payload["candidate_enrichment"][
                "maximum_candidate_ids_returned_per_capture"
            ],
        )

        get_contract = self.invoke(["contract", "get"])
        get_section_options = json.loads(get_contract.stdout)["section_options"]
        self.assertEqual({"resume", "task", "graph"}, set(get_section_options))
        self.assertEqual(500, get_section_options["resume"]["max_events"]["maximum"])
        self.assertEqual(
            "max_containment_depth",
            get_section_options["graph"]["graph_depth"]["maximum_setting"],
        )

        version = self.runner.invoke(app, ["--version"])
        self.assertEqual("0.1.0", version.stdout.strip())
        self.assertFalse(self.data.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.config.exists())

    def test_capture_guidance_is_complete_bounded_and_routed(self) -> None:
        required_payload_fields = {
            "work-item": "payload.objective",
            "investigation": "payload.question",
            "decision": "payload.decision",
        }
        for record_type, required_field in required_payload_fields.items():
            with self.subTest(record_type=record_type):
                result = self.invoke(
                    ["guidance", "--view", "capture", "--type", record_type]
                )
                self.assertEqual(0, result.exit_code, result.output)
                self.assertLessEqual(len(result.stdout), 4_000)
                self.assertIn("Protocol v5 | SHA-256", result.stdout)
                self.assertIn(f"resolve --type {record_type}", result.stdout)
                self.assertIn("agent-worklog checkpoint --input -", result.stdout)
                self.assertIn(required_field, result.stdout)
                self.assertIn("On `needs_input`, ask the user", result.stdout)
                self.assertNotIn("$defs", result.stdout)
                self.assertNotIn("## Projects and workstreams", result.stdout)
                self.assertNotIn("## Backfill", result.stdout)

        hierarchy = self.invoke(["guidance", "--view", "hierarchy"])
        self.assertEqual(0, hierarchy.exit_code, hierarchy.output)
        self.assertIn("## Hierarchies", hierarchy.stdout)
        self.assertNotIn("## Projects and workstreams", hierarchy.stdout)

        missing_type = self.invoke(["guidance", "--view", "capture"])
        self.assertEqual(2, missing_type.exit_code)
        self.assertIn("requires --type", missing_type.stderr)

        self.assertFalse(self.data.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.config.exists())

    def test_v4_retrieval_and_organisation_cli_wiring(self) -> None:
        project = self.invoke(
            ["project", "register", "--input", "-"],
            json.dumps(
                {
                    "project_id": "cli-project",
                    "display_name": "CLI project",
                    "existence_basis": "user_confirmed",
                    "registration_authority": "test user",
                }
            ),
        )
        self.assertEqual(0, project.exit_code, project.output)
        registered = self.invoke(
            ["workstream", "register", "--input", "-"],
            json.dumps(
                {
                    "workstream_id": "cli-stream",
                    "project_id": "cli-project",
                    "display_name": "CLI stream",
                    "registration_authority": "test user",
                }
            ),
        )
        self.assertEqual(0, registered.exit_code, registered.output)
        self.assertEqual("cli-stream", json.loads(registered.stdout)["workstream"]["id"])

        fetched_stream = self.invoke(["workstream", "get", "cli-stream"])
        listed_streams = self.invoke(
            [
                "workstream",
                "list",
                "--project",
                "cli-project",
                "--status",
                "active",
                "--limit",
                "1",
            ]
        )
        self.assertEqual("cli-stream", json.loads(fetched_stream.stdout)["id"])
        self.assertEqual(
            ["cli-stream"],
            [item["id"] for item in json.loads(listed_streams.stdout)["workstreams"]],
        )

        membership = [{"workstream_id": "cli-stream", "role": "primary"}]
        primary = self.invoke(
            ["checkpoint", "--input", "-"],
            json.dumps(
                {
                    "record_type": "work-item",
                    "title": "Primary CLI work",
                    "payload": {
                        "objective": "Exercise v4 CLI wiring",
                        "remaining_work": "Validate the bounded views",
                        "delegation": {
                            "task_id": "cli-v4",
                            "delegated_by": "parent-agent",
                            "assigned_to": "test-agent",
                        },
                    },
                    "workstream_memberships": membership,
                    "facets": ["CLI facet"],
                    "aliases": ["CLI primary"],
                    "events": [{"type": "progress", "summary": "CLI fixture created"}],
                }
            ),
        )
        self.assertEqual(0, primary.exit_code, primary.output)
        primary_id = json.loads(primary.stdout)["record"]["id"]
        secondary = self.invoke(
            ["checkpoint", "--input", "-"],
            json.dumps(
                {
                    "record_type": "work-item",
                    "title": "Secondary CLI work",
                    "status": "blocked",
                    "payload": {"objective": "Provide a second bounded result"},
                    "workstream_memberships": membership,
                    "facets": ["CLI facet"],
                    "aliases": ["CLI secondary"],
                }
            ),
        )
        self.assertEqual(0, secondary.exit_code, secondary.output)
        secondary_id = json.loads(secondary.stdout)["record"]["id"]

        queried = self.invoke(
            [
                "query",
                "--workstream",
                "cli-stream",
                "--facet",
                "cli facet",
                "--alias",
                "cli primary",
                "--alias",
                "cli secondary",
                "--limit",
                "1",
                "--offset",
                "1",
                "--field",
                "id",
            ]
        )
        self.assertEqual(0, queried.exit_code, queried.output)
        query_payload = json.loads(queried.stdout)
        self.assertEqual((1, 1), (query_payload["count"], query_payload["offset"]))
        self.assertIn(query_payload["results"][0]["id"], {primary_id, secondary_id})

        changes_before = self.invoke(
            [
                "changes",
                "--entity-type",
                "record",
                "--entity-id",
                primary_id,
                "--limit",
                "100",
                "--max-chars",
                "10000",
            ]
        )
        self.assertEqual(0, changes_before.exit_code, changes_before.output)
        retrieve = self.invoke(
            ["retrieve", "--input", "-"],
            json.dumps({"record_id": primary_id, "view": "resume", "max_events": 1}),
        )
        self.assertEqual(0, retrieve.exit_code, retrieve.output)
        retrieve_payload = json.loads(retrieve.stdout)
        self.assertEqual(
            ("retrieved", primary_id),
            (retrieve_payload["result"], retrieve_payload["record"]["id"]),
        )
        self.assertEqual("resume", retrieve_payload["view"]["view"])
        changes_after = self.invoke(
            [
                "changes",
                "--entity-type",
                "record",
                "--entity-id",
                primary_id,
                "--limit",
                "100",
            ]
        )
        self.assertEqual(
            [item["change_id"] for item in json.loads(changes_before.stdout)["changes"]],
            [item["change_id"] for item in json.loads(changes_after.stdout)["changes"]],
        )

        resume = self.invoke(["get", primary_id, "--section", "resume", "--max-events", "1"])
        task = self.invoke(["get", primary_id, "--section", "task", "--max-events", "1"])
        graph = self.invoke(
            [
                "get",
                primary_id,
                "--section",
                "graph",
                "--graph-depth",
                "0",
                "--graph-max-nodes",
                "1",
                "--relationship-type",
                "depends-on",
                "--record-type",
                "work-item",
            ]
        )
        self.assertEqual("resume", json.loads(resume.stdout)["view"])
        self.assertEqual("cli-v4", json.loads(task.stdout)["delegation"]["task_id"])
        graph_payload = json.loads(graph.stdout)
        self.assertEqual((0, 1), (graph_payload["depth"], graph_payload["node_limit"]))
        self.assertEqual(["depends-on"], graph_payload["relationship_types"])

        for index in range(3):
            pending = self.invoke(
                ["checkpoint", "--input", "-"],
                json.dumps(
                    {
                        "record_type": "work-item",
                        "payload": {"objective": f"Pending CLI item {index}"},
                        "workstream_memberships": membership,
                        "pending": True,
                        "pending_reason": "Several plausible records",
                        "candidates": [primary_id, "MISSING-RECORD", secondary_id],
                    }
                ),
            )
            self.assertEqual(0, pending.exit_code, pending.output)

        pending_page = self.invoke(["pending", "list", "--limit", "1", "--offset", "1"])
        pending_payload = json.loads(pending_page.stdout)
        self.assertEqual(
            (1, 1, 2),
            (
                pending_payload["count"],
                pending_payload["offset"],
                pending_payload["next_offset"],
            ),
        )
        self.assertEqual(
            {primary_id, secondary_id},
            {item["id"] for item in pending_payload["pending"][0]["candidate_records"]},
        )

        portfolio = self.invoke(
            ["portfolio", "--workstream", "cli-stream", "--attention-limit", "1"]
        )
        portfolio_payload = json.loads(portfolio.stdout)
        self.assertEqual(
            (2, 3),
            (portfolio_payload["record_count"], portfolio_payload["pending_count"]),
        )
        self.assertEqual(1, portfolio_payload["attention_limit"])

    def test_config_and_hierarchy_cli(self) -> None:
        configured = self.invoke(["config", "set", "default_tree_depth", "2"])
        self.assertEqual(0, configured.exit_code, configured.output)
        self.assertEqual(2, json.loads(configured.stdout)["value"])
        max_depth = self.invoke(["config", "set", "max_containment_depth", "6"])
        self.assertEqual(0, max_depth.exit_code, max_depth.output)

        root_input = {
            "record_type": "work-item",
            "title": "Umbrella",
            "payload": {"objective": "Coordinate investigations"},
        }
        root = self.invoke(["checkpoint", "--input", "-"], json.dumps(root_input))
        root_id = json.loads(root.stdout)["record"]["id"]
        child_input = {
            "record_type": "investigation",
            "title": "Child investigation",
            "parent_record_id": root_id,
            "payload": {"question": "What does the child establish?"},
        }
        child = self.invoke(["checkpoint", "--input", "-"], json.dumps(child_input))
        child_id = json.loads(child.stdout)["record"]["id"]

        tree = self.invoke(["get", root_id, "--section", "tree"])
        self.assertEqual({root_id, child_id}, {node["id"] for node in json.loads(tree.stdout)["nodes"]})
        queried = self.invoke(["query", "--parent-record-id", root_id])
        self.assertEqual([child_id], [item["id"] for item in json.loads(queried.stdout)["results"]])

    def test_backfill_proposal_review_and_freeze_cli_flow(self) -> None:
        staging = self.root / "backfill.sqlite3"
        with BackfillStore(staging) as store:
            for number in (1, 2):
                store.upsert_source(
                    SourceConversationInput(
                        source_key=f"codex:session-{number}",
                        harness="codex",
                        conversation_id=f"session-{number}",
                        source_path=f"/private/history/session-{number}.jsonl",
                        started_at=datetime(2026, 1, number, tzinfo=timezone.utc),
                        project_locator="example-project",
                        title=f"Synthetic conversation {number}",
                        content_digest=hashlib.sha256(f"source-{number}".encode()).hexdigest(),
                        parser_version="codex-v1",
                        batch_id="C1",
                    )
                )
                store.add_candidate(
                    CandidateInput(
                        source_key=f"codex:session-{number}",
                        ordinal=1,
                        checkpoint=CheckpointInput(
                            record_type="investigation",
                            title="Investigate queued retry failures",
                            summary="Queued retries fail during synthetic load.",
                            project_id="example-project",
                            status="concluded",
                            started_at=datetime(2026, 1, number, tzinfo=timezone.utc),
                            payload={
                                "question": "Why do queued retries fail during load?",
                                "conclusion": f"Synthetic conclusion variant {number}.",
                            },
                        ),
                        confidence=0.9,
                    )
                )
            store.replace_existing_records([])

        built = self.invoke(["backfill", "build-proposals", "--staging", str(staging)])
        self.assertEqual(0, built.exit_code, built.output)
        self.assertEqual(1, json.loads(built.stdout)["semantic_count"])

        review = self.invoke(["backfill", "review", "--staging", str(staging)])
        self.assertEqual(0, review.exit_code, review.output)
        review_payload = json.loads(review.stdout)
        self.assertEqual("compact", review_payload["format"])
        self.assertEqual(1, review_payload["contract_version"])
        self.assertEqual(1, review_payload["count"])
        group_id = review_payload["rows"][0]["group_id"]

        decided = self.invoke(
            ["backfill", "decide", "--staging", str(staging), "--input", "-"],
            json.dumps(
                [{
                    "group_id": group_id,
                    "action": "create_separately",
                    "reviewer": "user",
                    "rationale": "The synthetic conclusions are materially different.",
                }]
            ),
        )
        self.assertEqual(0, decided.exit_code, decided.output)

        plan_status = self.invoke(["backfill", "plan-status", "--staging", str(staging)])
        self.assertEqual(0, plan_status.exit_code, plan_status.output)
        status_payload = json.loads(plan_status.stdout)
        self.assertTrue(status_payload["fresh"])
        self.assertEqual(0, status_payload["unresolved_uncertain_count"])

        frozen = self.invoke(["backfill", "freeze", "--staging", str(staging)])
        self.assertEqual(0, frozen.exit_code, frozen.output)
        self.assertRegex(json.loads(frozen.stdout)["plan_digest"], r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
