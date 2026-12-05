#!/usr/bin/env bash
# Runs every Module 7a exercise against a kind cluster and checks the outcome.
# Used by CI (job k8s-basics) and usable by you:
#   kind create cluster --name learn --config docs/lab/k8s-basics/kind-basics.yaml
#   ./scripts/verify_k8s_basics.sh
# Prints "### 7a.x" sections with the commands and what they showed, then a summary.
set -uo pipefail
cd "$(dirname "$0")/../docs/lab/k8s-basics"
FAILS=0
step()  { echo; echo "### $*"; }
run()   { echo "\$ $*"; "$@"; }
check() { if eval "$2"; then echo "CHECK OK   - $1"; else echo "CHECK FAIL - $1"; FAILS=$((FAILS+1)); fi; }
k() { kubectl "$@"; }
busy() { k run "tmp-$RANDOM" --rm -i --restart=Never --image=busybox:1.36 --quiet -- "$@"; }

step "7a.1 Cluster"
run k get nodes
echo "\$ kubectl wait --for=condition=Ready nodes --all   (workers need a few seconds for networking)"
k wait --for=condition=Ready nodes --all --timeout=180s
run k get nodes
check "3 nodes Ready" '[ "$(k get nodes --no-headers | grep -c " Ready")" -eq 3 ]'

step "7a.2 Deployments and self-healing"
run k create deployment web --image=nginx:1.27 --replicas=3
run k rollout status deploy/web --timeout=120s
run k get pods -l app=web -o wide
VICTIM=$(k get pods -l app=web -o jsonpath='{.items[0].metadata.name}')
run k delete pod "$VICTIM" --wait=false
sleep 3
run k get pods -l app=web
k wait --for=condition=available deploy/web --timeout=60s >/dev/null
T0=$(date +%s); k wait --for=delete pod/"$VICTIM" --timeout=90s >/dev/null
echo "old pod finished terminating after $(( $(date +%s) - T0 )) more seconds (graceful shutdown)"
check "back to 3 ready replicas" '[ "$(k get deploy web -o jsonpath={.status.readyReplicas})" = 3 ]'
check "the deleted pod name is gone" '! k get pods -l app=web --no-headers | grep -q "$VICTIM"'
run k scale deploy/web --replicas=5
k rollout status deploy/web --timeout=60s >/dev/null
check "scaled to 5" '[ "$(k get deploy web -o jsonpath={.status.readyReplicas})" = 5 ]'
run k scale deploy/web --replicas=3

step "7a.3 Services and DNS"
run k expose deployment web --port=80
busy wget -qO- http://web | grep -o "<title>.*</title>"
check "ClusterIP service answers" 'busy wget -qO- http://web | grep -q "Welcome to nginx"'
cat <<'EOF' | k apply -f -
apiVersion: v1
kind: Service
metadata: {name: web-headless}
spec:
  clusterIP: None
  selector: {app: web}
  ports: [{port: 80}]
EOF
echo "\$ nslookup web (ClusterIP)";          busy nslookup web.default.svc.cluster.local | grep -A1 "^Name" | grep Address
echo "\$ nslookup web-headless (headless)";  busy nslookup web-headless.default.svc.cluster.local | grep -A10 "^Name" | grep Address
check "headless DNS returns 3 pod IPs" '[ "$(busy nslookup web-headless.default.svc.cluster.local | grep -A10 "^Name" | grep -c Address)" -eq 3 ]'
run k expose deployment web --name=web-np --type=NodePort --port=80
k patch svc web-np -p '{"spec":{"ports":[{"port":80,"nodePort":30081}]}}' >/dev/null
sleep 2
check "NodePort reachable from the laptop at localhost:8081" 'curl -s localhost:8081 | grep -q "Welcome to nginx"'

step "7a.4 ConfigMaps and Secrets"
run k create configmap greeting --from-literal=GREETING=hello
cat <<'EOF' | k apply -f -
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
k wait --for=condition=ready pod/cfg-demo --timeout=60s >/dev/null
run k logs cfg-demo --tail=1
k create configmap greeting --from-literal=GREETING=namaste --dry-run=client -o yaml | k apply -f - >/dev/null
echo "\$ (configmap changed to namaste; waiting for the mounted file to follow)"
T0=$(date +%s)
for i in $(seq 1 60); do k logs cfg-demo --tail=1 | grep -q "file=namaste" && break; sleep 3; done
echo "mounted file updated after $(( $(date +%s) - T0 )) s"
run k logs cfg-demo --tail=1
check "file updated, env not" 'k logs cfg-demo --tail=1 | grep -q "env=hello file=namaste"'
run k create secret generic db --from-literal=password=s3cret
run k get secret db -o jsonpath='{.data.password}'; echo
check "a Secret is only base64" '[ "$(k get secret db -o jsonpath={.data.password} | base64 -d)" = s3cret ]'

