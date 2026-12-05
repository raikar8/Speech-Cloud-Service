#!/usr/bin/env bash
# Runs every module 6a (Docker) exercise and checks the outcome.
# Used by CI (job docker-basics) and usable by you from the repo root:
#   ./scripts/verify_docker_basics.sh
# Needs Docker with BuildKit (Docker Desktop or Engine 23+), curl, ~4 GB free disk.
set -uo pipefail
cd "$(dirname "$0")/.."
FAILS=0
IMG=speech-cloud-service:dev
step()  { echo; echo "### $*"; }
run()   { echo "\$ $*"; "$@"; }
check() { if eval "$2"; then echo "CHECK OK   - $1"; else echo "CHECK FAIL - $1"; FAILS=$((FAILS+1)); fi; }
secs()  { local t0=$(date +%s.%N); "$@" > /tmp/build.log 2>&1; local rc=$?; python3 -c "print(round($(date +%s.%N)-$t0,1))"; return $rc; }
ctx_mb() { grep -oE "transferring context: [0-9.]+[kMG]?B" /tmp/build.log | tail -1 | python3 -c "
import re,sys; v,u=re.search(r'([0-9.]+)([kMG]?)B',sys.stdin.read()).groups(); print(round(float(v)*{'':1e-6,'k':1e-3,'M':1,'G':1e3}[u],2))"; }
pip_cached() { python3 - <<'PY'
import re
log = open("/tmp/build.log").read()
step = re.search(r"^#(\d+) \[[^\]]*\] RUN pip install", log, re.M).group(1)
raise SystemExit(0 if re.search(rf"^#{step} CACHED", log, re.M) else 1)
PY
}
size_mb() { docker image inspect "$1" --format '{{.Size}}' | python3 -c "import sys; print(round(int(sys.stdin.read())/1e6))"; }
cleanup() { docker rm -f gw gw-noexec gw-exec cache cpu-hog lab-registry >/dev/null 2>&1; docker network rm labnet >/dev/null 2>&1; git checkout -q -- vcl/gateway.py; rm -rf models/dummy-ignore-me.bin /tmp/noignore; }
trap cleanup EXIT
export DOCKER_BUILDKIT=1

step "6a.1 Build the image and look inside"
docker pull -q python:3.12-slim >/dev/null
T=$(secs docker build --progress=plain -t $IMG .) ; echo "cold build (base image already pulled): ${T}s"
run docker image ls $IMG
echo "\$ docker history $IMG   (largest layers)"
docker history $IMG --format '{{.Size}}\t{{.CreatedBy}}' | head -12 | cut -c1-110
check "image built" 'docker image inspect $IMG >/dev/null'
check "runs as a non-root user" '[ "$(docker run --rm $IMG id -u)" = 10001 ]'

step "6a.2 Layer cache: dependency layer first (good) vs code first (bad)"
echo "# cache-buster $(date +%s%N)" >> vcl/gateway.py
T=$(secs docker build --progress=plain -t $IMG .); echo "good order, after a code change: ${T}s"
grep -A1 "RUN pip install" /tmp/build.log | head -2
check "good order reuses the pip layer" 'pip_cached'
secs docker build --progress=plain -f docs/lab/docker/Dockerfile.bad-order -t lab:bad-order . >/dev/null
echo "# cache-buster $(date +%s%N)" >> vcl/gateway.py
T=$(secs docker build --progress=plain -f docs/lab/docker/Dockerfile.bad-order -t lab:bad-order .); echo "bad order, after a code change: ${T}s"
grep -A1 "RUN pip install" /tmp/build.log | head -2
check "bad order re-runs pip install" '! pip_cached'
git checkout -q -- vcl/gateway.py

step "6a.3 Build context and .dockerignore (with COPY . .)"
# BuildKit sends only the paths a Dockerfile COPYs, so the lab Dockerfile is
# safe either way. The risk is "COPY . ." (Dockerfile.bad-order): then every
# file not in .dockerignore is sent AND baked into the image.
mkdir -p models && head -c 300000000 /dev/urandom > models/dummy-ignore-me.bin   # stands in for model files
docker build --progress=plain -f docs/lab/docker/Dockerfile.bad-order -t lab:ctx-ignored . > /tmp/build.log 2>&1
WITH=$(ctx_mb); echo "COPY . . with .dockerignore:    context ${WITH} MB, image $(size_mb lab:ctx-ignored) MB"
mkdir -p /tmp/noignore && tar --exclude=.dockerignore -cf - . | tar -xf - -C /tmp/noignore
docker build --progress=plain -f /tmp/noignore/docs/lab/docker/Dockerfile.bad-order -t lab:ctx-all /tmp/noignore > /tmp/build.log 2>&1
WITHOUT=$(ctx_mb); echo "COPY . . without .dockerignore: context ${WITHOUT} MB, image $(size_mb lab:ctx-all) MB"
run docker run --rm lab:ctx-all sh -c 'ls -la /app/models | tail -2; ls -d /app/.git'
check "without .dockerignore the 300 MB file is sent" 'python3 -c "import sys; sys.exit(0 if $WITH < 50 and $WITHOUT > 250 else 1)"'
check "... and baked into the image, with .git" '[ $(( $(size_mb lab:ctx-all) - $(size_mb lab:ctx-ignored) )) -gt 200 ] && docker run --rm lab:ctx-all test -d /app/.git'
docker rmi -f lab:ctx-ignored lab:ctx-all >/dev/null
rm -rf models/dummy-ignore-me.bin /tmp/noignore

step "6a.4 Base image choice"
docker pull -q python:3.12 >/dev/null
echo "python:3.12-slim  $(size_mb python:3.12-slim) MB"
echo "python:3.12       $(size_mb python:3.12) MB"
docker build -q --build-arg BASE=python:3.12 -t lab:fullbase . >/dev/null
echo "lab image on slim: $(size_mb $IMG) MB   on full: $(size_mb lab:fullbase) MB"
check "slim base gives a smaller image" '[ "$(size_mb $IMG)" -lt "$(size_mb lab:fullbase)" ]'
docker rmi -f lab:fullbase python:3.12 >/dev/null

step "6a.5 Run: ports, env, logs, hardening"
run docker run -d --name gw -p 8080:8080 -e GATEWAY_MAX_SESSIONS=50 \
    --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges $IMG
for i in $(seq 30); do curl -fs localhost:8080/ready >/dev/null && break; sleep 1; done
run curl -s localhost:8080/ready; echo
run docker logs --tail 3 gw
run docker exec gw sh -c 'id; touch /app/x 2>&1; cat /proc/1/cmdline | tr "\0" " "; echo'
check "gateway ready behind a read-only root filesystem" 'curl -fs localhost:8080/ready | grep -q true'
check "root filesystem is read-only" '[[ "$(docker exec gw sh -c "touch /app/x" 2>&1)" == *Read-only* ]]'

step "6a.6 PID 1 and signals: why exec matters"
T=$(secs docker stop gw); echo "docker stop (exec-form CMD, python is PID 1): ${T}s, exit code $(docker inspect gw --format '{{.State.ExitCode}}')"
docker build -q -f docs/lab/docker/Dockerfile.entrypoint --build-arg SCRIPT=entrypoint-noexec.sh -t lab:noexec . >/dev/null
docker build -q -f docs/lab/docker/Dockerfile.entrypoint --build-arg SCRIPT=entrypoint-exec.sh -t lab:exec . >/dev/null
docker run -d --name gw-noexec lab:noexec >/dev/null; docker run -d --name gw-exec lab:exec >/dev/null; sleep 4
echo "PID 1 without exec: $(docker exec gw-noexec sh -c 'tr "\0" " " < /proc/1/cmdline')"
echo "PID 1 with exec:    $(docker exec gw-exec sh -c 'tr "\0" " " < /proc/1/cmdline')"
TN=$(secs docker stop gw-noexec); TE=$(secs docker stop gw-exec)
echo "docker stop without exec: ${TN}s, exit code $(docker inspect gw-noexec --format '{{.State.ExitCode}}')"
echo "docker stop with exec:    ${TE}s, exit code $(docker inspect gw-exec --format '{{.State.ExitCode}}')"
check "without exec: SIGKILL after the 10 s timeout (exit 137)" '[ "$(docker inspect gw-noexec --format {{.State.ExitCode}})" = 137 ]'
check "with exec: graceful stop in under 5 s" 'python3 -c "import sys; sys.exit(0 if $TE < 5 else 1)"'

step "6a.7 Resource limits: memory and CPU"
docker run --name oom --memory 64m --memory-swap 64m python:3.12-slim \
    python -c "b = bytearray(200 * 1024 * 1024)" ; echo "exit code: $?"
run docker inspect oom --format 'OOMKilled={{.State.OOMKilled}} ExitCode={{.State.ExitCode}}'
# Exit 137 is the reliable signal; the OOMKilled flag can be false on cgroup v2 hosts.
check "over the memory limit -> killed, exit 137" '[ "$(docker inspect oom --format {{.State.ExitCode}})" = 137 ]'
docker rm oom >/dev/null
docker run -d --name cpu-hog --cpus 0.5 python:3.12-slim python -c "while True: pass" >/dev/null; sleep 6
run docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}' cpu-hog
CPU=$(docker stats --no-stream --format '{{.CPUPerc}}' cpu-hog | tr -d '%')
check "--cpus 0.5 throttles a busy loop to about half a core" 'python3 -c "import sys; sys.exit(0 if 35 <= $CPU <= 60 else 1)"'
docker rm -f cpu-hog >/dev/null

