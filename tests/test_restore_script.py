from __future__ import annotations

import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_worklog.database import connect
from agent_worklog.models import CheckpointInput
from agent_worklog.repository import SQLiteRepository
from agent_worklog.service import WorklogService
from tests.helpers import ConfirmingProvider


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "restore_verified_backup.py"


def load_restore_module():
    spec = importlib.util.spec_from_file_location("restore_verified_backup", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load restore script: {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RestoreScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def create_database(path: Path, title: str) -> None:
        connection = connect(path)
        try:
            service = WorklogService(
                SQLiteRepository(connection),
                device_id="device-test",
                confirmation_provider=ConfirmingProvider(),
            )
            service.checkpoint(
                CheckpointInput(
                    action="create",
                    record_type="investigation",
                    title=title,
                    payload={"question": f"What produced {title}?"},
                ),
                idempotency_key=title,
                agent="test-agent",
                session_id="test-session",
            )
        finally:
            connection.close()

    @staticmethod
    def only_title(path: Path) -> str:
        uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
        try:
            return str(connection.execute("SELECT title FROM records").fetchone()[0])
        finally:
            connection.close()

    def test_verified_restore_preserves_recovery_copy_and_replaces_atomically(self) -> None:
        active = self.root / "active.sqlite3"
        backup = self.root / "backup.sqlite3"
        recovery = self.root / "recovery" / "active-before-restore.sqlite3"
        self.create_database(active, "Active record")
        self.create_database(backup, "Backup record")
        module = load_restore_module()

        report = module.restore(
            backup,
            active,
            recovery,
            reason="Recover the verified pre-failure snapshot",
            confirmation_provider=ConfirmingProvider(),
        )

        self.assertEqual("restored", report["result"])
        self.assertEqual("Backup record", self.only_title(active))
        self.assertEqual("Active record", self.only_title(recovery))
        self.assertEqual("ok", report["verification"]["integrity"])


if __name__ == "__main__":
    unittest.main()
