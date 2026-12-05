# Module 7b: CI/CD for a speech platform

**Goal:** explain, and change with confidence, the path from a commit to
production for a voice service: what is tested, what is built, how it is
promoted, and how a bad release is stopped before drivers notice.

**Why interviewers care:** "How do you ship a new ASR model / a new gateway
version safely?" is a standard architect question. A good answer goes beyond
"we have Jenkins": test layers, build once, quality gates on *accuracy and
latency*, progressive delivery, rollback, and who can deploy what.

**Time:** 5-6 hours. **Needs:** modules 6a (Docker) and 7a (Kubernetes basics);
a GitHub fork of the lab for 7b.3 and 7b.5.

> **Verified on every push.** The CI pipeline described here *is* the lab's
> real pipeline (`.github/workflows/ci.yml`). The GitOps and canary exercises
> run in CI through `scripts/verify_cicd.sh`. Expected results are from those runs.

---

## The big picture

```
 commit / PR
    │
    ├─ fast feedback (~1 min, every push) ── lint · unit tests · manifest render + schema check
    │
    ├─ build ONCE ─────────────────────────── image → digest → vulnerability scan → SBOM
    │                                                │
    ├─ prove it works on that build ──────────── integration (real models, Redis)
    │                                             compose smoke + QUALITY GATE (WER, latency)
    │                                             kind smoke + rollout drill + KEDA drill
    │
    └─ release (tag v*) ─────────────────────── multi-arch image to registry, digest in release notes
                                                     │
          deploy ─── staging (automatic or one click) ─ canary in production ─ full rollout
                     same digest everywhere, config differs per environment, rollback = previous digest
```

Four rules carry the whole design. Learn them by heart:

1. **Build once, promote the same artifact.** Never rebuild for production:
   the digest that passed the tests is the digest that ships.
2. **Gate on what users feel.** For speech, "tests pass" is not enough; WER
   and end-of-speech-to-first-audio latency are release criteria.
3. **Deploy progressively.** A few percent of cars first, watched by metrics,
   with automatic abort.
4. **Git is the source of truth.** What runs in the cluster is what's in Git;
   rollback is a revert.

---

## 7b.1 Read the pipeline

**Goal:** be able to draw the lab's pipeline from memory.

Open `.github/workflows/ci.yml` and the Actions tab of your fork.

| Job | Runs | What it proves | Typical time |
|---|---|---|---|
| `lint` | actionlint, hadolint | workflows and Dockerfile are valid | 30 s |
| `unit` | 70 unit tests | the logic (parsers, arbiter, percentiles, gate) | 40 s |
| `manifests` | kustomize + kubeconform | kind and AKS manifests render and match schemas | 30 s |
| `integration` | 16 tests with real models + Redis | the services work together, in-process | 2-3 min |
| `image` | build, push by digest, trivy, SBOM | one scanned, identified artifact | 2 min |
| `compose-smoke` | full stack, smoke, **quality gate**, observability | the product works and meets its gates | 5 min |
| `kind-smoke` | k8s deploy, rolling update under load, KEDA | it survives operations | 8 min |
| `docker-basics`, `k8s-basics`, `cicd-drills` | the lab exercises | your workbook stays correct | 4-8 min |

Notice three settings at the top of `ci.yml`:

```yaml
permissions:
  contents: read      # least privilege: the token can't push or publish
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true   # a new push cancels the old run on the same branch
```