step "6a.8 Networks and DNS between containers"
run docker network create labnet
run docker run -d --name cache --network labnet redis:7-alpine
sleep 2
run docker run --rm --network labnet redis:7-alpine redis-cli -h cache ping
check "containers on a user-defined network find each other by name" '[ "$(docker run --rm --network labnet redis:7-alpine redis-cli -h cache ping)" = PONG ]'
echo "\$ docker run --rm redis:7-alpine redis-cli -h cache ping     (default bridge network)"
docker run --rm redis:7-alpine redis-cli -h cache ping 2>&1 | head -1
check "the default bridge network has no name resolution" '! docker run --rm redis:7-alpine redis-cli -h cache ping >/dev/null 2>&1'

step "6a.9 Volumes: read-only models, persistent data"
run docker run --rm -v "$PWD/clients/audio:/models:ro" $IMG sh -c 'ls /models | head -3; touch /models/x'
check "a :ro mount cannot be written" '! docker run --rm -v "$PWD/clients/audio:/models:ro" $IMG touch /models/x 2>/dev/null'
docker volume rm -f labdata >/dev/null
docker run --rm -v labdata:/data python:3.12-slim sh -c 'date > /data/stamp'
run docker run --rm -v labdata:/data python:3.12-slim cat /data/stamp
check "a named volume outlives its container" 'docker run --rm -v labdata:/data python:3.12-slim test -s /data/stamp'
docker volume rm labdata >/dev/null

