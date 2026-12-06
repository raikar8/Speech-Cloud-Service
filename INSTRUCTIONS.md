# Instructions: where to start and in what order

This repository is a complete, laptop-sized cloud backend for an in-car voice
assistant (car → gateway → streaming ASR → NLU → streaming TTS → car), plus a
17-module workbook that teaches you to build, break, measure, ship and defend
it in a speech cloud architect interview. This page tells you where to begin,
which order to follow, and how to check yourself.

---

## 1. What you have

| Piece | Where | Use it for |
|---|---|---|
| **The system** | `vcl/` (Python services), `gateway-go/` (Go gateway), `clients/`, `proto/` | running and changing real code |
| **The workbook** | [`docs/lab/`](docs/lab/README.md), modules 0-10 plus 2b, 5b, 6a, 7a, 7b, 7c | hands-on exercises: predict → run → compare → explain |
| **The guide** | the companion "Car Voice..." doc in your Claude artifacts | the concepts and the architect's answers, read before each module |
| **Self-checks** | `tests/`, `scripts/verify_*.sh`, `scripts/quality_gate.py`, CI | proving your results match the reference runs |
| **Deployments** | `deploy/compose/`, `deploy/k8s/`, `deploy/azure/` | the same system on a laptop, on kind, on AKS |

Every number in the workbook came from a real run: a 2-vCPU cloud VM or
the GitHub Actions runners. CI re-runs the exercises on every push, so the
expected results stay true.

---

## 2. Your first 30 minutes

You need Linux, macOS or Windows with **WSL2**; 8 GB RAM (16 GB recommended
for the Kubernetes modules); 10 GB free disk; Python 3.12; Docker. Module 0
has the install commands.

```bash
git clone https://github.com/raikar8/Speech-Cloud-Service.git
cd Speech-Cloud-Service
make setup                 # .venv + Python dependencies
source .venv/bin/activate
make models                # ~450 MB of open-source models into ./models
make test                  # unit + integration tests; all green = your machine is ready
make run-local             # ASR, TTS, NLU, gateway as plain processes (logs: /tmp/vcl)
make car                   # a virtual car speaks three commands
```

You should see the transcript, the vehicle action (sent *before* the audio)
and the car-side latency for each command, about 100-250 ms from the end of
speech to the first audio. `make stop-local` stops everything.

If that works, open [`docs/lab/README.md`](docs/lab/README.md) and start module 0.

---

## 3. The flow

```
 Phase 0  Foundations          0 Setup ─► 6a Docker ─► 7a Kubernetes basics      (skip 6a/7a if you know them)
 Phase 1  The voice pipeline   1 Streaming turn ─► 2 Streaming ASR ─► 2b Codec, entities, biasing
                               ─► 3 NLU and hybrid ─► 4 TTS and barge-in
 Phase 2  Scale and operate    5 Capacity and machines ─► 5b Go vs Python ─► 6 Observability
                               ─► 7 Kubernetes for voice ─► 7b CI/CD ─► 8 Resilience
 Phase 3  Data and cloud       7c Data, features, MLOps ─► 9 Azure
 Phase 4  The interview        10 Capstone (45-minute mock design interview)
```

**Why this order:**
- **Phase 0 first** if containers or Kubernetes are new to you. Every later
  module uses them, and learning two things at once is slow.
- **Phase 1 is the core of the speech role:** what happens in one turn and
  where every millisecond goes. Everything else builds on these numbers.
- **Phase 2 turns one turn into a fleet:** concurrency, sizing, the knee,
  observability, safe rollouts, failure handling.
- **Phase 3 is what makes it a product:** the improvement loop and the move to Azure.
- **Phase 4 puts it together under interview conditions.**

### Suggested schedule (about 10 weeks, 6-8 hours a week)

| Week | Modules | Milestone you can say out loud |
|---|---|---|
| 1 | 0, 6a | "I can build a small, non-root image and explain PID 1 and signals." |
| 2 | 7a | "I can debug any pod state with get, describe and logs." |
| 3 | 1, 2 | "I know the latency budget of a turn and the tail-padding trade-off." |
| 4 | 2b, 3, 4 | "I measure entity errors, bias per driver, and arbitrate embedded vs cloud vs LLM." |
| 5 | 5, 5b | "I can size a fleet from a measured knee, and I know when Go pays off." |
| 6 | 6 | "I can go from an alert to the slow span in one trace." |
| 7 | 7, 7b | "I roll out without dropping a session and gate releases on WER and latency." |
| 8 | 8, 7c | "My system survives tunnels and outages, and learns from its own traffic." |
| 9 | 9 | "I can map every box to an Azure service and its cost." |
| 10 | 10 | two timed mock interviews, story bank complete |

### Shorter paths

| Your situation | Do these, in this order |
|---|---|
| Interview in **3 days** | 1 → 5 → 7 (read, run the drills) → 10; read the guide's Q&A section twice |
| Interview in **2 weeks** | 0 → 1 → 2 → 5 → 6 → 7 → 7b → 10 |
| Role leans **MLOps / speech data** | 0 → 1 → 2 → 2b → 7b → 7c → 10 |
| Role leans **platform / SRE** | 0 → 6a → 7a → 5 → 6 → 7 → 7b → 8 → 9 → 10 |
| Role leans **embedded + cloud (automotive)** | 0 → 1 → 2 → 2b → 3 (hybrid arbitration) → 4 → 8 → 10 |

---

## 4. How to work through one module

