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

OUT1=$(/opt/data/venvs/gws/bin/python ensure_missing_complaints.py 2>&1)
RC1=$?
OUT2=$(/opt/data/venvs/gws/bin/python writeback_ai_tags_batched.py 20 2>&1)
RC2=$?
echo "$OUT1" | tail -2
echo "$OUT2" | tail -2
echo "[$(date -u +%FT%TZ)] ensure rc=$RC1 :: $(echo "$OUT1" | tail -1) || write rc=$RC2 :: $(echo "$OUT2" | tail -1)" >> "$LOG"
if [ $RC1 -ne 0 ]; then exit $RC1; fi
exit $RC2
