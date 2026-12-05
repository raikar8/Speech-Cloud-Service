# Module 6a: Docker for speech services

**Goal:** understand containers well enough to build small, fast-building,
secure images for model servers, and to debug them when they misbehave.
Everything in Kubernetes (7a, 7) and CI/CD (7b) builds on this.

**Why interviewers care:** every cloud speech system ships as containers.
Expect questions like "why is your image 4 GB?", "why does your pod take 30 s
to stop?", "where do the models go?", "tag or digest?". Each exercise below
answers one of them with a measurement.

**Time:** 4-5 hours. **Needs:** Docker (Desktop or Engine with BuildKit), the repo.

> **Verified on every push.** `scripts/verify_docker_basics.sh` runs every
> exercise below in CI (job `docker-basics`, 20 checks). Expected results are
> from those runs on a GitHub runner. Run the same script at the end to compare.

## The mental model (5 minutes)

- An **image** is a stack of read-only **layers** plus metadata (command, user,
  env). Each Dockerfile instruction that changes files makes a layer.
- A **container** is a process on the host kernel, isolated by namespaces
  (its own PIDs, network, mounts) and limited by cgroups (CPU, memory), with a
  thin writable layer on top of the image. No VM, no second kernel.
- A **registry** stores images by **digest** (a hash of the content). Tags are
  movable names that point to a digest.

So: build time is about layers and cache, run time is about processes,
signals and cgroups, delivery is about digests.

---

## 6a.1 Build the image and look inside

```bash
docker build -t speech-cloud-service:dev .
docker image ls speech-cloud-service:dev
docker history speech-cloud-service:dev
docker run --rm speech-cloud-service:dev id
```

**Expected (CI run):**
```
IMAGE                      ID             DISK USAGE   CONTENT SIZE
speech-cloud-service:dev   751654521ab5        445MB          106MB

204MB   RUN /bin/sh -c pip install -r requirements.txt
86kB    COPY vcl ./vcl
582kB   COPY clients ./clients
...
uid=10001(app) gid=10001(app) groups=10001(app)
```

Read the `Dockerfile` next to this output. Almost all of the image is the
Python dependencies (sherpa-onnx, onnxruntime, numpy, grpcio); the code is
under 1 MB. **Content size** is what's pulled over the network (compressed);
**disk usage** is unpacked on the node. The models are not in the image at all
(see 6a.9).

### Self-test

Why does the Dockerfile end with `USER 10001`?

<details><summary>Answer</summary>

So the service doesn't run as root. If someone exploits the gateway (it
parses untrusted input from millions of cars), they get an unprivileged user
in a container, not root. Kubernetes can enforce it (`runAsNonRoot: true`), and
many clusters (AKS with Azure Policy, OpenShift) refuse root containers.
</details>

---

## 6a.2 Layer order and the build cache

**Predict:** you change one line in `vcl/gateway.py` and rebuild. How long
does it take with the lab's Dockerfile, and with `docs/lab/docker/Dockerfile.bad-order`
(which copies the code *before* installing dependencies)?

```bash
echo "# test" >> vcl/gateway.py
time docker build --progress=plain -t speech-cloud-service:dev . 2>&1 | grep -A1 "RUN pip install"
docker build -f docs/lab/docker/Dockerfile.bad-order -t lab:bad-order .      # warm its cache
echo "# test 2" >> vcl/gateway.py
time docker build --progress=plain -f docs/lab/docker/Dockerfile.bad-order -t lab:bad-order . 2>&1 | grep -A1 "RUN pip install"
git checkout vcl/gateway.py
```

**Expected (CI run):**
```
good order, after a code change: 0.6s
#8 [4/9] RUN pip install -r requirements.txt
#8 CACHED

bad order, after a code change: 20.6s
#8 [4/4] RUN pip install -r requirements.txt
#8 1.618 Collecting sherpa-onnx==1.12.40 ...
```

A layer is reused only if its instruction *and everything before it* are
unchanged. Copy what changes rarely (`requirements.txt`) first, install, then
copy the code. 20 s vs 0.6 s per build, dozens of builds a day per developer,
and the same on every CI run.

### Self-test

In CI every runner starts empty. How does the lab's `image` job still get cache hits?

<details><summary>Answer</summary>

`cache-from: type=gha` / `cache-to: type=gha,mode=max` in `build-push-action`
store BuildKit layers in the GitHub Actions cache between runs. Registry
caches (`type=registry`) do the same with ACR or GHCR.
</details>

---

## 6a.3 Build context and `.dockerignore`

**Predict:** you put a 300 MB file in `models/` (like real model files) and
build an image whose Dockerfile says `COPY . .`. What goes into the image?

