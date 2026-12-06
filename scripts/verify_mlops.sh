#!/usr/bin/env bash
# Runs workbook module 7c end to end on the Compose stack and checks each step:
# turn records -> Kafka -> lake -> mining -> labels -> versioned dataset ->
# evaluation in MLflow -> online features -> biasing in the next session -> deletion.
# Needs: models downloaded, Docker, pip install -r requirements-mlops.txt websockets
#   ./scripts/verify_mlops.sh
set -uo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH=$PWD MLFLOW_DISABLE_AGENT_HINT=1
F=deploy/compose/docker-compose.yml
FAILS=0
step()  { echo; echo "### $*"; }
run()   { echo "\$ $*"; "$@"; }
check() { if eval "$2"; then echo "CHECK OK   - $1"; else echo "CHECK FAIL - $1"; FAILS=$((FAILS+1)); fi; }
jq_py() { python3 -c "import json,sys; d=json.load(open('$1')); print($2)"; }
LOAD="python3 loadtest/loadgen.py --steps 6 --step-seconds 60 --ramp-seconds 3 --think 4,8 --consent-ratio 0.5 --repeat-on-mismatch --frontends aec-2.3,aec-2.4"
rm -rf data lake datasets mlruns mining && mkdir -p data
export LAB_UID=$(id -u) LAB_GID=$(id -g)   # the gateway writes captures as you, so you can delete them

step "7c.1 Start the stack with the data pipeline"
TURN_SINK=kafka://redpanda:9092/turns CAPTURE_SAMPLE_RATE=0.3 ASR_HOTWORDS=1 \
  docker compose -f $F --profile mlops up -d --build --wait redpanda redis asr tts nlu gateway
run docker compose -f $F ps --format '{{.Service}} {{.Status}}'

step "7c.2 Traffic: one hour of a small fleet, compressed (good ASR, then a bad ASR config)"
$LOAD --csv /tmp/load-good.csv | tail -3
if [ "$(python3 -c "import csv; print(sum(int(r['turns']) for r in csv.DictReader(open('/tmp/load-good.csv'))))")" -eq 0 ]; then
  echo "no turns completed - stopping"; docker compose -f $F logs --tail=60 gateway; exit 1
fi
TURN_SINK=kafka://redpanda:9092/turns CAPTURE_SAMPLE_RATE=0.3 ASR_HOTWORDS=1 ASR_TAIL_PADDING_S=0 \
  docker compose -f $F --profile mlops up -d --wait asr
$LOAD --csv /tmp/load-bad.csv | tail -3
TURN_SINK=kafka://redpanda:9092/turns CAPTURE_SAMPLE_RATE=0.3 ASR_HOTWORDS=1 \
  docker compose -f $F --profile mlops up -d --wait asr

step "7c.3 Ingest turn records from Kafka into the lake (Parquet)"
run python3 -m mlops.ingest --kafka localhost:19092 --topic turns --lake lake
run find lake -name "*.parquet"
echo "\$ rpk topic consume turns -n 1 -o -1   (the newest turn record on the topic)"
docker compose -f $F exec -T redpanda rpk topic consume turns -n 1 -o -1 | python3 -c "import json,sys; print(json.dumps(json.loads(json.load(sys.stdin)['value']), indent=1))"
check "turn records landed in partitioned Parquet" '[ -n "$(find lake/turns -path "*region=lab-eu/date=*" -name "*.parquet")" ]'

step "7c.4 Mine: where does the fleet fail?"
run python3 -m mlops.mine --lake lake --repeat-window 3 --json /tmp/mine.json --candidates mining/candidates.csv
GOOD=$(jq_py /tmp/mine.json "[r['repeat_pct'] for r in d['by_asr_version'] if 'pad=0.6' in r['asr_version']][0]")
BAD=$(jq_py /tmp/mine.json "[r['repeat_pct'] for r in d['by_asr_version'] if 'pad=0.0' in r['asr_version']][0]")
echo "repeat rate: good config ${GOOD}%, bad config ${BAD}%"
check "the bad ASR config shows more repeats than the good one" 'python3 -c "import sys; sys.exit(0 if $BAD > $GOOD else 1)"'
check "PCM16 uplink measured at 256 kbit/s per second of speech" '[ "$(jq_py /tmp/mine.json "[r[\"kbit_per_s_of_speech\"] for r in d[\"uplink\"] if r[\"codec\"]==\"pcm16\"][0]")" = 256.0 ]'

