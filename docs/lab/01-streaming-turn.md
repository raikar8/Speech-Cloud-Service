# Module 1: One streaming turn

**Goal:** trace a single voice turn from the car's microphone to the car's
speaker, and account for every millisecond of latency.

**Why interviewers care:** "Design a voice assistant" always becomes "where
does the latency go and how do you cut it?" Candidates who say "ASR, then
NLU, then TTS" lose points; candidates who say "they overlap, and here's the
budget" win them.

**Before you start:** module 0 done; venv active.

---

## 1.1 Run one turn and read every message

**Predict:** which of these reaches the car first: the transcript, the
vehicle action or the first audio byte? Roughly how many milliseconds after
the driver stops talking?

**Steps**

```bash
make run-local          # starts asr, tts, nlu, gateway as background processes
sleep 15                # model load + warm-up
make car                # three turns: set temperature, "a bit warmer", navigate
```

**Expected result (reference run):**
```
connected, session e6b52677024b

>> set_temp_22
   partial : SET THE
   partial : SET THE TEMPERA
   partial : SET THE TEMPERATURE TO
   partial : SET THE TEMPERATURE TO TWENTY
   partial : SET THE TEMPERATURE TO TWENTY TWO DE
   partial : SET THE TEMPERATURE TO TWENTY TWO DEGREES
   final   : SET THE TEMPERATURE TO TWENTY TWO DEGREES
   action  : climate.set_temperature {'zone': 'driver', 'celsius': 22}  (+58 ms after end of speech)
   status  : ok
   car-side end-of-speech -> final transcript: 55 ms
   car-side end-of-speech -> first audio: 64 ms
   server timings: {'asr_final_ms': 55, 'nlu_ms': 3, 'tts_first_chunk_ms': 6, 'eos_to_action_ms': 58, 'eos_to_first_audio_ms': 64, 'turn_total_ms': 2998}
   reply audio: 3.52 s -> clients/out/set_temp_22_reply.wav
```

Play `clients/out/set_temp_22_reply.wav` (from Windows: `explorer.exe clients\\out`).

**What to notice**

- Six partials arrive *while* the 2.7 s clip is still streaming: ASR works
  during speech, so at end of speech only the last chunk is left to decode.
- `turn_total_ms` is about 3 s, but the latency that matters is 64 ms: the
  turn total includes the driver speaking.
- The action (58 ms) beats the first audio (64 ms): the car can change the
  temperature before it says so.

**Check:** you can point to the line in `vcl/gateway.py` where the action is
sent, and the line where the first TTS chunk is forwarded.

### Self-test

1. Why does the reply take 3.5 s of audio but the car hears it after 64 ms?
2. What would change if the gateway waited for TTS to finish before sending audio?

<details><summary>Answer</summary>

1. TTS streams: the gateway forwards the first ~100 ms chunk as soon as the
   first clause is synthesized, and the car starts playing while the rest is
   still being produced.
2. Time to first audio would become the full synthesis time of the whole reply
   (hundreds of ms for one sentence, more for long answers), and the gateway
   would hold the whole reply in memory per turn.
</details>

---

## 1.2 Read the protocol

**Goal:** be able to draw the car ↔ gateway message sequence from memory.

**Steps**

1. Read the docstring at the top of `vcl/gateway.py`.
2. Read `run_turn()` in `clients/virtual_car.py`.
3. On paper, draw a sequence diagram with three lifelines: Car, Gateway, Models.
   Include: `start_turn`, binary audio frames, `end_of_speech`, `partial`,
   `final`, `action`, `reply_text`, `tts_start`, binary audio, `turn_done`.

**Check:** compare your drawing with the docstring. Every event that belongs to
a turn carries `turn_id`; audio frames don't (they are bounded by `tts_start`
and `turn_done`).

### Self-test

1. Why does the car send `start_turn` instead of just starting to send audio?
2. Why are audio frames binary WebSocket messages and not JSON with base64?
3. Why is the connection kept open between turns?

