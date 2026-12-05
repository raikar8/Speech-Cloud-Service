# Module 2: Streaming ASR internals

**Goal:** explain what a streaming recognizer does between "audio arrives" and
"final transcript", and tune its three big knobs (endpointing, tail padding,
batching) with measurements instead of guesses.

**Why interviewers care:** "How do you decide the user stopped talking?" and
"How does one GPU serve hundreds of cars?" are standard deep-dive questions.
Your background in acoustics makes the noise exercise (2.6) a strong story.

**Before you start:** `make run-local`, wait 15 s. The ASR service listens on
`127.0.0.1:50051` and exposes metrics on `:9101`. To restart only ASR with a
different setting:

```bash
pkill -f vcl.asr_server
ASR_ENDPOINT_SILENCE_S=0.4 nohup python -m vcl.asr_server > /tmp/vcl/asr.log 2>&1 &
```

ASR settings (environment variables, defaults in brackets): `ASR_ENDPOINT_SILENCE_S` [0.8],
`ASR_TAIL_PADDING_S` [0.6], `ASR_MAX_STREAMS` [32], `ASR_NUM_THREADS` [2],
`ASR_BATCH_INTERVAL_MS` [5].

---

## 2.1 Partials: fast, useful, and unstable

**Predict:** do partial transcripts only ever grow, or can earlier words change?

**Steps**

```bash
python clients/virtual_car.py clients/audio/play_jazz.wav clients/audio/open_window.wav
```

**Expected result (reference run):**
```
>> play_jazz
   partial : PLAY SOME
   partial : PLAY SOME JARZ
   partial : PLAY SOME JARZ MUS
   partial : PLAY SOME JARZ MUSIC
   final   : PLAY SOME JARZ MUSIC
>> open_window
   partial : OPEN
   partial : OPENED THE
   partial : OPENED THE DRIVER
   partial : OPENED THE DRIVER WI
   partial : OPENED THE DRIVER WINDOW
   final   : OPENED THE DRIVER WINDOW
```

**What to notice:** partials contain half words ("MUS", "WI") and mistakes
that survive into the final ("JARZ"). And earlier words can *change*: "OPEN"
became "OPENED" once more audio arrived. (The NLU accepts "opened the window"
for exactly this reason; see module 3.)

**Read the code:** `Batcher._after_decode` in `vcl/asr_server.py` emits a
PARTIAL whenever the text changes, and a FINAL on endpoint or end of input.

### Self-test

1. Name two uses of partials in a car.
2. Why is it risky to execute a vehicle action on a partial?

<details><summary>Answer</summary>

