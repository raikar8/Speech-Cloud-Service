# Run from WSL2 / macOS / Linux.  `make help` lists targets.
PY ?= python3
COMPOSE = docker compose -f deploy/compose/docker-compose.yml
CLUSTER = voice-lab

# shortcuts used in docs/lab
.PHONY: asr-eval check-obs drill-rollout drill-keda
.PHONY: help setup models audio proto test test-unit smoke run-local stop-local car load locust profile size \
        up down kind-up kind-deploy kind-keda kind-down \
        setup-mlops verify-docker verify-k8s-basics verify-cicd verify-mlops bench-gateways

help:
	@grep -E '^[a-z0-9-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*?## ' '{printf "  %-12s %s\n", $$1, $$2}'

setup: ## create .venv and install Python deps
	$(PY) -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt grpcio-tools locust websocket-client scipy pytest

models: ## download open-source models into ./models (~450 MB)
	./scripts/download_models.sh

audio: ## re-synthesize the test commands (overwrites the committed reference clips)
	$(PY) scripts/make_test_audio.py

proto: ## regenerate gRPC stubs from proto/voice.proto
	$(PY) -m grpc_tools.protoc -Iproto --python_out=vcl --grpc_python_out=vcl proto/voice.proto
	sed -i.bak 's/^import voice_pb2 as voice__pb2/from . import voice_pb2 as voice__pb2/' vcl/voice_pb2_grpc.py && rm -f vcl/voice_pb2_grpc.py.bak

test-unit: ## fast unit tests (no models needed)
	$(PY) -m pytest tests/unit -q

test: ## unit + integration tests (starts real services; needs `make models`)
	$(PY) -m pytest -q

smoke: ## smoke-test a running deployment on localhost:8080
	$(PY) scripts/smoke_test.py --url ws://localhost:8080/v1/voice

asr-eval: ## WER + final latency of the running ASR (workbook module 2)
	$(PY) tools/asr_eval.py --realtime

check-obs: ## check Prometheus/Jaeger/Grafana after `make up` + traffic (module 6)
	$(PY) scripts/check_observability.py

drill-rollout: ## rolling update of the gateway under load, kind/AKS (module 7)
	./scripts/drill_rollout.sh

drill-keda: ## KEDA scales ASR on active streams, kind/AKS (module 7)
	./scripts/drill_keda.sh

# ---- Level 0: plain processes (fastest feedback loop) ----
run-local: ## start asr, tts, nlu, gateway as local processes (logs in /tmp/vcl)
	mkdir -p /tmp/vcl
	nohup $(PY) -m vcl.asr_server > /tmp/vcl/asr.log 2>&1 &
	nohup $(PY) -m vcl.tts_server > /tmp/vcl/tts.log 2>&1 &
	nohup $(PY) -m uvicorn vcl.nlu_service:app --port 8081 > /tmp/vcl/nlu.log 2>&1 &
	nohup $(PY) -m vcl.gateway > /tmp/vcl/gateway.log 2>&1 &
	@echo "started; logs in /tmp/vcl. Try: make car"

stop-local: ## stop local processes
	-pkill -f "vcl\.(asr_server|tts_server|gateway)"; pkill -f "uvicorn vcl.nlu_service"

car: ## one virtual car, a few turns
	$(PY) clients/virtual_car.py clients/audio/set_temp_22.wav clients/audio/warmer.wav clients/audio/navigate_airport.wav

load: ## step load test to find the knee
	$(PY) loadtest/loadgen.py --steps 1,4,8,16,24 --step-seconds 45

locust: ## same load with Locust (the format Azure Load Testing runs)
	locust -f loadtest/locustfile.py --headless -u 16 -r 2 -t 3m --host ws://localhost:8080

profile: ## measure streams per core and memory on THIS machine
	$(PY) sizing/profile_models.py

size: ## turn a profile into a fleet + VM-shape sizing
	$(PY) sizing/capacity_calculator.py

# ---- Level 1: Docker Compose ----
up: ## build and start everything incl. Prometheus, Grafana, Jaeger
	mkdir -p data
	LAB_UID=$$(id -u) LAB_GID=$$(id -g) $(COMPOSE) up --build -d --wait
down:
	$(COMPOSE) down

# ---- Level 2: Kubernetes (kind) ----
kind-up: ## create a 3-node kind cluster and load the image
	sed "s|__MODELS__|$(CURDIR)/models|g" deploy/k8s/kind-config.tmpl.yaml > /tmp/kind-config.yaml
	kind create cluster --name $(CLUSTER) --config /tmp/kind-config.yaml
	docker build -t speech-cloud-service:dev .
	kind load docker-image speech-cloud-service:dev --name $(CLUSTER)

kind-deploy: ## apply the manifests
	kubectl apply -k deploy/k8s
	for d in asr tts nlu gateway; do kubectl -n voice rollout status deploy/$$d --timeout=300s; done

kind-keda: ## install KEDA and the ScaledObjects
	helm repo add kedacore https://kedacore.github.io/charts && helm repo update
	helm upgrade --install keda kedacore/keda --namespace keda --create-namespace --wait
	kubectl apply -f deploy/k8s/keda/scaledobjects.yaml

kind-down:
	kind delete cluster --name $(CLUSTER)

# ---- Self-checks for the workbook (the same scripts CI runs) ----
setup-mlops: ## extra tools for module 7c (DuckDB, Parquet, MLflow, Kafka client)
	. .venv/bin/activate && pip install -r requirements-mlops.txt

verify-docker: ## module 6a: every Docker exercise, checked
	./scripts/verify_docker_basics.sh

verify-k8s-basics: ## module 7a: needs the 3-node cluster from docs/lab/k8s-basics/kind-basics.yaml
	./scripts/verify_k8s_basics.sh

verify-cicd: ## module 7b: Argo CD + canary on a kind cluster; set REPO_URL to your fork
	./scripts/verify_cicd.sh

verify-mlops: ## module 7c: the whole data loop on Compose (about 6 minutes)
	./scripts/verify_mlops.sh

bench-gateways: ## module 5b: Python vs Go gateway on stub backends (needs Go 1.24)
	cd gateway-go && $(MAKE) build
	$(PY) scripts/bench_gateways.py
