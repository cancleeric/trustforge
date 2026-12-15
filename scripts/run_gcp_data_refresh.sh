#!/bin/sh
# GCP Cloud Run Job: refresh connector cache, then write trust snapshots from it.
# Environment comes from the job (CACHE_BACKEND/COST_LEDGER_BACKEND/ANALYSIS_BACKEND
# and Cloud SQL credentials); no local SQLite paths or virtualenv are assumed.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
ROOT="${TRUSTFORGE_HOME:-$(dirname "$SCRIPT_DIR")}"
PYTHON_BIN="${TRUSTFORGE_PYTHON:-python}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "[gcp_data_refresh] python unavailable" >&2
  exit 2
fi
cd "$ROOT" || exit 1
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"

fetch_status=0
"$PYTHON_BIN" scripts/fetch_scheduler.py \
  --allow-partial --parallelism "${TRUSTFORGE_FETCH_PARALLELISM:-4}" \
  --total-budget-sec "${TRUSTFORGE_FETCH_BUDGET_SEC:-600}" || fetch_status=$?

snapshot_status=0
"$PYTHON_BIN" scripts/fetch_scheduler.py --snapshot || snapshot_status=$?

if [ "$fetch_status" -ne 0 ] || [ "$snapshot_status" -ne 0 ]; then
  echo "[gcp_data_refresh] failed fetch_status=${fetch_status} snapshot_status=${snapshot_status}" >&2
  exit 1
fi
echo "[gcp_data_refresh] ok"
exit 0
