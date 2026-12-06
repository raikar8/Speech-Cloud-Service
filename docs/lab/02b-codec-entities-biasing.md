# Module 2b: Codec, entities and contextual biasing

**Goal:** make three changes a production in-car system needs, and measure
each one: compress the uplink with Opus, measure accuracy on the words that
matter (entities), and bias recognition towards each driver's own names and places.

**Why interviewers care:** "How much mobile data does your system use?", "Your
WER is 5 %, so why do users complain?", "How do you recognize contact names?"
These separate people who have shipped speech products from people who have
only trained models.

**Time:** 3 hours. **Needs:** module 2 done, the services running natively
(`make run`) or with Compose.

> **Verified in CI.** `tests/integration/test_data_and_codec.py` checks the Opus
> uplink, the bitrate and the biasing fix on every push. The tables below are
> from a reference run on a 2-vCPU cloud VM.

---

## 2b.1 What the car sends today, and what it costs

The lab's car sends raw 16 kHz, 16-bit PCM: 16,000 × 2 bytes = 32 KB per
second = **256 kbit/s** while the driver speaks.

**Predict:** a fleet of 300,000 cars, 8 commands per car per day, 3 s of speech
each. How much uplink data per month?

<details><summary>Answer</summary>

300,000 × 8 × 3 s × 32 KB ≈ 230 GB per day, about 7 TB per month, only for
the microphone audio. Every car pays for it on a cellular plan, and on a weak
cell a 256 kbit/s stream stalls, which shows up as late finals.
</details>

---

## 2b.2 Opus on the uplink

The car encodes each 20 ms frame with Opus; the gateway decodes back to PCM
before ASR (`vcl/codec.py`), so nothing behind the gateway changes. The car
says which codec it uses in `hello`:

```json
{"type": "hello", "device_id": "...", "codec": "opus", ...}
```

```bash
python clients/virtual_car.py --codec opus clients/audio/set_temp_22.wav
python tools/asr_eval.py --codec opus --bitrate 24000
```

**Expected (reference run, clean clips):**

| Uplink | kbit/s actually sent | WER | Entity errors |
|---|---|---|---|
| PCM16 | 256.0 | 4.9 % | 1/8 |
| Opus 32 kbit/s | 21.9 | 4.9 % | 1/8 |
| Opus 24 kbit/s | 16.9 | 4.9 % | 1/8 |
| Opus 16 kbit/s | 12.1 | 4.9 % | 1/8 |
| Opus 8 kbit/s | 6.3 | 4.9 % | 1/8 |

Opus is variable bitrate, so it sends less than the target on easy audio.
On these clean clips, even 8 kbit/s costs nothing. **Don't stop here.**

---

## 2b.3 Test the codec where it hurts: in noise

```bash
for snr in 10 5; do
  python tools/add_noise.py --snr $snr --out /tmp/audio_snr$snr
  cp clients/audio/expected.json /tmp/audio_snr$snr/
  for br in 24000 12000 8000; do
    python tools/asr_eval.py --audio-dir /tmp/audio_snr$snr --codec opus --bitrate $br | tail -1
  done
  python tools/asr_eval.py --audio-dir /tmp/audio_snr$snr | tail -1
done
```

**Expected (reference run):**

| Signal-to-noise | PCM16 | Opus 24 kbit/s | Opus 12 kbit/s | Opus 8 kbit/s |
|---|---|---|---|---|
| 10 dB | 2.4 % | 7.3 % | 2.4 % | 17.1 % |
| 5 dB | 4.9 % | 4.9 % | 12.2 % | **26.8 %** (5 of 8 entities lost) |

Two lessons. Low bitrates break exactly when the cabin is loud, which clean
test sets never show. And on 41 words, single errors swing the numbers
(10 dB at 24 kbit/s looks worse than 12 kbit/s); you need hundreds of
utterances per condition before you trust a difference of a few points.

**Decision for the lab:** Opus at 24 kbit/s: **11-15x less data** than PCM
(it sends more on noisy audio), and differences from PCM within the noise of
this small set (none at 5 dB, two words at 10 dB). 8 kbit/s is ruled out.
Before production, confirm on a few thousand noisy in-car utterances.

**For your acoustics background:** the codec sits *after* the car's echo
cancellation and noise suppression. A stronger noise suppressor can make the
codec's job easier or create artefacts the ASR model never saw in training.
That interaction is why module 7c records the front-end version with every turn.

---

## 2b.4 Measure what fails: entity error rate

