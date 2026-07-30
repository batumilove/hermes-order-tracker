import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
WRAPPER = ROOT / "scripts" / "shipment_db_sync_websites.sh"


class ShipmentDbSyncWrapperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hermes_home = self.root / ".hermes"
        self.state = self.hermes_home / "state" / "shipment_tracker"
        self.state.mkdir(parents=True)
        self.log = self.root / "calls.jsonl"
        self.shipmentctl = self.root / "shipmentctl"
        self.infisical = self.root / "hermes-infisical-run"
        self.shipmentctl.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(os.environ['CALL_LOG'], 'a') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        )
        self.infisical.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "if os.environ.get('INFISICAL_FAIL'):\n"
            "    print('website sync unavailable', file=sys.stderr)\n"
            "    raise SystemExit(23)\n"
            "args = sys.argv[1:]\n"
            "idx = args.index('--')\n"
            "os.execv(args[idx + 1], args[idx + 1:])\n"
        )
        self.shipmentctl.chmod(0o755)
        self.infisical.chmod(0o755)
        self.env = dict(os.environ)
        self.env.update(
            {
                "HERMES_HOME": str(self.hermes_home),
                "SHIPMENTCTL": str(self.shipmentctl),
                "HERMES_INFISICAL_RUN": str(self.infisical),
                "CALL_LOG": str(self.log),
            }
        )

    def tearDown(self):
        self.tmp.cleanup()

    def run_wrapper(self):
        return subprocess.run(
            ["bash", str(WRAPPER)],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
        )

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_missing_default_ledger_imports_existing_profile_ledger(self):
        profile_ledger = self.hermes_home / "profiles" / "pa" / "state" / "order_tracker" / "orders.json"
        profile_ledger.parent.mkdir(parents=True)
        profile_ledger.write_text('{"orders":[{"id":"pa"}]}')

        result = self.run_wrapper()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        sync_orders = [call for call in self.calls() if call and call[0] == "sync-orders"]
        self.assertEqual(len(sync_orders), 1)
        self.assertIn(str(profile_ledger), sync_orders[0])
        self.assertNotIn(str(self.hermes_home / "state" / "order_tracker" / "orders.json"), sync_orders[0])
        diagnostic = (self.state / "order_sync_missing_inputs.txt").read_text()
        self.assertIn("state/order_tracker/orders.json", diagnostic)
        self.assertNotIn("profiles/pa", diagnostic)

    def test_all_missing_ledgers_skip_only_order_import(self):
        result = self.run_wrapper()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        commands = [call[0] for call in self.calls()]
        self.assertNotIn("sync-orders", commands)
        self.assertIn("sync-carriers", commands)
        self.assertIn("sync-websites", commands)
        self.assertIn("alert-events", commands)
        self.assertIn("alert-candidates", commands)
        diagnostic = (self.state / "order_sync_missing_inputs.txt").read_text()
        self.assertEqual(diagnostic.count("missing-or-empty:"), 2)

    def test_website_failure_is_recorded_and_cleared_after_recovery(self):
        self.env["INFISICAL_FAIL"] = "1"

        failed = self.run_wrapper()

        self.assertEqual(failed.returncode, 0, failed.stdout + failed.stderr)
        diagnostic = self.state / "website_sync_last_error.txt"
        self.assertIn("website sync unavailable", diagnostic.read_text())
        failed_commands = [call[0] for call in self.calls()]
        self.assertIn("sync-carriers", failed_commands)
        self.assertIn("alert-events", failed_commands)
        self.assertIn("alert-candidates", failed_commands)

        self.env.pop("INFISICAL_FAIL")
        recovered = self.run_wrapper()

        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertEqual(diagnostic.read_text(), "")
        self.assertIn("sync-websites", [call[0] for call in self.calls()])


if __name__ == "__main__":
    unittest.main()