```bash
head -c 300000000 /dev/urandom > models/dummy-ignore-me.bin
cat .dockerignore
docker build --progress=plain -f docs/lab/docker/Dockerfile.bad-order -t lab:ctx . 2>&1 | grep "transferring context"
# now the same without .dockerignore
mv .dockerignore /tmp/di && docker build --progress=plain -f docs/lab/docker/Dockerfile.bad-order -t lab:ctx-all . 2>&1 | grep "transferring context"; mv /tmp/di .dockerignore
docker image ls lab
docker run --rm lab:ctx-all ls -d /app/.git /app/models
rm models/dummy-ignore-me.bin
```

**Expected (CI run):**
```
COPY . . with .dockerignore:    image 106 MB
COPY . . without .dockerignore: context 301.63 MB, image 406 MB
-rw-r--r-- 1 root root 300000000 Dec  5 18:55 dummy-ignore-me.bin
/app/.git
```

(With `.dockerignore` the context transfer was tiny partly because BuildKit
sends only what changed since the previous build; the image size is the
number to compare.) Two lessons. BuildKit only sends the paths a Dockerfile `COPY`s, so the lab's
Dockerfile (which copies named folders) is safe either way. With `COPY . .`
everything not in `.dockerignore` goes into the image: models, `.git` (your
whole history), and any `.env` file with secrets. Keep a `.dockerignore`
anyway, and prefer copying named folders.

---

## 6a.4 Choosing a base image

```bash
docker pull python:3.12-slim && docker pull python:3.12
docker image ls python
docker build --build-arg BASE=python:3.12 -t lab:fullbase .
docker image ls --format '{{.Repository}}:{{.Tag}} {{.Size}}' | grep -E "fullbase|speech-cloud"
```

**Expected (CI run, content sizes):**
```
python:3.12-slim   43 MB      lab image on slim:  106 MB
python:3.12       418 MB      lab image on full:  480 MB
```

The full image adds compilers and hundreds of Debian packages you don't
need at run time: 4.5x the size, slower pulls when a node scales out, and more
packages for the scanner to flag (6a.11).

| Base | Size | When |
|---|---|---|
| `python:3.12` | large | only to *build* wheels that need compilers (in a multi-stage build) |
| `python:3.12-slim` | small | the default for Python services (this lab) |
| distroless / chiseled (`gcr.io/distroless/python3`, Ubuntu chiseled) | smaller, no shell | hardened production; debug with `kubectl debug` ephemeral containers |
| `nvidia/cuda:*-runtime` | GBs | GPU model servers; match the CUDA version to the node driver |
| `scratch` / `distroless/static` | ~2 MB | a statically linked Go binary (see the Go discussion in the lab notes) |

