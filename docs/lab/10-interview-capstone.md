# Module 10: Interview capstone

**Goal:** run a full 45-minute system-design interview on "the cloud side of
an in-car voice assistant", out loud, against the clock, and score yourself.

**Before you start:** modules 1-8 done; your lab journal open. Do this at
least three times, a few days apart, with different variations (10.4).

---

## 10.1 The 45-minute script

Use a timer. Talk out loud (record yourself on your phone, or ask a friend to
play the interviewer). Draw on paper or a whiteboard.

| Minutes | Phase | What you do | Lab module backing it |
|---|---|---|---|
| 0-5 | Clarify | Ask about fleet size, languages, latency target, offline needs, privacy rules, which commands must work without network. State assumptions. | 3.5, 5.1 |
| 5-15 | High level | Draw car edge + gateway + ASR + NLU + TTS + session store + observability. Name the protocol, the two downlinks (action, audio), the streaming overlap. | 0.4, 1.1-1.2 |
| 15-30 | Two deep dives | Let the interviewer pick, or propose: latency budget and endpointing; scaling and capacity; Kubernetes deployment; hybrid embedded/cloud/LLM. | 1.3, 2.3, 5.2-5.6, 7.4-7.6, 3.5 |
| 30-40 | Failure and operations | Walk through outages, tunnels, storms, deploys; SLO and dashboard. | 6.2-6.4, 7.5, 8.1-8.4 |
| 40-45 | Trade-offs and next steps | Build vs buy, cascade vs speech-to-speech, what you'd measure first in production. | 9.5, guide Q&A 12 |

**Rules for yourself:** say a number with every claim you can ("in my lab,
end of speech to first audio was about 100 ms on CPU; production targets are
under one second at p95"). When you don't know, say what you'd measure.

---

## 10.2 Scoring rubric

Score each dimension 1-4 after every mock. Aim for 3+ everywhere.

| Dimension | 1 | 2 | 3 | 4 |
|---|---|---|---|---|
| Requirements | jumps to boxes | asks one or two questions | covers scale, latency, offline, privacy | states assumptions as numbers and revisits them |
| Streaming and latency | sequential pipeline | knows it should stream | overlap + budget table | knows endpointing dominates and why server metrics hide it |
| Capacity | "add servers" | autoscaling on CPU | Little's law + streams per pod | measured knee, admission control, VM shape from the binding resource |
| Kubernetes | "deploy on k8s" | probes and HPA | drain, gRPC L7 balancing, KEDA | names the traps (service links, cold readiness) and how they were drilled |
| Hybrid and LLM | "use an LLM" | rules + LLM fallback | embedded vs cloud policy with thresholds | guardrails, deadlines per domain, policy as a tested pure function |
| Resilience | not discussed | retries | fallback per dependency | detection signal + user-visible effect + fallback for each |
| Observability | "add logging" | metrics dashboard | SLO + trace + per-turn log | car-side SLO, burn-rate alert, no transcripts, cardinality |
| Communication | monologue | some structure | clear phases, checks in | numbers from experience, crisp trade-offs |

---

## 10.3 Your story bank (STAR, from this lab)

Interviewers remember stories. Each of these happened while building or
testing this lab; practise telling each in under 90 seconds.

| Story | Situation → action → result | Module |
|---|---|---|
| Stale events after barge-in | the next turn reported the previous turn's transcript; tagged every turn event with `turn_id`, added a deterministic test, confirmed the test fails when the filter is removed | 4.4 |
| Kubernetes service links | pods crash-looped only in Kubernetes; found injected `ASR_PORT=tcp://...`; `enableServiceLinks: false` + cluster smoke test in CI | 7.3 |
| gRPC and proxy variables | multi-address gRPC target routed through an HTTP proxy from the environment; disabled proxy use for internal channels | 7.4 |
| Server metric hides endpointing | server said 14 ms, car measured ~800 ms; moved the SLO to car-side timestamps | 2.3 |
| Tail padding trade-off | 0.2 s cut final words (WER 12%), 0.6 s fixed it (4.9%) for +60 ms; chose by measurement | 2.4 |
| Cache beat workers | phrase cache cut p95 ~3× under load; a second worker halved queue wait but didn't move p95 on saturated CPU | 4.3 |
| Noise colour matters | white noise at 10 dB SNR hurt WER as much as road noise at 0 dB; argue for band-aware evaluation of the front end | 2.6 |
| Percentile off by one rank | the load generator's p50 of 1..100 was 51; unit test caught it, switched to nearest-rank | 5.2 |
| Zero-loss deploy | rolling update under load: 157 turns, 0 lost, 8 clean reconnects | 7.5 |

---

## 10.4 Variations to practise

Each mock, pick one twist and adapt the design out loud:

1. **10 languages at launch.** (Managed speech for the long tail; language
   identification; per-language pools; what changes in capacity.)
2. **Privacy-first market:** no audio may leave the car unless the driver opts in.
3. **The LLM can act:** "book a charging spot and tell my wife I'll be late".
   (Tools, confirmation, whitelists, idempotency, partial failure.)
4. **Cut the cloud bill by half.** (Cache, templates, on-device share, model
   size, quantization, autoscaling curve, reserved capacity.)
5. **Multi-region, active-active.** (Pinning cars, session context per region, failover.)
6. **A new feature must ship weekly without dropping a single turn.**
   (Canary by stream, shadow traffic, drain, automated rollback on SLO burn.)
7. **Latency target 500 ms p95 end to end, car-side.** (Where every millisecond
   goes; what you'd change first.)

---

## 10.5 Numbers to have at your fingertips

From your own lab runs (fill in yours; the reference values are a 2-vCPU VM):

| Quantity | Reference | Yours |
|---|---|---|
| End of speech → vehicle action | 60-110 ms | |
| End of speech → first audio | 65-215 ms | |
| ASR final latency, streaming vs after the fact | 91 vs 280 ms | |
| Endpointing at 0.8 s, car-side | ~800 ms | |
| Streams per core at 70% load (ASR) | 16 | |
| TTS real-time factor (1 thread) | 0.054 | |
| ASR / TTS model memory | 134 / 102 MB | |
| Knee (cars) | between 8 and 16 | |
| 300,000 cars → concurrent ASR streams | 1,500 | |

---

## 10.6 Final self-check

You're ready when you can do each of these without notes:

- [ ] Draw the architecture and the car protocol sequence in under 5 minutes.
- [ ] Give the latency budget with numbers and say which term dominates in a car.
- [ ] Size ASR for a given fleet with Little's law and a per-core measurement.
- [ ] Explain why Kubernetes doesn't balance gRPC, and three fixes.
- [ ] Explain a zero-loss rolling update step by step.
- [ ] State the embedded / cloud / LLM policy and the LLM guardrails.
- [ ] Name the SLO, the alert, and the three most important dashboard panels.
- [ ] Tell three stories from 10.3 in STAR form.
- [ ] Map every component to Azure and make the build-vs-buy argument.

Then go back to the interview guide and answer its twelve questions out loud.
