# Module 7: Kubernetes for streaming voice

**Goal:** run the system on a real (local) cluster and prove, with drills,
that the seven Kubernetes defaults that break voice systems are fixed.

**Why interviewers care:** "How do you deploy without dropping calls?", "How
does gRPC load balancing work in Kubernetes?", "What do you autoscale on?"
are standard for cloud speech roles, and most candidates answer from blog posts.
You'll answer from drills.

**Before you start:** finish [module 7a](07a-kubernetes-basics.md) if Kubernetes is new to you. Install kind, kubectl and helm (module 0). Docker
Desktop needs at least 8 GB RAM for this module. Stop Level 0 and Compose
(`make stop-local; make down`).

> **What CI verifies:** 7.1, 7.5 and 7.6 run on every push in the `kind-smoke`
> job; 7.3 reproduces a failure CI found. 7.4 (Kubernetes part), 7.7 and 7.8
> were not run in CI; their expected results follow from how Kubernetes works,
> so treat them as predictions to confirm.

---

## 7.1 Create the cluster and deploy

```bash
make kind-up          # 3 nodes: control plane, pool=cpu, pool=speech; loads the image
make kind-deploy      # applies deploy/k8s, waits for rollouts
kubectl get nodes --show-labels | grep -o 'pool=[a-z]*'
kubectl -n voice get pods -o wide
make smoke            # through NodePort 30080 -> localhost:8080
```

**Expected:** asr and tts pods on the `pool=speech` node, gateway, nlu, redis
and prometheus on `pool=cpu`; two `PASS` lines from the smoke test.

**Inspect:**
```bash
kubectl -n voice get pod -l app=asr -o jsonpath='{.items[0].status.qosClass}{"\n"}'   # Guaranteed
kubectl -n voice describe deploy gateway | grep -A3 -i "prestop\|grace"
kubectl -n voice get pdb
```

### Self-test

1. Why does the ASR pod get QoS class `Guaranteed`, and why does that matter?
2. Why is the gateway's `terminationGracePeriodSeconds` 90 but ASR's 30?

<details><summary>Answer</summary>

1. Its CPU and memory requests equal its limits. Guaranteed pods are the last
   to be evicted under node pressure and are never CPU-throttled below their
   request by noisy neighbours, which keeps inference latency predictable.
2. The gateway's preStop hook waits for every car to move away (up to
   `DRAIN_TIMEOUT_S`=60 s) plus the last turn; ASR only has to finish
   in-flight utterances (a few seconds; `ASR_DRAIN_GRACE_S`=20).
</details>

---

## 7.2 Readiness: no traffic to a cold model

**Predict:** during an ASR restart, for how long is the new pod Running but not Ready?

```bash
kubectl -n voice rollout restart deploy/asr
kubectl -n voice get pods -l app=asr -w          # Ctrl-C when both are 1/1
kubectl -n voice get endpoints asr-headless       # only Ready pods are listed
```

**What to notice:** the new pod shows `0/1 Running` for the model load and
warm-up (several seconds), and its IP joins `asr-headless` only when it turns
`1/1`. **Read:** `serve()` in `vcl/asr_server.py`: the gRPC port opens only
after `warm_up()`, which is why a plain TCP readiness probe is honest here.

---

## 7.3 The service-links trap (a real bug from this project)

**Goal:** reproduce the failure CI found, so you can tell the story with confidence.

```bash
kubectl -n voice patch deploy asr --type json \
  -p '[{"op":"remove","path":"/spec/template/spec/enableServiceLinks"}]'
kubectl -n voice get pods -l app=asr -w            # CrashLoopBackOff after a few seconds
kubectl -n voice logs deploy/asr --previous | tail -3
kubectl -n voice run envcheck --rm -it --image=busybox:1.36 --restart=Never -- env | grep '^ASR_'   # what Kubernetes injects into a pod with service links on
kubectl apply -k deploy/k8s                         # restore
```

**Expected result:** `ValueError: invalid literal for int() with base 10:
'tcp://10.96.x.x:50051'`. Kubernetes injects Docker-link style variables for
every Service in the namespace: the Service named `asr` produces `ASR_PORT=tcp://...`,
which overwrites the variable the ASR server reads for its own port.

### Interview drill

> "Tell me about a production issue you debugged."

<details><summary>Model answer (STAR)</summary>

"**Situation:** first deployment of my speech backend to Kubernetes; ASR and
gateway pods crash-looped, while the same image ran fine in Docker Compose.
**Task:** find why only in Kubernetes. **Action:** the logs showed `int()`
failing on `tcp://10.96...:50051`, an address I never set. Kubernetes injects
service-link variables like `ASR_PORT` for every Service, and my service read
`ASR_PORT` for its own port. I set `enableServiceLinks: false` on every pod and
added the cluster smoke test to CI so this class of bug fails the build.
**Result:** green on every push since; lesson: avoid `<SERVICE>_PORT`-style
names, or turn service links off."
</details>

