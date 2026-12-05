# Module 7a: Kubernetes basics on your laptop

**Goal:** learn the core Kubernetes objects by doing, on a free 3-node cluster
on your laptop, so that module 7 (Kubernetes for streaming voice) feels like
applying what you know rather than learning two things at once.

**Why interviewers care:** cloud speech roles assume you can deploy, debug and
scale services on Kubernetes. They test it with "what happens when..."
questions: a probe fails, a node is drained, memory runs out, a rollout goes bad.

**Time:** 8-12 hours, across about two weeks of evenings. One section per evening.

> **Verified on every push.** `scripts/verify_k8s_basics.sh` runs every
> exercise below on a 3-node kind cluster (Kubernetes v1.35) in CI and checks
> the outcome (31 checks). All expected results are from those runs. You can
> run the same script yourself at the end, to compare with your own results.

## Setup

Needs Docker, kind, kubectl and helm (module 0.1).

```bash
cd ~/Speech-Cloud-Service
kind create cluster --name learn --config docs/lab/k8s-basics/kind-basics.yaml
kubectl wait --for=condition=Ready nodes --all --timeout=180s
cd docs/lab/k8s-basics          # the YAML files for this module
```

Optional but recommended: [k9s](https://k9scli.io/) in a second terminal to
*watch* everything you do. Tear down any time with `kind delete cluster --name learn`.

**Habits for the whole module**
- Before every `apply`, say out loud what you expect to see.
- Keep `kubectl get pods -w` running in a second terminal.
- When something isn't right: `get` → `describe` (read the Events at the bottom) → `logs` → `exec`.

---

## 7a.1 The cluster

```bash
kubectl get nodes -o wide
```

**Expected:** three nodes, `learn-control-plane`, `learn-worker`, `learn-worker2`.
Right after creation the workers may show `NotReady` for a few seconds while
the network plugin starts; that's why setup waits for `Ready`.

**Self-test:** why do your app pods never land on `learn-control-plane`?

<details><summary>Answer</summary>

The control-plane node carries a `NoSchedule` taint
(`kubectl describe node learn-control-plane | grep Taints`). Ordinary pods
don't tolerate it, so they go to the workers. You'll use the same mechanism
yourself in 7a.8.
</details>

---

## 7a.2 Deployments and self-healing

**Predict:** you delete one of three pods. What happens, and how fast?

```bash
kubectl create deployment web --image=nginx:1.27 --replicas=3
kubectl rollout status deploy/web
kubectl get pods -l app=web -o wide
kubectl delete pod <one-of-the-pod-names> --wait=false
kubectl get pods -l app=web
```

**Expected (CI run):**
```
NAME                   READY   STATUS              RESTARTS   AGE
web-5974c5bb9c-2lmvq   0/1     ContainerCreating   0          3s
web-5974c5bb9c-6xvc6   1/1     Terminating         0          12s
web-5974c5bb9c-tkcvj   1/1     Running             0          12s
web-5974c5bb9c-tthx9   1/1     Running             0          12s
```

A replacement is created *before* the old pod has finished terminating. Then scale:

```bash
kubectl scale deploy/web --replicas=5 && kubectl get pods -l app=web
kubectl scale deploy/web --replicas=3
```

### Self-test

1. Who created the replacement pod: the Deployment, the ReplicaSet or the kubelet?
2. What is "desired state", and where is it stored?

<details><summary>Answer</summary>

1. The ReplicaSet controller (owned by the Deployment) saw 2 pods where 3 were
   desired and created one; the scheduler placed it; the kubelet on that node
   started it. Check with `kubectl get rs` and `kubectl describe pod` (Controlled By).
2. What you declared (`replicas: 3`, the pod template), stored in etcd via
   the API server. Controllers keep comparing actual to desired state and act
   on the difference. That loop is the core idea of Kubernetes.
</details>

---

## 7a.3 Services and DNS

**Predict:** a Service named `web` and a *headless* Service `web-headless`
select the same three pods. What does DNS return for each?

```bash
kubectl expose deployment web --port=80
kubectl run tmp --rm -it --image=busybox:1.36 --restart=Never -- wget -qO- http://web | grep title
kubectl apply -f - <<'EOF'
apiVersion: v1
kind: Service
metadata: {name: web-headless}
spec:
  clusterIP: None
  selector: {app: web}
  ports: [{port: 80}]
EOF
kubectl run tmp --rm -it --image=busybox:1.36 --restart=Never -- nslookup web
kubectl run tmp --rm -it --image=busybox:1.36 --restart=Never -- nslookup web-headless
```

**Expected (CI run):**
```
<title>Welcome to nginx!</title>
nslookup web            -> Address: 10.96.99.229                 (one virtual IP)
nslookup web-headless   -> Address: 10.244.2.3
                           Address: 10.244.1.3
                           Address: 10.244.1.4                   (every pod IP)
```

Now reach it from your laptop through a NodePort (the cluster config maps
node port 30081 to localhost:8081):

```bash
kubectl expose deployment web --name=web-np --type=NodePort --port=80
kubectl patch svc web-np -p '{"spec":{"ports":[{"port":80,"nodePort":30081}]}}'
curl -s localhost:8081 | grep title
```

### Self-test

1. When would you use a headless Service?
2. ClusterIP, NodePort, LoadBalancer: who uses each?

<details><summary>Answer</summary>

1. When the *client* should see every pod and choose: gRPC client-side load
   balancing (module 7.4), StatefulSets where each pod has an identity, peer
   discovery. The voice lab's gateway uses `asr-headless` for exactly this.
2. ClusterIP: other pods inside the cluster. NodePort: reach a service on
   every node's IP at a fixed port (labs, or behind your own load balancer).
   LoadBalancer: the cloud provider creates an external load balancer (on AKS,
   an Azure Load Balancer); this is how cars would reach the gateway.
</details>

---

## 7a.4 ConfigMaps and Secrets

**Predict:** a pod reads the same ConfigMap value as an environment variable
*and* as a mounted file. You change the ConfigMap. What does the pod see?

```bash
kubectl create configmap greeting --from-literal=GREETING=hello
kubectl apply -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata: {name: cfg-demo}
spec:
  containers:
    - name: c
      image: busybox:1.36
      command: ["sh", "-c", "while true; do echo \"env=$GREETING file=$(cat /cfg/GREETING)\"; sleep 3; done"]
      envFrom: [{configMapRef: {name: greeting}}]
      volumeMounts: [{name: cfg, mountPath: /cfg}]
  volumes: [{name: cfg, configMap: {name: greeting}}]
EOF
kubectl logs cfg-demo --tail=1
kubectl create configmap greeting --from-literal=GREETING=namaste --dry-run=client -o yaml | kubectl apply -f -
kubectl logs -f cfg-demo          # watch; Ctrl-C when it changes
```

**Expected (CI runs):** `env=hello file=hello`, and after **65-86 s**
`env=hello file=namaste`. Mounted files follow the ConfigMap after the
kubelet's next sync; environment variables are fixed at container start.

Then Secrets:

```bash
kubectl create secret generic db --from-literal=password=s3cret
kubectl get secret db -o jsonpath='{.data.password}'; echo          # czNjcmV0
kubectl get secret db -o jsonpath='{.data.password}' | base64 -d; echo
```

### Self-test

1. You changed a setting the app reads from an env var. How do you apply it?
2. "Secrets are encrypted", true or false?

<details><summary>Answer</summary>

1. Restart the pods: `kubectl rollout restart deploy/<name>`. Many teams put a
   hash of the config in a pod annotation so any config change triggers a
   rollout automatically (kustomize's `configMapGenerator` does this).
2. False by default: a Secret is base64, which anyone with read access to it
   can decode. Protect them with RBAC, encryption at rest for etcd, and on
   Azure, Key Vault via the Secrets Store CSI driver.
</details>

---

## 7a.5 Write YAML without memorizing it

```bash
kubectl create deployment draft --image=nginx:1.27 --dry-run=client -o yaml > draft.yaml
kubectl explain deployment.spec.strategy.rollingUpdate.maxSurge
kubectl explain pod.spec.containers.readinessProbe --recursive | head -30
```

**Expected:** a complete Deployment skeleton (nothing is created on the
cluster), and the official field documentation in your terminal.

**Rule for the rest of the module:** start every new manifest from a
`--dry-run=client -o yaml` skeleton, look fields up with `kubectl explain`,
and *type* the additions yourself. Muscle memory is the goal.

---

## 7a.6 Probes: readiness and liveness

**Predict:** `probes.yaml` runs nginx with a readiness probe on `/ready`,
a path nginx doesn't serve. What will `get pods` show, and will the Service send traffic?

```bash
kubectl apply -f probes.yaml
sleep 20
kubectl get pods -l app=probed
kubectl get endpointslices -l kubernetes.io/service-name=probed -o yaml | grep -E "ip|ready:"
kubectl describe pod -l app=probed | grep "Readiness probe failed"
```

**Expected (CI run):**
```
NAME                      READY   STATUS    RESTARTS   AGE
probed-67c746b954-2b6dg   0/1     Running   0          20s
probed-67c746b954-r7dxk   0/1     Running   0          20s
endpoints: 10.244.1.6 ready=false, 10.244.2.10 ready=false
Readiness probe failed: HTTP probe failed with statuscode: 404
```

The pods run, but the Service routes to neither. (Older guides use
`kubectl get endpoints`; since Kubernetes 1.33 it prints a deprecation
warning. EndpointSlices are the current API, and they show *not-ready*
addresses too, with `ready=false`.) Fix the probe:

```bash
kubectl patch deploy probed --type json -p '[{"op":"replace","path":"/spec/template/spec/containers/0/readinessProbe/httpGet/path","value":"/"}]'
kubectl rollout status deploy/probed
```

Now **liveness**. `liveness.yaml` creates a file, deletes it after 15 s, and the probe checks for it.

**Predict:** when does the first restart happen?

```bash
kubectl apply -f liveness.yaml
kubectl get pod liveness-demo -w
kubectl get events --field-selector involvedObject.name=liveness-demo
```

**Expected (CI runs):** the probe fails about 20 s in, but the first restart
appears about **52 s** after the pod was ready:
```
Unhealthy   Liveness probe failed: cat: can't open '/tmp/healthy': No such file or directory
Killing     Container app failed liveness probe, will be restarted
```

**Why so late?** Kubernetes sends SIGTERM and waits up to
`terminationGracePeriodSeconds` (30 s) before SIGKILL. The container's PID 1 is
`sh`, which ignores SIGTERM, so it waits the full 30 s. Your services must
handle SIGTERM themselves. The voice lab's ASR and TTS servers do
(`loop.add_signal_handler(SIGTERM, ...)`), and the gateway drains in `preStop`.

### Self-test

1. Readiness vs liveness: what does failing each one do?
2. Why is an aggressive liveness probe dangerous for a model server?

<details><summary>Answer</summary>

1. Failing readiness removes the pod from Service endpoints (no traffic), and
   nothing restarts. Failing liveness makes the kubelet kill and restart the container.
2. Under heavy load a busy model server answers probes slowly; a tight
   liveness probe then restarts healthy-but-busy pods, throwing away warm
   models exactly when capacity is needed most, a cascading failure. Keep
   liveness lenient and readiness strict (module 7.2).
</details>

---

## 7a.7 Rolling updates, rollback and resources

**Predict:** you roll out an image tag that doesn't exist. Will users of `web` see errors?

```bash
kubectl set image deploy/web nginx=nginx:9.99-does-not-exist
kubectl rollout status deploy/web --timeout=30s
kubectl get pods -l app=web
kubectl run tmp --rm -it --image=busybox:1.36 --restart=Never -- wget -qO- http://web | grep title
kubectl rollout undo deploy/web
kubectl rollout history deploy/web
```

**Expected (CI run):**
```
Waiting for deployment "web" rollout to finish: 1 out of 3 new replicas have been updated...
error: timed out waiting for the condition
NAME                   READY   STATUS         RESTARTS   AGE
web-5974c5bb9c-7b2qw   1/1     Running        0          3m12s
web-5974c5bb9c-pflqf   1/1     Running        0          3m16s
web-5974c5bb9c-zffkt   1/1     Running        0          3m21s
web-94bbcb45d-t922d    0/1     ErrImagePull   0          30s
<title>Welcome to nginx!</title>
```

The rollout stalls with one broken new pod, the three old pods keep serving,
and `rollout undo` restores the previous version. That's the default strategy
at work (`maxSurge` 25%, `maxUnavailable` 25%; with 3 replicas that rounds to
"add 1 extra, remove 0 until it's ready").

**Resources.** `oom.yaml` allocates 100 MiB with a 50 MiB limit:

```bash
kubectl apply -f oom.yaml
kubectl get pod oom-demo -w            # Ctrl-C after it terminates
kubectl get pod oom-demo -o jsonpath='{.status.containerStatuses[0].state.terminated.reason} {.status.qosClass}{"\n"}'
```

**Expected (CI run):** `OOMKilled Guaranteed` after a few seconds.

### Self-test

1. Requests vs limits: which one does the scheduler use, and which one kills you?
2. Why does the voice lab set requests equal to limits for ASR?

<details><summary>Answer</summary>

1. The scheduler places pods by *requests* (reserved capacity). *Limits* are
   enforced at run time: over the memory limit means OOMKilled; over the CPU
   limit means throttling (slower, not killed).
2. QoS class Guaranteed: predictable CPU for inference latency and last in
   line for eviction under node memory pressure.
</details>

---

## 7a.8 Disruption budgets, labels and taints

**Part A: PodDisruptionBudget.** **Predict:** with a PDB that requires all 3
of 3 `web` pods to stay available, can you drain a node that runs one of them?

```bash
kubectl apply -f pdb.yaml
kubectl patch pdb web --type merge -p '{"spec":{"minAvailable":3}}'
NODE=$(kubectl get pods -l app=web -o jsonpath='{.items[0].spec.nodeName}')
kubectl drain $NODE --ignore-daemonsets --delete-emptydir-data --force --timeout=20s
kubectl patch pdb web --type merge -p '{"spec":{"minAvailable":2}}'
kubectl drain $NODE --ignore-daemonsets --delete-emptydir-data --force --timeout=120s
kubectl get pods -l app=web -o wide
kubectl uncordon $NODE
```

**Expected (CI run):**
```
error when evicting pods/"web-...-pflqf" (will retry after 5s): Cannot evict pod as it would violate the pod's disruption budget.
... (timeout)
pod/web-5974c5bb9c-7b2qw evicted
node/learn-worker2 drained
```

A PDB that allows zero disruptions blocks node maintenance forever, a real
production anti-pattern. With `minAvailable: 2` the drain evicts one pod at a
time and waits for each replacement. (`--force` is needed because the earlier
single-pod demos have no controller to recreate them; drain refuses to delete
those otherwise.)

**Part B: labels, nodeSelector, taints.**

```bash
SPEECH=learn-worker2
kubectl label node $SPEECH pool=speech
kubectl taint node $SPEECH dedicated=speech:NoSchedule
kubectl apply -f scheduling.yaml
kubectl get pods speech-pod general-pod -o wide
kubectl describe pod general-pod | grep -A2 FailedScheduling
```

**Expected (CI run):**
```
speech-pod    1/1     Running   0   15s   10.244.1.9   learn-worker2
general-pod   0/1     Pending   0   15s   <none>       <none>
0/3 nodes are available: 1 node(s) didn't match Pod's node affinity/selector, 2 node(s) had untolerated taint(s).
```

Read the scheduler's message carefully: it tells you exactly why each node was rejected.

### Self-test

1. Label vs taint: which one *attracts* pods and which one *repels* them?
2. How would you reserve GPU nodes for model servers only?

<details><summary>Answer</summary>

1. A nodeSelector or affinity on a label *attracts* a pod to nodes. A taint
   *repels* every pod that doesn't explicitly tolerate it. You usually need
   both: the taint keeps others off, the selector puts your pod on.
2. Taint the GPU node pool (`nvidia.com/gpu=present:NoSchedule`; AKS can set
   pool taints at creation), give model-server pods the toleration plus a node
   selector or affinity for that pool, and request `nvidia.com/gpu: 1`.
</details>

---

## 7a.9 Storage

**Predict:** a pod writes a file to a PersistentVolumeClaim and is deleted. Does a new pod see the file?

```bash
kubectl apply -f storage.yaml
kubectl get pvc notes
kubectl delete pod writer
kubectl apply -f reader.yaml
kubectl logs reader
```

**Expected (CI run):** the claim is `Bound` (StorageClass `standard`, 100Mi,
RWO), and the reader prints the timestamp the writer stored:
`Sat Dec  5 18:24:09 UTC 2026`.

### Self-test

1. What does RWO mean, and why does it matter for model files?
2. What would you use on AKS for models shared by many ASR pods?

<details><summary>Answer</summary>

1. ReadWriteOnce: mounted read-write by one *node*. Many ASR pods on many
   nodes can't share an RWO disk.
2. A ReadWriteMany volume such as Azure Files (`azurefile-csi`), as in the
   lab's AKS overlay; or, for faster cold starts, models baked into the node
   image or copied to local disk by a DaemonSet.
</details>

---

## 7a.10 CPU autoscaling (HPA)

kind doesn't ship metrics-server, so install it first (the extra flag is only
needed because kind's kubelets use self-signed certificates):

```bash
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
kubectl -n kube-system patch deploy metrics-server --type json \
  -p '[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'
kubectl -n kube-system rollout status deploy/metrics-server
kubectl apply -f hpa.yaml
for n in 1 2 3; do kubectl run load-$n --image=busybox:1.36 --restart=Never -- sh -c "while true; do wget -q -O- http://cpu-app >/dev/null; done"; done
kubectl get hpa cpu-app -w           # Ctrl-C after it scales
kubectl top pods -l app=cpu-app
kubectl delete pod load-1 load-2 load-3
```

**Expected (CI run):** `cpu: <unknown>/50%` for the first ~30 s (no metrics
yet), then replicas grow from 1 to 4 while the busiest pod shows `200m` (its
CPU limit). After you stop the load, the HPA scales back down after its
stabilization window (about 5 minutes by default).

### Self-test

Why does module 7 scale ASR with KEDA on `asr_active_streams` instead of this CPU HPA?

<details><summary>Answer</summary>

CPU is a proxy. A streaming model server hits its stream limit (and its
latency knee) at a CPU level that depends on batching and the model, while
the business metric, open streams per pod, maps directly to the measured
capacity and to the admission limit. HPA can use custom or external metrics
too; KEDA makes that easy and adds scalers (Prometheus, queues, cron).
</details>

---

## 7a.11 Kustomize and Helm

**Kustomize:** one base, per-environment overlays that change only what differs.

```bash
kubectl kustomize kustomize/overlays/prod      # render without applying
kubectl apply -k kustomize/overlays/prod
kubectl get deploy prod-hello
```

**Expected (CI run):** `prod-hello`, 3 replicas, image `nginx:1.27-alpine`, while the base says 1 replica of `nginx`.

**Helm:** packages with versions you can upgrade and roll back.

```bash
helm create /tmp/hello-chart
helm install demo /tmp/hello-chart --wait
helm upgrade demo /tmp/hello-chart --set replicaCount=2 --wait
helm history demo
helm rollback demo 1 --wait
helm uninstall demo
```

**Expected (CI run):** revision 1 `Install complete`, revision 2 `Upgrade
complete`, then `Rollback was a success!`.

### Self-test

When do you reach for Kustomize, and when for Helm?

<details><summary>Answer</summary>

Kustomize for your own services: plain YAML, patches per environment, built
into kubectl (the voice lab uses it for kind vs AKS). Helm to install
third-party software with many options and lifecycle (KEDA, Prometheus,
ingress controllers), or to publish your software for others to install.
</details>

---

## 7a.12 Debugging drill

`broken.yaml` contains three Deployments, each with a different bug. Find
each bug using only `get`, `describe` and `logs`. Don't read the YAML first.

```bash
kubectl apply -f broken.yaml
sleep 40
kubectl get pods
kubectl describe pod -l app=broken-image | tail -5
kubectl describe pod -l app=broken-config | tail -5
POD=$(kubectl get pods -l app=broken-crash -o jsonpath='{.items[0].metadata.name}')
kubectl logs $POD --previous
kubectl get pod $POD -o jsonpath='{.status.containerStatuses[0].lastState.terminated.exitCode} {.status.containerStatuses[0].lastState.terminated.message}{"\n"}'
```

**Expected (CI run):**
```
broken-config-78bbbb674-mfq8h   0/1   CreateContainerConfigError   0             40s
broken-crash-6b4b8fd49d-gwbm5   0/1   Error                        2 (35s ago)   40s
broken-image-65ff5b4bdd-56wtm   0/1   ErrImagePull                 0             40s

Failed to pull image "nginx:9.99-does-not-exist": ... not found
Error: configmap "settings-that-do-not-exist" not found
1 fatal: MODEL_PATH is not set
```

**Note:** in the CI runs, `kubectl logs --previous` sometimes couldn't
retrieve the crashed container's log ("unable to retrieve container logs").
The last line still showed the cause, because the crash container uses
`terminationMessagePolicy: FallbackToLogsOnError`, which copies its last log
lines into the pod status. Add it to your own services: the reason for a
crash survives log rotation and restarts.

| Status | Usual cause | Where the answer is |
|---|---|---|
| `ErrImagePull` / `ImagePullBackOff` | wrong image or tag, no registry access | `describe` Events |
| `CreateContainerConfigError` | missing ConfigMap/Secret or key | `describe` Events |
| `CrashLoopBackOff` / `Error` | the app exits | `logs --previous`, termination message |
| `Pending` | no node fits (resources, selectors, taints) | `describe` → FailedScheduling |
| `OOMKilled` | over the memory limit | `get pod -o jsonpath=...terminated.reason` |
| `Running` but `0/1` | readiness probe failing | `describe` Events, EndpointSlices |

### Interview drill

> "A pod is in CrashLoopBackOff in production. Walk me through what you do."

<details><summary>Model answer</summary>

"First the blast radius: is the Deployment still serving from older pods, and
did a rollout just happen? If so, `kubectl rollout undo` to stop the bleeding.
Then diagnose: `describe` for events and the last state (exit code, OOMKilled
or not), `logs --previous` for the crashed container's output, or the
termination message if logs are gone. Exit 137 with OOMKilled means memory
limits or a leak; an app error usually means missing config or an unreachable
dependency. Then check what changed: image, ConfigMap, Secret, a node. Finally
fix forward through the pipeline, not by editing the live object, and add a
test or alert so it's caught earlier next time."
</details>

---

## Check your work against CI

From the repository root, on a fresh cluster:

```bash
kind delete cluster --name learn
kind create cluster --name learn --config docs/lab/k8s-basics/kind-basics.yaml
./scripts/verify_k8s_basics.sh
```

**Expected:** `### SUMMARY: 0 check(s) failed`. Compare its outputs with
yours: different pod names and IPs are normal; different behaviour means
something to investigate.

**Finish:** `kind delete cluster --name learn`. Journal sentence, for example:
*"Controllers reconcile desired state; Services find pods by label; readiness
gates traffic, liveness restarts; requests schedule, limits kill; taints repel,
selectors attract; get, describe, logs."* Then go on to [module 7](07-kubernetes.md).
