from __future__ import annotations

import importlib.util
import stat
import tempfile
import unittest
from pathlib import Path

from agent_worklog.paths import ApplicationPaths
from tests.helpers import ConfirmingProvider


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "remediate_permissions.py"


def load_remediation_module():
    spec = importlib.util.spec_from_file_location("remediate_permissions", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load remediation script: {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PermissionRemediationScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        data = self.root / "data"
        state = self.root / "state"
        config = self.root / "config"
        for directory in (data, state, config):
            directory.mkdir(mode=0o755)
            directory.chmod(0o755)
        database = data / "worklog.sqlite3"
        device = state / "device.json"
        settings = config / "settings.json"
        for path in (database, device, settings):
            path.write_text("test", encoding="utf-8")
            path.chmod(0o644)
        self.paths = ApplicationPaths(
            data_dir=data,
            database=database,
            state_dir=state,
            device_file=device,
            config_file=settings,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_confirmed_remediation_applies_and_verifies_exact_modes(self) -> None:
        module = load_remediation_module()
        result = module.remediate(
            self.paths,
            reason="Protect private work history",
            confirmation_provider=ConfirmingProvider(),
        )

        self.assertEqual("remediated", result["result"])
        self.assertTrue(result["verified"])
        for directory in (
            self.paths.data_dir,
            self.paths.state_dir,
            self.paths.config_file.parent,
        ):
            self.assertEqual(0o700, stat.S_IMODE(directory.stat().st_mode))
        for path in (
            self.paths.database,
            self.paths.device_file,
            self.paths.config_file,
        ):
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))

        replay = module.remediate(
            self.paths,
            reason="Verify the completed remediation",
            confirmation_provider=ConfirmingProvider(),
        )
        self.assertEqual("no_changes", replay["result"])


if __name__ == "__main__":
    unittest.main()