---

## 7.4 gRPC load balancing: L4 vs L7

**Goal:** see why Kubernetes Services don't balance gRPC calls, and fix it.

**Part A: on your laptop, no Kubernetes (verified).** Two ASR replicas, one gateway:

```bash
make stop-local
nohup python -m vcl.asr_server > /tmp/vcl/asr.log 2>&1 &
ASR_PORT=50061 METRICS_PORT=9111 nohup python -m vcl.asr_server > /tmp/vcl/asr2.log 2>&1 &
nohup python -m vcl.tts_server > /tmp/vcl/tts.log 2>&1 &
nohup python -m uvicorn vcl.nlu_service:app --port 8081 > /tmp/vcl/nlu.log 2>&1 &
sleep 15
for policy in pick_first round_robin; do
  pkill -f vcl.gateway; sleep 1
  ASR_TARGET="ipv4:127.0.0.1:50051,127.0.0.1:50061" GRPC_LB_POLICY=$policy \
    nohup python -m vcl.gateway > /tmp/vcl/gateway.log 2>&1 &
  sleep 3
  a0=$(curl -s localhost:9101/metrics | awk '/^asr_audio_seconds_total/{print $2}')
  b0=$(curl -s localhost:9111/metrics | awk '/^asr_audio_seconds_total/{print $2}')
  python loadtest/loadgen.py --steps 6 --step-seconds 25 --csv /tmp/lb.csv | sed -n 2p
  a1=$(curl -s localhost:9101/metrics | awk '/^asr_audio_seconds_total/{print $2}')
  b1=$(curl -s localhost:9111/metrics | awk '/^asr_audio_seconds_total/{print $2}')
  python -c "a=$a1-$a0; b=$b1-$b0; print('$policy: A %.0f s, B %.0f s of audio (%.0f%% / %.0f%%)' % (a, b, 100*a/(a+b), 100*b/(a+b)))"
done
```

**Expected result (reference run):**
```
pick_first: A 95 s, B 0 s of audio (100% / 0%)
round_robin: A 45 s, B 48 s of audio (48% / 52%)
```

