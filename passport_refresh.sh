#!/usr/bin/env bash
# Rebuild the passport proposals and the new-SKU queue from the replica.
# Read-only on AmzManager; writes only automation_philip. Idempotent: decided
# rows keep their status, only pending proposals are refreshed.
set -uo pipefail
cd /opt/data/cx-review-app || exit 1
set -a; . /opt/data/.env; set +a
exec /opt/data/venvs/gws/bin/python passport_propose.py
