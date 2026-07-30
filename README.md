# Hermes Order Tracker

Quiet order and shipment monitor for Hermes cron jobs. It keeps a local JSON ledger of order-status URLs and carrier tracking numbers, fingerprints stable status/ETA snippets, and only emits user-visible alerts when something changes.

## Features

- Local ledger: `~/.hermes/state/order_tracker/orders.json` by default
- Runtime fingerprints: `~/.hermes/state/order_tracker/state.json`
- Change-only output prefixes: `ALERT`, `ERROR`, `NO_CHANGES`, `SETUP_NEEDED`
- Common carrier tracking URL inference for UPS, FedEx, USPS, DHL, OnTrac, and LaserShip
- Optional Himalaya envelope-subject scan for receipt/tracking candidates
- Privacy-oriented output: no full page bodies, card-like numbers redacted, sensitive URL query params scrubbed

## Install

From a checkout:

```bash
pip install -e .
```

Run directly without installing:

```bash
python3 -m hermes_order_tracker.order_tracker --check
```

## Usage

Initialize files:

```bash
hermes-order-tracker --init
```

Add an order status URL:

```bash
hermes-order-tracker --add \
  --merchant 'Store Name' \
  --order-number 'ORDER123' \
  --status-url 'https://store.example/orders/ORDER123/status'
```

Add carrier tracking:

```bash
hermes-order-tracker --add \
  --merchant 'Store Name' \
  --order-number 'ORDER123' \
  --tracking 'ups:1Z9999999999999999'
```

Manual check:

```bash
hermes-order-tracker --check
```

Use a custom state directory for tests or non-Hermes deployments:

```bash
ORDER_TRACKER_STATE_DIR=/tmp/order-tracker-state hermes-order-tracker --check
```

## Hermes cron pattern

For quiet monitoring, schedule the script with local cron delivery and have the cron prompt send Telegram only when stdout starts with `ALERT` or `ERROR`. Do not send Telegram for `NO_CHANGES` or `SETUP_NEEDED`.

The repository also carries the DB-native production wrapper at
`scripts/shipment_db_sync_websites.sh`. It imports every existing non-empty
compatibility ledger, records absent inputs in
`state/shipment_tracker/order_sync_missing_inputs.txt`, and continues the
carrier/website/alert stages when one or both compatibility ledgers are absent.
`HERMES_HOME`, `SHIPMENTCTL`, and `HERMES_INFISICAL_RUN` may be overridden for
isolated tests; their defaults match a normal Hermes installation.

## Recovery acceptance

A valid archive alone does not prove that live shipment state was restored.
After installing recovered files and running the normal sync wrapper, use the
fail-closed acceptance helper:

```bash
python3 scripts/shipment_recovery_acceptance.py \
  --hermes-home "$HOME/.hermes" \
  --critical-cron shipment-db-sync-and-alert-30m \
  --not-before 2026-07-29T15:00:00Z
```

The helper requires a valid, non-empty order ledger; a readable shipment DB;
`PRAGMA integrity_check=ok`; all required domain tables; non-empty core domain
tables; and a successful critical cron run at or after the recovery boundary.
It emits JSON and exits nonzero on any failed check.

For backup-to-restore count comparison, supply a protected baseline file:

```json
{
  "domain_counts": {
    "orders": 38,
    "tracking_sources": 72,
    "shipment_events": 116,
    "shipment_current": 20,
    "camex_packages": 51
  }
}
```

```bash
python3 scripts/shipment_recovery_acceptance.py \
  --hermes-home "$HOME/.hermes" \
  --baseline-counts /path/to/shipment-baseline.json \
  --critical-cron shipment-db-sync-and-alert-30m \
  --not-before 2026-07-29T15:00:00Z
```

Counts lower than the recorded baseline fail acceptance. A newly recreated,
integrity-clean but empty SQLite file therefore cannot produce `PASS`.

## Privacy notes

- Do not commit `orders.json`, `state.json`, or `email_candidates.json`; they may contain order numbers or tracking URLs.
- Keep `watch_full_text` disabled unless the page is static; dynamic pages can create noisy alerts.
- If a status URL requires login, MFA, CAPTCHA, or payment-session authentication, treat it as a blocker rather than trying to bypass it.