1. Live captions on the head-unit screen (the driver sees they're heard), and
   speculative work: start NLU or prefetch a navigation search on a stable prefix.
2. Partials change. "Open the window" might become "open the window a bit"
   or "open the window settings". Only finals (or a stability score above a
   threshold) should drive actions.
</details>

**Stretch:** in `vcl/gateway.py`, start an NLU request on each partial and
cancel it when a newer partial arrives. Measure how much `eos_to_action_ms`
drops, and count wasted NLU calls.

---

## 2.2 Streaming vs "upload then recognize"

**Goal:** see, in numbers, why ASR must run *during* speech.

**Predict:** if the whole clip arrives at once at end of speech, how much
longer does the final take than when audio streams in real time?

**Steps**

```bash
python tools/asr_eval.py --realtime      # audio paced like a microphone
python tools/asr_eval.py                 # whole clip pushed at once
```

**Expected result (reference run, 2-vCPU VM):**

| Mode | Final latency after end of speech, median |
|---|---|
| real time (streaming) | 91 ms |
| whole clip at once | 280 ms |

**Why:** in real time, the recognizer decodes chunks while the driver talks;
at end of speech only the last chunk is left. Pushed at once, the whole
utterance is decoded *after* end of speech.

### Interview drill

> "Why not record the utterance and send it to a batch ASR API?"

<details><summary>Model answer</summary>

"Latency and feedback. With streaming, decoding overlaps with speech, so the
final arrives roughly one chunk after the user stops; in my lab that was about
90 ms versus 280 ms for the same clips decoded after the fact, and the gap
grows with utterance length. Streaming also gives partials for live captions
and server-side endpointing. Batch ASR is fine for offline work like
re-transcribing logs for training."
</details>

---

## 2.3 Endpointing: who decides the driver has stopped?

**Goal:** understand the biggest single latency term in a voice assistant,
and why server-side metrics hide it.

Two options exist:
- **Car VAD** (default in the lab): the car sends `end_of_speech`.
- **Server endpointing**: the car keeps streaming; the ASR declares the end
  after `ASR_ENDPOINT_SILENCE_S` of trailing silence.

**Predict:** with server endpointing at 0.8 s, what will the *server* report
as `eos_to_first_audio_ms`, and what will the *car* measure?

**Steps**

1. Car VAD:
   ```bash
   python clients/virtual_car.py clients/audio/set_temp_22.wav
   ```
2. Server endpointing at 0.8 s (default):
   ```bash
   python clients/virtual_car.py --server-endpointing clients/audio/set_temp_22.wav
   grep turn.completed /tmp/vcl/gateway.log | tail -1     # look for "endpoint_by":"server"
   ```
3. Server endpointing at 0.4 s: restart ASR with `ASR_ENDPOINT_SILENCE_S=0.4` (see top of this page) and repeat step 2.

**Expected result (reference run):**

| Mode | Car measures (end of speech → first audio) | Server reports `eos_to_first_audio_ms` |
|---|---|---|
| Car VAD | 82 ms | 81 ms |
| Server endpointing, 0.8 s | 797 ms | 14 ms |
| Server endpointing, 0.4 s | ~400-500 ms | ~10 ms |

**What to notice:** with server endpointing the server's own metric looks
excellent, because its clock starts when *it* decided the turn ended. The
driver waited the whole silence window. This is why you measure from the car.

### 2.3b The cost of a short window

**Predict:** what happens to a driver who pauses for 0.6 s in the middle of a sentence?

```bash
python tools/make_pause_clip.py set_temp_22 turn_on_ac --pause 0.6 --out /tmp/pause.wav
# ASR at 0.8 s (default):
python clients/virtual_car.py --server-endpointing /tmp/pause.wav
# restart ASR with ASR_ENDPOINT_SILENCE_S=0.4, then:
python clients/virtual_car.py --server-endpointing /tmp/pause.wav
```

**Expected result (reference run):**

| Window | Final transcript | Car-side latency |
|---|---|---|
| 0.8 s | SET THE TEMPERATURE TO TWENTY TWO DEGREES TURN ON THE AIR CONDITIONING | 1353 ms |
| 0.4 s | SET THE TEMPERATURE TO TWENTY TWO DEGREES | 0 ms (*) |

(*) "0 ms" means the final arrived while the clip was still playing: the ASR
cut the driver off, and "turn on the air conditioning" was lost.

### Self-test

1. Why not just use 0.2 s everywhere?
2. Name two signals better than silence alone for deciding end of turn.
3. Which side should own endpointing in a car, and why?

<details><summary>Answer</summary>

1. People pause mid-sentence (thinking, reading a street name, a passing truck).
   A short window cuts them off; the 0.6 s pause above was enough to lose half a request.
2. A semantic end-of-turn model (is the sentence grammatically complete? "set
   the temperature to" is not), prosody (falling pitch at the end of a
   statement), and the dialog state (a yes/no question expects a short answer,
   so the window can be shorter).
3. Usually the car: its VAD runs on the clean, echo-cancelled beamformed signal
   with zero network delay and can stop streaming (saving bandwidth). The
   server still keeps an endpoint rule as a safety net. Either way, the car
   must report its own timestamps.
</details>

### Interview drill

> "Your p95 latency dashboard says 150 ms but users complain it's slow. What's going on?"

<details><summary>Model answer</summary>

"The dashboard probably starts its clock at the server's end-of-turn decision.
Endpointing silence happens before that and is invisible to the server. In my
lab, server endpointing at 0.8 s showed 14 ms on the server and about 800 ms in
the car. I'd add car-side timestamps for end of speech, first audio played and
VAD hangover, and alert on the car-side metric. Then tune endpointing per
context with a semantic end-of-turn model rather than a fixed silence."
</details>

---

## 2.4 Tail padding: an accuracy vs latency knob

**Goal:** measure a trade-off and choose a value with data.

At end of speech the server appends `ASR_TAIL_PADDING_S` of silence, so the
model's look-ahead (right context) can flush the last word.

**Predict:** what happens to WER and to final latency at 0.2 s, 0.6 s and 1.0 s?

**Steps:** for each value, restart ASR and run the evaluation.

```bash
for pad in 0.2 0.6 1.0; do
  pkill -f vcl.asr_server; sleep 1
  ASR_TAIL_PADDING_S=$pad nohup python -m vcl.asr_server > /tmp/vcl/asr.log 2>&1 &
  echo "== tail padding $pad s"; python tools/asr_eval.py --realtime | tail -1
done
```

**Expected result (reference run):**

| Tail padding | WER | Final latency (median) | Typical error |
|---|---|---|---|
| 0.2 s | 12.2% | 29 ms | last word cut: "MAKE IT A BIT WARM", "TURN ON THE AIR CONDITION" |
| 0.6 s | 4.9% | 91 ms | none from padding |
| 1.0 s | 4.9% | 132 ms | none; just slower |

**Check:** you can explain why WER stops improving after 0.6 s while latency
keeps rising, and you've picked a value for this model.

### Self-test

1. Why does a *different* model need a different tail padding?
2. 41 words is a tiny test set. How would you make this decision in production?

<details><summary>Answer</summary>

1. The padding must cover the model's right context (how many future frames
   the encoder looks at before emitting a token) plus its chunk size. A model
   exported with a different chunk or look-ahead needs a different value.
