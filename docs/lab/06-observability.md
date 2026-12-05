# Module 6: Observability (metrics, traces, logs, SLOs)

**Goal:** answer "why was this turn slow?" and "are we meeting our latency
promise?" from data, and design logging that respects privacy.

**Why interviewers care:** a voice system you can't see into can't be operated.
Expect: "What would you put on the dashboard?", "How do you trace one slow
request?", "What do you log, and what must you never log?"

**Before you start:** stop Level 0 (`make stop-local`). This module uses Docker Compose.

---

## 6.1 Bring up the full stack

```bash
make up                                   # builds the image, starts 8 containers
docker compose -f deploy/compose/docker-compose.yml ps
make smoke                                # two real turns through the stack
python loadtest/loadgen.py --steps 6 --step-seconds 120 --csv /tmp/o.csv &   # background traffic
```

**Expected:** `make smoke` prints two `PASS` lines. Then open:

| Tool | URL | What it holds |
|---|---|---|
| Grafana | http://localhost:3000 | dashboard "Speech Cloud Service" (anonymous viewer) |
| Prometheus | http://localhost:9090 | raw metrics, PromQL |
| Jaeger | http://localhost:16686 | one trace per turn |

**Check the whole stack with one command:**

```bash
TRACE=$(docker compose -f deploy/compose/docker-compose.yml logs --no-log-prefix gateway \
  | grep '"turn.completed"' | tail -1 | python -c "import json,sys; print(json.loads(sys.stdin.read())['trace_id'])")
python scripts/check_observability.py --trace-id "$TRACE"
```

All lines should say `PASS` (this exact check runs in CI on every push).

---

## 6.2 Write the PromQL yourself

**Goal:** be able to write the queries behind a voice dashboard without looking them up.

Open Prometheus → Graph. Write each query *before* opening the answer, run
it, and check the result makes sense against the loadgen output.

1. p95 end of speech → first audio, over 1 minute.
2. p95 per stage (ASR final, NLU, TTS first chunk), one line per stage.
3. Turns per second, split by status.
4. Share of turns rejected or failed (not `ok`).
5. Open streams per ASR replica (try it after `--scale asr=2` in 6.5).
6. Mean ASR batch size.
7. TTS queue wait p95.

<details><summary>Answers</summary>

```promql
# 1
histogram_quantile(0.95, sum(rate(gateway_eos_to_first_audio_seconds_bucket[1m])) by (le))
# 2
histogram_quantile(0.95, sum(rate(gateway_stage_seconds_bucket[1m])) by (le, stage))
# 3
sum(rate(gateway_turns_total[1m])) by (status)
# 4
sum(rate(gateway_turns_total{status!="ok"}[5m])) / sum(rate(gateway_turns_total[5m]))
# 5
asr_active_streams
# 6
sum(rate(asr_batch_size_sum[1m])) / sum(rate(asr_batch_size_count[1m]))
# 7
histogram_quantile(0.95, sum(rate(tts_queue_wait_seconds_bucket[1m])) by (le))
```

Why `sum(...) by (le)` before `histogram_quantile`: percentiles can't be
averaged across pods; you add up the bucket counts from every pod first, then
compute one percentile from the combined histogram.
</details>

### Self-test

1. Why are latencies exported as histograms and not as a "p95" gauge per pod?
2. Why must `session_id` never be a metric label?

<details><summary>Answer</summary>

1. A per-pod p95 can't be combined into a fleet p95 (the average of p95s is
   not the p95). Histogram buckets add up, so any percentile can be computed
   later, over any set of pods and any time window.
2. Every distinct label value creates a new time series. Millions of sessions
   means millions of series: Prometheus memory explodes and hosted vendors
   (Datadog, Azure Monitor) bill per series. Per-session detail belongs in
   logs and traces.
</details>

---

## 6.3 Define an SLO and its burn-rate alert

**Goal:** turn "fast enough" into a number with an alert.

**SLO:** 99% of turns get first audio within 1 second, over 30 days. The
error budget is the other 1%.