step "7c.5 Label consented captures (the oracle stands in for human annotators)"
run python3 -m mlops.label --captures data/captures --oracle --out data/labels.jsonl --label-studio /tmp/tasks.json
check "some consented audio was captured and labelled" '[ "$(wc -l < data/labels.jsonl)" -ge 5 ]'

step "7c.6 Build a versioned dataset"
run python3 -m mlops.dataset build --name incar-eval --captures data/captures --labels data/labels.jsonl
run python3 -m mlops.dataset list
check "dataset digest verifies" 'python3 -m mlops.dataset verify --name incar-eval'

step "7c.7 Evaluate the running ASR on it, tracked in MLflow (with and without biasing)"
run python3 -m mlops.evaluate --dataset incar-eval --json /tmp/eval-plain.json
run python3 -m mlops.evaluate --dataset incar-eval --hotwords "JAZZ" --json /tmp/eval-bias.json
DIGEST=$(jq_py /tmp/eval-plain.json "d['dataset_digest']")
run python3 -m mlops.evaluate --runs-using "$DIGEST"
check "both runs are traceable to the dataset digest" '[ "$(python3 -m mlops.evaluate --runs-using "$DIGEST" | grep -c sherpa)" -eq 2 ]'
check "biasing does not make entity errors worse" '[ "$(jq_py /tmp/eval-bias.json "d[\"entity_misses\"]")" -le "$(jq_py /tmp/eval-plain.json "d[\"entity_misses\"]")" ]'

step "7c.8 Features: offline -> Redis online, then check for skew"
run python3 -m mlops.features materialize --redis redis://localhost:6379/0
check "online features equal offline features" 'python3 -m mlops.features check --redis redis://localhost:6379/0'
docker compose -f $F exec -T redis redis-cli --scan --pattern 'features:*' | head -3
docker compose -f $F exec -T redis sh -c 'for k in $(redis-cli --scan --pattern "features:*"); do b=$(redis-cli hget $k biasing); [ -n "$b" ] && echo "$k biasing=$b"; done' | head -3

step "7c.9 Close the loop: a consenting car's next session is biased by what it said before"
python3 - <<'PY'
import asyncio, json, os, sys, websockets
sys.path.insert(0, "clients")
from virtual_car import hello_message, run_turn
from vcl.turn_record import vehicle_hash
import redis
r = redis.from_url("redis://localhost:6379/0", decode_responses=True)
car = next(i for i in range(50) if r.hget(f"features:{vehicle_hash(f'loadgen-car-{i}')}", "biasing"))
print("car", car, "has learned biasing:", r.hget(f"features:{vehicle_hash(f'loadgen-car-{car}')}", "biasing"))
async def go():
    async with websockets.connect("ws://localhost:8080/v1/voice", max_size=None) as ws:
        await ws.recv()
        await ws.send(json.dumps(hello_message(f"loadgen-car-{car}")))
        await ws.recv()
        return await run_turn(ws, "clients/audio/play_jazz.wav", realtime=False, quiet=True)
print("final:", asyncio.run(go())["final"])
PY
sleep 3
run python3 -m mlops.ingest --kafka localhost:19092 --topic turns --lake lake
check "the newest turn record shows biasing phrases from features" \
  '[ "$(python3 -c "import duckdb; print(duckdb.connect().execute(\"SELECT biasing_phrases FROM read_parquet(\x27lake/turns/**/*.parquet\x27) ORDER BY ts_start DESC LIMIT 1\").fetchone()[0])")" -gt 0 ]'

step "7c.10 A driver asks for deletion"
VEH=$(python3 -c "import json; m=json.load(open('datasets/incar-eval/v1/manifest.json')); print(m['items'][0]['vehicle'])")
BEFORE=$(find data/captures -name "*.wav" | wc -l)
run python3 -m mlops.dataset forget --vehicle "$VEH" --captures data/captures
AFTER=$(find data/captures -name "*.wav" | wc -l)
echo "captured audio files: $BEFORE before, $AFTER after"
check "no item of that vehicle remains in any dataset version" \
  'python3 -c "import json,glob,sys; sys.exit(any(i[\"vehicle\"]==\"$VEH\" for p in glob.glob(\"datasets/incar-eval/*/manifest.json\") for i in json.load(open(p))[\"items\"]))"'
check "that vehicle's raw captures are deleted too" '[ "$AFTER" -lt "$BEFORE" ]'
check "the deletion is logged" 'grep -q "$VEH" datasets/deletion_log.jsonl'
check "dataset still verifies after redaction" 'python3 -m mlops.dataset verify --name incar-eval'

echo; echo "### SUMMARY: $FAILS check(s) failed"
exit $FAILS