2. Thousands of utterances from real in-cabin recordings, stratified by speed,
   accent, noise and utterance length; WER and final-latency distributions per
   setting; plus an A/B on live traffic for word-cut-off rate.
</details>

---

## 2.5 Batching: one model step, many cars

**Goal:** see cross-stream batching happen, and know where it lives in code.

**Read:** `Batcher._run` in `vcl/asr_server.py`. One thread owns the model.
Every loop it gathers every stream with enough audio buffered (`is_ready`) and
decodes them together with `decode_streams()`.

**Steps**

```bash
curl -s localhost:9101/metrics | grep -E "^asr_batch_size_(count|sum)"     # before
python loadtest/loadgen.py --steps 24 --step-seconds 30 --csv /tmp/b.csv
curl -s localhost:9101/metrics | grep -E "^asr_batch_size_(count|sum|bucket)"
```

Mean batch size = Δsum / Δcount across the two readings.

**Expected result (reference run, 24 cars):** batch sizes up to 16; most
steps had 1-4 streams, under heavy load 8+.

### Self-test

1. Why does batching cut cost but can add latency?
2. What is the GPU equivalent of this batcher?

<details><summary>Answer</summary>

1. One step over N streams costs far less than N separate steps (shared
   weights, better hardware utilization; module 5.4 measures 16 streams at
   about 8× the cost of one). But a stream may wait for the current step to
   finish before its chunk is processed: that wait is the latency cost, bounded
   by the step time.
2. A sequence batcher (for example Triton's): it keeps per-stream state slots
   on the GPU and batches the next chunk of every active sequence. For LLMs the
   analogue is continuous batching (vLLM, TensorRT-LLM).
</details>

---

## 2.6 Noise: what road noise does to WER (acoustics special)

**Goal:** quantify robustness, and connect your acoustics work to ASR quality.

`tools/add_noise.py` mixes noise at a target SNR. The default "road" colour is
low-pass filtered noise (most energy below a few hundred Hz, like tyre and
engine noise); "white" spreads energy across the whole band.

**Predict:** at the same 10 dB SNR, which hurts WER more: road or white noise?

**Steps**

```bash
for snr in 20 10 5 0; do
  python tools/add_noise.py --snr $snr --out /tmp/audio_snr$snr
  echo "road $snr dB: $(python tools/asr_eval.py --audio-dir /tmp/audio_snr$snr | tail -1)"
done
python tools/add_noise.py --snr 10 --colour white --out /tmp/audio_w10
echo "white 10 dB: $(python tools/asr_eval.py --audio-dir /tmp/audio_w10 | tail -1)"
```

**Expected result (reference run):**

| Noise | SNR | WER |
|---|---|---|
| road | 20 dB | 4.9% |
| road | 10 dB | 4.9% |
| road | 5 dB | 7.3% |
| road | 0 dB | 12.2% |
| white | 10 dB | 12.2% |

**Why:** speech intelligibility lives mostly in 1-4 kHz (consonants). Road
noise concentrates below that, so at the same overall SNR it masks far less of
the speech-relevant band. A single broadband SNR number hides this; band-wise
SNR (or a speech-weighted measure) predicts ASR accuracy better.

### Interview drill

> "How does the in-car front end affect cloud ASR accuracy?"

<details><summary>Model answer</summary>

"Directly. The cloud model only sees what the front end gives it. In my lab,
low-frequency road noise barely moved WER until 5 dB SNR, while white noise
at 10 dB was as harmful as road noise at 0 dB, because it masks the
consonant band. So the front end's job is to protect the 1-4 kHz band:
beamforming toward the driver, AEC so the assistant's own TTS doesn't leak back,
and noise suppression tuned not to smear consonants. I'd evaluate the whole
chain, front end plus ASR, on WER per noise condition, not on SNR improvement alone."
</details>

**Stretch:** record your own voice (16 kHz, mono, 16-bit WAV; Audacity
works) saying the eight commands, add the files to a new folder with a
matching `transcripts.json`, and run `tools/asr_eval.py --audio-dir` on it.
Your real voice is the honest test set.

**Finish:** restore defaults (`make stop-local && make run-local`). Journal
sentence, for example: *"Endpointing is the biggest latency term, invisible to
server metrics; tail padding trades WER for latency; road noise hurts less
than white noise at equal SNR."*
