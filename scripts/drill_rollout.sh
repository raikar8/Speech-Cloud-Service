#!/usr/bin/env bash
# Drill: rolling update of the gateway while cars are talking (kind or AKS).
# Pass = zero lost turns. Cars on the draining pod get `goaway` and reconnect;
# in-flight turns finish first. `busy` answers are retried by the car and are
# reported separately.
#   CARS=6 SECS=90 ./scripts/drill_rollout.sh
set -euo pipefail
cd "$(dirname "$0")/.."
CARS=${CARS:-6}; SECS=${SECS:-90}; URL=${URL:-ws://localhost:8080/v1/voice}
python3 loadtest/loadgen.py --url "$URL" --steps "$CARS" --step-seconds "$SECS" \
  --ramp-seconds 5 --csv /tmp/drill_rollout.csv &
LG=$!
sleep 20
echo ">> rollout restart deploy/gateway while $CARS cars are talking"
kubectl -n voice rollout restart deploy/gateway
kubectl -n voice rollout status deploy/gateway --timeout=240s
wait $LG
python3 - <<'PY'
import csv, json, sys
row = next(csv.DictReader(open("/tmp/drill_rollout.csv")))
st = json.loads(row["status"])
busy = sum(v for k, v in st.items() if k.startswith("busy"))
lost = sum(v for k, v in st.items() if k != "ok" and not k.startswith("busy"))
print(f"RESULT ok_turns={st.get('ok', 0)} lost_or_failed={lost} busy_retried={busy} "
      f"clean_reconnects={row['reconnects']} p95_ms={row['p95_ms']}")
sys.exit(1 if lost or not st.get("ok") else 0)
PY
