import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class SmokeTests(unittest.TestCase):
    def test_init_and_check_with_custom_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["PYTHONPATH"] = "src"
            env["ORDER_TRACKER_STATE_DIR"] = str(Path(tmp) / "state")
            root = Path(__file__).parents[1]
            cmd = [sys.executable, "-m", "hermes_order_tracker.order_tracker"]
            init = subprocess.run(cmd + ["--init"], cwd=root, env=env, text=True, capture_output=True)
            self.assertEqual(init.returncode, 0, init.stderr + init.stdout)
            check = subprocess.run(cmd + ["--check"], cwd=root, env=env, text=True, capture_output=True)
            self.assertEqual(check.returncode, 0, check.stderr + check.stdout)
            self.assertTrue(check.stdout.startswith("SETUP_NEEDED"), check.stdout)


if __name__ == "__main__":
    unittest.main()
