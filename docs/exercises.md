# Lab exercises: each one gives you something concrete to say in an interview

Do them in order. Each exercise has: what to do, what to look at, and the
sentence you should be able to say afterwards.

## 1. One turn, end to end (Level 0)
`make run-local && make car`

Look at the virtual car output: partials arrive while audio is still
streaming, the `action` arrives before the first audio byte, and the server
timings split the latency into `asr_final_ms`, `nlu_ms`, `tts_first_chunk_ms`.

> "Perceived latency is end-of-speech to first audio byte. Every stage
> streams, so the vehicle command is executed ~70 ms after the driver stops
> talking and the voice starts ~100 ms after; TTS synthesis of the full
> reply doesn't matter, only time to first chunk."

Note: the car's VAD hangover (silence it waits for before declaring
end-of-speech, typically 300-700 ms) comes *before* this number. User-perceived
latency = VAD hangover + end-of-speech-to-audio. Endpointing is often the
biggest single term.

## 2. Context outside the pod
Start Redis (`docker run -d -p 6379:6379 redis:7-alpine`) and run the gateway
with `REDIS_URL=redis://localhost:6379/0`. Run `set_temp_22.wav`, note the
session id, restart the gateway, then
`python clients/virtual_car.py --session-id <id> clients/audio/warmer.wav`.
"A bit warmer" still becomes 23 degrees on the new gateway process.

> "Gateway pods are disposable because dialog context lives in Redis. A car
> can reconnect to any pod. Redis being down degrades context, it never
> fails the turn."

## 3. Barge-in
`python clients/virtual_car.py --barge-in-ms 300 clients/audio/open_question.wav clients/audio/set_temp_22.wav`

The gateway streams audio faster than real time, so a short reply has often
been fully sent before the driver interrupts. Barge-in is therefore mostly a
*car-side* action (stop playback, the in-car AEC keeps the mic usable during
playback), plus a `cancel` so the server stops work on long replies.
Every turn event carries `turn_id` so the car can discard stale events -
that bug was found while building this lab.

## 4. Find the knee (load test)
`make load` (asyncio) or `make locust` (Locust).

Read `loadtest/results.csv`: p95 stays flat, then bends upward. On a 2-vCPU
test VM the bend came between 8 and 16 concurrent cars (p95 161 -> 313 ms; a
rerun gave 183 -> 308 ms).
Your laptop will differ: that is the point of measuring.

> "I size from the measured knee, not from CPU%. The scaling threshold is the
> concurrency one step before the knee, minus a margin."

## 5. Admission control
Restart ASR with `ASR_MAX_STREAMS=3` and run `loadgen.py --steps 8`.
Rejected turns return `asr_busy` + `fallback: on_device` within milliseconds,
and the accepted turns keep their latency.

> "Fail fast and let the car fall back to on-device ASR/NLU for vehicle
> commands, instead of letting every driver's latency degrade."

## 6. gRPC load balancing (Compose or kind)
Compose: `docker compose ... up --scale asr=3`, then run a load test and look
at the Grafana panel "ASR streams per replica". Then set
`GRPC_LB_POLICY: pick_first` and repeat - one replica takes everything.

kind: compare `ASR_TARGET=asr.voice.svc...` (ClusterIP, L4) with
`asr-headless...` + `round_robin`.

> "Kubernetes Services balance per connection. gRPC multiplexes all calls on
> one HTTP/2 connection, so you need per-call (L7) balancing: client-side
> round_robin over a headless service, Envoy, or a mesh. Each turn is pinned
> to one ASR pod for its duration because the decoder state lives there."

## 7. Graceful drain / rolling update
Local: open a session, start a turn, `curl -X POST localhost:8080/admin/drain`.
kind: `kubectl -n voice rollout restart deploy/gateway` while `make load` runs.
Expect zero failed turns: idle cars get `goaway` (close 1012) and reconnect,
the in-flight turn completes first, readiness turns 503.

## 8. Batching = cost
`curl localhost:9101/metrics | grep asr_batch_size` under load. Then
`make profile`: one stream costs ~0.07 of real time, 16 streams together ~0.54.

> "Batching across streams is why one model instance serves many cars. On
> GPU this is Triton's sequence batcher; on LLMs, continuous batching."

## 9. Size the fleet and pick the machine
`make profile` on your laptop, then
`python sizing/capacity_calculator.py --profile sizing/profile_<host>.json --cars 300000`.
Try the VM shapes; see which resource is the binding one. See the guide's
"choosing machines" section for GPU-bound and memory-bound cases.

## 10. Traces and logs (Compose)
Open Jaeger (http://localhost:16686), pick service `gateway`, open a `turn`
trace: spans for `asr.recognize`, `nlu.understand`, `tts.synthesize` across
four services. Gateway logs have one `turn.completed` JSON line per turn with
all timings and **no transcript text** (PII).

## 11. Kill a pod mid-turn (kind)
`kubectl -n voice delete pod -l app=asr --wait=false` during load. Watch
which turns fail (`asr_unavailable`), how fast readiness removes the pod,
and whether the PDB protected you during a node drain
(`kubectl drain <node> --ignore-daemonsets`).

## 12. Swap in a managed service (Azure)
Write an adapter that implements the same `Asr` gRPC contract on top of
Azure AI Speech streaming recognition. Nothing else changes - that is why
the contract is a `.proto`, and why "build vs buy" is a per-tier decision.

## 13. Hybrid arbitration: embedded vs cloud vs LLM
`python clients/hybrid_arbiter.py` prints nine scenarios (tunnel, privacy
mode, slow cloud, LLM proposing an out-of-range action...). Change the
thresholds (`HIGH_CONF`, `LOW_CONF`, `DEADLINE_MS`) and predict each outcome
before you run it.

> "Vehicle commands the device is sure about execute on-device without
> waiting for the cloud; knowledge requests wait for the cloud; the LLM is
> the last resort inside the cloud, and nothing it proposes reaches the car
> without a whitelist and range check."

## 14. Break it on purpose (tests)
`make test`, then remove one safeguard and run it again: the stale `turn_id`
filter in `clients/virtual_car.py`, the `ASR_MAX_STREAMS` check in
`vcl/asr_server.py`, or `enableServiceLinks: false` in `deploy/k8s/` (the kind
job in CI goes red: pods crash because Kubernetes injects `ASR_PORT=tcp://...`).

> "I verify safeguards by mutating them and watching a test fail; a test that
> can't fail proves nothing."
