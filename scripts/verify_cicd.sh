#!/usr/bin/env bash
# Runs the cluster-side exercises of workbook module 7b (CI/CD): GitOps with
# Argo CD and a canary release. Used by CI (job cicd-drills); usable by you:
#   kind create cluster --name cicd
#   REPO_URL=https://github.com/<you>/Speech-Cloud-Service ./scripts/verify_cicd.sh
# REPO_URL must be a public Git repo containing this lab (your fork is fine).
set -uo pipefail
cd "$(dirname "$0")/.."
FAILS=0
step()  { echo; echo "### $*"; }
run()   { echo "\$ $*"; "$@"; }
check() { if eval "$2"; then echo "CHECK OK   - $1"; else echo "CHECK FAIL - $1"; FAILS=$((FAILS+1)); fi; }
k() { kubectl "$@"; }
wait_for() { local i; for i in $(seq "$2"); do eval "$1" && return 0; sleep 2; done; return 1; }
REPO_URL=${REPO_URL:-$(git remote get-url origin 2>/dev/null | sed -E 's#git@github.com:#https://github.com/#; s#^https://[^@]+@#https://#; s#\.git$##')}
REVISION=${REVISION:-$(git rev-parse HEAD)}

step "7b.5 GitOps with Argo CD"
run k create namespace argocd
echo "\$ kubectl apply -n argocd --server-side -f <argo-cd stable install.yaml>"
k apply -n argocd --server-side --force-conflicts -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml >/dev/null
k -n argocd rollout status deploy/argocd-repo-server --timeout=300s
k -n argocd rollout status statefulset/argocd-application-controller --timeout=300s
echo "Application: repo=$REPO_URL revision=$REVISION"
sed "s|__REPO__|$REPO_URL|; s|__REVISION__|$REVISION|" docs/lab/cicd/argocd-app.tmpl.yaml | k apply -f -
wait_for '[ "$(k -n argocd get application hello-prod -o jsonpath={.status.sync.status}/{.status.health.status})" = Synced/Healthy ]' 120
run k -n argocd get application hello-prod
run k -n gitops-demo get deploy
check "Argo CD synced the prod overlay from Git (3 replicas)" '[ "$(k -n gitops-demo get deploy prod-hello -o jsonpath={.status.readyReplicas})" = 3 ]'

echo; echo "--- drift: someone scales by hand"
run k -n gitops-demo scale deploy/prod-hello --replicas=1
T0=$(date +%s)
wait_for '[ "$(k -n gitops-demo get deploy prod-hello -o jsonpath={.spec.replicas})" = 3 ]' 60
echo "Argo CD restored replicas=3 after $(( $(date +%s) - T0 )) s (selfHeal)"
check "manual drift is reverted to what Git says" '[ "$(k -n gitops-demo get deploy prod-hello -o jsonpath={.spec.replicas})" = 3 ]'
echo; echo "--- drift: someone deletes the whole Deployment"
run k -n gitops-demo delete deploy prod-hello
T0=$(date +%s)
wait_for '[ "$(k -n gitops-demo get deploy prod-hello -o jsonpath={.status.readyReplicas} 2>/dev/null)" = 3 ]' 90
echo "Argo CD recreated it, 3/3 ready after $(( $(date +%s) - T0 )) s"
check "a deleted object is recreated from Git" '[ "$(k -n gitops-demo get deploy prod-hello -o jsonpath={.status.readyReplicas})" = 3 ]'
echo "\$ kubectl -n argocd get application hello-prod -o jsonpath='{.status.sync.revision}'"
k -n argocd get application hello-prod -o jsonpath='{.status.sync.revision}{"\n"}'

step "7b.6 Canary release by replica ratio"
run k apply -f docs/lab/cicd/canary.yaml
k rollout status deploy/echo-stable --timeout=120s >/dev/null; k rollout status deploy/echo-canary --timeout=120s >/dev/null
count() {  # 200 requests from inside the cluster; failed requests are counted as ERR
  local p="curl-$RANDOM"
  k run "$p" --restart=Never --image=busybox:1.36 -- \
    sh -c 'for i in $(seq 200); do wget -qO- -T 2 http://hello-echo 2>/dev/null || echo ERR; done' >/dev/null
  k wait --for=jsonpath='{.status.phase}'=Succeeded pod/"$p" --timeout=180s >/dev/null
  k logs "$p" | sort | uniq -c; k delete pod "$p" --wait=false >/dev/null; }
echo "200 requests with 3 stable + 1 canary pods:"; OUT=$(count); echo "$OUT"
V2=$(echo "$OUT" | awk '$2=="v2"{print $1}'); V2=${V2:-0}
check "canary gets a minority share (10-45%)" '[ "$V2" -ge 20 ] && [ "$V2" -le 90 ]'
echo; echo "--- canary looks good: promote (v2 everywhere), then retire v1"
run k scale deploy/echo-canary --replicas=3
k rollout status deploy/echo-canary --timeout=120s >/dev/null
run k scale deploy/echo-stable --replicas=0
k wait --for=delete pod -l track=stable --timeout=90s >/dev/null; OUT=$(count); echo "$OUT"
check "after promotion all 200 requests answered by v2" 'echo "$OUT" | grep -q "200 v2"'
echo; echo "--- abort instead: scale the canary to 0 and traffic returns to stable"
k scale deploy/echo-stable --replicas=3; k rollout status deploy/echo-stable --timeout=120s >/dev/null
run k scale deploy/echo-canary --replicas=0
k wait --for=delete pod -l track=canary --timeout=90s >/dev/null; OUT=$(count); echo "$OUT"
check "after abort all 200 requests answered by v1" 'echo "$OUT" | grep -q "200 v1"'

echo; echo "### SUMMARY: $FAILS check(s) failed"
exit $FAILS