and `needs:` on each job, which builds the dependency graph (the slow jobs
don't start if `unit` fails).

### Self-test

1. Why are lint and unit tests separate jobs from the 5-minute compose smoke?
2. What does `cancel-in-progress` save, and when would you *not* want it?

<details><summary>Answer</summary>

1. Fast feedback: most mistakes are caught in under a minute, and the
   expensive jobs never start for a commit that can't work (`needs: [unit]`).
   Developers wait less, runners cost less.
2. Runner minutes, and confusing results from outdated commits. Never cancel
   *deployment* runs halfway: that's why `deploy-aks.yml` uses
   `cancel-in-progress: false` (a half-applied deploy is worse than a slow one).
</details>

---

## 7b.2 Break the build on purpose

**Predict:** you change the fast-path rule so "warmer" adds 2 °C instead of 1.
Which jobs fail?

```bash
git switch -c break-it
sed -i 's/delta = 1 if "warmer"/delta = 2 if "warmer"/' vcl/nlu_service.py
pytest tests/unit -q                                     # always run locally first
git commit -am "experiment: warmer adds 2" && git push -u origin break-it
```

Open a pull request from `break-it` in your fork and watch the checks.

**Expected:** `tests/unit/test_nlu.py` fails within a minute (it expects
22 °C + "a bit warmer" = 23), and every job that `needs: [unit]` is skipped. Close the PR
and delete the branch.

**Then make branch protection enforce it:** in your fork, Settings → Branches
(or Rules) → add a rule for `main`: require a pull request, require the
status checks `unit`, `integration`, `compose-smoke`, and block force pushes.
Now a red build *cannot* reach `main`.

### Self-test

Where should a test that needs real model files run: `unit` or `integration`? Why?

<details><summary>Answer</summary>

`integration`. Unit tests must be fast and hermetic (no downloads, no
network) so they run on every push in seconds. Tests with ~300 MB of models
are slower and depend on a cache; the lab caches models keyed on
`hashFiles('scripts/download_models.sh')`, so they're downloaded again only
when the model list changes.
</details>

---

## 7b.3 Build once, identify by digest

**Goal:** understand why production deploys reference `image@sha256:...` and not `image:latest`.

You proved in 6a.10 that one tag can point to different images over time,
while a digest always means the same bytes. The `image` job applies that:

```yaml
- id: build
  uses: docker/build-push-action@v6
  with:
    push: true
    tags: localhost:5000/speech-cloud-service:${{ github.sha }}
    cache-from: type=gha          # reuse layers from earlier runs
    cache-to: type=gha,mode=max
- run: echo "digest: ${{ steps.build.outputs.digest }}"
```

**Expected (CI run):**
```
digest: sha256:9e8774a7a3fea9f5be4dc82bca7f30597cb468d2113b5ae7d78004db064b0013
```

The same job then scans that digest (7b.8) and writes an SBOM, and the job
summary on the run page shows the digest and the commit it came from.

**Releases:** `.github/workflows/release.yml` runs only when *you* push a
version tag. It builds for `linux/amd64` and `linux/arm64`, pushes to GitHub
Container Registry, and puts the digest in the release notes. Try it in your fork:

```bash
git switch main && git pull
git tag v0.1.0 && git push origin v0.1.0
# Actions → release; then Releases → v0.1.0 shows "Deploy this exact image: ghcr.io/<you>/speech-cloud-service@sha256:..."
docker pull ghcr.io/<you>/speech-cloud-service:0.1.0
```

(New GHCR packages are private by default; make the package public in its
settings if you want to pull it without logging in.)

To deploy a digest with kustomize:

```bash
cd deploy/azure
kustomize edit set image speech-cloud-service=myacr.azurecr.io/speech-cloud-service@sha256:9e87...
```

### Self-test

1. Why multi-arch for a speech service?
2. Why does the AKS deploy *import* the image into ACR instead of pulling from GHCR?

<details><summary>Answer</summary>

1. ARM nodes (Azure Ampere/Cobalt, AWS Graviton) often give better
   price-performance for CPU inference, and developers on Apple silicon run
   the same image locally. One tag serves both architectures; each node pulls its own.
2. Production pulls should not depend on an external registry's availability
   or rate limits, and AKS authenticates to ACR with its managed identity
   (no pull secrets). `az acr import` copies the exact digest.
</details>

---

## 7b.4 Quality gates: accuracy and latency are release criteria

**Goal:** a build that makes recognition worse or replies slower is blocked,
even if every unit test passes.

**Why interviewers care:** this is the speech-specific heart of CI/CD.
Model, decoder or endpointing changes rarely break tests; they quietly cost
accuracy or latency.

The gate (`scripts/quality_gate.py`) reads two reports and compares them with
thresholds kept in Git (`ci/quality_gates.json`):

```json
{
  "asr":  {"max_wer": 0.08, "max_final_ms_median": 400},
  "load": {"max_p95_ms": 1200, "min_ok_ratio": 0.98}
}
```

**Steps** (with the Compose stack from module 0 running):

```bash
python tools/asr_eval.py --realtime --json /tmp/asr.json
python loadtest/loadgen.py --steps 6 --step-seconds 60 --csv /tmp/load.csv
python scripts/quality_gate.py --asr /tmp/asr.json --load /tmp/load.csv; echo "exit code $?"
```

**Expected (CI run, GitHub runner):**
```
clip                 WER  final ms partials  hypothesis
set_temp_22           0%        52        6  SET THE TEMPERATURE TO TWENTY TWO DEGREES
play_jazz            25%        49        4  PLAY SOME JARZ MUSIC
open_window          25%        46        5  OPENED THE DRIVER WINDOW
...
WER 4.9% (2/41 words) | final latency median 47 ms, max 52 ms

 cars  turns  turns/s    p50    p95    p99 act_p95 reconn  status
    6    105     1.65     61    153    191     114      0  {'ok': 105}

PASS  asr.wer                4.9% (limit 8.0%)
PASS  asr.final_ms_median    47 ms (limit 400 ms)
PASS  load.p95_ms            153 ms at 6 cars (limit 1200 ms)
PASS  load.ok_ratio          100.0% of 105 turns ok (limit 98%) {'ok': 105}

quality gate: passed
exit code 0
```

**Now make it fail.** Restart only ASR with no tail padding (module 2.4
showed this clips the last word), and gate again:

```bash
ASR_TAIL_PADDING_S=0 docker compose -f deploy/compose/docker-compose.yml up -d asr
python tools/asr_eval.py --realtime --json /tmp/asr.json
python scripts/quality_gate.py --asr /tmp/asr.json; echo "exit code $?"
docker compose -f deploy/compose/docker-compose.yml up -d asr      # restore (padding 0.6)
```

**Predict, then check.** CI runs this exact experiment after every passing
gate, to prove the gate can fail (a gate that never fails proves nothing):

**Expected (CI run):**
```
clip                 WER  final ms partials  hypothesis
warmer               20%         5        2  MAKE IT A BIT
navigate_airport     25%         1        3  NAVIGATE TO THE AIR
play_jazz            50%         5        3  PLAY SOME JARZ MUS
open_window          50%         4        4  OPENED THE DRIVER WI
...
WER 22.0% (9/41 words) | final latency median 4 ms, max 5 ms
FAIL  asr.wer                21.9% (limit 8.0%)
PASS  asr.final_ms_median    4 ms (limit 400 ms)

quality gate: FAILED asr.wer
```

Read it as an architect: the change made finalization **12x faster** (4 ms vs
47 ms) and would look like a great latency win on a dashboard, while cutting
the last word of most commands. "Turn on the air condition", "navigate to the
air". That's why the gate checks accuracy and latency together.

**Why the WER limit is 8 % and not 5 %:** the reference run measured 4.9 %
on 41 words. One extra error is 2.4 points. A gate set right at the current
value fails at random (flaky gates get ignored, then deleted). On 41 words
the gate can only catch big regressions; production gates use thousands of
utterances per domain and accent, and compare with the current production
model statistically, not with a fixed number.

### Self-test

1. Name three changes that pass unit tests but should fail a speech quality gate.
2. Why gate the *last* load step and not the average?
3. Who may change `ci/quality_gates.json`?

<details><summary>Answer</summary>

1. A new ASR model or quantization (int8 vs fp32), a changed endpointing
   threshold or tail padding, a smaller TTS worker pool, a different
   `ASR_MAX_STREAMS`, a library upgrade (the sherpa-onnx 2.x frontend break
   from module 0 is a real example).
2. The gate protects the operating point you promise (the concurrency your
   scaling policy allows). An average over steps hides a bad tail at the
   highest load.
3. Anyone, through a reviewed pull request that states why. Thresholds are
   product decisions; keeping them in Git gives them history and review.
</details>

### Interview drill

> "Your team wants to ship a new ASR model. How do you make sure it's better?"

<details><summary>Model answer</summary>

"Offline first: WER on a versioned evaluation set split by domain (commands,
navigation, open questions), accent, noise condition and speed, compared with
the production model on the same set, plus latency and memory per stream on
the target VM. If it wins, it ships like code: same container pipeline,
digest-pinned, with the model version in config. Then shadow traffic: real
audio goes to both models, only the old one answers, and we compare
transcripts, confidence and latency at scale. Then a canary of a few percent of
cars watched on task-success proxies (NLU fallback rate, repeats and
cancellations, barge-ins) and latency; automatic rollback if any breaches.
Embedded models in the car follow the same idea with OTA rollout rings."
</details>