**Stretch:** write a multi-stage Dockerfile: stage 1 `FROM python:3.12 AS build`
creates a virtualenv and installs requirements; stage 2
`FROM python:3.12-slim` copies only `/venv` and the code. Compare sizes. (With
only pre-built wheels, as here, the gain is small; with packages that compile
C extensions it's large.)

---

## 6a.5 Run it: ports, environment, logs, hardening

```bash
docker run -d --name gw -p 8080:8080 -e GATEWAY_MAX_SESSIONS=50 \
    --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
    speech-cloud-service:dev
curl -s localhost:8080/ready
docker logs --tail 3 gw
docker exec gw sh -c 'id; touch /app/x; tr "\0" " " < /proc/1/cmdline; echo'
```

**Expected (CI run):**
```
{"ready":true,"sessions":0}
{"ts":...,"level":"info","service":"gateway","msg":"gateway.started",...,"max_sessions":50}
uid=10001(app) gid=10001(app) groups=10001(app)
touch: cannot touch '/app/x': Read-only file system
python -m vcl.gateway
```

The gateway runs happily with a read-only root filesystem, no Linux
capabilities and no privilege escalation; only `/tmp` is writable. The same
settings in Kubernetes are `securityContext.readOnlyRootFilesystem`,
`capabilities.drop: [ALL]` and `allowPrivilegeEscalation: false`. The env var
changed the configuration without rebuilding: one image, configured per environment.

---

## 6a.6 PID 1 and signals: why `exec` matters

**Predict:** `docker stop` sends SIGTERM, waits 10 s, then SIGKILLs. How long
does it take to stop the gateway (a) as built, (b) started by a shell script
without `exec`, (c) started by the same script with `exec`?

```bash
time docker stop gw
docker build -f docs/lab/docker/Dockerfile.entrypoint --build-arg SCRIPT=entrypoint-noexec.sh -t lab:noexec .
docker build -f docs/lab/docker/Dockerfile.entrypoint --build-arg SCRIPT=entrypoint-exec.sh -t lab:exec .
docker run -d --name gw-noexec lab:noexec; docker run -d --name gw-exec lab:exec; sleep 4
docker exec gw-noexec sh -c 'tr "\0" " " < /proc/1/cmdline'; echo
docker exec gw-exec sh -c 'tr "\0" " " < /proc/1/cmdline'; echo
time docker stop gw-noexec; time docker stop gw-exec
docker inspect gw-noexec gw-exec --format '{{.Name}} exit={{.State.ExitCode}}'
```

**Expected (CI run):**
```
docker stop (exec-form CMD, python is PID 1): 0.4s, exit code 0
PID 1 without exec: /bin/sh /app/start.sh
PID 1 with exec:    python -m vcl.gateway
docker stop without exec: 10.1s, exit code 137
docker stop with exec:    0.3s, exit code 0
```

Without `exec`, the shell is PID 1; it doesn't forward SIGTERM, so Python
never learns it should stop and is killed hard after 10 s (exit 137 =
128 + SIGKILL). For a voice gateway that means every open car session is cut
without a `goaway`, on every deploy. You saw the same effect in Kubernetes in
7a.6 (30 s grace period).

Fixes: exec-form `CMD ["python", ...]` (the lab's Dockerfile), `exec` as the
last line of start scripts, or `docker run --init` / `tini` when the process
can't be made PID 1.

---

## 6a.7 Resource limits: memory and CPU

```bash
docker run --name oom --memory 64m --memory-swap 64m python:3.12-slim \
    python -c "b = bytearray(200 * 1024 * 1024)"; echo "exit code: $?"
docker inspect oom --format 'OOMKilled={{.State.OOMKilled}} ExitCode={{.State.ExitCode}}'; docker rm oom
docker run -d --name cpu-hog --cpus 0.5 python:3.12-slim python -c "while True: pass"
sleep 5; docker stats --no-stream cpu-hog; docker rm -f cpu-hog
```

**Expected (CI runs):**
```
exit code: 137
OOMKilled=true ExitCode=137        (one run showed OOMKilled=false, see below)
NAME      CPU %     MEM USAGE / LIMIT
cpu-hog   50.14%    4.258MiB / 15.61GiB
```

Exit code 137 (128 + SIGKILL) is the reliable signal. Docker's `OOMKilled`
flag can read `false` on cgroup v2 hosts even when the kernel's OOM killer did
it (one of our CI runs showed exactly that); `dmesg` or the cgroup's
`memory.events` (`oom_kill` count) confirms it. Kubernetes reports the
reason as `OOMKilled` from the kubelet, as you saw in 7a.7.

Same cgroup mechanics as Kubernetes limits (7a.7): over the memory limit the
kernel kills the process; over the CPU quota it is *throttled*, never killed.
For ASR that difference matters: a CPU-throttled model server gets slower
(latency climbs past the knee) without any error in the logs. Watch
`container_cpu_cfs_throttled_periods_total` in Prometheus.

---

## 6a.8 Networks and DNS between containers

```bash
docker network create labnet
docker run -d --name cache --network labnet redis:7-alpine
docker run --rm --network labnet redis:7-alpine redis-cli -h cache ping
docker run --rm redis:7-alpine redis-cli -h cache ping
docker rm -f cache; docker network rm labnet
```

**Expected (CI run):**
```
PONG
Could not connect to Redis at cache:6379: Name does not resolve
```

User-defined networks have built-in DNS (container name → IP); the default
bridge network doesn't. Docker Compose creates a network per project, which
is why the gateway reaches `asr:50051` by name in module 0, just as
Kubernetes Services do in 7a.3.

---

## 6a.9 Volumes: models read-only, data persistent

```bash
docker run --rm -v "$PWD/clients/audio:/models:ro" speech-cloud-service:dev sh -c 'ls /models | head -3; touch /models/x'
docker run --rm -v labdata:/data python:3.12-slim sh -c 'date > /data/stamp'
docker run --rm -v labdata:/data python:3.12-slim cat /data/stamp
docker volume rm labdata
```

**Expected (CI run):**
```
call_mother.wav
navigate_airport.wav
open_question.wav
touch: cannot touch '/models/x': Read-only file system
Sat Dec  5 18:50:10 UTC 2026
```

The lab mounts models at `/models` read-only (Compose: `../../models:/models:ro`;
kind: hostPath; AKS: Azure Files, module 9). **Models in the image or mounted?**

| | Baked into the image | Mounted / downloaded |
|---|---|---|
| Artifact | one immutable digest (code + model) | code digest + model version |
| Image size, pull time | +GBs on every node scale-out | small image; models cached on the node or shared |
| Release cadence | new image per model | models and code ship independently |
| Rollback | previous digest | previous model version in config |

Module 7b.9 shows how production platforms version models like images.

---

## 6a.10 Registry, tags and digests

**Predict:** you push `gateway:1.0`, then rebuild and push `gateway:1.0` again.
Which image does someone who deployed "1.0" yesterday get when a node restarts?

```bash
docker run -d --name lab-registry -p 5000:5000 registry:2
docker tag speech-cloud-service:dev localhost:5000/voice/gateway:1.0
docker push localhost:5000/voice/gateway:1.0
curl -s localhost:5000/v2/voice/gateway/tags/list
curl -sI -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json" \
    localhost:5000/v2/voice/gateway/manifests/1.0 | grep -i docker-content-digest
printf 'FROM speech-cloud-service:dev\nLABEL rebuilt=yes\n' | docker build -t localhost:5000/voice/gateway:1.0 -
docker push localhost:5000/voice/gateway:1.0       # then the curl -sI line again
```

**Expected (CI run):**
```
{"name":"voice/gateway","tags":["1.0"]}
pushed 1.0       -> sha256:27e6de2fbe0625d030dcfc6d46a9a4c04ce866626c7e674e839005e4529942c0
pushed 1.0 again -> sha256:6d1e9fdeb920fdf209bea50f504ffa37fc5a7246c471ad7cc09874b4071a3745
```

The tag moved; the old digest still exists and still pulls the old image
(`docker pull localhost:5000/voice/gateway@sha256:27e6...`). So a node that
restarts gets *whatever 1.0 points to now*: two pods of one Deployment can run
different code. Production manifests pin digests (7b.3), and registries can
make tags immutable (ACR: `az acr repository update --write-enabled false`, or
tag locking). Notice also that the registry is just an HTTP API: the digest
came from a `HEAD` request.

---

## 6a.11 Lint and scan

```bash
docker run --rm -i hadolint/hadolint < Dockerfile; echo "exit $?"
docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy:latest \
    image --scanners vuln --severity HIGH,CRITICAL speech-cloud-service:dev
```

**Expected (CI run):** hadolint prints nothing (exit 0: the Dockerfile follows
its rules). Trivy, December 2026:

```
| type   | severity | fix           | findings | packages |
| debian | HIGH     | fix available | 7        | openssl, openssl-provider-legacy, ... |
| debian | HIGH     | no fix yet    | 47       | perl-base, util-linux, ... |
```

Every finding is in a Debian package of the base image, none in the Python
dependencies, and most have no fix yet. Your numbers will differ (the
database changes daily). What to do with them is a CI/CD policy question,
answered in 7b.8.

---

## 6a.12 Compose: healthchecks and start order

Model servers take seconds to load and warm up. `depends_on` alone only waits
for the container to *start*. The lab's Compose file waits for *healthy*:

```yaml
gateway:
  depends_on:
    asr: {condition: service_healthy}   # ASR opens its port only after warm-up
asr:
  healthcheck:
    test: ["CMD", "python", "-c", "import socket; socket.create_connection(('127.0.0.1', 50051), 2)"]
    interval: 3s
    retries: 40
```

```bash
docker compose -f deploy/compose/docker-compose.yml up -d
docker compose -f deploy/compose/docker-compose.yml ps --format '{{.Service}} {{.Status}}'
```

**Expected (CI run):**
```
asr Up 10 seconds (healthy)
tts Up 10 seconds (healthy)
nlu Up 10 seconds (healthy)
gateway Up 3 seconds (health: starting)
redis Up 10 seconds
```

The gateway started 7 s after the others, once ASR, TTS and NLU were healthy.
This is the Compose version of a Kubernetes readiness probe (7a.6), and the
reason ASR only opens its port after warm-up (module 2).

### Interview drill

> "Your ASR container takes 40 seconds to stop and pods restart slowly during deploys. What do you check?"

<details><summary>Model answer</summary>

"First, who is PID 1 and does it handle SIGTERM: a shell wrapper without
`exec` means the app never hears SIGTERM and is SIGKILLed after the grace
period. I'd check `/proc/1/cmdline` and the exit code (137 = killed). Then the
app's own shutdown: it should stop accepting new streams, finish or hand off
in-flight ones within a bounded drain time, and exit. Then the startup side:
image size and pull time (slim base, models not baked in, pre-pulled on the
node), model load and warm-up time, and readiness so traffic arrives only
when warm. I'd measure each: `docker stop` time, `docker pull` time, and time
from container start to ready."
</details>

---

## Check your work

```bash
./scripts/verify_docker_basics.sh
```

**Expected:** `### SUMMARY: 0 check(s) failed`. It cleans up after itself.

Journal sentence, for example: *"Dependencies before code for the cache;
slim base, non-root, read-only; exec so PID 1 gets SIGTERM; limits mean
OOMKilled for memory and throttling for CPU; deploy digests, not tags."*
Then go on to [module 7a](07a-kubernetes-basics.md).
