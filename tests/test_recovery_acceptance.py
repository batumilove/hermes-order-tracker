import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "shipment_recovery_acceptance.py"


class ShipmentRecoveryAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / ".hermes"
        (self.home / "state" / "order_tracker").mkdir(parents=True)
        (self.home / "state" / "shipment_tracker").mkdir(parents=True)
        (self.home / "cron").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    @property
    def ledger(self):
        return self.home / "state" / "order_tracker" / "orders.json"

    @property
    def database(self):
        return self.home / "state" / "shipment_tracker" / "shipment.db"

    def write_ledger(self, orders=None):
        self.ledger.write_text(json.dumps({"orders": orders or []}))

    def write_database(self, counts):
        con = sqlite3.connect(self.database)
        for table in (
            "orders",
            "tracking_sources",
            "shipment_events",
            "shipment_current",
            "camex_packages",
        ):
            con.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
            for _ in range(counts.get(table, 0)):
                con.execute(f"INSERT INTO {table} DEFAULT VALUES")
        con.commit()
        con.close()

    def write_jobs(self, *, status="ok", last_run="2026-07-29T15:16:44+00:00"):
        payload = {
            "jobs": [
                {
                    "name": "shipment-db-sync-and-alert-30m",
                    "last_status": status,
                    "last_error": None if status == "ok" else "boom",
                    "last_run_at": last_run,
                }
            ]
        }
        (self.home / "cron" / "jobs.json").write_text(json.dumps(payload))

    def run_check(self, *extra):
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--hermes-home",
                str(self.home),
                "--critical-cron",
                "shipment-db-sync-and-alert-30m",
                "--not-before",
                "2026-07-29T15:00:00Z",
                *extra,
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )

    def test_missing_order_ledger_fails_closed(self):
        self.write_database({"orders": 1, "tracking_sources": 1, "shipment_events": 1, "shipment_current": 1})
        self.write_jobs()

        result = self.run_check()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["verdict"], "FAIL")
        self.assertIn("order_ledger_exists", report["failed_checks"])

    def test_integrity_ok_but_empty_domain_tables_is_not_recovery(self):
        self.write_ledger([{"id": "one"}])
        self.write_database({})
        self.write_jobs()

        result = self.run_check()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["checks"]["sqlite_integrity"], "ok")
        self.assertIn("minimum_domain_rows", report["failed_checks"])

    def test_missing_database_fails_closed(self):
        self.write_ledger([{"id": "one"}])
        self.write_jobs()

        result = self.run_check()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertFalse(report["checks"]["shipment_database_exists"])
        self.assertIn("shipment_database_exists", report["failed_checks"])

    def test_corrupt_database_fails_closed(self):
        self.write_ledger([{"id": "one"}])
        self.database.write_bytes(b"not a sqlite database")
        self.write_jobs()

        result = self.run_check()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["checks"]["shipment_database_exists"])
        self.assertIn("sqlite_readable", report["failed_checks"])
        self.assertIn("sqlite_error", report["checks"])

    def test_duplicate_critical_cron_jobs_are_rejected_in_any_order(self):
        self.write_ledger([{"id": "one"}])
        self.write_database({"orders": 1, "tracking_sources": 1, "shipment_events": 1, "shipment_current": 1})
        healthy = {
            "name": "shipment-db-sync-and-alert-30m",
            "last_status": "ok",
            "last_error": None,
            "last_run_at": "2026-07-29T15:16:44+00:00",
        }
        failed = {
            "name": "shipment-db-sync-and-alert-30m",
            "last_status": "failed",
            "last_error": "boom",
            "last_run_at": "2026-07-29T15:16:44+00:00",
        }
        for jobs in ([healthy, failed], [failed, healthy]):
            with self.subTest(order=[job["last_status"] for job in jobs]):
                (self.home / "cron" / "jobs.json").write_text(json.dumps({"jobs": jobs}))

                result = self.run_check()

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["verdict"], "FAIL")
                self.assertEqual(report["failed_checks"], ["critical_crons"])
                cron = report["checks"]["critical_crons"]["shipment-db-sync-and-alert-30m"]
                self.assertFalse(cron["ok"])
                self.assertEqual(cron["reason"], "duplicate")

    def test_stale_cron_success_before_restore_is_rejected(self):
        self.write_ledger([{"id": "one"}])
        self.write_database({"orders": 1, "tracking_sources": 1, "shipment_events": 1, "shipment_current": 1})
        self.write_jobs(last_run="2026-07-29T14:59:59Z")

        result = self.run_check()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertIn("critical_crons", report["failed_checks"])

    def test_invalid_row_minimum_cannot_pass_recovery(self):
        self.write_ledger([{"id": "one"}])
        self.write_database({
            "orders": 1, "tracking_sources": 1, "shipment_events": 1, "shipment_current": 1,
        })
        self.write_jobs()
        baseline = self.home / "shipment-baseline.json"

        for minimum in (False, True, -1):
            with self.subTest(minimum=minimum):
                baseline.write_text(json.dumps({"domain_counts": {"orders": minimum}}))
                result = self.run_check("--baseline-counts", str(baseline))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                report = json.loads(result.stdout)
                self.assertIn("baseline_domain_rows", report["failed_checks"])
                self.assertIn("orders", report["checks"]["below_baseline"])

        baseline.write_text(json.dumps({"domain_counts": {"orders": 1, "camex_packages": 0}}))
        result = self.run_check("--baseline-counts", str(baseline))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_counts_below_recorded_baseline_are_rejected(self):
        self.write_ledger([{"id": "one"}])
        self.write_database({"orders": 2, "tracking_sources": 1, "shipment_events": 1, "shipment_current": 1})
        self.write_jobs()
        baseline = self.home / "shipment-baseline.json"
        baseline.write_text(json.dumps({"domain_counts": {"orders": 3}}))

        result = self.run_check("--baseline-counts", str(baseline))

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertIn("baseline_domain_rows", report["failed_checks"])

    def test_healthy_runtime_and_post_restore_cron_pass(self):
        self.write_ledger([{"id": "one"}])
        self.write_database({"orders": 2, "tracking_sources": 1, "shipment_events": 3, "shipment_current": 1})
        self.write_jobs()

        result = self.run_check()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["failed_checks"], [])
        self.assertEqual(report["checks"]["domain_counts"]["orders"], 2)


if __name__ == "__main__":
    unittest.main()