---

## 7b.5 GitOps with Argo CD

**Goal:** see "Git is the source of truth" enforced by a controller, not by discipline.

**Push vs pull deployment:** in *push* mode the pipeline runs `kubectl apply`
with cluster credentials (`deploy-aks.yml`, 7b.7). In *pull* mode (GitOps) an
agent inside the cluster watches Git and applies changes itself; CI only
commits the new digest to Git. No cluster credentials leave the cluster, and
manual changes are reverted.

**Steps** (on a fresh kind cluster; `REPO_URL` must be your public fork):

```bash
kind create cluster --name cicd
kubectl create namespace argocd
kubectl apply -n argocd --server-side -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml
kubectl -n argocd rollout status deploy/argocd-repo-server --timeout=300s
sed "s|__REPO__|https://github.com/<you>/Speech-Cloud-Service|; s|__REVISION__|main|" \
    docs/lab/cicd/argocd-app.tmpl.yaml | kubectl apply -f -
kubectl -n argocd get application hello-prod -w        # wait for Synced / Healthy
kubectl -n gitops-demo get deploy
```

(`--server-side` is needed because Argo CD's CRDs are too large for the
annotation that client-side apply writes.)

**Expected (CI run):**
```
NAME         SYNC STATUS   HEALTH STATUS
hello-prod   Synced        Healthy
NAME         READY   UP-TO-DATE   AVAILABLE   AGE
prod-hello   3/3     3            3           3s
```