1. **Read** the matching section of the guide doc (10 minutes): the *why*.
2. **Open the module** in `docs/lab/` and read its goal and "why interviewers care".
3. For each exercise: **write your prediction first**, then run the commands.
4. **Compare** with "Expected result". Different absolute numbers are normal
   (your machine differs); a different *shape* (what grows with what, where
   the knee is) is worth investigating.
5. Answer the **self-test** before opening the answers.
6. Do the **interview drill out loud**, in under 60 seconds, then compare with the model answer.
7. Write **one sentence** in your journal (`notes/lab-journal.md`, git-ignored).
   These sentences become your interview stories in module 10.

Rules that make the lab work: predict before you run; change one thing at a
time; measure from the car; break it on purpose; write the sentence.

---

## 5. Three ways to run the system

| Level | Command | Use in modules | Why |
|---|---|---|---|
| Plain processes | `make run-local` / `make stop-local` | 1-5, 2b | fastest feedback, easy to restart one service with new settings |
| Docker Compose | `make up` / `make down` | 0, 6, 6a, 7b, 7c, 8 | the full stack with Prometheus, Grafana, Jaeger, Redis, Kafka |
| Kubernetes (kind) | `make kind-up kind-deploy` | 7a, 7, 7b, 8 | probes, rollouts, KEDA, PDBs, GitOps |
| Azure (AKS) | `deploy/azure/` | 9 | the real cloud, with cost guardrails |

Run only one level at a time: they use the same ports (8080 for the gateway).

Useful URLs with Compose: gateway `ws://localhost:8080/v1/voice`, Grafana
http://localhost:3000, Prometheus http://localhost:9090, Jaeger http://localhost:16686.

---

## 6. Check yourself

| What | Command | Expected |
|---|---|---|
| Code works | `make test-unit` (no models) / `make test` (with models) | all tests pass |
| A deployment answers | `make smoke` | every command recognised and acted on |
| ASR accuracy + latency | `make asr-eval` | WER about 5 %, entity errors 1/8 without biasing |
| Release gate | `python tools/asr_eval.py --realtime --json /tmp/asr.json && python scripts/quality_gate.py --asr /tmp/asr.json` | `quality gate: passed` |
| Module 6a | `make verify-docker` | `### SUMMARY: 0 check(s) failed` |
| Module 7a | `kind create cluster --name learn --config docs/lab/k8s-basics/kind-basics.yaml && make verify-k8s-basics` | 0 failed |
| Module 7b | `REPO_URL=https://github.com/<you>/Speech-Cloud-Service make verify-cicd` | 0 failed |
| Module 7c | `make setup-mlops && make verify-mlops` | 0 failed (about 6 minutes) |
| Module 5b | `make bench-gateways` (needs Go 1.24) | a Python vs Go table like the one in 5b |

The CI pipeline (`.github/workflows/ci.yml`) runs all of these on every push;
the Actions tab of your fork shows the same output as the workbook.

---

## 7. Map of the repository

| Folder | What's inside |
|---|---|
| `vcl/` | the services: `gateway.py`, `asr_server.py`, `nlu_service.py`, `tts_server.py`, plus `codec.py` (Opus), `turn_record.py` (data capture), `session_store.py`, `telemetry.py` |
| `gateway-go/` | the Go gateway (same protocol), stub backends, tests, Dockerfile |
| `proto/` | `voice.proto`: the gRPC contracts between gateway and model servers |
| `clients/` | `virtual_car.py` (one car), `hybrid_arbiter.py` (embedded vs cloud vs LLM), reference audio clips and expected results |
| `loadtest/` | `loadgen.py` (step load, the knee), `locustfile.py` (Azure Load Testing format) |
| `sizing/` | profile models on your machine, size a fleet and choose VM shapes |
| `tools/` | `asr_eval.py` (WER, entities, codec, biasing), noise, network simulation, TTS probe |
| `mlops/` | ingest, mining, labelling, datasets, evaluation, features (module 7c) |
| `scripts/` | model download, smoke test, drills, verification scripts, quality gate, benchmark |
| `deploy/` | Compose, Kubernetes (kind) and Azure (AKS) deployments |
| `ci/` | release thresholds (`quality_gates.json`) |
| `tests/` | unit and integration tests |
| `docs/lab/` | the workbook, with exercise files for Docker, Kubernetes and CI/CD |

---

## 8. When something goes wrong

| Symptom | Likely cause | Fix |
|---|---|---|
| `make test` skips integration tests | models not downloaded | `make models` |
| `address already in use` on 8080 / 50051 | another level is still running | `make stop-local`, `make down`, or `kind delete cluster ...` |
| gateway not reachable right after `docker compose up` | model servers still warming up | `make up` waits for health; otherwise add `--wait` |
| `PermissionError` deleting files under `data/` | containers wrote them as another user | `export LAB_UID=$(id -u) LAB_GID=$(id -g)` before Compose (module 7c) |
| kind nodes `NotReady` | networking starts a few seconds after the cluster | `kubectl wait --for=condition=Ready nodes --all --timeout=180s` |
| pods crash with `ASR_PORT=tcp://...` | Kubernetes service links | already fixed with `enableServiceLinks: false`; module 7 explains it |
| TTS fails after upgrading sherpa-onnx | 2.x dropped the Piper frontend | keep `sherpa-onnx==1.12.40` (module 0) |
| numbers very different from the workbook | different machine, or a noisy shared one | compare shapes and ratios; repeat the run (module 5b shows why) |

Each module's text covers its own failure modes in more detail.

---

## 9. After the workbook

The workbook's README lists what it doesn't cover yet: security and identity
(per-car certificates, mTLS, network policies, secrets), multi-region and
disaster recovery, advanced release engineering, model training, and cost
engineering. Good next projects, and good answers to "what would you do next?"
