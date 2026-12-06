# Module 7c: Data, features and MLOps for in-car speech

**Goal:** build the loop that makes a voice platform improve on its own
traffic: record every turn, keep audio only with consent, find failures
without anyone listening, label, version datasets, evaluate with full
lineage, serve features, feed them back into recognition, and honour deletion.

**Why interviewers care:** "How does your system get better after launch?"
and "How do you handle voice data under GDPR?" are senior questions. Most
candidates answer with a training pipeline; a strong answer starts with *what
you capture, under which consent, and how you find what to learn from*.

**Time:** 5-6 hours. **Needs:** modules 2b, 6 and 7b; Docker;
`pip install -r requirements-mlops.txt`.

> **Verified on every push.** CI job `mlops` runs every step below on the
> Compose stack with `scripts/verify_mlops.sh` (13 checks). Expected results
> are from that run.

```
car ─► gateway ──turn record──► Kafka ─► lake (Parquet) ─► mining ─► labelling ─► versioned dataset
          │      (every turn,                     │                                    │
          │       metadata only)                  └──► features ─► Redis ─┐     evaluation (MLflow)
          └──consented audio──► captures (in region, with retention)       │            │
                                                                          ▼            ▼
                                     next session: ASR biasing  ◄── gateway    quality gate → release (7b)
```

## Setup

```bash
mkdir -p data
export LAB_UID=$(id -u) LAB_GID=$(id -g)   # the gateway writes captures as you (see 7c.10)
TURN_SINK=kafka://redpanda:9092/turns CAPTURE_SAMPLE_RATE=0.3 ASR_HOTWORDS=1 \
  docker compose -f deploy/compose/docker-compose.yml --profile mlops up -d --build --wait \
  redpanda redis asr tts nlu gateway
pip install -r requirements-mlops.txt websockets
export PYTHONPATH=$PWD
```

---

## 7c.1 Two tiers of capture

Open `vcl/turn_record.py` and the `record()` method in `vcl/gateway.py`.

**Tier 1, every turn: a turn record.** Look at one:

```bash
python clients/virtual_car.py --consent clients/audio/set_temp_22.wav >/dev/null
docker compose -f deploy/compose/docker-compose.yml exec -T redpanda \
  rpk topic consume turns -n 1 -o -1 | python -c "import json,sys; print(json.dumps(json.loads(json.load(sys.stdin)['value']), indent=1))"
```

**Expected (shortened):**
```json
{"schema_version": 1, "region": "lab-eu", "vehicle": "27b475750d990518",
 "car_sw": "lab-1.0", "frontend": "aec-lab-1", "codec": "pcm16",
 "speed_band": "50-80", "noise_db": 62, "network": "lte",
 "asr_version": "sherpa-onnx-streaming-zipformer-en-2023-06-26;pad=0.6;ep=0.8;modified_beam_search",
 "nlu_version": "rules-1;no-llm", "tts_version": "vits-piper-en_US-amy-low",
 "status": "ok", "route": "fast_path", "intent": "climate.set_temperature",
 "words": 7, "uplink_bytes": 93020, "audio_ms": 2907, "consent_audio": true,
 "asr_final_ms": 82, "eos_to_first_audio_ms": 154, "captured": false}
```

Notice what is **in**: every component's version (ASR reports its own over
gRPC metadata, so the record says what *actually* served the turn), context,
timings, outcome. And what is **not**: no transcript, no audio, no device ID
(the `vehicle` is an HMAC of it with a secret salt: stable for analytics, not
reversible without the key).

**Tier 2, only with consent:** audio plus a redacted transcript, written under
`data/captures/region=lab-eu/date=.../` with a `retain_until` date. A
consented turn is kept if it failed or fell back (targeted) or by random
sampling (`CAPTURE_SAMPLE_RATE`).

**Interview point:** keeping every recording would break data minimisation,
cost a fortune at fleet scale, and teach *less* per gigabyte than targeted
sampling of failures.

---

## 7c.2 Generate a day of fleet traffic, with a bad release in the middle

