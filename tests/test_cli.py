from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from typer.testing import CliRunner

from agent_worklog.cli import app


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        self.state = self.root / "state"
        self.runner = CliRunner(env={"XDG_STATE_HOME": str(self.state)})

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


if __name__ == "__main__":
    unittest.main()