**Predict:** you scale `prod-hello` to 1 by hand. What happens?

```bash
kubectl -n gitops-demo scale deploy/prod-hello --replicas=1
kubectl -n gitops-demo get deploy prod-hello -w
kubectl -n gitops-demo delete deploy prod-hello
kubectl -n gitops-demo get deploy prod-hello -w
```

**Expected (CI run):** `Argo CD restored replicas=3 after 2 s (selfHeal)`,
and the deleted Deployment is recreated and back to 3/3 within seconds.

**Now deploy the GitOps way:** in your fork, change `count: 3` to `count: 4`
in `docs/lab/k8s-basics/kustomize/overlays/prod/kustomization.yaml`, commit,
push, and watch (Argo CD polls Git about every 3 minutes; click Refresh in the
UI to skip the wait):

```bash
kubectl -n argocd port-forward svc/argocd-server 8443:443 &
kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d; echo
# https://localhost:8443  user: admin
```

Roll back with `git revert HEAD && git push`. That's a rollback with an
author, a reason and a review trail.

### Self-test

1. What is "drift", and what did selfHeal do about it?
2. In GitOps, what does the CI pipeline change to deploy a new version?
3. Where would you put Argo CD on Azure?

<details><summary>Answer</summary>

1. The cluster differing from Git (a manual scale, a hotfix by kubectl, a
   deleted object). With `selfHeal: true` Argo CD re-applies Git within
   seconds; without it, it only shows the app as OutOfSync.
2. Only Git: it commits the new image digest (for example with
   `kustomize edit set image`) to the environment's config, usually by pull
   request for production. The agent does the rest.
3. AKS has a GitOps extension based on Flux (`az k8s-configuration flux`),
   managed by Azure; Argo CD can also be installed with Helm. Same idea, both
   are interview-acceptable; say which you'd pick and why (managed extension
   vs Argo CD's UI and app-of-apps patterns).
</details>

---

## 7b.6 Progressive delivery: canary

**Goal:** release to a small share of traffic first, watch, then promote or abort.

`docs/lab/cicd/canary.yaml` runs 3 stable pods (answer `v1`) and 1 canary pod
(answer `v2`) behind one Service that selects both.

**Predict:** out of 200 requests, how many reach v2?

```bash
kubectl apply -f docs/lab/cicd/canary.yaml
kubectl rollout status deploy/echo-canary
kubectl run sampler --restart=Never --image=busybox:1.36 -- \
  sh -c 'for i in $(seq 200); do wget -qO- -T 2 http://hello-echo || echo ERR; done'
kubectl wait --for=jsonpath='{.status.phase}'=Succeeded pod/sampler
kubectl logs sampler | sort | uniq -c; kubectl delete pod sampler
```

**Expected (CI run):**
```
    155 v1
     45 v2
```

About a quarter, because kube-proxy picks a backend at random per connection.
Then promote (scale canary to 3, stable to 0: all 200 answered by `v2`) or
abort (scale canary to 0: all 200 back on `v1`). `verify_cicd.sh` does both.

