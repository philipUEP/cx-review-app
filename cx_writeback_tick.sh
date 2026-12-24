#!/bin/bash
# Push new AI complaint tags into AmzManager's CX tables.
#
# Runs every 30 minutes alongside the classification tick. Picks up reviews that
# were classified since the last run and inserts cx_reviews_complaints_rel and
# cx_reviews_complaints_log rows (tag_source='AI', user_id 1098) in 500-row batches,
# verifying counts and parents after every commit. Leaves reviews whose label has
# no complaint under their parent untouched.
#
# Bounded to 20 batches (10,000 tags) per run; the next run continues.
set -uo pipefail
cd /opt/data/cx-review-app || exit 1
set -a; . /opt/data/.env; set +a
mkdir -p /opt/data/logs
LOG=/opt/data/logs/cx_writeback_tick.log

exec 9>/opt/data/cache/cx_writeback_tick.lock
if ! flock -n 9; then
  echo "writeback: previous run still active, skipped"
  exit 0
fi

OUT=$(/opt/data/venvs/gws/bin/python writeback_ai_tags_batched.py 20 2>&1)
RC=$?
echo "$OUT" | tail -3
echo "[$(date -u +%FT%TZ)] rc=$RC :: $(echo "$OUT" | tail -1)" >> "$LOG"
exit $RC
