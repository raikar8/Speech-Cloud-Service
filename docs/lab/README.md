# Speech Cloud Service: interview lab workbook

Seventeen modules that take you from "I know the boxes" to "I built it, broke it,
measured it and can defend every decision". Every exercise runs on a laptop
for free; module 9 moves the same system to Azure.

Not sure where to begin? [INSTRUCTIONS.md](../../INSTRUCTIONS.md) at the repo
root has the flow, a 10-week schedule and shorter paths.

## How each exercise works

Every exercise has the same parts. Do them in order; don't skip the prediction.

| Part | What you do |
|---|---|
| **Goal** | the one thing you will be able to explain afterwards |
| **Why interviewers care** | the question this prepares you for |
| **Predict** | write down what you expect *before* running anything |
| **Steps** | exact commands, copy-paste ready |
| **Expected result** | what a reference run produced (numbers will differ on your machine) |
| **Check** | how you know you're done |
| **Self-test** | questions; answers are folded under "Answer" |
| **Interview drill** | say the answer out loud in under 60 seconds, then compare with the model answer |
| **Stretch** | optional, harder |

Keep a notebook (`notes/lab-journal.md`, git-ignored is fine) with your
predictions, your measured numbers and one sentence of insight per exercise.
Those sentences become your interview stories.

## Modules

| # | Module | You will be able to explain | Time |
|---|---|---|---|
| 0 | [Setup](00-setup.md) | how the lab is wired; prove it works with `make test` | 1-2 h |
| 1 | [One streaming turn](01-streaming-turn.md) | the protocol, the latency budget, where every millisecond goes | 2 h |
| 2 | [Streaming ASR internals](02-streaming-asr.md) | partials, endpointing, tail padding, accuracy vs latency, batching | 3 h |
| 2b | [Codec, entities and contextual biasing](02b-codec-entities-biasing.md) | Opus uplink (11-15x less data), codec damage in noise, entity error rate, per-driver hotword biasing | 3 h |
| 3 | [NLU, dialog state, hybrid arbitration](03-nlu-dialog-hybrid.md) | rules vs LLM, context in Redis, embedded vs cloud decisions, LLM guardrails | 3 h |
| 4 | [Streaming TTS and barge-in](04-tts-bargein.md) | time to first audio, clause streaming, caching, barge-in, turn ids | 2 h |
| 5 | [Capacity and choosing machines](05-capacity-machines.md) | Little's law, the knee, admission control, profiling, VM selection | 4 h |
| 5b | [Go vs Python for the gateway, measured](05b-go-vs-python-gateway.md) | a fair benchmark: memory per connection, CPU per turn, tail latency, turns per core, image size | 3 h |
| 6 | [Observability](06-observability.md) | metrics, traces, logs, SLOs, PII, Datadog vs Azure Monitor | 3 h |
| 6a | [Docker for speech services](06a-docker.md) | layers and cache, base images, PID 1 and signals, limits, networks, volumes, digests, scanning | 4-5 h |
| 7a | [Kubernetes basics on your laptop](07a-kubernetes-basics.md) | Pods, Deployments, Services, config, probes, rollouts, resources, scheduling, storage, HPA, Kustomize, Helm, debugging | 8-12 h |
| 7 | [Kubernetes for streaming voice](07-kubernetes.md) | probes, drain, gRPC balancing, KEDA, PDBs, service links | 4-5 h |
| 7b | [CI/CD for a speech platform](07b-cicd.md) | build once, digests, WER and latency quality gates, GitOps, canary, OIDC deploys to AKS, supply chain, model releases | 5-6 h |
| 7c | [Data, features and MLOps](07c-data-features-mlops.md) | turn records vs consented audio, Kafka to Parquet, mining implicit failures, labelling, versioned datasets, MLflow lineage, feature skew, biasing loop, deletion | 5-6 h |
| 8 | [Resilience drills](08-resilience.md) | cellular networks, tunnels, outages, reconnect storms | 3 h |
| 9 | [Moving to Azure](09-azure.md) | the Azure equivalent of every piece, cost, build vs buy | 3-6 h |
| 10 | [Interview capstone](10-interview-capstone.md) | a 45-minute system-design interview, end to end | 3 h |

Suggested pace: two modules a week, in order, for about ten weeks. Modules
0-6a need only Python and Docker; 7a, 7 and 7b need kind; 7b needs a GitHub
fork of the lab; 9 needs an Azure account. If containers and Kubernetes are
new to you, do 6a and 7a first, right after module 0.

Modules 2b, 5b, 6a, 7a, 7b and 7c are checked on every push by CI (integration
tests and the `go-gateway`, `docker-basics`, `k8s-basics`, `cicd-drills` and
`mlops` jobs), so their expected results stay true.

## Progress

- [ ] 0 Setup
- [ ] 1 One streaming turn
- [ ] 2 Streaming ASR internals
- [ ] 2b Codec, entities, biasing
- [ ] 3 NLU, dialog state, hybrid arbitration
- [ ] 4 Streaming TTS and barge-in
- [ ] 5 Capacity and choosing machines
- [ ] 5b Go vs Python gateway
- [ ] 6 Observability
- [ ] 6a Docker
- [ ] 7a Kubernetes basics
- [ ] 7 Kubernetes for streaming voice
- [ ] 7b CI/CD
- [ ] 7c Data, features and MLOps
- [ ] 8 Resilience drills
- [ ] 9 Azure
- [ ] 10 Capstone

## What this workbook does not cover yet

An architect review of the lab, so you know where the edges are (each is a
good "what would you add?" answer in an interview, and a candidate future module):

- **Security and identity in depth:** mTLS between services, per-vehicle
  device certificates and token exchange, NetworkPolicies, secrets in Key
  Vault via CSI, workload identity on AKS. (7b covers CI identity with OIDC and image scanning.)
- **Multi-region and disaster recovery:** active-active regions, routing cars
  to the nearest healthy region, session-state replication, regional failover drills.
- **Advanced release engineering:** service mesh or Gateway API weighted
  routing, Argo Rollouts analysis, shadow traffic for models (7b explains
  them; the lab drills only the replica-ratio canary).
- **Training:** 7c builds the data loop up to evaluation and features; fine-tuning
  an ASR model on the curated data (and an offline teacher model for pre-labels)
  needs GPU time and is not part of the free lab.
- **Cost engineering:** spot node pools for batch work, reserved capacity,
  cost per 1,000 turns per region.

## Rules of the lab

1. **Predict before you run.** A wrong prediction is the most valuable result you can get.
2. **Change one thing at a time.** Every experiment below varies exactly one setting.
3. **Measure from the car.** Server-side numbers hide network and endpointing time (module 2 proves it).
4. **Break it on purpose.** If you can't make a safeguard fail, you don't understand it.
5. **Write the sentence.** End each exercise with one sentence you'd say in an interview.

## Reference numbers

Numbers quoted as "reference run" come from a 2-vCPU Linux cloud VM with no
GPU, and from GitHub Actions runners for the Compose and kind drills. Your
laptop will be faster or slower; the *shape* of each result (where the knee
is, what grows with what) is what transfers.