step "7a.5 Writing YAML: dry-run and explain"
run k create deployment draft --image=nginx:1.27 --dry-run=client -o yaml
run k explain deployment.spec.strategy.rollingUpdate.maxSurge
check "dry-run created nothing" '! k get deploy draft >/dev/null 2>&1'

step "7a.6 Probes"
run k apply -f probes.yaml
sleep 20
run k get pods -l app=probed
eps() { k get endpointslices -l kubernetes.io/service-name=probed \
  -o jsonpath='{range .items[*].endpoints[*]}{.addresses[0]} ready={.conditions.ready}{"\n"}{end}'; }
echo "\$ kubectl get endpointslices -l kubernetes.io/service-name=probed (addresses + ready flag)"; eps
k describe pod -l app=probed | grep -m1 "Readiness probe failed" || true
check "pods run but are never Ready" '[ "$(k get pods -l app=probed --no-headers | grep -c "0/1")" -eq 2 ]'
check "service routes to no pod (both endpoints ready=false)" '[ "$(eps | grep -c "ready=true")" -eq 0 ] && [ "$(eps | grep -c "ready=false")" -eq 2 ]'
run k patch deploy probed --type json -p '[{"op":"replace","path":"/spec/template/spec/containers/0/readinessProbe/httpGet/path","value":"/"}]'
k rollout status deploy/probed --timeout=90s >/dev/null
sleep 3
echo "\$ (endpointslices after the fix)"; eps
check "after the fix: 2 ready endpoints" '[ "$(eps | grep -c "ready=true")" -eq 2 ]'
run k apply -f liveness.yaml
k wait --for=condition=ready pod/liveness-demo --timeout=60s >/dev/null
T0=$(date +%s)
for i in $(seq 1 40); do
  [ "$(k get pod liveness-demo -o jsonpath='{.status.containerStatuses[0].restartCount}')" -ge 1 ] && break; sleep 3
done
echo "first restart $(( $(date +%s) - T0 )) s after the pod became ready (file removed at 15 s)"
run k get pod liveness-demo
k describe pod liveness-demo | grep -m1 "Liveness probe failed" || true
k get events --field-selector involvedObject.name=liveness-demo -o custom-columns=AGE:.lastTimestamp,REASON:.reason,MSG:.message --no-headers | grep -E "Killing|Unhealthy" | head -3
check "liveness restarted the container" '[ "$(k get pod liveness-demo -o jsonpath={.status.containerStatuses[0].restartCount})" -ge 1 ]'

step "7a.7 Rolling update, rollback, resources"
run k set image deploy/web nginx=nginx:9.99-does-not-exist
k rollout status deploy/web --timeout=30s; echo "(rollout status exit code: $?)"
run k get pods -l app=web
check "old pods keep serving during the stuck rollout" 'busy wget -qO- http://web | grep -q "Welcome to nginx"'
run k rollout undo deploy/web
k rollout status deploy/web --timeout=120s >/dev/null
run k rollout history deploy/web
check "rolled back to nginx:1.27" '[ "$(k get deploy web -o jsonpath={.spec.template.spec.containers[0].image})" = nginx:1.27 ]'
run k apply -f oom.yaml
for i in $(seq 1 40); do r=$(k get pod oom-demo -o jsonpath='{.status.containerStatuses[0].state.terminated.reason}' 2>/dev/null); [ -n "$r" ] && break; sleep 3; done
run k get pod oom-demo
echo "terminated reason: $(k get pod oom-demo -o jsonpath='{.status.containerStatuses[0].state.terminated.reason}')"
echo "QoS class: $(k get pod oom-demo -o jsonpath='{.status.qosClass}')"
check "OOMKilled" '[ "$(k get pod oom-demo -o jsonpath={.status.containerStatuses[0].state.terminated.reason})" = OOMKilled ]'
check "QoS Guaranteed" '[ "$(k get pod oom-demo -o jsonpath={.status.qosClass})" = Guaranteed ]'

step "7a.8 Disruption budgets, labels and taints"
run k apply -f pdb.yaml
run k patch pdb web --type merge -p '{"spec":{"minAvailable":3}}'
NODE=$(k get pods -l app=web -o jsonpath='{.items[0].spec.nodeName}')
echo "\$ kubectl drain $NODE (PDB minAvailable=3 of 3 replicas)"
k drain "$NODE" --ignore-daemonsets --delete-emptydir-data --force --timeout=20s 2>&1 | grep -m2 -E "Cannot evict|error when evicting|timed out" ; DRAIN1=${PIPESTATUS[0]}
check "drain blocked by a zero-disruption PDB" '[ "$DRAIN1" -ne 0 ]'
run k patch pdb web --type merge -p '{"spec":{"minAvailable":2}}'
echo "\$ kubectl drain $NODE (PDB minAvailable=2)"
k drain "$NODE" --ignore-daemonsets --delete-emptydir-data --force --timeout=120s 2>&1 | tail -2; DRAIN2=${PIPESTATUS[0]}
check "drain succeeds with minAvailable=2" '[ "$DRAIN2" -eq 0 ]'
run k get pods -l app=web -o wide
check "no web pod left on the drained node" '! k get pods -l app=web -o wide --no-headers | grep -q " $NODE "'
run k uncordon "$NODE"
SPEECH=$(k get nodes --no-headers -l '!node-role.kubernetes.io/control-plane' -o custom-columns=N:.metadata.name | tail -1)
run k label node "$SPEECH" pool=speech --overwrite
run k taint node "$SPEECH" dedicated=speech:NoSchedule --overwrite
run k apply -f scheduling.yaml
sleep 15
run k get pods speech-pod general-pod -o wide
k describe pod general-pod | grep -m1 -i "untolerated taint" || true
check "speech-pod runs on the speech node" '[ "$(k get pod speech-pod -o jsonpath={.spec.nodeName})" = "$SPEECH" ]'
check "general-pod stays Pending" '[ "$(k get pod general-pod -o jsonpath={.status.phase})" = Pending ]'

