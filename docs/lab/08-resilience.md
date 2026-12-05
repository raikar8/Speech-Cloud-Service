# Module 8: Resilience drills

**Goal:** know exactly what the driver experiences when the network is slow,
the car drives into a tunnel, a dependency dies, or the whole fleet
reconnects at once, and have a designed answer for each.

**Why interviewers care:** "What happens when X fails?" is asked about every
box you draw. The best answers name the user-visible effect, the detection
signal and the fallback.

**Before you start:** `make run-local` (Level 0 is enough for every drill here).

---

## 8.1 A cellular network between car and cloud

`tools/netem_proxy.py` sits between the car and the gateway and delays every
chunk in both directions, keeping TCP order. No root, works on WSL.

**Predict:** with 60 ± 20 ms one way, how much will the car's end-of-speech →
first-audio grow, and will the server's own metric change?

```bash
python clients/virtual_car.py clients/audio/set_temp_22.wav clients/audio/call_mother.wav | grep "first audio"
python tools/netem_proxy.py --listen 8090 --target 127.0.0.1:8080 --delay-ms 60 --jitter-ms 20 &
python clients/virtual_car.py --url ws://localhost:8090/v1/voice clients/audio/set_temp_22.wav clients/audio/call_mother.wav | grep -E "first audio|server timings"
kill %1
```

**Expected result (reference run):**

| Path | Car measures | Server reports |
|---|---|---|
| direct | 112 ms, 74 ms | (same) |
| via 60 ± 20 ms | 203 ms, 216 ms | 73 ms, 84 ms |

**What to notice:** the car saw about one extra round trip (~2 × 60 ms) that
no server metric shows: the `end_of_speech` message travels up, the first
audio travels down. Module 2's lesson again: measure from the car.

### Self-test

1. Name three ways to cut network latency for a car fleet.
2. Why Opus instead of raw PCM over cellular?

<details><summary>Answer</summary>

1. Regional deployments close to the cars (and pinning cars to the nearest
   region), keeping one connection open (no handshake per turn), and sending
   the vehicle action before audio; also QUIC/WebRTC transports that cope
   better with loss and handovers.
2. 16 kHz PCM is 256 kbit/s; Opus at 16-24 kbit/s is 10× smaller with good
   speech quality, which matters on weak cellular links and for data costs at
   fleet scale. The cost is encoder CPU on the head unit and a decoder in the gateway.
</details>

---

## 8.2 Tunnels: connections that just die

**Predict:** if every connection is cut every 10 s, what fraction of turns is lost, and do cars recover?

```bash
python tools/netem_proxy.py --listen 8090 --target 127.0.0.1:8080 --delay-ms 40 --cut-every-s 10 &
python loadtest/loadgen.py --url ws://localhost:8090/v1/voice --steps 4 --step-seconds 30 --csv /tmp/cut.csv
kill %1
```

**Expected result (reference run):**
```
 cars  turns  turns/s    p50    p95    p99 act_p95 reconn  status
    4     42     1.28    187    256    264     255      0  {'ok': 31, 'connection_lost': 11}
```

**What to notice:** cuts abort the TCP connection without a close handshake
(like losing signal), so the car only finds out when its next send fails or a
read times out. Every car reconnected with backoff and carried on.

### Self-test

1. How quickly should a car detect a dead connection, and how?
2. The driver was mid-sentence when the tunnel started. What should happen?

<details><summary>Answer</summary>

1. Within a few seconds: application-level pings (the gateway runs WebSocket
   pings every 20 s; a car would use a shorter interval while a turn is active)
   plus a read timeout during a turn.
2. The embedded recognizer, which was running in parallel, takes over:
   vehicle commands still execute on-device (module 3.5); for cloud-only
   requests, tell the driver it can't be done right now and offer to retry when
   back online. Don't silently drop it.
</details>

---

## 8.3 A dependency dies

**Goal:** for each dependency, know what the car sees and what the user hears.

Run each drill, then restore with `make stop-local && make run-local`.

```bash
# TTS down
pkill -f vcl.tts_server
python clients/virtual_car.py clients/audio/set_temp_22.wav | grep -E "action|status"

# NLU down
pkill -f "uvicorn vcl.nlu_service"
python clients/virtual_car.py clients/audio/set_temp_22.wav | grep -E "action|status"

# ASR down
pkill -f vcl.asr_server
python clients/virtual_car.py clients/audio/set_temp_22.wav | grep -E "action|status"
```

**Expected result** (the same cases are covered by `tests/integration/test_pipeline.py`):