<details><summary>Answer</summary>

1. It marks the wake-word moment and gives the turn an id; the gateway opens a
   fresh ASR stream per turn, so each utterance starts with clean decoder state.
2. Base64 adds 33% size and encode/decode CPU at 50 messages per second per
   car. In production you would also compress (Opus) instead of raw PCM.
3. A new TLS + WebSocket handshake over cellular costs one to several round
   trips (100s of ms). Keeping the connection also lets the server push
   (goaway, actions) at any time.
</details>

---

## 1.3 Build the latency budget from measurements

**Goal:** turn the timings into a budget table you can defend.

**Steps**

1. Run ten turns and collect the timings:
   ```bash
   python clients/virtual_car.py clients/audio/*.wav | grep "server timings"
   ```
2. Fill in this table in your notes (median of your runs):

   | Stage | Your median (ms) | Typical production budget |
   |---|---|---|
   | Endpointing (car VAD hangover) | not measured here (see 2.3) | 200-800 |
   | Network, one way | ~0 (localhost; see 8.1) | 30-100 |
   | ASR final after end of speech (`asr_final_ms`) | | 50-150 |
   | NLU (`nlu_ms`) | | <5 rules, 150-400 LLM first token |
   | TTS first chunk (`tts_first_chunk_ms`) | | 80-200 |
   | **End of speech → first audio** | | **< ~1000 at p95** |

3. Add the stages up and compare with `eos_to_first_audio_ms`. They should
   roughly match; any gap is gateway overhead.

**Expected result (reference run):** ASR final 55-80 ms, NLU 2-18 ms, TTS first
chunk 1-130 ms (1 ms when the phrase cache hits), total 65-215 ms.

**Check:** you can say which stage dominates on your machine, and which stage
would dominate in a real car (answer: endpointing, then the network).

### Interview drill

> "Your users say the assistant feels slow. Where do you look first?"

<details><summary>Model answer</summary>

"I split end-of-speech-to-first-audio into stages, per turn, from the car's
timestamps and the server trace: endpointing, network, ASR finalization, NLU,
TTS first chunk. In my lab the cloud stages sum to under 100 ms on CPU, so the
first suspects are endpointing (VAD hangover is often 500 ms or more) and the
cellular round trip. Then I look at p95 rather than the median, and at which
stage's p95 moves with load: that's queueing, which is a capacity problem
rather than a model problem."
</details>

---

## 1.4 Interrupt the overlap (thought experiment, then code reading)

**Goal:** understand what "streaming" buys, stage by stage.

For each change, predict the effect on end-of-speech → first audio, then find
the code that would change:

| Change | Predicted effect | Code that would change |
|---|---|---|
| ASR returns only a final, no partials | | |
| ASR receives the whole utterance only after end of speech | | |
| NLU waits for TTS to finish before sending `action` | | |
| TTS synthesizes the full reply before streaming | | |
| A new WebSocket per turn | | |

<details><summary>Answer</summary>

| Change | Effect | Code |
|---|---|---|
| No partials | first audio unchanged; you lose early UI feedback and the option to start NLU on partials | `Batcher._after_decode` (PARTIAL emit) |
| Whole utterance after EOS | adds the decode time of the whole utterance (module 2.2 measures it: ~200-300 ms more on this CPU) | `Turn._audio_iter` would buffer |
| Action after TTS | action latency becomes TTS time; the car waits to change the temperature | order of sends in `Turn.run` |
| Full synthesis first | first audio = full synthesis time of the reply (module 4.1: ~300-400 ms for two sentences instead of ~5-130 ms) | `TtsService.Synthesize` |
| New WebSocket per turn | + TLS/WebSocket handshake, one or more cellular round trips | car client |
</details>

**Finish:** `make stop-local`. Write your sentence for this module in your
journal, for example: *"In a cascaded voice system the stages overlap; in my
lab the cloud path is under 100 ms, so endpointing and the network decide
perceived latency."*