```bash
LOAD="python loadtest/loadgen.py --steps 6 --step-seconds 60 --ramp-seconds 3 --think 4,8 \
      --consent-ratio 0.5 --repeat-on-mismatch --frontends aec-2.3,aec-2.4"
$LOAD --csv /tmp/load-good.csv
TURN_SINK=kafka://redpanda:9092/turns CAPTURE_SAMPLE_RATE=0.3 ASR_HOTWORDS=1 ASR_TAIL_PADDING_S=0 \
  docker compose -f deploy/compose/docker-compose.yml --profile mlops up -d --wait asr
$LOAD --csv /tmp/load-bad.csv
TURN_SINK=kafka://redpanda:9092/turns CAPTURE_SAMPLE_RATE=0.3 ASR_HOTWORDS=1 \
  docker compose -f deploy/compose/docker-compose.yml --profile mlops up -d --wait asr
```

Half the cars consent; two front-end versions are in the fleet; when a
command does the wrong thing, the virtual driver **says it again** after
about a second, as real drivers do.

**Expected (CI run):**
```
 cars  turns  turns/s    p50    p95    p99 act_p95 reconn repeat  status
    6     44     0.65     64    205    245      98      0      0  {'ok': 44}                      (good)
    6     54     0.81     10     93    147      11      0     11  {'asr_unavailable': 3, 'ok': 51} (bad)
```

