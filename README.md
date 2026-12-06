# Speech Cloud Service

A laptop-sized, fully open-source version of the cloud backend behind an
in-car voice assistant: **car → gateway → streaming ASR → NLU → streaming TTS → car**,
built as separate microservices with the same concerns as a production
system: real-time streaming, concurrency, admission control, graceful
drain, autoscaling, tracing, logging, load testing and capacity sizing.
Free to run locally; the same design maps one-to-one onto Azure (AKS).

**New here? Start with [INSTRUCTIONS.md](INSTRUCTIONS.md)**: the first 30
minutes, the order of the 17 workbook modules, shorter paths for close
interviews, and how to check yourself.

```
 car (virtual_car.py / loadgen / Locust)
   │  WebSocket: PCM16 20 ms frames up · partials, action, TTS audio down
   ▼
 gateway (FastAPI) ── session context ──► Redis
   │ gRPC bidi stream / turn        │ HTTP                │ gRPC server stream
   ▼                                ▼                     ▼
 asr_server (sherpa-onnx       nlu_service (rules     tts_server (Piper/VITS
 streaming zipformer,          fast path, optional    voice, clause streaming,
 cross-stream batching)        Ollama LLM)            phrase cache)
   └──────── metrics (Prometheus) · traces (OTLP→Jaeger) · JSON logs (stdout) ────────┘
```

## Measured in testing (2 vCPU cloud VM, CPU only; CI smoke runs on GitHub runners)

| | |
|---|---|
| End of speech → vehicle action sent | ~60–110 ms |
| End of speech → first audio byte (car side) | ~65–215 ms, p95 161–183 ms at 8 cars (two runs) |
| Load test knee (this VM) | between 8 and 16 concurrent cars (p95 161 → 313 ms; rerun 183 → 308 ms) |
| ASR batching | 1 stream = 0.07 of real time; 16 streams together = 0.54 |
| ASR model memory / TTS per instance | ~134 MB / ~102 MB (+~35 MB Python runtime each) |

Your laptop will give different numbers; measuring them is the point.

## Quick start (Windows: run inside WSL2 Ubuntu; also macOS/Linux)

```bash
make setup && . .venv/bin/activate      # Python 3.12 venv + deps
make models                              # ~450 MB of open-source models from GitHub
```

| Level | Command | You learn |
|---|---|---|
| 0 · processes | `make run-local` then `make car` | the streaming protocol and per-stage latency |
| 1 · Docker Compose | `make up` → Grafana :3000, Jaeger :16686, Prometheus :9090 | observability, scaling replicas, gRPC load balancing |
| 2 · Kubernetes (kind) | `make kind-up kind-deploy kind-keda` | node pools, probes, drain, PDBs, KEDA autoscaling |
| 3 · Azure (AKS) | [`deploy/azure/README.md`](deploy/azure/README.md) | the managed equivalents and what changes in production |

Then work through the **[lab workbook](docs/lab/README.md)**: eleven modules
of step-by-step exercises for interview preparation, each with predictions,
exact commands, reference results, self-tests with answers and interview
drills, ending in a 45-minute mock system-design interview.

## Tests and verification

| Command | What it checks |
|---|---|
| `make test-unit` | 64 unit tests: NLU rules and LLM fallback, hybrid arbitration and the LLM action guard, session store degradation, clause splitting, percentiles, sizing math, drain endpoint access |
| `make test` | + 16 integration tests on real models and sockets: full turns, partials while speaking, context across reconnect, stale-event handling after barge-in, admission control, ASR/NLU/TTS outages, gateway capacity, graceful drain, metrics |
| `make smoke` | one command turn + one context turn against any running deployment (Compose, kind, AKS) |
| GitHub Actions (`.github/workflows/ci.yml`) | unit, integration with Redis, Compose and kustomize validation + kubeconform, a Docker Compose smoke run, and a kind cluster smoke run |

The tests were checked against deliberate bugs (stale-event filter removed, ASR
admission control removed, LLM guard disabled): each one makes a test fail.

## Repository layout

```
proto/voice.proto            contracts: Asr (bidi stream), Tts (server stream)
vcl/gateway.py               car-facing WebSocket, turn orchestration, drain, admission control
vcl/asr_server.py            streaming ASR + batcher thread + endpointing + metrics
vcl/tts_server.py            clause-streaming TTS, worker pool, phrase cache
vcl/nlu_service.py           intents/slots, LLM route, fallback
vcl/session_store.py         Redis context (degrades, never fails a turn)
vcl/telemetry.py             JSON logs, OpenTelemetry tracing, shared buckets
clients/virtual_car.py       one realistic car (real-time pacing, barge-in, car-side latency)
clients/hybrid_arbiter.py    head-unit logic: embedded ASR/NLU vs cloud NLU vs LLM
loadtest/loadgen.py          step load test -> knee, CSV
loadtest/locustfile.py       same, for Locust / Azure Load Testing
sizing/profile_models.py     streams per core, RTF, memory on THIS machine
sizing/capacity_calculator.py fleet -> pods -> VM shape (bin-packing, zone redundancy)
docs/lab/                    the interview lab workbook (modules 0-10)
tools/                       asr_eval, tts_probe, netem_proxy, add_noise, make_pause_clip
tests/unit, tests/integration  pytest suites (make test)
scripts/smoke_test.py        smoke test for any deployment
.github/workflows/ci.yml     CI: tests, manifests, Compose and kind smoke runs
deploy/compose/              Compose + Prometheus + Grafana dashboard + Jaeger
deploy/k8s/                  kind cluster, manifests, KEDA ScaledObjects
deploy/azure/                AKS overlay and Azure service mapping
```

## Car ↔ gateway protocol

See the docstring at the top of [`vcl/gateway.py`](vcl/gateway.py). Every
turn event carries `turn_id`; vehicle `action`s are sent before any audio;
errors carry `fallback: on_device` so the head unit can degrade gracefully.

## Notes

- `sherpa-onnx` is pinned to 1.12.40: in testing, 2.0.3 could not phonemize Piper voices.
- The Compose and kind paths are exercised by CI (see the Actions tab); the AKS
  overlay is rendered and schema-checked in CI but needs an Azure subscription to run.
- Not production code: no auth/mTLS on the car connection, no Opus codec
  (raw PCM to keep it readable), single-language rules NLU.