| Down | Car receives | Action executed? | What the driver hears |
|---|---|---|---|
| TTS | `error: tts_unavailable, fallback: on_device_tts` | yes | the reply spoken by the car's embedded TTS |
| NLU | `error: nlu_unavailable, fallback: on_device` | no (from the cloud) | the embedded NLU's handling, or "I can't do that right now" |
| ASR | `error: asr_unavailable, fallback: on_device` | no (from the cloud) | the embedded recognizer's result |

**What to notice:** the order of work matters. Because the action is sent
before TTS starts, a TTS outage costs a voice, not the temperature change.

### Self-test

1. What should the gateway do on the *next* turn after three NLU failures in a row?
2. Which of these failures should page someone at 3 a.m.?

<details><summary>Answer</summary>

1. Open a circuit breaker: tell cars `nlu_unavailable` immediately for a
   short period instead of waiting for timeouts, then probe with one request
   before closing it again. Cars meanwhile run on-device.
2. Any that breaks the SLO or the error-budget burn rate (module 6.3). In
   practice: ASR or NLU unavailable at fleet level pages; a TTS outage with
   working on-device fallback may be a ticket rather than a page, depending on
   your promise to users.
</details>

---

## 8.4 Reconnect storm

**Scenario:** a cellular outage ends, or an over-the-air update finishes, and
thousands of cars reconnect within seconds.

**Predict:** cap the gateway at 20 sessions and connect 60 cars at once. What
happens to the 20 that get in, and to the 40 that don't?

```bash
pkill -f vcl.gateway; sleep 1
GATEWAY_MAX_SESSIONS=20 nohup python -m vcl.gateway > /tmp/vcl/gateway.log 2>&1 &
sleep 3
python loadtest/loadgen.py --steps 60 --step-seconds 40 --ramp-seconds 0 --csv /tmp/storm.csv
curl -s localhost:8080/metrics/ | grep '^gateway_rejected_sessions_total'
```

**Expected result (reference run, 2 vCPUs):**
```
 cars  turns  turns/s    p50    p95    p99 act_p95 reconn  status
   60    773    16.54    259    497    596     486      0  {'busy_capacity': 540, 'ok': 233}
gateway_rejected_sessions_total{reason="capacity"} 540.0
```

**What to notice:** the gateway answered 540 connection attempts with `busy`
and close code 1013 in milliseconds, so the 20 admitted cars kept working.
The cars waiting outside retried with **jittered exponential backoff**
(`car()` in `loadtest/loadgen.py`), which spreads the retries out instead of
hammering in lockstep.

### Self-test

1. Why jitter, if backoff already spaces retries out?
2. At fleet scale, what else protects you from a storm?

<details><summary>Answer</summary>

1. Without jitter, every car that failed at the same moment retries at the
   same moments (1 s, 2 s, 4 s...), recreating the spike each time. Jitter
   spreads them across the interval.
2. Connection-rate limits at the load balancer or gateway, `retry_after_ms`
   hints the car obeys, autoscaling the gateway on connection rate, spare
   warm capacity, and for planned events (OTA updates) staggering by vehicle
   cohort on the fleet side.
</details>

---

## 8.5 Design exercise: a per-stage deadline

`TURN_TIMEOUT_S` (30 s) covers the *whole* turn, including the time the driver
speaks. That is a safety net, not a latency guarantee.

**Task (stretch, no reference solution):** change `Turn.run` in
`vcl/gateway.py` so that after end of speech the rest of the turn must finish
within a budget (for example 2 s to first audio), and a slow NLU or TTS
triggers the fallback path instead of a long wait. Add an integration test
that starts a deliberately slow NLU (for example a tiny FastAPI app that
sleeps 5 s) and asserts the car gets an error with a fallback in under 2.5 s.

### Interview drill

> "Walk me through what happens when your speech backend has a bad day."

<details><summary>Model answer</summary>

"I designed for it per failure. Slow cellular links add a round trip the
server can't see, so latency SLOs use car-side timestamps. Tunnels kill
connections without a close, so the car pings, times out reads and reconnects
with jittered backoff, while the embedded recognizer covers vehicle commands.
If a cloud service dies, the gateway returns an error with a fallback hint
within milliseconds: TTS down still executes the action because actions are
sent before audio. When the fleet reconnects at once, the gateway admits up to
its limit and refuses the rest fast. In my lab, 540 refusals kept 20 sessions
healthy. And every one of these has a drill or a test."
</details>

**Finish:** `make stop-local`. Journal sentence, for example: *"For every
box: the user-visible effect, the signal that detects it, and the fallback,
each one drilled."*
