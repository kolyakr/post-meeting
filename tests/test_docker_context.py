"""The local commands must respect the user's selected Docker context."""
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DockerContextTests(unittest.TestCase):
    def test_make_uses_the_active_context_and_every_migration(self):
        plan = subprocess.run(['make', '-n', 'up'], cwd=ROOT, text=True, capture_output=True, check=True).stdout
        self.assertIn('docker compose up', plan)
        self.assertNotIn('--context', plan)
        self.assertNotIn('orbctl', plan)
        order = [plan.index('/project/db/migrations/' + file.name)
                 for file in sorted((ROOT / 'db/migrations').glob('*.sql'))]
        self.assertEqual(order, sorted(order))
        self.assertGreater(plan.index('/project/db/access.sql'), order[-1])


if __name__ == '__main__':
    unittest.main()
