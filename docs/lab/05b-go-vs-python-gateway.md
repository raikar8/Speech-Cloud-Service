# Module 5b: Go vs Python for the gateway, measured

**Goal:** answer "should this service be in Go?" with numbers you produced,
and know where the answer is "no".

**Why interviewers care:** language choice is an architecture decision with
cost, latency, hiring and operational consequences. A strong answer names
the workload type first (I/O-bound or compute-bound), then the measurements,
then the trade-offs.

**Time:** 3 hours. **Needs:** Go 1.24 (`sudo apt install golang` or go.dev), `protoc`
with `protoc-gen-go` and `protoc-gen-go-grpc` (only to regenerate code), module 5 done.

> **Verified on every push.** CI job `go-gateway` builds the Go gateway, runs
> its tests with the race detector, builds both images, and runs the exact
> benchmark below. All numbers are from that job (GitHub runner, 4 vCPUs,
> each gateway pinned to **one** core).

---

## 5b.1 Which services could benefit?

| Service | Where its time goes | Would Go help? |
|---|---|---|
| Gateway | holding thousands of WebSockets, JSON and protobuf framing, fan-out to gRPC and HTTP | **yes**: memory per connection, CPU per turn, tail latency |
| ASR / TTS servers | neural network inference inside ONNX Runtime (C++) | **barely**: Python only orchestrates; batching and the model matter far more |
| NLU fast path | a few regexes per request | a little, but it's cheap either way |
| NLU / LLM orchestration | waiting on the LLM | no; the Python ML ecosystem matters more |

So the experiment is the gateway. Read `gateway-go/main.go` next to
`vcl/gateway.py`: same protocol, same admission control, same drain, same
`turn.completed` log line. (What the Go version leaves out is listed at the
top of `main.go`: Opus, Redis context, turn records, capture, tracing.)

---

## 5b.2 Build and test the Go gateway

```bash
cd gateway-go
make gen        # only after changing ../proto/voice.proto (the generated voicepb/ is committed)
make test       # go vet + go test -race
make build      # static binaries: bin/gateway, bin/stubs
ls -la bin/
cd ..
docker build -f gateway-go/Dockerfile -t speech-gateway-go:dev .
docker image ls | grep -E "speech-(cloud-service|gateway-go)"
```

**Expected (CI run):**
```
ok      github.com/raikar8/speech-cloud-service/gateway-go   1.048s
speech-gateway-go:dev      40.7MB
speech-cloud-service:dev   629MB
```

The Go image is one static binary on distroless: no shell, no package
manager, nothing for a scanner to flag except the binary's own dependencies.
The Python image carries an interpreter, numpy, ONNX Runtime and FFmpeg (for
Opus): it's shared by all four services in this lab, but even a gateway-only
Python image would be a few hundred MB.

**Try it with the real stack:** stop the Python gateway and start the Go one
on port 8080 with the same environment variables (`ASR_TARGET`, `TTS_TARGET`,
`NLU_URL`); `python clients/virtual_car.py clients/audio/set_temp_22.wav`
works unchanged. That's the point of a stable car protocol: the
implementation behind it can change.

---

## 5b.3 A fair benchmark: change one thing

The rules that make the comparison worth quoting:

1. **Same protocol, same client, same clip** (`clients/audio/set_temp_22.wav`).
2. **Same backends, and instant ones** (`bin/stubs`: fake ASR, TTS and NLU
   that answer at once), so every millisecond and every CPU second measured is
   the gateway's own.
3. **Same CPU budget:** each gateway is pinned to one core with `taskset`;
   stubs and the load client run on the other cores, so they don't steal from it.
