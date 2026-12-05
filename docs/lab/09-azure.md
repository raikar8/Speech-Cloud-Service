# Module 9: Moving to Azure

**Goal:** name the Azure service for every lab component, run the same
manifests on AKS within the free credit, and make a reasoned build-vs-buy call
with real prices.

**Why interviewers care:** many automotive teams run on Azure, so expect
"how would you build this on Azure?" and "would you use Azure Speech or
host your own models?". Answer with a mapping and a cost model, not a product list.

> **Not run in the reference environment.** These steps need an Azure
> subscription. Everything they deploy is the same image and manifests that
> CI verifies on kind; the Azure-specific overlay (`deploy/azure/`) is rendered
> and schema-checked in CI. Expect to fix small things on first run: that's
> part of the exercise.

---

## 9.1 Map the system (from memory first)

Fill the right column without looking, then check.

| Lab component | Azure service |
|---|---|
| kind cluster | |
| node labels `pool=cpu` / `pool=speech` | |
| `docker build` + `kind load` | |
| `hostPath` models | |
| NodePort WebSocket gateway | |
| Redis container | |
| Prometheus + Grafana | |
| Jaeger | |
| stdout JSON logs | |
| KEDA via Helm | |
| Locust | |
| async voice-data pipeline (Kafka) | |
| self-hosted ASR/TTS | |
| self-hosted cascade, all in one | |
| Ollama | |

<details><summary>Answer</summary>

| Lab component | Azure service |
|---|---|
| kind cluster | AKS (Free tier for learning; Standard tier adds the API-server uptime SLA) |
| node labels | AKS node pools (`az aks nodepool add --labels pool=speech`) |
| build + load | Azure Container Registry (`az acr build`), attached to AKS |
| hostPath models | Azure Files PVC (`azurefile-csi`), or models baked into node images / pre-pulled by a DaemonSet for fast cold starts |
| NodePort gateway | Application Gateway for Containers (WebSocket and gRPC via the Gateway API) or an L4 Azure Load Balancer |
| Redis | Azure Managed Redis (Azure Cache for Redis is being retired) |
| Prometheus + Grafana | Azure Monitor managed service for Prometheus + Azure Managed Grafana |
| Jaeger | Application Insights via OpenTelemetry |
| logs | Container insights → Log Analytics |
| KEDA | AKS KEDA add-on (`--enable-keda`) |
| Locust | Azure Load Testing (runs JMeter or Locust scripts) |
| Kafka | Event Hubs Kafka endpoint (Standard tier and above) |
| ASR/TTS | Azure AI Speech (streaming speech to text, neural TTS) |
| all-in-one cascade | Voice Live API (speech to speech for voice agents) |
| Ollama | Azure OpenAI in Microsoft Foundry |
</details>

---

## 9.2 Set cost guardrails before creating anything

1. Create the free account (new accounts get a time-limited credit; check the
   current offer on the Azure free account page).
2. In the portal: **Cost Management → Budgets → Add**. Set a small monthly
   budget (for example the credit amount) with email alerts at 50%, 80% and 100%.
3. Decide your teardown habit now: every lab session ends with
   `az group delete -n voice-lab-rg --yes --no-wait`.

**Check:** you received the budget confirmation email.

### Self-test

AKS Free tier doesn't charge for the control plane. Name four things in this
lab that still cost money on AKS.

<details><summary>Answer</summary>

The VMs in the node pools (the main cost), the public load balancer and its IP,
managed disks and the Azure Files share, Log Analytics ingestion if monitoring
is enabled, and the container registry.
</details>

---

## 9.3 Deploy the lab to AKS

Follow `deploy/azure/README.md` section 2. The checkpoints:

| Step | Command | Check |
|---|---|---|
| cluster | `az aks get-credentials ...` | `kubectl get nodes --show-labels` shows `pool=cpu` and `pool=speech` |
| image | `az acr build -r $ACR -t speech-cloud-service:v1 .` | the build log ends with the image digest |
| manifests | `kubectl apply -k deploy/azure` | `kubectl -n voice get pvc models` is `Bound` |
| models | `kubectl -n voice cp models/. models-loader:/models` | `kubectl -n voice exec models-loader -- ls /models` lists three model folders |
| rollout | `kubectl -n voice rollout restart deploy/asr deploy/tts` | all pods `1/1` |
| smoke | `kubectl -n voice get svc gateway` → EXTERNAL-IP | `python scripts/smoke_test.py --url ws://<EXTERNAL-IP>:8080/v1/voice` prints two `PASS` |

Then rerun two drills against the real cluster:

```bash
URL=ws://<EXTERNAL-IP>:8080/v1/voice CARS=6 SECS=90 ./scripts/drill_rollout.sh
URL=ws://<EXTERNAL-IP>:8080/v1/voice ./scripts/drill_keda.sh     # KEDA add-on, in-cluster Prometheus
```

**Compare with kind:** note `eos_to_first_audio_ms` from your laptop to Azure.
The difference from the kind numbers is your real network round trip (module 8.1).