The bad configuration *looks faster* (p50 10 ms vs 64 ms): it skips the tail
padding (module 2.4). The 3 `asr_unavailable` turns are the ASR restart
itself: Compose replaced the container without draining (Kubernetes with
preStop drain, module 7, wouldn't drop them).

---

## 7c.3 Ingest into the lake

```bash
python -m mlops.ingest --kafka localhost:19092 --topic turns --lake lake
find lake -name "*.parquet"
```

**Expected:** `{"accepted": 98, "rejected": 0, "files": 1}` and a file under
`lake/turns/region=lab-eu/date=2026-12-06/`. The ingest **validates** each
record and sends bad ones to `lake/_rejected/` instead of the lake: a record
carrying a `text` or `transcript` field is rejected as forbidden. That check
is your last line of defence against a gateway bug leaking transcripts into
analytics. The consumer commits its Kafka offset only after reading, so a crash
re-reads rather than loses records.

---

## 7c.4 Mine without listening to anything

```bash
python -m mlops.mine --lake lake --repeat-window 3 --candidates mining/candidates.csv
```

**Expected (CI run):**
```
## by_asr_version
asr_version                         turns  repeat_pct  failed_pct  p95_first_audio_ms  median_asr_final_ms
(empty: the restart)                    3         0.0       100.0                None                 None
...;pad=0.0;...                        51        21.6        58.8                  65                    4
...;pad=0.6;...                        44         0.0        27.3                 201                   58
## by_frontend
aec-2.3                                65        12.3        46.2
aec-2.4                                33         9.1        45.5
## uplink
pcm16                                  98  256.0 kbit/s of speech   61.4 KiB per turn
21 labelling candidates (captured AND (repeated OR failed)) -> mining/candidates.csv
```

A **repeat** (same session, next turn within the window, utterance length
within ±30 %) is an implicit failure label computed from metadata alone, for
100 % of the fleet. The bad version shows 21.6 % repeats against 0 %: you
would catch this release from the turn records within minutes, before
anyone listens to a single recording. Its latency looks *better*, which is
why dashboards that watch only latency miss it.

**Be careful with conclusions.** `failed_pct` is high for both versions
because the lab has no LLM (open questions fall back) and "make it warmer"
without an earlier temperature has no context. And the front-end comparison
is noise: six cars were split randomly, and both front ends saw both ASR
versions. Before blaming a front end, check sample sizes and confounders
(here: which ASR version each car met, which clips it spoke).

The real-world `--repeat-window` is longer (around 10 s); the lab's cars
think 4-8 s between commands, so 3 s separates repeats from new commands.

---

## 7c.5 Label

```bash
python -m mlops.label --captures data/captures --oracle --out data/labels.jsonl --label-studio /tmp/tasks.json
```

**Expected:** `30 Label Studio tasks` and `labelled 30 of 30 captured turns`.

In production, annotators transcribe in a tool like Label Studio (the export
above imports directly), usually starting from a pre-label by a large offline
model. The lab's `--oracle` stands in for them: the cars speak known
reference clips, so a capture is matched to its clip by audio hash.
(Opus captures don't match byte for byte and stay unlabelled, as real data
would until a human looks.)

---

## 7c.6 Version the dataset

```bash
python -m mlops.dataset build --name incar-eval --captures data/captures --labels data/labels.jsonl
python -m mlops.dataset list
python -m mlops.dataset verify --name incar-eval
```

**Expected:**
```
incar-eval v1: 30 items from 3 vehicles, sha256:8b40fac3c0c2... -> datasets/incar-eval/v1/manifest.json
incar-eval v1: digest ok, 30 items, 0 missing blobs
```

Audio is stored once by content hash (`datasets/blobs/<sha256>.wav`); a
version is an immutable manifest of items plus a digest over them, exactly
like an image digest in 7b. Each item keeps its lineage: which turn, which
vehicle (pseudonymous), which front end and ASR version captured it.

---

## 7c.7 Evaluate with lineage

```bash
python -m mlops.evaluate --dataset incar-eval
python -m mlops.evaluate --dataset incar-eval --hotwords "JAZZ"
python -m mlops.evaluate --runs-using sha256:8b40fac3...      # paste your digest
```

**Expected (CI run):**
```
incar-eval v1 (30 items, sha256:8b40fac3c0c2...) on ...;pad=0.6;...: WER 5.7%, entity errors 3/30, final median 56 ms
incar-eval v1 (30 items, sha256:8b40fac3c0c2...) on ...;pad=0.6;...: WER 3.8%, entity errors 0/30, final median 56 ms
```

Each run is in MLflow (`./mlruns`; `mlflow ui` to browse) with the dataset
name, version and digest, the ASR version the *server* reported, and the
settings. `--runs-using` answers the lineage question auditors ask: which
evaluations, and so which release decisions, used this exact data?

Note the dataset came from *real fleet captures*, not the curated reference
clips: this is how evaluation sets stay representative as the fleet changes.

---

## 7c.8 Features: offline and online, computed once

```bash
python -m mlops.features compute | head -3
python -m mlops.features materialize --redis redis://localhost:6379/0
python -m mlops.features check --redis redis://localhost:6379/0
```

**Expected:**
```
materialized 6 vehicles (3 with biasing phrases), version f1, TTL 7 days
checked 6 vehicles: 0 with online/offline skew
features:a16df96ae87270e1 biasing=AIR CONDITIONING/DRIVER WINDOW/TALLEST MOUNTAIN/TWENTY TWO/WARMER
```

One function computes features for both training and serving, so they can't
drift apart (training/serving skew: the problem a feature store exists for).

**A real skew this check caught:** the first version computed `top_intent`
with SQL `mode()`, which picks an arbitrary winner when two intents are tied.
Two computations over the *same* data disagreed for 2 of 6 vehicles, and the
CI run failed with `SKEW 9b123ec8b2f84ea0: ['top_intent']`. The fix is a
deterministic tie-break (highest count, then name). In production the same
class of bug comes from time zones, rounding, or a "last 7 days" window
evaluated at different moments: always test online and offline values against
each other, not just each one against expectations.
Tier-1 features exist for every vehicle; the `biasing` feature comes from
labelled, consented audio only, so **only drivers who consented get it**.
On Azure, Azure ML's managed feature store plays this role, with Azure
Managed Redis as the online store.

---

## 7c.9 Close the loop

The gateway reads `features:<vehicle>` at `hello` and sends the phrases to
ASR as hotwords (module 2b). Pick a consenting car with learned phrases and
let it ask for jazz in a **new** session, without sending any biasing itself:

```bash
python - <<'EOF'
import asyncio, json, sys, redis, websockets
sys.path.insert(0, "clients")
from virtual_car import hello_message, run_turn
from vcl.turn_record import vehicle_hash
r = redis.from_url("redis://localhost:6379/0", decode_responses=True)
car = next(i for i in range(50) if r.hget(f"features:{vehicle_hash(f'loadgen-car-{i}')}", "biasing"))
async def go():
    async with websockets.connect("ws://localhost:8080/v1/voice", max_size=None) as ws:
        await ws.recv(); await ws.send(json.dumps(hello_message(f"loadgen-car-{car}"))); await ws.recv()
        return await run_turn(ws, "clients/audio/play_jazz.wav", realtime=False, quiet=True)
print(asyncio.run(go())["final"])
EOF
```

**Expected (CI run):**
```
car 1 has learned biasing: AIR CONDITIONING/AIRPORT/DRIVER WINDOW/JAZZ/TWENTY TWO/WARMER
final: PLAY SOME JAZZ MUSIC
```

Without biasing the same clip gives "PLAY SOME JARZ MUSIC" (2b.4). The new
turn record shows `biasing_phrases > 0`, so you can compare the repeat rate of
biased and unbiased sessions in the lake: the improvement is measurable in
production, not only offline.

---

## 7c.10 A driver asks for deletion

```bash
VEH=$(python -c "import json; print(json.load(open('datasets/incar-eval/v1/manifest.json'))['items'][0]['vehicle'])")
python -m mlops.dataset forget --vehicle $VEH --captures data/captures
python -m mlops.dataset verify --name incar-eval
cat datasets/deletion_log.jsonl
```

**Expected (CI run):**
```
{"vehicle": "a16df96ae87270e1",
 "dataset_versions": [{"dataset": "incar-eval", "version": "v1",
                       "old_digest": "sha256:3e46ce08...", "removed": 9}],
 "files_deleted": 10, ...}
captured audio files: 29 before, 19 after
incar-eval v1: digest ok, 17 items, 0 missing blobs
```

(From a later CI run than the tables above, so the counts differ.)

**The first CI run of this step failed, usefully:** `PermissionError` on
deleting a capture. The gateway container wrote files as its own user, and the
person running the deletion couldn't remove them. Deletion has to work across
every store *and* every owner; that's why the Compose file now runs the
gateway as `LAB_UID`, and why in production one service account owns the
capture store and runs the deletion workflow.

Every dataset version is rewritten without that vehicle (with a redaction
note and a new digest), audio blobs nobody references any more are deleted,
and so are the raw captures. The deletion log records which dataset versions
were affected; `python -m mlops.evaluate --runs-using <old digest>` lists the
evaluations (and models) that used them, which is what a DPO asks next.
Turn records keep only the pseudonymous hash; deleting the salt mapping for
that vehicle (or rotating salts) makes them anonymous.

---

## What production adds

| Lab | Production (Azure) |
|---|---|
| Redpanda | Event Hubs (Kafka protocol), one namespace per region |
| Parquet on disk | ADLS Gen2 / Fabric lakehouse, Delta tables, partitioned by region and date |
| DuckDB queries | Fabric / Synapse SQL, Databricks, or Azure Data Explorer for near-real-time |
| Oracle labeller | annotation vendor or in-house team, pre-labels by a large offline model, inter-annotator agreement checks |
| Manifests in a folder | Azure ML data assets (versioned), DVC, or Delta time travel |
| MLflow file store | Azure ML workspace (MLflow-compatible tracking and model registry) |
| Redis features | Azure ML managed feature store + Azure Managed Redis |
| `forget` command | a data-subject-request workflow across every store, with audit, Purview lineage |

### Self-test

1. Why does the ASR server report its version instead of the gateway knowing it from config?
2. Why are implicit labels (repeats) so valuable, and what are their limits?
3. A driver withdraws consent. What changes?

<details><summary>Answer</summary>

1. During a rollout two versions serve at once, and a misconfigured pod can
   run something unexpected. Only the server knows what actually answered;
   config tells you what *should* have.
2. They exist for 100 % of the fleet, cost nothing and arrive in minutes, so
   they catch bad releases early (7c.4). Limits: they're noisy (people repeat
   for other reasons), they say *that* something failed, not *what*, and they
   miss silent failures (wrong slot value, the car does the wrong thing and the
   driver gives up). Use them to target labelling, not as ground truth.
