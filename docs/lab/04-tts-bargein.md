# Module 4: Streaming TTS and barge-in

**Goal:** make the assistant start talking fast, keep TTS cheap under load,
and let the driver interrupt it cleanly.

**Why interviewers care:** "time to first audio" is the TTS metric that
matters, and barge-in is where cloud design meets in-car acoustics (AEC), a
natural place for your background to show.

**Before you start:** `make run-local`. TTS listens on `127.0.0.1:50052`,
metrics on `:9102`. TTS settings: `TTS_WORKERS` [2], `TTS_NUM_THREADS` [1],
`TTS_CACHE_SIZE` [256].

---

## 4.1 Time to first audio vs total synthesis

**Predict:** for two sentences (~7 s of speech), how long until the first
audio chunk, and how long until all audio is synthesized?

**Steps**

```bash
python tools/tts_probe.py --repeat 2 "Rerouting to the nearest charging station, which is about fourteen minutes away. Your arrival time changes by six minutes."
```

Use a sentence you haven't used before, otherwise the phrase cache answers.

**Expected result (reference run):**
```
first chunk    174 ms | all audio    506 ms | 7.68 s of speech in 78 chunks | RTF 0.066
first chunk      1 ms | all audio      5 ms | 7.68 s of speech in 78 chunks | RTF 0.001
```

**What to notice:** the car can start speaking after ~170 ms, not ~500 ms. The
real-time factor (RTF) of 0.066 means one CPU core produces ~15 s of speech
per second, so TTS is cheap per turn but adds up at fleet scale. The second
call is the phrase cache.

---

## 4.2 Clauses decide time to first audio

**Goal:** see why the TTS splits text into clauses, and why the NLU or LLM's
punctuation matters to latency.

**Predict:** same length of text, one long clause without punctuation. First chunk time?

```bash
python tools/tts_probe.py "Rerouting to the nearest fast charging station which is about seventeen minutes away and your arrival time changes by nine minutes"
```

**Expected result (reference run):**

| Text | First chunk | All audio |
|---|---|---|
| with commas and full stops (4.1) | 174 ms | 506 ms |
| one clause, no punctuation | 491 ms | 499 ms |

**Read:** `split_clauses()` and `Synthesize()` in `vcl/tts_server.py`. While
clause 1 streams, clause 2 is already being synthesized (`asyncio.ensure_future` on the next clause).

### Self-test

1. An LLM writes long sentences with few commas. What do you do?
2. Why not split into single words?

<details><summary>Answer</summary>

1. Instruct short spoken sentences in the system prompt, split on more
   boundaries (conjunctions, a maximum clause length), and stream LLM tokens
   into TTS so the first clause starts as soon as it's complete.
2. Prosody: intonation and rhythm are planned over a phrase. Word-by-word
   synthesis sounds robotic, and per-call overhead grows.
</details>

---

## 4.3 The phrase cache and the worker pool under load

**Goal:** see which TTS optimisation actually matters at load, and learn that
adding workers doesn't add CPU.

**Steps:** run the same load with three TTS configurations. For each, restart
TTS, run the load, then read the metrics.

```bash
run_tts() {   # usage: run_tts <workers> <cache_size>
  pkill -f vcl.tts_server; sleep 1
  TTS_WORKERS=$1 TTS_CACHE_SIZE=$2 nohup python -m vcl.tts_server > /tmp/vcl/tts.log 2>&1 &
  sleep 8
  python loadtest/loadgen.py --steps 16 --step-seconds 40 --think 0.2,0.8 --csv /tmp/t.csv | sed -n 2p
  curl -s localhost:9102/metrics | awk '/^tts_queue_wait_seconds_sum/{s=$2}/^tts_queue_wait_seconds_count/{c=$2}END{printf "queue wait mean %.0f ms over %d synthesized clauses\n", 1000*s/c, c}'
}
run_tts 1 256     # cache on, 1 worker
run_tts 1 0       # cache off, 1 worker
run_tts 2 0       # cache off, 2 workers
```

**Expected result (reference run, 16 cars, 2 vCPUs shared with ASR):**

| Config | Clauses synthesized | Queue wait (mean) | End of speech → first audio p95 |
|---|---|---|---|
| cache on, 1 worker | 16 | 55 ms | 402 ms |
| cache off, 1 worker | 393 | 142 ms | 1108 ms |
| cache off, 2 workers | 393 | 56 ms | 1072 ms |

**What to notice:**

