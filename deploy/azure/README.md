# Level 3: the same system on Azure (AKS)

Everything you ran locally maps one-to-one onto Azure. Do Levels 0-2 first,
for free, then use this page. **Cost warning:** AKS Free tier means no charge
for the control plane, but the VMs, load balancer, storage and logs are billed.
Delete the resource group when you finish each session.

## 1. Local -> Azure mapping

| In the lab | On Azure | Why it matters in interviews |
|---|---|---|
| kind cluster | **AKS** (Free tier for learning, Standard tier = API-server SLA for production) | node pools, zones, upgrades |
| `pool: cpu` / `pool: speech` node labels | **AKS node pools** (`az aks nodepool add --labels ...`), GPU pools for big models | right VM family per tier |
| `docker build` + `kind load` | **Azure Container Registry** (`az acr build`) | supply chain, image pull time |
| hostPath `/models` | **Azure Files PVC** (simple) or a node-local cache warmed by a DaemonSet (fast cold start) | cold-start time |
| NodePort gateway | **Application Gateway for Containers** (WebSocket + gRPC via Gateway API) or an L4 Azure Load Balancer | long-lived connections, idle timeouts |
| Redis container | **Azure Managed Redis** (Azure Cache for Redis is being retired) | session context outside pods |
| in-cluster Prometheus | **Azure Monitor managed service for Prometheus** + **Azure Managed Grafana** | SLO dashboards, alerts |
| Jaeger (OTLP) | **Application Insights** via OpenTelemetry (or Datadog) | per-turn traces |
| stdout JSON logs | **Container insights -> Log Analytics** (or Datadog Logs) | redaction, retention, cost |
| KEDA via Helm | **AKS KEDA add-on** (`--enable-keda`) | scale on streams, not CPU |
| Locust locally | **Azure Load Testing** (runs JMeter or Locust scripts) | load from cloud regions |
| Kafka (not in lab) | **Event Hubs** Kafka endpoint | voice-data pipeline off the hot path |
| self-hosted ASR/TTS | **Azure AI Speech** (streaming STT/TTS) or **Voice Live** (speech-to-speech) | build vs buy |
| Ollama | **Azure OpenAI** (Foundry) | managed LLM, quotas |

## 2. Minimal deployment (Azure CLI, from WSL)

```bash
RG=voice-lab-rg; LOC=centralindia; ACR=voicelab$RANDOM; AKS=voice-lab
az group create -n $RG -l $LOC
az acr create -g $RG -n $ACR --sku Basic

# Free-tier control plane; KEDA and Managed Prometheus as managed add-ons.
# Pick VM sizes with sizing/capacity_calculator.py (CPU-bound models -> compute-optimized).
az aks create -g $RG -n $AKS --tier free \
  --node-count 2 --node-vm-size Standard_D2s_v5 --nodepool-labels pool=cpu \
  --enable-keda --enable-azure-monitor-metrics \
  --attach-acr $ACR --generate-ssh-keys
az aks nodepool add -g $RG --cluster-name $AKS -n speech \
  --node-count 1 --node-vm-size Standard_F4s_v2 --labels pool=speech
az aks get-credentials -g $RG -n $AKS

az acr build -r $ACR -t speech-cloud-service:v1 .
```

Then apply the overlay in this folder (image from ACR, models from Azure Files):

```bash
sed -i "s|<ACR>|$ACR|" deploy/azure/kustomization.yaml
kubectl apply -k deploy/azure
# copy models into the share once (simplest: a pod that mounts the PVC, then kubectl cp)
kubectl apply -f deploy/azure/models-loader.yaml
kubectl -n voice cp models/. models-loader:/models
kubectl -n voice delete pod models-loader
kubectl -n voice rollout restart deploy/asr deploy/tts
```

The KEDA ScaledObjects in `deploy/k8s/keda/` work unchanged against the
in-cluster Prometheus. To scale from **Managed Prometheus** instead, point
the trigger at your Azure Monitor workspace query endpoint and authenticate
KEDA with workload identity (see the AKS KEDA + Managed Prometheus docs).

**Tear down:** `az group delete -n $RG --yes --no-wait`

## 3. What changes in production (talk about these, don't build them for the lab)

- **Zones:** spread node pools across 3 availability zones; topology spread on `topology.kubernetes.io/zone`.
- **Ingress:** Application Gateway for Containers or an L4 load balancer; set idle timeouts above the car's keepalive interval; mTLS with per-car device certificates (or IoT Hub device identity).
- **GPU pool** for larger ASR/LLM models; NVIDIA GPU Operator; MIG / time-slicing to share big GPUs.
- **Model artifacts** baked into node images or pre-pulled by a DaemonSet, so scale-out isn't waiting on a multi-GB download.
- **Regions:** one stack per data-residency region; cars pinned by geography.
- **Managed speech as a fallback tier:** if self-hosted ASR is saturated, route overflow to Azure AI Speech instead of rejecting.