3. Stop capturing immediately (`consent_audio` false in the next `hello`),
   delete their tier-2 data (`forget`), drop their learned biasing features,
   and record it. Tier-1 records stay only if pseudonymous and allowed by the
   legal basis for operating the service.
</details>

### Interview drill

> "How would you continuously improve ASR quality for a fleet of a million cars?"

<details><summary>Model answer</summary>

"Start with capture. Every turn emits a small metadata record: versions of
every component, context like speed and noise, timings and outcome, no audio
and no text. Audio is kept only with consent, sampled and targeted at
failures, stored in the driver's region with retention. From the records I
mine implicit failure signals, mainly repeats within a few seconds, by
ASR version, front end, locale and noise, which catches bad releases within
minutes. Those signals choose what gets labelled. Labelled data becomes
versioned evaluation and training sets with lineage to the turns. Every model
is evaluated on them, tracked in MLflow, gated in CI on WER and entity
accuracy, then shadowed and canaried. Per-vehicle features, like phrases each
consenting driver uses, are computed once and served from Redis for
contextual biasing. And deletion requests flow through every store, with a
log of which datasets and models were affected."
</details>

**Journal sentence:** *"Capture everything about every turn and nothing in it
without consent; mine repeats to find failures; version data like images;
compute features once for offline and online; deletion must reach every copy."*