4. **Same features on:** turn records, capture, tracing and Redis are off for
   the Python gateway (the Go one doesn't have them).

```bash
(cd gateway-go && make build)
ulimit -n 65536
python scripts/bench_gateways.py --json /tmp/bench.json
```

**Predict first:** which gateway uses more memory per idle car? By how much?
Where does Python's latency start to climb?

**Expected (CI run):**

| | Python (FastAPI + uvicorn) | Go (net/http + gorilla/websocket) |
|---|---|---|
| startup to ready | 355 ms | 21 ms |
| RSS at start | 75.9 MB | 11.2 MB |
| RSS with 2,000 idle cars | 219.9 MB | 63.5 MB |
| **memory per idle connection** | **73.7 KB** | **26.8 KB** |
| CPU holding 2,000 idle cars (pings) | 0.3 % of a core | 0.15 % |
| 10 cars: p50 / p95 / p99 added latency | 4 / 12 / 16 ms | 0 / 1 / 3 ms |
| 50 cars: p50 / p95 / p99 | 3 / 7 / 13 ms | 1 / 1 / 2 ms |
| **200 cars: p50 / p95 / p99** | **137 / 215 / 313 ms** | **1 / 1 / 4 ms** |
| CPU per turn (200 cars) | 14.8 ms | 4.7 ms |
| **max turns/s on one core** (fast mode) | **88** | **473** |

**A second CI run, same code, an hour later:**

| | Python | Go |
|---|---|---|
| KB per idle connection | 73.8 | 26.1 |
| 200 cars: p50 / p95 / p99 | 948 / 1237 / 1500 ms | 1 / 2 / 8 ms |
| CPU per turn (200 cars) | 21.6 ms | 7.1 ms |
| max turns/s on one core | 49.5 | 296.9 |

Absolute numbers moved a lot (a slower shared runner: Python's ceiling fell from
88 to 50 turns/s, Go's from 473 to 297), but the **ratios** held: about 2.8x
less memory per connection, 3x less CPU per turn, 6x the turns per core.
Shared CI machines are noisy: compare ratios measured in the same run, repeat
runs, and benchmark on the VM type you'll actually deploy before you size a fleet.

---

## 5b.4 Read the results like an architect

**1. At low load, it doesn't matter to the driver.** With 10-50 cars, Python
adds 3-4 ms at the median against a turn budget of several hundred
milliseconds (module 1). If someone says "rewrite it in Go so the assistant
feels faster", the data says no.

**2. At high load per core, it matters a lot.** At 200 cars on one core,
Python's single event loop is saturated: every turn waits for every other
turn's JSON and framing work, and p50 goes from 3 ms to 137 ms. Go spreads
the same work over goroutines with far less CPU per turn (4.7 vs 14.8 ms) and
stays at 1 ms. The knee (module 5) is about 5x further out: 473 vs 88 turns/s.

**3. Memory per connection decides cost for always-connected cars.**
300,000 connected cars × 73.7 KB ≈ 22 GB of gateway RAM in Python vs about
8 GB in Go, before any turn happens. (An earlier measurement in this lab, on
a different VM with tracing and the full stack, saw 203 KB per connection in
Python: always measure on your own build and settings.)

**4. What it means in pods** (from the numbers above, one core per pod,
50 % headroom for spikes and drains):

| Fleet peak | Python pods (≈ 44 turns/s each) | Go pods (≈ 236 turns/s each) |
|---|---|---|
| 1,000 turns/s | 23 | 5 |

That's the business case: fewer gateway nodes, faster scale-out (21 ms vs
355 ms to ready, plus a smaller image to pull), and steadier tail latency.

**5. What it costs.** A second language in the team, a second set of
libraries for metrics, tracing and Kafka, and parity work every time the
protocol changes (the Go gateway here has no Opus, Redis context or turn
records yet). Python can also go further than this benchmark shows: several
worker processes per pod, uvloop, orjson, moving Opus decoding elsewhere. A
common path is to start in Python, measure, and port the gateway alone once
the fleet makes the cost real, keeping the models and ML code in Python.

### Self-test

1. Why pin each gateway to one core instead of letting both use all four?
2. Why would "Python with 4 worker processes" not simply be 4x better here?
3. Name two parts of the stack where Go would *not* help.

<details><summary>Answer</summary>

1. To compare work per core, which is what you pay for. Unpinned, Go would
   also use more cores (good for it, but a different question), and the client
   and stubs would compete with the gateways for CPU.
2. Separate processes share nothing: each holds its own sessions, so drain,
   admission limits and in-memory context are per process; the kernel's load
   balancing of new connections across workers is uneven for long-lived
   WebSockets; and memory per process adds up. It helps throughput, but the
   design gets more complex.
3. ASR and TTS inference (time is in ONNX Runtime's C++ kernels and the
   model; batching and the right VM matter far more) and LLM orchestration
   (waiting on the model; the ecosystem matters more than the language).
</details>

### Interview drill

> "Should we write our voice gateway in Go or Python?"

<details><summary>Model answer</summary>

"It depends on scale, and I'd measure rather than guess. The gateway is
I/O-bound with long-lived connections, which is where Go is strongest. In my
lab, on one core with instant backends, Go used about a third of the memory
per idle connection, a third of the CPU per turn, and handled about 5x the
turns per second before latency rose; at the load where Python's p50 reached
137 ms, Go was at 1 ms. At low load, Python added only a few milliseconds,
which drivers can't feel. So I'd start in Python if the team is
Python-first, and plan the gateway as the first service to port when the
fleet grows, keeping ASR, TTS and NLU in Python with C++ runtimes. The car
protocol stays the contract, so the port is invisible to cars."
</details>

**Journal sentence:** *"Go is worth it for the gateway at scale (about 3x less
memory per connection, 3x less CPU per turn, 5x the turns per core), not for
model servers, and not for latency at low load."*
