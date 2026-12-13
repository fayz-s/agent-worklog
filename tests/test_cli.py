from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from agent_worklog.cli import app
from agent_worklog.confirmation import ConfirmedAction
from agent_worklog.operations import OPERATIONS


class TargetV3CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        self.state = self.root / "state"
        self.config = self.root / "config"
        self.runner = CliRunner(
            env={
                "XDG_STATE_HOME": str(self.state),
                "XDG_CONFIG_HOME": str(self.config),
            }
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def invoke(self, arguments: list[str], input_text: str | None = None):
        return self.runner.invoke(
            app,
            ["--data-dir", str(self.data), *arguments],
            input=input_text,
        )

    @staticmethod
    def payload(result) -> dict:
        return json.loads(result.stdout or result.stderr)

    def create_investigation(self, *, key: str = "create-investigation") -> dict:
        result = self.invoke(
            [
                "record",
                "checkpoint",
                "--input",
                "-",
                "--idempotency-key",
                key,
                "--session-id",
                "cli-session",
            ],
            json.dumps(
                {
                    "action": "create",
                    "record_type": "investigation",
                    "title": "Trace request failures",
                    "summary": "A concise investigation",
                    "payload": {
                        "question": "Where do requests fail?",
                        "conclusion": "At the proxy",
                    },
                }
            ),
        )
        self.assertEqual(0, result.exit_code, result.output)
        return self.payload(result)

    def test_manifest_drives_all_routes_help_capabilities_and_contracts(self) -> None:
        self.assertEqual(56, len(OPERATIONS))
        for operation in OPERATIONS:
            with self.subTest(operation=operation.operation_id):
                result = self.invoke([*operation.path, "--help"])
                self.assertEqual(0, result.exit_code, result.output)
        capabilities = self.invoke(["protocol", "capabilities", "--limit", "100"])
        body = self.payload(capabilities)
        self.assertEqual(
            [operation.operation_id for operation in OPERATIONS],
            [item["operation_id"] for item in body["data"]["items"]],
        )
        self.assertFalse(self.data.exists())

        contract = self.invoke(["protocol", "contract", "record.checkpoint"])
        contract_data = self.payload(contract)["data"]
        self.assertEqual("idempotency-key", contract_data["idempotency"]["guard"])
        self.assertFalse(contract_data["input_schema"]["additionalProperties"])
        self.assertEqual(
            "https://json-schema.org/draft/2020-12/schema",
            contract_data["input_schema"]["$schema"],
        )

    def test_storage_free_guidance_and_config_show_do_not_create_paths(self) -> None:
        guidance = self.invoke(
            ["protocol", "guidance", "record.query"]
        )
        self.assertEqual(0, guidance.exit_code, guidance.output)
        self.assertIn("Query command", guidance.stdout)
        shown = self.invoke(["config", "show"])
        self.assertEqual(0, shown.exit_code, shown.output)
        self.assertEqual("built_in", self.payload(shown)["data"]["provenance"]["default_timezone"])
        self.assertFalse(self.data.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.config.exists())

    def test_read_only_absence_and_old_schema_fail_without_mutation(self) -> None:
        absent = self.invoke(["record", "query", "--limit", "1"])
        self.assertEqual(7, absent.exit_code)
        self.assertEqual("storage_absent", self.payload(absent)["error"]["code"])
        self.assertFalse(self.data.exists())

        self.data.mkdir(mode=0o700)
        database = self.data / "worklog.sqlite3"
        connection = sqlite3.connect(database)
        try:
            connection.execute(
                "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            connection.execute("INSERT INTO schema_migrations VALUES (5, 'test')")
            connection.commit()
        finally:
            connection.close()
        database.chmod(0o600)
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        old = self.invoke(["record", "query", "--limit", "1"])
        self.assertEqual(7, old.exit_code)
        self.assertEqual("schema_migration_required", self.payload(old)["error"]["code"])
        self.assertEqual(before, hashlib.sha256(database.read_bytes()).hexdigest())
        self.assertFalse(database.with_name(database.name + "-wal").exists())
        self.assertFalse(database.with_name(database.name + "-shm").exists())

    def test_read_only_newer_schema_and_unsafe_permissions_fail_closed(self) -> None:
        self.data.mkdir(mode=0o700)
        database = self.data / "worklog.sqlite3"
        connection = sqlite3.connect(database)
        try:
            connection.execute(
                "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            connection.execute("INSERT INTO schema_migrations VALUES (999, 'test')")
            connection.commit()
        finally:
            connection.close()
        database.chmod(0o600)
        before = hashlib.sha256(database.read_bytes()).hexdigest()

        newer = self.invoke(["record", "query", "--limit", "1"])
        self.assertEqual(7, newer.exit_code)
        self.assertEqual("schema_newer", self.payload(newer)["error"]["code"])
        self.assertEqual(before, hashlib.sha256(database.read_bytes()).hexdigest())
        self.assertFalse(database.with_name(database.name + "-wal").exists())
        self.assertFalse(database.with_name(database.name + "-shm").exists())

        database.chmod(0o644)
        unsafe = self.invoke(["record", "query", "--limit", "1"])
        self.assertEqual(3, unsafe.exit_code)
        self.assertEqual(
            "unsafe_storage_permissions", self.payload(unsafe)["error"]["code"]
        )
        self.assertEqual(before, hashlib.sha256(database.read_bytes()).hexdigest())

    def test_read_only_lock_returns_retryable_locked_error(self) -> None:
        self.create_investigation()
        database = self.data / "worklog.sqlite3"
        locker = sqlite3.connect(database, timeout=0)
        try:
            locker.execute("PRAGMA journal_mode = DELETE").fetchone()
            locker.execute("BEGIN EXCLUSIVE")
            locked = self.invoke(["record", "query", "--limit", "1"])
        finally:
            locker.rollback()
            locker.close()
        self.assertEqual(6, locked.exit_code)
        error = self.payload(locked)["error"]
        self.assertEqual("locked", error["category"])
        self.assertTrue(error["retryable"])

    def test_record_flow_uses_envelopes_cursors_and_exact_input_semantics(self) -> None:
        created = self.create_investigation()
        record = created["data"]["record"]
        self.assertEqual("record.checkpoint", created["operation"])
        self.assertFalse(created["data"]["idempotency_replayed"])

        replay = self.create_investigation()
        self.assertTrue(replay["data"]["idempotency_replayed"])
        self.assertEqual(record["id"], replay["data"]["record"]["id"])

        queried = self.invoke(
            [
                "record",
                "query",
                "--text",
                "proxy",
                "--limit",
                "1",
                "--field",
                "id",
                "--field",
                "title",
            ]
        )
        page = self.payload(queried)["data"]
        self.assertEqual(1, page["count"])
        self.assertEqual({"id", "title"}, set(page["items"][0]))

        invalid_input = self.invoke(
            ["record", "retrieve", "--input", "literal search text"]
        )
        self.assertEqual(2, invalid_input.exit_code)
        self.assertEqual("invalid_input_source", self.payload(invalid_input)["error"]["code"])

        missing = self.invoke(["record", "show", "INV-DOES-NOT-EXIST"])
        self.assertEqual(4, missing.exit_code)
        self.assertEqual("not_found", self.payload(missing)["error"]["category"])

    def test_cursor_is_bound_to_its_operation_and_selector_set(self) -> None:
        self.create_investigation(key="cursor-record-one")
        self.create_investigation(key="cursor-record-two")
        first = self.invoke(["record", "query", "--limit", "1"])
        cursor = self.payload(first)["data"]["next_cursor"]
        self.assertIsNotNone(cursor)

        mismatch = self.invoke(
            [
                "record",
                "query",
                "--limit",
                "1",
                "--text",
                "proxy",
                "--cursor",
                cursor,
            ]
        )
        self.assertEqual(2, mismatch.exit_code)
        self.assertEqual("cursor_mismatch", self.payload(mismatch)["error"]["code"])

    def test_confirmation_is_required_and_a_confirmed_registration_is_journalled(self) -> None:
        self.create_investigation()
        registration = {
            "project_id": "example-project",
            "display_name": "Example Project",
            "existence_basis": "user_confirmed",
            "registration_authority": "test user",
            "reason": "Register the durable project identity",
        }
        rejected = self.invoke(
            [
                "project",
                "register",
                "--input",
                "-",
                "--idempotency-key",
                "register-project",
            ],
            json.dumps(registration),
        )
        self.assertEqual(3, rejected.exit_code)
        self.assertEqual(
            "interactive_confirmation_required",
            self.payload(rejected)["error"]["code"],
        )

        def confirmed(_provider, preview):
            return ConfirmedAction(preview.digest, "test")

        with patch(
            "agent_worklog.confirmation.TerminalConfirmationProvider.confirm",
            new=confirmed,
        ):
            accepted = self.invoke(
                [
                    "project",
                    "register",
                    "--input",
                    "-",
                    "--idempotency-key",
                    "register-project",
                ],
                json.dumps(registration),
            )
        self.assertEqual(0, accepted.exit_code, accepted.output)
        body = self.payload(accepted)
        self.assertEqual("example-project", body["data"]["project"]["id"])
        self.assertTrue(body["data"]["change_id"].startswith("CHG-"))

    def test_config_backup_journal_and_doctor_use_private_artifacts(self) -> None:
        self.create_investigation()
        configured = self.invoke(["config", "set", "default_tree_depth", "2"])
        self.assertEqual(0, configured.exit_code, configured.output)
        self.assertEqual(2, self.payload(configured)["data"]["value"])

        backup = self.root / "backup.sqlite3"
        backed_up = self.invoke(["backup", str(backup)])
        self.assertEqual(0, backed_up.exit_code, backed_up.output)
        verification = self.payload(backed_up)["data"]["verification"]
        self.assertEqual("ok", verification["integrity"])
        self.assertEqual(0, verification["foreign_key_violations"])
        self.assertEqual(0o600, backup.stat().st_mode & 0o777)

        journal = self.root / "journal.ndjson"
        exported = self.invoke(["journal", "export", "--output", str(journal)])
        self.assertEqual(0, exported.exit_code, exported.output)
        first_line = json.loads(journal.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual("agent-worklog-journal-metadata", first_line["kind"])
        self.assertEqual(0o600, journal.stat().st_mode & 0o777)

        doctor = self.invoke(["doctor"])
        self.assertEqual(0, doctor.exit_code, doctor.output)
        report = self.payload(doctor)["data"]
        self.assertEqual("ok", report["overall_status"])
        self.assertEqual(0, report["exit_category"])
        check_ids = {item["id"] for item in report["checks"]}
        self.assertTrue(
            {
                "config.directory_permissions",
                "config.file_permissions",
                "state.directory_permissions",
                "state.device_permissions",
                "storage.directory_permissions",
                "storage.database_permissions",
                "storage.schema_version",
                "storage.integrity",
                "storage.foreign_keys",
                "storage.lock",
            }.issubset(check_ids)
        )

    def test_doctor_reports_unsafe_config_and_state_without_repairing(self) -> None:
        self.create_investigation()
        configured = self.invoke(["config", "set", "default_tree_depth", "2"])
        self.assertEqual(0, configured.exit_code, configured.output)
        state_directory = self.state / "agent-worklog"
        config_file = self.config / "agent-worklog" / "settings.json"
        state_directory.chmod(0o755)
        config_file.chmod(0o644)

        doctor = self.invoke(["doctor"])
        self.assertEqual(3, doctor.exit_code)
        report = self.payload(doctor)["data"]
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("error", checks["state.directory_permissions"]["status"])
        self.assertEqual("error", checks["config.file_permissions"]["status"])
        self.assertEqual(0o755, state_directory.stat().st_mode & 0o777)
        self.assertEqual(0o644, config_file.stat().st_mode & 0o777)


if __name__ == "__main__":
    unittest.main()