`clients/audio/expected.json` lists, for each clip, the words that must be
exactly right for the command to work: `TWENTY TWO`, `AIRPORT`, `MOTHER`,
`JAZZ`, `DRIVER WINDOW`... `tools/asr_eval.py` now reports how many are missing.

```bash
python tools/asr_eval.py
```

**Expected:**
```
play_jazz             25%        49        4  PLAY SOME JARZ MUSIC   <- entity missed
...
WER 4.9% (2/41 words) | entity errors 1/8 | ...
```

WER 4.9 % sounds good. But one of eight commands plays the wrong thing, a
12.5 % failure rate for what the driver asked. That's the number users feel,
so the CI quality gate now also checks `max_entity_error_rate` (module 7b).

---

## 2b.5 Contextual biasing (hotwords)

A driver's contacts, favourite destinations and music are known in advance.
Biasing boosts those phrases during decoding. In sherpa-onnx this needs
**modified beam search** (`ASR_HOTWORDS=1`), and the phrases come per stream
in gRPC metadata (`x-hotwords`), so each car gets its own list.

```bash
# restart ASR with biasing enabled
pkill -f vcl.asr_server; ASR_HOTWORDS=1 nohup python -m vcl.asr_server > /tmp/vcl/asr.log 2>&1 &
python tools/asr_eval.py | tail -1
python tools/asr_eval.py --hotwords "JAZZ" | tail -1
python tools/asr_eval.py --hotwords "JAZZ/BROTHER/AIRPLANE/DRIVER WINDOW/TEMPERATURE/MOUNTAIN" | tail -1
python clients/virtual_car.py --biasing "JAZZ" clients/audio/play_jazz.wav
```

**Expected (reference run):**

| Decoding | WER | Entity errors | ASR CPU for 5 passes (82 s of audio) |
|---|---|---|---|
| greedy (default) | 4.9 % | 1/8 | 24.6 s |
| beam search, no phrases | 4.9 % | 1/8 | about the same |
| beam search + `JAZZ` | **2.4 %** | **0/8** | 24.1 s |
| beam search + 6 phrases, incl. unrelated ones | 2.4 % | 0/8 | |

"PLAY SOME JARZ MUSIC" becomes "PLAY SOME JAZZ MUSIC", and unrelated phrases
in the list ("BROTHER", "AIRPLANE") did not pull other words towards them on
this set. For this model, beam search cost no measurable CPU: the encoder
dominates. Measure that on your own model before you claim it.

**Where the phrases come from** (the gateway merges both, `vcl/gateway.py`):
- **From the car,** in `hello.biasing`: contact names from the paired phone.
  They are used for this session only and **never stored**.
- **From learned features** (`features:<vehicle>` in Redis): entities this
  vehicle used before, only for drivers who consented. Module 7c builds them.

**Risks to mention in an interview:** over-biasing (a long list with a high
score turns similar words into list entries, so tune `ASR_HOTWORDS_SCORE` on
a test set with *negative* examples), list size and latency, and privacy
(contact names are personal data: keep them per session, never in logs).

### Self-test

1. Why does the gateway decode Opus instead of sending Opus to ASR?
2. Why is the phrase list per stream and not per ASR pod?

<details><summary>Answer</summary>

1. ASR stays codec-agnostic and the gRPC contract doesn't change; one place
   (the gateway) handles all car formats. The cost is gateway CPU for decoding,
   which is small per stream; at very large scale you might decode on the ASR
   pods instead to save a hop of PCM bandwidth inside the cluster.
2. Each car has different contacts and places, and pods serve many cars at
   once. Per-stream lists also keep one driver's names out of another's results.
</details>

### Interview drill

> "Drivers say the assistant can't call their contacts, but your WER is fine. What do you do?"

<details><summary>Model answer</summary>

"WER averages over all words; names are rare and hard, so they barely move it.
I'd measure entity accuracy on contacts specifically, by locale, and look at
the failures. The usual fix is contextual biasing: the car sends the paired
phone's contact names for the session, the decoder boosts them, and I tune the
boost on a test set that includes negatives so it doesn't hallucinate names.
I'd also check the NLU side: fuzzy matching against the contact list after
ASR catches near misses. And I'd keep the names out of storage and logs."
</details>

**Journal sentence:** *"Opus at 24 kbit/s cuts uplink data 11-15x; 8 kbit/s
collapses in noise, which clean test sets hide; measure entity errors, not just WER; bias
per stream with the driver's own phrases, never storing them."*
