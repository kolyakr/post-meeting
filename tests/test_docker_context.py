"""The local commands must respect the user's selected Docker context."""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import replay


class DockerContextTests(unittest.TestCase):
    def test_make_uses_active_context_without_starting_a_runtime(self):
        result = subprocess.run(["make", "-n", "up"], cwd=ROOT, text=True,
                                capture_output=True, check=True)
        self.assertNotIn("--context orbstack", result.stdout)
        self.assertNotIn("orbctl", result.stdout)
        self.assertIn("docker compose up", result.stdout)

    @patch("replay.subprocess.run")
    def test_replay_uses_active_context(self, run):
        run.return_value.stdout = "ok\n"
        self.assertEqual(replay.query("SELECT 1"), "ok")
        self.assertEqual(run.call_args.args[0][:3], ["docker", "compose", "exec"])


if __name__ == "__main__":
    unittest.main()
