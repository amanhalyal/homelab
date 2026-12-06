#!/bin/bash
# Weekly Cerberus sanity check (Sunday 06:00 IST, user crontab).
# Runs the classifier's --self-test battery and records the result in the
# event ledger. Only a failure is worth reading; a pass is routine.
set -uo pipefail
. /opt/homelab/scripts/homelab-events/lib/producer_event.sh

LOG="${XDG_CACHE_HOME:-$HOME/.cache}/cerberus-self-test.log"

OUT=$(cd /opt/homelab/scripts/alert-filter && timeout 300 python3 filter_alert.py --self-test 2>&1)
PASS=$(printf '%s\n' "$OUT" | grep -oE "[0-9]+/[0-9]+ passed" | tail -1)

if ! printf '%s\n' "$OUT" | /usr/bin/python3 /opt/homelab/scripts/llama/self_test_result.py; then
  emit_event_local self-test-weekly legion cerberus-self-test cerberus classifier_or_digest_worker_degradation failure warning digest "Cerberus self-test did not pass all checks."
  echo "$(date) FAIL ${PASS:-no summary}" >> "$LOG"
  exit 1
fi
emit_event_local self-test-weekly legion cerberus-self-test cerberus routine_success success info digest "Cerberus self-test passed all checks."
echo "$(date) OK ${PASS:-all checks}" >> "$LOG"