**Steps**

1. Write the "bad turn ratio" over 5 minutes (turns slower than 1 s):
   <details><summary>Answer</summary>

   ```promql
   1 - (
     sum(rate(gateway_eos_to_first_audio_seconds_bucket{le="1.0"}[5m]))
     / sum(rate(gateway_eos_to_first_audio_seconds_count[5m]))
   )
   ```
   </details>
2. A burn rate of 1 uses the budget in exactly 30 days. Write an alert that
   fires when the last hour burns budget 14.4× faster than that (the whole
   month's budget gone in ~2 days):
   <details><summary>Answer</summary>

   ```promql
   (1 - (sum(rate(gateway_eos_to_first_audio_seconds_bucket{le="1.0"}[1h]))
         / sum(rate(gateway_eos_to_first_audio_seconds_count[1h])))) > 14.4 * 0.01
   ```
   In production, pair it with a short window (for example 5 m) so the alert
   stops quickly once the problem is fixed.
   </details>
3. Make it burn: restart TTS without its cache and with 1 worker
   (`docker compose -f deploy/compose/docker-compose.yml stop tts`, then
   `TTS_CACHE_SIZE=0` and `TTS_WORKERS=1` in the compose file's `tts`
   environment and `up -d tts`), raise the load to 16 cars, and watch query 1
   rise in Prometheus. Restore the file afterwards (`git checkout deploy/compose/docker-compose.yml`).

### Self-test

1. Why alert on burn rate rather than "p95 > 1 s for 5 minutes"?
2. The car-side and server-side latencies differ (module 2.3). Which should the SLO use?

<details><summary>Answer</summary>

1. Burn rate ties the alert to user impact against the promise: a short spike
   that barely touches the budget doesn't page anyone, while a moderate but
   sustained problem that will exhaust the month's budget does.
2. The car-side one, because it's what the driver experiences, including
   endpointing and the network. The server-side SLO is still useful for the
   team that owns the cloud stages.
</details>

---

## 6.4 Follow one slow turn: log → trace

**Goal:** the core debugging move. Start from a log line, end at the span that was slow.

**Steps**

1. Find the slowest recent turn in the gateway log:
   ```bash
   docker compose -f deploy/compose/docker-compose.yml logs --no-log-prefix gateway | grep '"turn.completed"' \
     | python -c "
   import json, sys
   turns = [json.loads(l) for l in sys.stdin]
   slow = max(turns, key=lambda t: t.get('eos_to_first_audio_ms') or 0)
   print(json.dumps({k: slow.get(k) for k in ('trace_id','eos_to_first_audio_ms','asr_final_ms','nlu_ms','tts_first_chunk_ms','intent')}, indent=1))"
   ```
2. In Jaeger, paste the `trace_id` into the search box (top left).
3. Expand the trace: `turn` (gateway) contains `asr.recognize`, `nlu.understand`
   and `tts.synthesize`, each from its own service.

**What to notice:** the trace answers "which stage", the log line answers
"which car, which intent, which outcome", and the shared `trace_id` joins them.

### Self-test

1. Which span would you expect to be longest in a normal turn, and why is that *not* a problem?
2. How does the `trace_id` get from the gateway to the ASR service?

<details><summary>Answer</summary>

1. `asr.recognize`: it lasts as long as the driver speaks. What matters is the
   time after end of speech, which is why the gateway records the stage
   timings as span attributes (`timing.*`).
2. The gateway injects the W3C `traceparent` header into the gRPC metadata
   (`inject_headers()` in `vcl/telemetry.py`), and the ASR server extracts it
   (`extract_context`) to start its span as a child.
</details>

---

## 6.5 What the dashboard shows when load balancing is wrong

**Steps**

```bash
docker compose -f deploy/compose/docker-compose.yml up -d --scale asr=2
python loadtest/loadgen.py --steps 8 --step-seconds 90 --csv /tmp/lb.csv
```

Look at the Grafana panel "ASR streams per replica". Then set
`GRPC_LB_POLICY: pick_first` in the compose file, `up -d gateway`, and repeat.

**Expected:** with `round_robin` both replicas carry streams; with
`pick_first` one replica carries everything while the other sits idle. (The
same experiment at Level 0 in module 7.4 measured 48% / 52% vs 100% / 0%.)
Restore the file afterwards.

---

## 6.6 Logs and privacy

**Goal:** prove the logs carry what operations needs and nothing they mustn't.

**Steps**

1. Look at one summary event:
   ```bash
   docker compose -f deploy/compose/docker-compose.yml logs --no-log-prefix gateway | grep '"turn.completed"' | tail -1 | python -m json.tool
   ```
2. Search every service's logs for words the driver said:
   ```bash
   docker compose -f deploy/compose/docker-compose.yml logs | grep -ci "airport\|mother\|jazz"
   ```

**Expected result:** step 1 shows ids, intent, route, status and every stage
timing, plus `text_chars` instead of the text. Step 2 prints `0`: no transcript
words in any log (verified in the reference run; intent names like
`climate.set_temperature` are fine, transcripts are not).

### Self-test

1. `device_id` is in the log. Is that a problem?
2. Where does consented audio for model training go, if not the logs?

<details><summary>Answer</summary>

1. It can be: a stable vehicle identifier links behaviour to a person. In
   production it should be a pseudonymous id (a keyed hash of the VIN), and
   any redaction (Datadog Sensitive Data Scanner, an Observability Pipelines
   processor, or an OpenTelemetry collector processor) should run before logs
   leave your network.
2. A separate, access-controlled store fed asynchronously (Kafka or Event Hubs
   to object storage), only for drivers who consented, with retention limits;
   never the general logging platform.
</details>

### Interview drill

> "What would you put on the voice platform's main dashboard?"

<details><summary>Model answer</summary>

"Top row: the SLO, which is car-side end of speech to first audio at p95, with
the error budget left; turns per second by status; rejections by reason.
Second row: stage p95s (ASR final, NLU, TTS first chunk) so any regression
points to one service. Third row: capacity, meaning active streams per ASR pod
against the measured limit, batch size, TTS queue wait, gateway sessions per
pod. All from histograms and low-cardinality labels. Per-turn detail lives in
one summary log line and one trace that share a trace id, and no transcripts
in either. Whether it's Prometheus and Grafana, Azure Monitor or Datadog is
a backend choice, because the services emit OpenTelemetry and Prometheus metrics."
</details>

---

## 6.7 Map it to Datadog and Azure Monitor (no code)

Fill in the table from memory, then compare with the interview guide (section
"Logging, tracing and monitoring") and `deploy/azure/README.md`.

| Lab | Datadog | Azure |
|---|---|---|
| Prometheus metrics | | |
| Grafana dashboard | | |
| Jaeger traces | | |
| JSON logs on stdout | | |
| KEDA scaling on a Prometheus query | | |
| Redaction before logs leave the network | | |

<details><summary>Answer</summary>

| Lab | Datadog | Azure |
|---|---|---|
| Prometheus metrics | Agent OpenMetrics check / custom metrics | Azure Monitor managed service for Prometheus |
| Grafana dashboard | Datadog dashboards | Azure Managed Grafana (or Grafana dashboards in the portal) |
| Jaeger traces | APM (send OpenTelemetry) | Application Insights (OpenTelemetry) |
| JSON logs on stdout | Log Management via the Agent | Container insights → Log Analytics |
| KEDA scaling on a Prometheus query | KEDA's Datadog scaler, or the Cluster Agent external metrics provider | AKS KEDA add-on with Managed Prometheus |
| Redaction before logs leave the network | Observability Pipelines + Sensitive Data Scanner | OpenTelemetry collector processors / data collection rules |
</details>

**Finish:** `make down`. Journal sentence, for example: *"Histograms and
low-cardinality labels for the fleet view; one trace and one log line per
turn, joined by trace id; SLOs on the car-side metric; no transcripts in logs."*