- The cache removed ~96% of synthesis (the test set has eight fixed replies)
  and cut p95 by almost 3×. In a car, confirmations ("Okay, setting the
  temperature to 22 degrees") repeat constantly.
- A second worker cut queue wait, but end-to-end p95 barely moved: on 2 vCPUs
  ASR and TTS were already competing for the same cores. More workers move the
  queue; only more CPU (or less work) removes it.

### Self-test

1. What's in the cache key, and what else could go into it?
2. When must the cache be emptied?
3. Which metric would trigger TTS autoscaling, and why not CPU?

<details><summary>Answer</summary>

1. Lower-cased clause text and speed. Voice id, language and model version
   belong in it too once there are several.
2. On a voice or model update (old audio sounds different), and for anything
   personal (names, addresses) it shouldn't hold at all, or only per session.
3. Queue wait p95 (`tts_queue_wait_seconds`): it rises before users notice and
   it directly measures "not enough workers or CPU". CPU can be 100% while
   latency is fine (batched, cached work) or low while a lock causes queuing.
</details>

### Interview drill

> "TTS is getting expensive as the fleet grows. What do you do?"

<details><summary>Model answer</summary>

"First measure what's synthesized: in my lab a phrase cache removed most
synthesis and cut p95 almost 3× under load, because car replies are highly
repetitive. Then template the variable parts (cache 'Okay, setting the
temperature to', synthesize only the number), stream clause by clause so
latency doesn't depend on reply length, and scale TTS on queue wait. I'd also
check placement: adding workers on a saturated node only moves the queue,
which I saw directly when a second worker halved queue wait but left p95 unchanged."
</details>

---

## 4.4 Barge-in

**Goal:** understand what really happens when the driver interrupts, and why
every turn event carries `turn_id`.

**Steps**

1. Interrupt 300 ms after the reply starts, then make a normal request:
   ```bash
   python clients/virtual_car.py --barge-in-ms 300 clients/audio/open_question.wav clients/audio/set_temp_22.wav
   grep '"status":"cancelled"' /tmp/vcl/gateway.log | wc -l
   ```
2. Read `Session._cancel_turn` in `vcl/gateway.py` and the `turn_id` filter in `run_turn()` in `clients/virtual_car.py`.
3. Run the two tests that protect this:
   ```bash
   python -m pytest tests/integration/test_pipeline.py -q -k "barge or stale"
   ```
4. Break it: in `clients/virtual_car.py` replace
   `if ev.get("turn_id") not in (None, turn_id):` with `if False:`, rerun step 3,
   then `git checkout clients/virtual_car.py`.

**Expected result:**

- Step 1: both turns finish; the first shows `status : barged_in`. Whether the
  server logged a `cancelled` turn depends on timing: short replies are often
  fully sent before the cancel arrives.
- Step 4: `test_stale_events_from_an_unread_turn_are_ignored` fails with
  `assert 'TEMPERATURE' in 'NAVIGATE TO THE AIRPORT'`: the car took the old
  turn's transcript for the new one.

**What to notice:** the gateway forwards TTS audio faster than real time, so
by the time the driver interrupts, much of the reply is already sitting in the
car's buffer. Barge-in is therefore mostly a **car-side** action: stop
playback at once (your AEC keeps the microphone usable while the assistant
talks), start a new turn, and send `cancel` so the cloud stops generating a
long answer.

### Self-test

1. Why can't the car simply use "the next `turn_done`" as the end of its new turn?
2. What does AEC have to do with barge-in?
3. Name two server-side costs saved by `cancel` on long LLM answers.

<details><summary>Answer</summary>

1. Events from the abandoned turn can still be in flight or unread; the next
   `turn_done` may belong to the old turn. Tagging every event with `turn_id`
   (and bounding audio with `tts_start`/`turn_done`) makes ownership explicit.
   This was a real bug found while building the lab.
2. Without echo cancellation the microphone hears the assistant's own voice,
   so the wake word or VAD fires on TTS output, or the driver's interruption is
   masked. AEC uses the TTS playback as the reference signal and removes it,
   so the driver can talk over the assistant.
3. LLM tokens (GPU time and cost) and TTS synthesis for audio nobody will hear;
   also bandwidth to the car.
</details>

**Finish:** restore defaults (`make stop-local && make run-local` or just
`make stop-local`). Journal sentence, for example: *"Clause streaming sets
time to first audio; the phrase cache sets the TTS bill; barge-in lives in
the car, with turn ids keeping the protocol honest."*
