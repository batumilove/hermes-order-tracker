#!/usr/bin/env python3
"""Fail-closed acceptance checks for restored shipment-tracker runtime state."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DOMAIN_TABLES = (
    "orders",
    "tracking_sources",
    "shipment_events",
    "shipment_current",
    "camex_packages",
)
NONEMPTY_TABLES = DOMAIN_TABLES[:4]


def parse_timestamp(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def check_order_ledger(path: Path, checks: dict[str, Any], failures: list[str]) -> None:
    checks["order_ledger"] = str(path)
    checks["order_ledger_exists"] = path.is_file()
    if not path.is_file():
        failures.append("order_ledger_exists")
        return
    try:
        payload = load_json(path)
    except (OSError, json.JSONDecodeError) as exc:
        checks["order_ledger_json"] = f"invalid: {exc}"
        failures.append("order_ledger_json")
        return
    orders = payload.get("orders") if isinstance(payload, dict) else None
    checks["order_ledger_json"] = "ok"
    checks["order_ledger_orders"] = len(orders) if isinstance(orders, list) else None
    if not isinstance(orders, list) or not orders:
        failures.append("order_ledger_nonempty")


def check_database(
    path: Path,
    checks: dict[str, Any],
    failures: list[str],
    baseline_path: Path | None,
) -> None:
    checks["shipment_database"] = str(path)
    checks["shipment_database_exists"] = path.is_file() and path.stat().st_size > 0
    if not checks["shipment_database_exists"]:
        failures.append("shipment_database_exists")
        return

    counts: dict[str, int] = {}
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            integrity_rows = [row[0] for row in connection.execute("PRAGMA integrity_check")]
            checks["sqlite_integrity"] = "ok" if integrity_rows == ["ok"] else integrity_rows
            if integrity_rows != ["ok"]:
                failures.append("sqlite_integrity")
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            missing_tables = sorted(set(DOMAIN_TABLES) - tables)
            checks["missing_domain_tables"] = missing_tables
            if missing_tables:
                failures.append("required_domain_tables")
            for table in DOMAIN_TABLES:
                if table in tables:
                    counts[table] = int(
                        connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    )
        finally:
            connection.close()
    except sqlite3.Error as exc:
        checks["sqlite_error"] = str(exc)
        failures.append("sqlite_readable")
        return

    checks["domain_counts"] = counts
    if any(counts.get(table, 0) < 1 for table in NONEMPTY_TABLES):
        failures.append("minimum_domain_rows")

    if baseline_path is not None:
        try:
            baseline_payload = load_json(baseline_path)
            baseline = baseline_payload.get("domain_counts", {})
            checks["baseline_counts"] = baseline
            below = {
                table: {"actual": counts.get(table, 0), "minimum": minimum}
                for table, minimum in baseline.items()
                if table in DOMAIN_TABLES
                and (
                    type(minimum) is not int
                    or minimum < 0
                    or counts.get(table, 0) < minimum
                )
            }
            checks["below_baseline"] = below
            if below:
                failures.append("baseline_domain_rows")
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            checks["baseline_error"] = str(exc)
            failures.append("baseline_counts_readable")


def extract_jobs(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [job for job in payload if isinstance(job, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("jobs"), list):
        return [job for job in payload["jobs"] if isinstance(job, dict)]
    raise ValueError("jobs.json must be a job list or contain a jobs list")


def check_crons(
    jobs_path: Path,
    names: list[str],
    not_before: datetime | None,
    checks: dict[str, Any],
    failures: list[str],
) -> None:
    if not names:
        checks["critical_crons"] = {}
        return
    if not_before is None:
        checks["critical_crons_error"] = "--not-before is required with --critical-cron"
        failures.append("critical_crons")
        return
    try:
        jobs = extract_jobs(load_json(jobs_path))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        checks["critical_crons_error"] = str(exc)
        failures.append("critical_crons")
        return

    by_name: dict[Any, list[dict[str, Any]]] = {}
    for job in jobs:
        by_name.setdefault(job.get("name"), []).append(job)
    cron_results: dict[str, Any] = {}
    cron_failed = False
    for name in names:
        matches = by_name.get(name, [])
        if not matches:
            cron_results[name] = {"ok": False, "reason": "missing"}
            cron_failed = True
            continue
        if len(matches) > 1:
            cron_results[name] = {"ok": False, "reason": "duplicate"}
            cron_failed = True
            continue
        job = matches[0]
        try:
            last_run = parse_timestamp(str(job.get("last_run_at")))
        except (TypeError, ValueError):
            last_run = None
        ok = (
            job.get("last_status") == "ok"
            and not job.get("last_error")
            and last_run is not None
            and last_run >= not_before
        )
        cron_results[name] = {
            "ok": ok,
            "last_status": job.get("last_status"),
            "last_error": job.get("last_error"),
            "last_run_at": job.get("last_run_at"),
        }
        cron_failed = cron_failed or not ok
    checks["critical_crons"] = cron_results
    if cron_failed:
        failures.append("critical_crons")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-home", type=Path, default=Path.home() / ".hermes")
    parser.add_argument("--order-ledger", type=Path)
    parser.add_argument("--shipment-db", type=Path)
    parser.add_argument("--jobs-json", type=Path)
    parser.add_argument("--baseline-counts", type=Path)
    parser.add_argument("--critical-cron", action="append", default=[])
    parser.add_argument("--not-before", help="Earliest acceptable critical-cron run (ISO-8601)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    home = args.hermes_home.expanduser().resolve()
    ledger = args.order_ledger or home / "state" / "order_tracker" / "orders.json"
    database = args.shipment_db or home / "state" / "shipment_tracker" / "shipment.db"
    jobs_path = args.jobs_json or home / "cron" / "jobs.json"

    checks: dict[str, Any] = {}
    failures: list[str] = []
    check_order_ledger(ledger, checks, failures)
    check_database(database, checks, failures, args.baseline_counts)
    try:
        not_before = parse_timestamp(args.not_before) if args.not_before else None
    except ValueError as exc:
        checks["not_before_error"] = str(exc)
        failures.append("not_before")
        not_before = None
    check_crons(jobs_path, args.critical_cron, not_before, checks, failures)

    failed_checks = list(dict.fromkeys(failures))
    report = {
        "verdict": "FAIL" if failed_checks else "PASS",
        "failed_checks": failed_checks,
        "checks": checks,
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if failed_checks else 0


if __name__ == "__main__":
    sys.exit(main())