**Teardown:** `az group delete -n $RG --yes --no-wait`.

---

## 9.4 Load test from the cloud with Azure Load Testing

1. Create an Azure Load Testing resource (portal).
2. New test → upload script → **Locust** → upload `loadtest/locustfile.py`
   plus the eight WAV files and `transcripts.json` from `clients/audio/` as
   additional files.
3. Environment variables: `GATEWAY_HOST=ws://<EXTERNAL-IP>:8080` and
   `AUDIO_DIR=.` (uploaded files sit next to the script).
4. Load: start with 16 users, 2 per second spawn rate, 5 minutes.
5. Read the `eos_to_first_audio` request type's p95 and failure rate, and
   compare with your laptop runs.

### Self-test

Why might the cloud-generated load show *lower* latency than your laptop's
load test against the same cluster?

<details><summary>Answer</summary>

The test engines run in an Azure region, close to the cluster, so the network
round trip is smaller than from your laptop; and they don't share CPU with the
system under test. To measure what cars experience, generate load from where
the cars are (different regions, cellular-like conditions), not only from next door.
</details>

---

## 9.5 Build vs buy: a cost model with real prices

**Goal:** a one-page comparison you could show a manager.

1. Take the fleet from module 5.5: 300,000 driving cars at peak, 6 turns per
   hour, 3 s of speech per turn.
2. **Self-hosted ASR:** from 5.5, 177 one-core ASR pods ≈ 177 vCPUs at peak.
   Look up the hourly price of your chosen VM family in your region on the
   Azure pricing page. Peak-hour cost = nodes × price. Then estimate a day:
   traffic isn't peak all day, so autoscaling matters (assume an average of
   40% of peak, or use a daily traffic curve if you have one).
3. **Managed ASR:** audio hours per peak hour = 500 turns/s × 3 s × 3600 /
   3600 = 1,500 audio hours per hour. Look up Azure AI Speech real-time
   speech-to-text per-hour pricing (and any commitment-tier discounts).
4. Compare cost per 1,000 turns, then list what the numbers leave out.

| | Self-hosted | Azure AI Speech |
|---|---|---|
| Cost per 1,000 turns (your numbers) | | |
| Languages and accents out of the box | | |
| Latency control (placement, batching, endpointing) | | |
| Customization (vocabulary, domain) | | |
| Operations team needed | | |
| Data residency and privacy | | |
| Same model on the head unit (offline parity) | | |

<details><summary>What a strong conclusion looks like</summary>

"Managed speech wins on time to market, language coverage and operations;
self-hosting wins at fleet scale on cost per turn, latency control and offline
parity with the head unit's model. A common path is to launch on managed
services for many languages, then move the highest-volume languages and the
vehicle-command domain in-house once volume justifies a team, keeping the
managed service as an overflow and fallback tier behind the same `Asr` contract."
</details>

---

## 9.6 Stretch: an Azure AI Speech adapter behind the same contract

**Goal:** prove the contract is the architecture: swap ASR vendors without
touching the gateway.

Write `vcl/azure_asr_adapter.py`: a gRPC server implementing
`voice.Asr/Recognize` (same `.proto`) that forwards audio to Azure AI Speech.
Outline (check every call against the current Speech SDK documentation):

1. `pip install azure-cognitiveservices-speech`; create a Speech resource
   (the free F0 tier includes a monthly allowance of real-time transcription).
2. Per `Recognize` call: create a `PushAudioInputStream` with a 16 kHz, 16-bit,
   mono format, a `SpeechRecognizer` on it, and connect the `recognizing`
   (→ PARTIAL) and `recognized` (→ FINAL) events to an `asyncio.Queue` with
   `loop.call_soon_threadsafe` (the SDK calls back on its own threads; the
   same pattern as `Slot.emit` in `vcl/asr_server.py`).
3. Write each `AudioChunk.pcm16` to the push stream; on `end_of_speech`, close it.
4. Run it on port 50051 instead of `vcl.asr_server`, then run `make car` and
   `python tools/asr_eval.py --realtime`. Compare WER and final latency with
   the self-hosted model.

### Interview drill

> "Would you use Azure AI Speech or host your own ASR for a car fleet?"

<details><summary>Model answer</summary>

"I'd decide per tier with a cost model and a quality test, not by preference.
My service talks to ASR through one streaming gRPC contract, so either can sit
behind it. Managed Speech gets every language and accent on day one with no
ops; self-hosting at 300,000 cars means about 1,500 concurrent streams at
peak, and at that volume cost per turn, latency control and running the same
model on the head unit usually favour our own models for the core languages.
So: start managed, measure, move high-volume languages in-house, and keep the
managed service as overflow and fallback."
</details>

**Finish:** confirm the resource group is deleted (`az group list -o table`).
Journal sentence, for example: *"Same contracts, same manifests; Azure changes
the building blocks and the bill, and the build-vs-buy call is a per-tier
cost and quality decision."*
