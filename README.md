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

## Privacy notes

- Do not commit `orders.json`, `state.json`, or `email_candidates.json`; they may contain order numbers or tracking URLs.
- Keep `watch_full_text` disabled unless the page is static; dynamic pages can create noisy alerts.
- If a status URL requires login, MFA, CAPTCHA, or payment-session authentication, treat it as a blocker rather than trying to bypass it.