step "6a.10 Registry, tags and digests"
run docker run -d --name lab-registry -p 5000:5000 registry:2
sleep 3
docker tag $IMG localhost:5000/voice/gateway:1.0
# A registry is just an HTTP API; the digest is the hash of the image manifest.
digest() { curl -sI -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.docker.distribution.manifest.list.v2+json" \
  http://localhost:5000/v2/voice/gateway/manifests/1.0 | tr -d '\r' | awk 'tolower($1)=="docker-content-digest:"{print $2}'; }
docker push -q localhost:5000/voice/gateway:1.0 >/dev/null
D1=$(digest); echo "pushed 1.0 -> $D1"
run curl -s http://localhost:5000/v2/voice/gateway/tags/list; echo
printf 'FROM %s\nLABEL rebuilt="%s"\n' $IMG "$(date +%s%N)" | docker build -q -t localhost:5000/voice/gateway:1.0 - >/dev/null
docker push -q localhost:5000/voice/gateway:1.0 >/dev/null
D2=$(digest); echo "pushed 1.0 again -> $D2"
check "same tag, different content -> different digest" '[ -n "$D1" ] && [ "$D1" != "$D2" ]'
docker rmi -f localhost:5000/voice/gateway:1.0 >/dev/null
run docker pull -q "localhost:5000/voice/gateway@$D1"
check "the old digest still pulls the old image (no rebuilt label)" \
  '[ -z "$(docker image inspect localhost:5000/voice/gateway@$D1 --format "{{index .Config.Labels \"rebuilt\"}}")" ]'

step "6a.11 Lint and scan the image"
echo "\$ hadolint Dockerfile"
docker run --rm -i hadolint/hadolint < Dockerfile; echo "hadolint exit code: $?"
echo "\$ trivy image --severity HIGH,CRITICAL $IMG"
docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$HOME/.cache/trivy:/root/.cache/" \
    aquasec/trivy:latest image --quiet --scanners vuln --severity HIGH,CRITICAL --format json $IMG > /tmp/trivy.json 2>/tmp/trivy.err
python3 scripts/trivy_summary.py /tmp/trivy.json
check "trivy produced a report" 'python3 -c "import json; json.load(open(\"/tmp/trivy.json\"))"'

echo; echo "### SUMMARY: $FAILS check(s) failed"
exit $FAILS