step "7a.9 Storage"
run k apply -f storage.yaml
k wait --for=condition=ready pod/writer --timeout=120s >/dev/null
run k get pvc notes
run k delete pod writer
run k apply -f reader.yaml
k wait --for=condition=ready pod/reader --timeout=120s >/dev/null
run k logs reader
check "data outlived the pod that wrote it" '[ -n "$(k logs reader)" ]'

step "7a.10 CPU autoscaling (HPA + metrics-server)"
k apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml >/dev/null
k -n kube-system patch deploy metrics-server --type json \
  -p '[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]' >/dev/null
k -n kube-system rollout status deploy/metrics-server --timeout=180s >/dev/null
run k apply -f hpa.yaml
k rollout status deploy/cpu-app --timeout=90s >/dev/null
for n in 1 2 3; do k run "load-$n" --image=busybox:1.36 --restart=Never -- sh -c "while true; do wget -q -O- http://cpu-app >/dev/null; done" >/dev/null; done
MAX=1
for i in $(seq 1 36); do
  sleep 5
  R=$(k get deploy cpu-app -o jsonpath='{.spec.replicas}'); [ "$R" -gt "$MAX" ] && MAX=$R
  [ $((i % 6)) -eq 0 ] && k get hpa cpu-app --no-headers
  [ "$MAX" -ge 3 ] && break
done
run k top pods -l app=cpu-app
echo "max replicas reached: $MAX"
check "HPA scaled out on CPU" '[ "$MAX" -ge 2 ]'
k delete pod load-1 load-2 load-3 --wait=false >/dev/null

step "7a.11 Kustomize and Helm"
run k kustomize kustomize/overlays/prod
run k apply -k kustomize/overlays/prod
k rollout status deploy/prod-hello --timeout=90s >/dev/null
check "overlay: 3 replicas of nginx:1.27-alpine" '[ "$(k get deploy prod-hello -o jsonpath={.spec.replicas}{.spec.template.spec.containers[0].image})" = "3nginx:1.27-alpine" ]'
if command -v helm >/dev/null; then
  rm -rf /tmp/hello-chart && helm create /tmp/hello-chart >/dev/null
  run helm install demo /tmp/hello-chart --wait --timeout 120s
  run helm upgrade demo /tmp/hello-chart --set replicaCount=2 --wait --timeout 120s
  run helm history demo
  run helm rollback demo 1 --wait --timeout 120s
  check "helm rollback restored 1 replica" '[ "$(k get deploy demo-hello-chart -o jsonpath={.spec.replicas})" = 1 ]'
  run helm uninstall demo
fi

step "7a.12 Debugging drill"
run k apply -f broken.yaml
sleep 40
run k get pods -l 'app in (broken-image,broken-config,broken-crash)'
echo "--- describe broken-image (events)";  k describe pod -l app=broken-image  | grep -E "Failed|BackOff" | head -2
echo "--- describe broken-config (events)"; k describe pod -l app=broken-config | grep -E "Error|not found" | head -2
CRASH=$(k get pods -l app=broken-crash -o jsonpath='{.items[0].metadata.name}')
echo "--- logs $CRASH --previous"; k logs "$CRASH" --previous 2>&1 | tail -1
echo "--- last termination (exit code + message)"
k get pod "$CRASH" -o jsonpath='{.status.containerStatuses[0].lastState.terminated.exitCode} {.status.containerStatuses[0].lastState.terminated.message}'; echo
check "image error found"  'k get pods -l app=broken-image --no-headers | grep -Eq "ErrImagePull|ImagePullBackOff"'
check "config error found" 'k get pods -l app=broken-config --no-headers | grep -q CreateContainerConfigError'
check "crash loop found"   'k get pods -l app=broken-crash --no-headers | grep -Eq "CrashLoopBackOff|Error"'
check "crash reason readable from the pod status" 'k get pod "$CRASH" -o jsonpath={.status.containerStatuses[0].lastState.terminated.message} | grep -q MODEL_PATH'

echo
echo "### SUMMARY: $FAILS check(s) failed"
exit $FAILS