**What changes for speech:**
- **Sessions are long.** A WebSocket stays on its pod for the whole drive.
  Traffic share is per *new connection*, so a canary fills slowly and a
  rollback must drain (module 7: preStop → `/admin/drain`, goaway 1012).
- **Split by car, not by request.** A driver shouldn't hear two different
  voices in one trip. Route by a hash of the vehicle ID at the gateway or
  ingress, so the same car stays in the same group.
- **Decide on metrics, automatically.** Compare canary vs stable on
  `eos_to_first_audio_ms` p95, error/busy ratio, ASR confidence, NLU fallback
  rate. Argo Rollouts or Flagger run that analysis and abort on their own; on
  Azure, App Gateway for Containers or a service mesh gives exact weights.
- **Shadow before canary** for models: duplicate audio to the new ASR, discard
  its answers, compare offline. No driver is exposed.

### Self-test

Why is replica ratio a poor way to run a 1 % canary?

<details><summary>Answer</summary>

You'd need 99 stable pods for 1 canary pod, and the share moves every time
the autoscaler changes either Deployment. Weighted routing at the ingress or
mesh sets the percentage independently of replica counts.
</details>

---

## 7b.7 Deploying to Azure (AKS) safely

**Goal:** know the production-grade deploy setup: no stored passwords, approval
for production, one deploy at a time, automatic rollback.

Read `.github/workflows/deploy-aks.yml`. It runs only when started by hand
with a digest and an environment, and it needs your Azure set up first.

**One-time setup** (do it in module 9, when you have the AKS cluster):

```bash
# 1. An Entra app that GitHub Actions can sign in as, via OIDC (no client secret)
az ad app create --display-name gh-speech-deploy --query appId -o tsv           # -> APP_ID
az ad sp create --id $APP_ID
az ad app federated-credential create --id $APP_ID --parameters '{
  "name": "gh-production", "issuer": "https://token.actions.githubusercontent.com",
  "subject": "repo:<you>/Speech-Cloud-Service:environment:production",
  "audiences": ["api://AzureADTokenExchange"]}'
# (repeat with environment:staging)
# 2. Least privilege: push to the registry, deploy to the cluster
az role assignment create --assignee $APP_ID --role AcrPush --scope $(az acr show -n $ACR --query id -o tsv)
az role assignment create --assignee $APP_ID --role "Azure Kubernetes Service Cluster User Role" \
   --scope $(az aks show -g $RG -n $AKS --query id -o tsv)
# plus a Kubernetes RoleBinding in namespace "voice" (or the AKS RBAC Writer role scoped to it)
```

3. In GitHub: Settings → Secrets and variables → Actions → **Variables**:
   `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`,
   `AKS_RESOURCE_GROUP`, `AKS_CLUSTER`, `ACR_NAME` (IDs are not secrets; there is no secret).
4. Settings → Environments → `production` → Required reviewers: yourself.

**Run it:** Actions → deploy-aks → Run workflow → paste the digest from the
release notes → `staging`; then again for `production`, which waits for your approval.

**What each line buys you:**

| Setting | Protects against |
|---|---|
| `permissions: id-token: write` + `azure/login` with OIDC | leaked long-lived credentials (the token is valid minutes, for this repo and environment only) |
| `environment: production` with reviewers | an unreviewed deploy to production |
| `concurrency: deploy-<env>`, no cancel | two deploys racing on one cluster, a half-applied deploy |
| `az acr import` of the digest | production depending on GHCR; tag confusion |
| `rollout status` + `rollout undo` | a broken release staying live |

This workflow is checked by `actionlint` in CI but can't run there (it needs
your subscription). Everything it does, you did by hand in 7a and 7b.3.

---

## 7b.8 Supply chain: scan, SBOM, dependencies

**Goal:** know what's inside your image and get told when it becomes vulnerable.

The `image` job scans the built digest with Trivy and fails only on
**critical** findings **that have a fix** (`--ignore-unfixed --exit-code 1`).
High findings are reported, not blocking. That policy keeps the pipeline
honest without blocking every build on issues nobody can fix yet.

**Expected (CI run, December 2026):** the job summary table shows about 54
HIGH findings, all in Debian packages of the base image (openssl,
util-linux, perl-base, ...): 7 with a fixed version available, 47 without.
No CRITICAL finding with a fix, so the gate passes. The Python packages had
none. The SBOM step prints `126 components in the SBOM`; download the `sbom`
artifact from the run page and find `sherpa-onnx` and `grpcio` with their exact versions.

