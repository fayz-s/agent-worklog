from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_worklog.database import connect
from agent_worklog.errors import ValidationError
from agent_worklog.models import (
    ChangesInput,
    CheckpointInput,
    DelegationInput,
    PortfolioInput,
    QueryInput,
    ResolveInput,
    RetrieveInput,
)
from agent_worklog.project_models import (
    ProjectRegistrationInput,
    WorkstreamRegistrationInput,
)
from agent_worklog.repository import SQLiteRepository
from agent_worklog.service import WorklogService


class RetrievalOrganisationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.connection = connect(self.root / "worklog.sqlite3")
        self.repository = SQLiteRepository(self.connection)
        self.service = WorklogService(
            self.repository,
            device_id="device-test",
            max_tree_nodes=10,
        )
        self.service.register_project(
            ProjectRegistrationInput(
                project_id="alpha-project",
                display_name="Alpha Project",
                existence_basis="user_confirmed",
                registration_authority="test user",
            ),
            agent="test-agent",
            session_id="setup-session",
        )
        self.register_workstream(
            "stream-alpha",
            display_name="Alpha Stream",
            aliases=["Primary Delivery"],
        )
        self.register_workstream("stream-beta", display_name="Beta Stream")

    def tearDown(self) -> None:
        self.connection.close()
        self.temporary.cleanup()

    def register_workstream(
        self,
        workstream_id: str,
        *,
        display_name: str,
        aliases: list[str] | None = None,
    ) -> dict:
        return self.service.register_workstream(
            WorkstreamRegistrationInput(
                workstream_id=workstream_id,
                project_id="alpha-project",
                display_name=display_name,
                aliases=aliases or [],
                registration_authority="test user",
            ),
            agent="test-agent",
            session_id="setup-session",
        )

    def checkpoint(self, value: dict, *, session_id: str = "write-session") -> dict:
        return self.service.checkpoint(
            CheckpointInput.model_validate(value),
            idempotency_key=None,
            agent="test-agent",
            session_id=session_id,
        )

    def work_item(self, title: str, **extra: object) -> dict:
        value: dict[str, object] = {
            "record_type": "work-item",
            "title": title,
            "payload": {"objective": title},
        }
        value.update(extra)
        return self.checkpoint(value)

    def ids(self, result: dict) -> list[str]:
        return [item["id"] for item in result["results"]]

    def test_secret_guard_recurses_without_rejecting_safe_variable_references(self) -> None:
        safe = self.work_item(
            "Safe variable reference",
            events=[
                {
                    "type": "note",
                    "summary": "Credential source recorded by name",
                    "payload": {"nested": {"variable_name": "RACF_PASSWORD"}},
                }
            ],
        )
        self.assertEqual("Safe variable reference", safe["record"]["title"])

        delegation = {
            "task_id": "guard-contract",
            "delegated_by": "parent-agent",
            "assigned_to": "child-agent",
            "expected_result_contract": {"nested": {"client_secret": None}},
        }
        cases = {
            "event payload": {
                "record_type": "work-item",
                "title": "Unsafe event",
                "payload": {"objective": "Unsafe event"},
                "events": [
                    {
                        "type": "note",
                        "summary": "Nested material",
                        "payload": {"nested": {"integration_password": None}},
                    }
                ],
            },
            "pending capture": {
                "record_type": "work-item",
                "payload": {"objective": "Pending", "nested": {"api_key": None}},
                "pending": True,
                "pending_reason": "Needs review",
            },
            "delegation contract": {
                "record_type": "work-item",
                "title": "Unsafe delegation",
                "payload": {"objective": "Unsafe delegation", "delegation": delegation},
            },
            "private key marker": {
                "record_type": "work-item",
                "title": "Unsafe marker",
                "payload": {"objective": "Unsafe marker"},
                "events": [
                    {
                        "type": "note",
                        "summary": "Marker",
                        "payload": {"text": "-----BEGIN EC PRIVATE KEY-----"},
                    }
                ],
            },
            "assignment string": {
                "record_type": "work-item",
                "title": "Unsafe assignment",
                "payload": {"objective": "Unsafe assignment"},
                "events": [
                    {
                        "type": "note",
                        "summary": "Assignment",
                        "payload": {
                            "text": "password" + "=" + "placeholder-value"
                        },
                    }
                ],
            },
        }
        for label, value in cases.items():
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValidationError, "secret material") as caught:
                    self.checkpoint(value)
                self.assertNotIn("placeholder-value", str(caught.exception))

    def test_delegation_contract_collections_and_serialized_result_are_bounded(self) -> None:
        base = {
            "task_id": "bounded-contract",
            "delegated_by": "parent-agent",
            "assigned_to": "child-agent",
        }
        invalid_updates = (
            {"acceptance_conditions": [""]},
            {"owned_resources": ["x" * 4001]},
            {"dependency_ids": [f"dependency-{index}" for index in range(101)]},
            {"expected_result_contract": {"result": "x" * 20_001}},
        )
        for update in invalid_updates:
            with self.subTest(field=next(iter(update))):
                with self.assertRaises(ValueError):
                    DelegationInput.model_validate({**base, **update})

    def test_workstream_registration_inheritance_replacement_and_filtering(self) -> None:
        detail = self.service.get_workstream("stream-alpha")
        self.assertEqual("alpha-project", detail["project_id"])
        self.assertEqual(
            {"Alpha Stream", "Primary Delivery"},
            {item["alias"] for item in detail["aliases"]},
        )
        listed = self.service.list_workstreams(project_id="alpha-project")
        self.assertEqual(2, listed["count"])

        parent = self.work_item(
            "Parent delivery",
            workstream_memberships=[
                {"workstream_id": "stream-alpha", "role": "primary"}
            ],
        )
        parent_id = parent["record"]["id"]
        child = self.work_item("Child delivery", parent_record_id=parent_id)
        child_id = child["record"]["id"]
        inherited = self.service.get(child_id, section="summary")["record"]
        self.assertEqual(
            [("stream-alpha", "primary")],
            [
                (item["workstream_id"], item["role"])
                for item in inherited["workstreams"]
            ],
        )

        replaced = self.checkpoint(
            {
                "record_id": child_id,
                "workstream_memberships": [
                    {"workstream_id": "stream-beta", "role": "related"}
                ],
            }
        )
        self.assertEqual(1, replaced["inserted"]["workstream_memberships"])
        self.assertEqual(1, replaced["removed"]["workstream_memberships"])
        primary_alpha = self.service.query(
            QueryInput(
                workstream_ids=["stream-alpha"],
                workstream_role="primary",
                fields=["id"],
            )
        )
        related_beta = self.service.query(
            QueryInput(
                workstream_ids=["stream-beta"],
                workstream_role="related",
                fields=["id"],
            )
        )
        self.assertEqual([parent_id], self.ids(primary_alpha))
        self.assertEqual([child_id], self.ids(related_beta))

    def test_facet_and_alias_normalization_replacement_and_ambiguity(self) -> None:
        first = self.work_item(
            "First indexed record",
            facets=["  Reliability  ", "Customer Impact"],
            aliases=["Exact Handle", "Shared Handle"],
        )
        first_id = first["record"]["id"]
        second = self.work_item("Second indexed record", aliases=["shared handle"])
        second_id = second["record"]["id"]

        exact = self.service.retrieve(RetrieveInput(alias=" exact handle "))
        self.assertEqual("retrieved", exact["result"])
        self.assertEqual(first_id, exact["record"]["id"])
        ambiguous = self.service.retrieve(RetrieveInput(alias="SHARED HANDLE"))
        self.assertEqual("needs_input", ambiguous["result"])
        self.assertEqual(
            {first_id, second_id},
            {item["id"] for item in ambiguous["candidates"]},
        )
        normalized = self.service.query(
            QueryInput(facets=["RELIABILITY"], aliases=["EXACT HANDLE"], fields=["id"])
        )
        self.assertEqual([first_id], self.ids(normalized))

        self.checkpoint(
            {
                "record_id": first_id,
                "facets": ["Security"],
                "aliases": ["Replacement Handle"],
            }
        )
        self.assertEqual(
            [], self.ids(self.service.query(QueryInput(facets=["reliability"], fields=["id"])))
        )
        replaced = self.service.query(
            QueryInput(
                facets=["security"],
                aliases=["replacement handle"],
                fields=["id", "facets", "aliases"],
            )
        )
        self.assertEqual([first_id], self.ids(replaced))
        self.assertEqual(["Security"], replaced["results"][0]["facets"])
        self.assertEqual(["Replacement Handle"], replaced["results"][0]["aliases"])

    def test_facets_use_normalized_names_without_rewriting_legacy_tag_ids(self) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO tags(id, display_name, normalized_name) VALUES (?, ?, ?)",
                ("LEGACY-ARBITRARY-ID", "Legacy Facet", "legacy facet"),
            )
        record = self.work_item("Legacy tagged record", facets=["Legacy Facet"])
        record_id = record["record"]["id"]

        stored_tag_id = self.connection.execute(
            "SELECT tag_id FROM record_tags WHERE record_id = ?", (record_id,)
        ).fetchone()[0]
        self.assertEqual("LEGACY-ARBITRARY-ID", stored_tag_id)
        matched = self.service.query(
            QueryInput(facets=[" legacy FACET "], fields=["id", "facets"])
        )
        self.assertEqual([record_id], self.ids(matched))
        self.assertEqual(["Legacy Facet"], matched["results"][0]["facets"])

    def test_text_matches_are_always_candidates_in_global_and_parent_scopes(self) -> None:
        global_record = self.work_item("Quasar zebra investigation")
        global_id = global_record["record"]["id"]
        parent = self.work_item("Text match parent")
        parent_id = parent["record"]["id"]
        child = self.work_item(
            "Nebula yak follow-up",
            parent_record_id=parent_id,
        )
        child_id = child["record"]["id"]
        self.work_item("Unrelated child", parent_record_id=parent_id)

        for result in (
            self.service.retrieve(RetrieveInput(hint="quasar zebra")),
            self.service.resolve(ResolveInput(hint="quasar zebra")),
        ):
            self.assertEqual("needs_input", result["result"])
            self.assertEqual([global_id], [item["id"] for item in result["candidates"]])
        for result in (
            self.service.retrieve(
                RetrieveInput(parent_record_id=parent_id, hint="nebula yak")
            ),
            self.service.resolve(
                ResolveInput(parent_record_id=parent_id, hint="nebula yak")
            ),
        ):
            self.assertEqual("needs_input", result["result"])
            self.assertEqual([child_id], [item["id"] for item in result["candidates"]])

    def test_parent_scope_applies_all_exact_selectors_and_context_locators(self) -> None:
        parent = self.work_item("Exact selector parent")
        parent_id = parent["record"]["id"]
        good = self.work_item(
            "Exact selector child",
            parent_record_id=parent_id,
            project_id="alpha-project",
            aliases=["Scoped Handle"],
            links=[
                {"type": "evidence", "target": "external:scoped"},
                {"type": "workspace", "target": "/workspace/scoped"},
                {"type": "branch", "target": "feature/scoped"},
            ],
        )
        good_id = good["record"]["id"]
        self.work_item(
            "Partial context child",
            parent_record_id=parent_id,
            project_id="alpha-project",
            links=[{"type": "workspace", "target": "/workspace/scoped"}],
        )
        self.work_item("Unfiltered sibling", parent_record_id=parent_id)

        retrieve_request = RetrieveInput(
            parent_record_id=parent_id,
            external_reference="external:scoped",
            alias="scoped handle",
            project_id="alpha-project",
            cwd="/workspace/scoped",
            branch="feature/scoped",
        )
        retrieved = self.service.retrieve(retrieve_request)
        self.assertEqual("retrieved", retrieved["result"])
        self.assertEqual(good_id, retrieved["record"]["id"])

        alias_scoped = self.service.retrieve(
            RetrieveInput(parent_record_id=parent_id, alias="scoped handle")
        )
        self.assertEqual("retrieved", alias_scoped["result"])
        self.assertEqual(good_id, alias_scoped["record"]["id"])

        reference_scoped = self.service.resolve(
            ResolveInput(
                parent_record_id=parent_id,
                external_reference="external:scoped",
            )
        )
        self.assertEqual("resume", reference_scoped["result"])
        self.assertEqual(good_id, reference_scoped["record"]["id"])

        resolved = self.service.resolve(
            ResolveInput.model_validate(retrieve_request.model_dump(exclude={"view", "max_events"}))
        )
        self.assertEqual("resume", resolved["result"])
        self.assertEqual(good_id, resolved["record"]["id"])

        context_only = self.service.retrieve(
            RetrieveInput(
                project_id="alpha-project",
                cwd="/workspace/scoped",
                branch="feature/scoped",
            )
        )
        self.assertEqual("retrieved", context_only["result"])
        self.assertEqual(good_id, context_only["record"]["id"])

    def test_typed_delegation_is_exposed_by_task_manifest(self) -> None:
        dependency = self.work_item("Prepare fixture")
        dependency_id = dependency["record"]["id"]
        decision = self.checkpoint(
            {
                "record_type": "decision",
                "title": "Choose retrieval shape",
                "payload": {
                    "decision": "Use a bounded task manifest",
                    "decision_authority": "architecture-owner",
                },
            }
        )
        decision_id = decision["record"]["id"]
        delegation = DelegationInput(
            task_id="retrieval-tests",
            delegated_by="parent-agent",
            assigned_to="test-agent",
            acceptance_conditions=["The task manifest is bounded"],
            owned_resources=["tests/test_retrieval_organisation.py"],
            allowed_actions=["write tests"],
            forbidden_actions=["edit source"],
            dependency_ids=[dependency_id],
            governing_decision_ids=[decision_id],
            input_refs=["contract:v4"],
            stop_conditions=["public API diverges"],
            expected_result_contract={"status": "passed"},
        )
        delegated = self.work_item(
            "Implement retrieval tests",
            payload={
                "objective": "Implement retrieval tests",
                "delegation": delegation.model_dump(mode="json"),
            },
            relationships=[
                {"relationship": "depends-on", "target_record_id": dependency_id}
            ],
        )

        task = self.service.get(delegated["record"]["id"], section="task")
        self.assertEqual("task", task["view"])
        self.assertEqual("retrieval-tests", task["delegation"]["task_id"])
        self.assertEqual([dependency_id], [item["id"] for item in task["dependencies"]])
        self.assertEqual(
            [decision_id], [item["id"] for item in task["governing_decisions"]]
        )
        self.assertEqual("parent-agent", task["delegation"]["delegated_by"])
        self.assertEqual("test-agent", task["delegation"]["assigned_to"])
        decision_task = self.service.get(decision_id, section="task")
        self.assertEqual(
            "architecture-owner", decision_task["outcome"]["decision_authority"]
        )

    def test_role_views_bound_children_and_relationships_with_metadata(self) -> None:
        delegation = DelegationInput(
            task_id="bounded-role-view",
            delegated_by="authority-agent",
            assigned_to="worker-agent",
        )
        parent = self.work_item(
            "Bounded role parent",
            payload={
                "objective": "Bounded role parent",
                "delegation": delegation.model_dump(mode="json"),
            },
        )
        parent_id = parent["record"]["id"]
        for index in range(21):
            self.work_item(f"Bounded child {index}", parent_record_id=parent_id)

        task = self.service.get(parent_id, section="task")
        self.assertEqual(20, len(task["children"]))
        self.assertEqual(21, task["children_total"])
        self.assertTrue(task["children_truncated"])
        self.assertEqual(20, len(task["relationships"]))
        self.assertEqual(21, task["relationships_total"])
        self.assertTrue(task["relationships_truncated"])
        self.assertEqual("authority-agent", task["delegation"]["delegated_by"])
        self.assertEqual("worker-agent", task["delegation"]["assigned_to"])

    def test_resume_uses_the_latest_bounded_events(self) -> None:
        record = self.work_item(
            "Event ordering",
            events=[
                {
                    "type": "note",
                    "occurred_at": "2026-01-01T12:00:00Z",
                    "summary": "oldest",
                },
                {
                    "type": "verified",
                    "occurred_at": "2026-01-03T12:00:00Z",
                    "summary": "newest",
                },
                {
                    "type": "progress",
                    "occurred_at": "2026-01-02T12:00:00Z",
                    "summary": "middle",
                },
            ],
        )
        record_id = record["record"]["id"]
        resume = self.service.get(record_id, section="resume", max_events=2)
        self.assertEqual(["middle", "newest"], [item["summary"] for item in resume["events"]])
        retrieved = self.service.retrieve(
            RetrieveInput(record_id=record_id, view="resume", max_events=1)
        )
        self.assertEqual(["newest"], [item["summary"] for item in retrieved["view"]["events"]])

    def test_retrieve_is_read_only_and_does_not_bind_a_session(self) -> None:
        record = self.work_item("Read-only retrieval", aliases=["read-only-alias"])
        before_bindings = self.connection.execute(
            "SELECT COUNT(*) FROM session_bindings"
        ).fetchone()[0]
        before_changes = self.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0]

        result = self.service.retrieve(
            RetrieveInput(alias="READ-ONLY-ALIAS", view="summary")
        )

        self.assertEqual(record["record"]["id"], result["record"]["id"])
        self.assertEqual(
            before_bindings,
            self.connection.execute("SELECT COUNT(*) FROM session_bindings").fetchone()[0],
        )
        self.assertEqual(
            before_changes,
            self.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0],
        )

    def test_query_pagination_and_character_budget_are_bounded(self) -> None:
        for index in range(4):
            self.work_item(
                f"Paged record {index}",
                summary=f"summary-{index}-" + ("x" * 350),
                facets=["pagination"],
            )

        first = self.service.query(
            QueryInput(facets=["pagination"], fields=["id"], limit=2)
        )
        second = self.service.query(
            QueryInput(
                facets=["pagination"],
                fields=["id"],
                limit=2,
                offset=first["next_offset"],
            )
        )
        self.assertTrue(first["has_more"])
        self.assertEqual(2, first["next_offset"])
        self.assertFalse(second["has_more"])
        self.assertEqual(set(), set(self.ids(first)) & set(self.ids(second)))
        self.assertEqual(4, len(set(self.ids(first) + self.ids(second))))

        budgeted = self.service.query(
            QueryInput(
                facets=["pagination"],
                fields=["id", "summary"],
                limit=4,
                max_chars=650,
            )
        )
        encoded = json.dumps(
            budgeted, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        self.assertTrue(budgeted["budget"]["truncated"])
        self.assertGreater(budgeted["budget"]["omitted_items"], 0)
        self.assertLessEqual(len(encoded), 650)
        self.assertEqual(len(encoded), budgeted["budget"]["used_chars"])
        self.assertGreater(budgeted["next_offset"], budgeted["offset"])

        with self.assertRaisesRegex(ValidationError, "max_chars is too small"):
            self.service.query(
                QueryInput(
                    facets=["pagination"],
                    fields=["id", "summary"],
                    limit=4,
                    max_chars=1,
                )
            )

    def test_relationship_graph_respects_type_depth_and_node_bounds(self) -> None:
        root = self.work_item("Graph root")
        first = self.work_item("First dependency")
        second = self.work_item("Second dependency")
        third = self.work_item("Third dependency")
        root_id = root["record"]["id"]
        first_id = first["record"]["id"]
        second_id = second["record"]["id"]
        third_id = third["record"]["id"]
        self.checkpoint(
            {
                "record_id": root_id,
                "relationships": [
                    {"relationship": "depends-on", "target_record_id": first_id}
                ],
            }
        )
        self.checkpoint(
            {
                "record_id": first_id,
                "relationships": [
                    {"relationship": "informs", "target_record_id": second_id}
                ],
            }
        )
        self.checkpoint(
            {
                "record_id": second_id,
                "relationships": [
                    {"relationship": "implements", "target_record_id": third_id}
                ],
            }
        )

        typed = self.service.get(
            root_id,
            section="graph",
            graph_depth=3,
            graph_max_nodes=10,
            relationship_types=["depends-on"],
        )
        self.assertEqual({root_id, first_id}, {item["id"] for item in typed["nodes"]})
        self.assertEqual({"depends-on"}, {item["relationship"] for item in typed["edges"]})
        bounded = self.service.get(
            root_id,
            section="graph",
            graph_depth=3,
            graph_max_nodes=2,
        )
        self.assertEqual(2, len(bounded["nodes"]))
        self.assertTrue(bounded["truncated"])

        dense_types = ["informs", "implements", "supersedes", "continues"]
        self.checkpoint(
            {
                "record_id": root_id,
                "relationships": [
                    {"relationship": relationship, "target_record_id": first_id}
                    for relationship in dense_types
                ],
            }
        )
        self.checkpoint(
            {
                "record_id": first_id,
                "relationships": [
                    {"relationship": relationship, "target_record_id": root_id}
                    for relationship in ["depends-on", *dense_types]
                ],
            }
        )
        edge_bounded = self.service.get(
            root_id,
            section="graph",
            graph_depth=1,
            graph_max_nodes=2,
        )
        self.assertEqual(8, edge_bounded["edge_limit"])
        self.assertEqual(8, len(edge_bounded["edges"]))
        self.assertTrue(edge_bounded["edges_truncated"])
        self.assertTrue(edge_bounded["truncated"])

    def test_changes_use_a_bounded_typed_cursor_and_filters(self) -> None:
        target = self.work_item("Cursor target")
        target_id = target["record"]["id"]
        self.checkpoint(
            {
                "record_id": target_id,
                "events": [{"type": "verified", "summary": "target updated"}],
            }
        )
        self.work_item("Unrelated change")

        first = self.service.changes(
            ChangesInput(entity_types=["record"], entity_ids=[target_id], limit=1)
        )
        self.assertEqual(1, first["count"])
        self.assertTrue(first["has_more"])
        self.assertIsNotNone(first["next_cursor"])
        self.assertEqual(target_id, first["changes"][0]["entity_id"])
        cursor = first["next_cursor"]
        second = self.service.changes(
            ChangesInput(
                after_time=cursor["after_time"],
                after_change_id=cursor["after_change_id"],
                entity_types=["record"],
                entity_ids=[target_id],
                limit=1,
            )
        )
        self.assertEqual(1, second["count"])
        self.assertEqual(target_id, second["changes"][0]["entity_id"])
        self.assertNotEqual(
            first["changes"][0]["change_id"], second["changes"][0]["change_id"]
        )

        budgeted = self.service.changes(
            ChangesInput(
                entity_types=["record"],
                entity_ids=[target_id],
                limit=100,
                max_chars=700,
            )
        )
        encoded = json.dumps(
            budgeted, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        self.assertTrue(budgeted["budget"]["truncated"])
        self.assertGreaterEqual(budgeted["count"], 1)
        self.assertIsNotNone(budgeted["next_cursor"])
        self.assertEqual(len(encoded), budgeted["budget"]["used_chars"])
        self.assertLessEqual(len(encoded), 700)
        next_page = self.service.changes(
            ChangesInput(
                after_time=budgeted["next_cursor"]["after_time"],
                after_change_id=budgeted["next_cursor"]["after_change_id"],
                entity_types=["record"],
                entity_ids=[target_id],
                limit=100,
            )
        )
        self.assertGreaterEqual(next_page["count"], 1)
        self.assertNotEqual(
            budgeted["changes"][-1]["change_id"],
            next_page["changes"][0]["change_id"],
        )

    def test_portfolio_groups_status_and_bounds_attention(self) -> None:
        memberships = [{"workstream_id": "stream-alpha", "role": "primary"}]
        self.work_item("Active portfolio item", workstream_memberships=memberships)
        blocked = self.work_item(
            "Blocked portfolio item",
            status="blocked",
            workstream_memberships=memberships,
        )
        self.work_item(
            "Completed portfolio item",
            status="completed",
            workstream_memberships=memberships,
        )
        self.checkpoint(
            {
                "record_type": "work-item",
                "payload": {"objective": "Pending portfolio item"},
                "workstream_memberships": memberships,
                "pending": True,
                "pending_reason": "Awaiting an unambiguous target",
            }
        )

        portfolio = self.service.portfolio(
            PortfolioInput(workstream_id="stream-alpha", attention_limit=1)
        )
        grouped = {
            (item["record_type"], item["type_status"]): item["count"]
            for item in portfolio["grouped_counts"]
        }
        self.assertEqual(3, portfolio["record_count"])
        self.assertEqual(1, grouped[("work-item", "active")])
        self.assertEqual(1, grouped[("work-item", "blocked")])
        self.assertEqual(1, grouped[("work-item", "completed")])
        self.assertEqual([blocked["record"]["id"]], [item["id"] for item in portfolio["attention"]])
        self.assertEqual(1, portfolio["pending_count"])

    def test_pending_review_is_enriched_offset_and_bounded(self) -> None:
        first = self.work_item("First candidate")["record"]["id"]
        second = self.work_item("Second candidate")["record"]["id"]
        for index in range(3):
            self.checkpoint(
                {
                    "record_type": "work-item",
                    "payload": {"objective": f"Pending item {index}"},
                    "pending": True,
                    "pending_reason": "Several plausible records",
                    "candidates": [first, "MISSING-RECORD", second],
                }
            )

        review = self.service.list_pending(limit=1, offset=1)
        self.assertEqual(1, review["count"])
        self.assertEqual(1, review["limit"])
        self.assertEqual(1, review["offset"])
        self.assertTrue(review["has_more"])
        self.assertEqual(2, review["next_offset"])
        capture = review["pending"][0]
        self.assertEqual([first, "MISSING-RECORD", second], capture["candidates"])
        self.assertEqual(
            {first, second}, {item["id"] for item in capture["candidate_records"]}
        )
        self.assertEqual(3, capture["candidates_total"])
        self.assertFalse(capture["candidates_truncated"])

    def test_pending_candidate_ids_and_summaries_are_capped(self) -> None:
        candidate_ids = [
            self.work_item(f"Pending candidate {index}")["record"]["id"]
            for index in range(25)
        ]
        self.checkpoint(
            {
                "record_type": "work-item",
                "payload": {"objective": "Bound pending candidates"},
                "pending": True,
                "pending_reason": "Several plausible records",
                "candidates": candidate_ids,
            }
        )

        capture = self.service.list_pending(limit=1)["pending"][0]
        self.assertEqual(candidate_ids[:20], capture["candidates"])
        self.assertEqual(20, len(capture["candidate_records"]))
        self.assertEqual(25, capture["candidates_total"])
        self.assertTrue(capture["candidates_truncated"])


if __name__ == "__main__":
    unittest.main()
