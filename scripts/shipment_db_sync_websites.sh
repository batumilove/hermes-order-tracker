#!/usr/bin/env bash
set -euo pipefail

HERMES_HOME=${HERMES_HOME:-"$HOME/.hermes"}
DBDIR="$HERMES_HOME/state/shipment_tracker"
SHIPMENTCTL=${SHIPMENTCTL:-"$HOME/.local/bin/shipmentctl"}
HERMES_INFISICAL_RUN=${HERMES_INFISICAL_RUN:-"$HOME/.local/bin/hermes-infisical-run"}
mkdir -p "$DBDIR"
export SHIPMENT_TRACKER_HOME="$DBDIR"
LOCKFILE="$DBDIR/db_sync.lock"
ALERT_STATE="$DBDIR/alert_events_state.json"
CANDIDATE_ALERT_STATE="$DBDIR/alert_candidates_state.json"
EMAIL_MESSAGES="$DBDIR/email_candidates_current.json"
WEBSITE_ERR="$DBDIR/website_sync_last_error.txt"
ORDER_INPUT_ERR="$DBDIR/order_sync_missing_inputs.txt"

exec 9>"$LOCKFILE"
if ! flock -n 9; then
  # A previous tick still owns the DB refresh. Overlap is healthy and quiet.
  exit 0
fi

if [ -s "$EMAIL_MESSAGES" ]; then
  "$SHIPMENTCTL" sync-email-receipts --quiet --messages-file "$EMAIL_MESSAGES"
fi

order_args=()
: > "$ORDER_INPUT_ERR.tmp"
for order_file in \
  "$HERMES_HOME/state/order_tracker/orders.json" \
  "$HERMES_HOME/profiles/pa/state/order_tracker/orders.json"
do
  if [ -s "$order_file" ]; then
    order_args+=(--orders "$order_file")
  else
    printf 'missing-or-empty: %s\n' "$order_file" >> "$ORDER_INPUT_ERR.tmp"
  fi
done
mv "$ORDER_INPUT_ERR.tmp" "$ORDER_INPUT_ERR"
if ((${#order_args[@]})); then
  "$SHIPMENTCTL" sync-orders --quiet "${order_args[@]}"
fi

"$SHIPMENTCTL" sync-carriers --quiet
# Website sync depends on live credentials. Preserve other source refreshes if
# that external edge is unavailable, and retain the diagnostic locally.
if "$HERMES_INFISICAL_RUN" --path /hermes/shopping -- "$SHIPMENTCTL" sync-websites --quiet >"$WEBSITE_ERR.tmp" 2>&1; then
  : > "$WEBSITE_ERR"
else
  mv "$WEBSITE_ERR.tmp" "$WEBSITE_ERR"
fi
"$SHIPMENTCTL" alert-events --state "$ALERT_STATE"
"$SHIPMENTCTL" alert-candidates --state "$CANDIDATE_ALERT_STATE"