**Part B: in the cluster (not run in CI).** Switch the gateway to the normal
ClusterIP Service with `pick_first`, then compare per-pod load in Prometheus
(http://localhost:9090):

```bash
kubectl -n voice scale deploy asr --replicas 3
kubectl -n voice patch configmap voice-config --type merge \
  -p '{"data":{"ASR_TARGET":"asr.voice.svc.cluster.local:50051","GRPC_LB_POLICY":"pick_first"}}'
kubectl -n voice rollout restart deploy/gateway && kubectl -n voice rollout status deploy/gateway
python loadtest/loadgen.py --steps 8 --step-seconds 90 --csv /tmp/k.csv
# Prometheus query:  sum by (pod) (increase(asr_audio_seconds_total[2m]))
kubectl apply -k deploy/k8s && kubectl -n voice rollout restart deploy/gateway   # restore
```

**Predict, then check:** with 2 gateway pods and 3 ASR pods, at most 2 ASR
pods get traffic (one long-lived HTTP/2 connection per gateway pod, each
pinned by kube-proxy to one backend), and the third sits idle. With the
headless Service and `round_robin`, all three share the load.

### Self-test

1. Why does this problem hit gRPC but not plain HTTP/1.1 REST?
2. Name three fixes and one trade-off of each.

<details><summary>Answer</summary>

1. kube-proxy balances *connections*. HTTP/1.1 clients open many short or
   pooled connections, which spread naturally; gRPC multiplexes every call
   over one long-lived HTTP/2 connection, so one connection = one backend for
   all calls.
2. (a) Headless Service + client-side `round_robin`: simple, no extra hops; the
   client must re-resolve DNS to see new pods (gRPC does on reconnect; set
   `max_connection_age` on servers to force refresh). (b) An L7 proxy (Envoy):
   per-request balancing, retries, outlier detection; one more hop and component
   to run. (c) A service mesh (Linkerd, Istio): transparent, adds mTLS too;
   operational weight and sidecar or ambient overhead.
</details>

---

## 7.5 Rolling update under load (verified in CI)

**Goal:** deploy a new gateway version while cars are talking, with zero lost turns.

```bash
CARS=6 SECS=90 ./scripts/drill_rollout.sh
```

**Expected result (CI reference run):**
```
>> rollout restart deploy/gateway while 6 cars are talking
...
RESULT ok_turns=157 lost_or_failed=0 busy_retried=8 clean_reconnects=8 p95_ms=67
```

**Read the mechanics** in `deploy/k8s/20-gateway-nlu.yaml` and `vcl/gateway.py`:

1. Kubernetes starts a new pod first (`maxSurge: 1, maxUnavailable: 0`).
2. On the old pod, `preStop` calls `POST /admin/drain`:
   readiness turns 503 (no new cars), idle cars get `goaway` (close 1012) and
   reconnect, cars mid-turn finish the turn and then get `goaway`.
3. When no sessions are left, `preStop` returns, SIGTERM follows, the pod exits.

**What the 8 `busy_retried` are:** cars that reconnected in the ~2 s before
the readiness probe removed the draining pod from the Service; they were told
`busy`, retried with backoff, and landed on a healthy pod.

### Break it

Remove the `lifecycle:` block from the gateway Deployment
(`kubectl -n voice edit deploy gateway`), rerun the drill, and compare
`lost_or_failed`. Restore with `kubectl apply -k deploy/k8s`.

### Self-test

1. Why `maxUnavailable: 0`?
2. What would shrink the 8 busy retries further?

<details><summary>Answer</summary>

1. So capacity never drops below the current replica count during a rollout;
   the old pod only drains after its replacement is Ready.
2. A shorter readiness period, or having the drain endpoint wait one
   readiness period before sending `goaway`, so the Service stops routing new
   connections first. An L7 ingress that understands draining also helps.
</details>

---

## 7.6 Autoscaling on active streams with KEDA (verified in CI)

```bash
make kind-keda                      # installs KEDA with helm + the ScaledObjects
./scripts/drill_keda.sh             # lowers the ASR threshold to 1 stream/pod and applies load
kubectl -n voice get scaledobject,hpa
```

**Expected result (CI reference run):**
```
t=5s asr replicas=2
t=15s asr replicas=4  hpa: keda-hpa-asr=2 ...
t=30s asr replicas=6  hpa: keda-hpa-asr=2 ...
RESULT max_asr_replicas=6
```

Then watch the scale-in after the drill ends: `kubectl -n voice get deploy asr -w`.
It takes `cooldownPeriod` (120 s) after the metric drops.

**Read:** `deploy/k8s/keda/scaledobjects.yaml`. Three scalers, three
different business metrics: ASR on `sum(asr_active_streams)`, gateway on open
sessions, TTS on queue-wait p95.

### Self-test

1. Why not the HPA's built-in CPU target?
2. Why scale in slowly but out quickly?
3. In a real cluster the new ASR pods might stay Pending. Why, and what helps?

<details><summary>Answer</summary>

1. An ASR pod can hit its stream limit at moderate CPU (and batching makes CPU
   a poor proxy for streams); the business metric is what the admission limit
   and the latency knee are expressed in.
2. Scale-in destroys warm capacity and drains connections; flapping costs more
   than a few minutes of spare pods. Scale-out protects the SLO.
3. No free node: the cluster autoscaler (or Karpenter) must add a node, which
   for GPU nodes takes minutes. Fixes: warm headroom with low-priority
   placeholder pods, scheduled pre-scaling before commute peaks, node images
   with models pre-loaded.
</details>

---

## 7.7 Disruption budgets and a single-node pool (prediction, not run in CI)

```bash
kubectl -n voice get pods -l app=asr -o wide            # both on the speech node
kubectl drain voice-lab-worker2 --ignore-daemonsets --delete-emptydir-data --timeout=60s
kubectl -n voice get pods -l app=asr
kubectl uncordon voice-lab-worker2
```

**Predict:** the drain evicts one ASR pod, but its replacement can't schedule
(the only `pool=speech` node is the one being drained), so the PDB
(`minAvailable: 1`) blocks evicting the second, and the drain times out.

**Lesson:** the PDB did its job (one ASR pod kept serving), but a node pool
with one node is a single point of failure. Production: at least two nodes per
pool, spread across zones, with `topologySpreadConstraints` on the zone.

---

## 7.8 Graceful vs crash (prediction, not run in CI)

Run load (`python loadtest/loadgen.py --steps 6 --step-seconds 60 --csv /tmp/c.csv`) and, in another terminal:

```bash
kubectl -n voice delete pod -l app=asr --wait=false                      # graceful: SIGTERM, drain
# ... later, same again but as a crash:
kubectl -n voice delete pod -l app=asr --grace-period=0 --force
```

**Predict:** graceful deletion lets in-flight utterances finish (the ASR
server stops accepting and waits up to `ASR_DRAIN_GRACE_S`), so lost turns are
near zero; the forced kill fails every in-flight turn with `asr_unavailable`
and the car falls back on-device.

**Finish:** `make kind-down` when you're done. Journal sentence, for example:
*"Readiness after warm-up, drain before SIGTERM, L7 balancing for gRPC, scale
on streams, no service links, two nodes per pool. Each one has a drill."*
