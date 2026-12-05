#!/usr/bin/env bash
# Drill: KEDA scales ASR on active streams (kind or AKS; KEDA installed: make kind-keda).
# The threshold is lowered to 1 stream per pod so laptop-sized load triggers it.
# Pass = the asr Deployment is scaled to >= 3 replicas during load.
set -euo pipefail
cd "$(dirname "$0")/.."
URL=${URL:-ws://localhost:8080/v1/voice}
kubectl apply -f deploy/k8s/keda/scaledobjects.yaml
kubectl -n voice patch scaledobject asr --type merge -p \
  '{"spec":{"triggers":[{"type":"prometheus","metadata":{"serverAddress":"http://prometheus.voice.svc.cluster.local:9090","query":"sum(asr_active_streams)","threshold":"1"}}]}}'
python3 loadtest/loadgen.py --url "$URL" --steps 6 --step-seconds 100 --ramp-seconds 5 \
  --think 0.2,0.8 --csv /tmp/drill_keda.csv &
LG=$!
max=0
for i in $(seq 1 20); do
  sleep 5
  r=$(kubectl -n voice get deploy asr -o jsonpath='{.spec.replicas}')
  hpa=$(kubectl -n voice get hpa -o jsonpath='{range .items[*]}{.metadata.name}={.status.currentMetrics[0].external.current.averageValue} {end}' 2>/dev/null || true)
  echo "t=$((i*5))s asr replicas=$r  hpa: $hpa"
  [ "$r" -gt "$max" ] && max=$r
done
wait $LG || true
kubectl apply -f deploy/k8s/keda/scaledobjects.yaml >/dev/null   # restore the real threshold
echo "RESULT max_asr_replicas=$max"
[ "$max" -ge 3 ]