Your numbers will differ: the vulnerability database changes daily, which is
exactly why scans run on every build *and* on a schedule. The 7 fixable ones
disappear when the base image is rebuilt with patched packages, so rebuild
images regularly even when your code doesn't change.

**Keep dependencies current** with Dependabot. Create `.github/dependabot.yml` in your fork:

```yaml
version: 2
updates:
  - {package-ecosystem: pip,            directory: "/", schedule: {interval: weekly}}
  - {package-ecosystem: docker,         directory: "/", schedule: {interval: weekly}}
  - {package-ecosystem: github-actions, directory: "/", schedule: {interval: weekly}}
```

Each update arrives as a pull request that runs the full pipeline, including
the quality gate. That's the point: an upgrade like sherpa-onnx 2.x (which
broke TTS in module 0) gets caught by the gate, not by drivers.

**Further hardening to mention in interviews:** pin third-party actions to a
commit SHA (tags can be moved), sign images (cosign / Notation) and let the
cluster admit only signed images (Azure Policy / Ratify on AKS), and generate
build provenance (SLSA).

### Self-test

The scan finds a CRITICAL vulnerability with no fixed version. What do you do?

<details><summary>Answer</summary>

Assess exploitability in your context (is the vulnerable code path reachable?
is the component even used at run time?), record an exception with an expiry
date (`.trivyignore` with a comment and ticket), mitigate if needed (network
policy, remove the package, different base image), and watch for the fix.
Blocking all releases on an unfixable finding also blocks your other security fixes.
</details>

---

## 7b.9 Models are artifacts too

The lab downloads pinned models at deploy time (`scripts/download_models.sh`,
mounted read-only at `/models`). At scale, treat models like images:

| Question | Lab | Production |
|---|---|---|
| Where are models stored? | release URLs, pinned in a script | a model registry (Azure ML registry, or blob storage with versioned paths) |
| How is a version identified? | file name | immutable version + checksum, like a digest |
| How does a pod get it? | hostPath / Azure Files | init container or sidecar downloads by version to local disk; or baked into the image |
| How is it promoted? | edit the script | eval gate (7b.4) → shadow → canary, separately from code releases |
| How do you roll back? | edit the script back | change the model version in config; GitOps reverts it like any other change |

**Baked into the image vs mounted:** baked gives one immutable artifact
(simple rollback, but multi-GB images, slow pulls and a rebuild per model);
mounted keeps images small and lets models and code ship on separate cadences,
but you must version and verify the model yourself. Large speech platforms
usually mount or download by version, and pre-pull on nodes to keep scale-out fast.

---

## Interview drill

> "Design the CI/CD for a cloud voice assistant used by a million cars."

<details><summary>Model answer</summary>

"Trunk-based development with short-lived branches and required checks. On
every PR: lint, unit tests, manifest validation, then integration tests with
real models. Merge builds one multi-arch image per service, identified by
digest, scanned, with an SBOM. That digest goes through a staging environment
where we run the speech quality gate (WER on a versioned eval set, latency
under load at our target concurrency per pod) plus resilience drills (rolling
update under load, node drain).

Production deploys are GitOps: CI opens a PR that bumps the digest in the
production config; approval merges it; Argo CD or Flux applies it. Rollout is
progressive and per car: 1 %, 10 %, 50 %, 100 %, routed by vehicle-ID hash, with
automated analysis on first-audio latency p95, error and busy rates, NLU
fallback rate and ASR confidence, and automatic abort. Long-lived sessions
drain gracefully. Models follow the same path, with shadow traffic before canary.
Embedded models in cars ship by OTA in rings, with the cloud as fallback.

Credentials: OIDC federation, no secrets in CI; least-privilege roles; signed
images enforced at admission. Multi-region: same digest, region by region,
never all at once."
</details>

---

## Check your work

- `./scripts/quality_gate.py` passes on your stack and fails with `ASR_TAIL_PADDING_S=0`.
- `REPO_URL=https://github.com/<you>/Speech-Cloud-Service ./scripts/verify_cicd.sh`
  on a fresh kind cluster ends with `### SUMMARY: 0 check(s) failed`.
- You can draw the pipeline from 7b.1 and explain each of the four rules.

Journal sentence, for example: *"Build once and promote the digest; gate on
WER and first-audio latency, not just tests; canary per car with automatic
abort; Git is the source of truth and rollback is a revert."*
