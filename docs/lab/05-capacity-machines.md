# Module 5: Capacity and choosing machines

**Goal:** size a fleet from first principles, find a machine's real limit by
measurement, protect latency when that limit is hit, and choose VM shapes that
use compute and memory fully.

**Why interviewers care:** "How many servers do you need for 300,000 cars?"
and "CPU or GPU?" separate architects from people who've only drawn boxes.
The answer is a method: Little's law → measured capacity per unit → packing →
redundancy.

**Before you start:** `make run-local`. Close other heavy programs: these
exercises measure your CPU.

---

## 5.1 Little's law, checked against reality

**Formula:** concurrent work L = arrival rate λ × time each item is held W.

**Predict:** with 8 virtual cars, the load generator will report turns per
second. Each turn holds an ASR stream for about the clip length plus ~0.1 s.
How many ASR streams will be open on average?

**Steps**

```bash
python -c "import glob,wave; d=[wave.open(f).getnframes()/16000 for f in glob.glob('clients/audio/*.wav')]; print(f'mean clip {sum(d)/len(d):.2f} s')"
python loadtest/loadgen.py --steps 8 --step-seconds 60 --csv /tmp/l.csv &
sleep 10
for i in $(seq 1 45); do curl -s localhost:9101/metrics | awk '/^asr_active_streams /{print $2}'; sleep 1; done > /tmp/samples.txt
wait
python -c "v=[float(x) for x in open('/tmp/samples.txt') if x.strip()]; print(f'measured mean {sum(v)/len(v):.2f}, max {max(v):.0f}')"
```

Then compute L = (turns/s from the loadgen line) × (mean clip + 0.1 s).

**Expected result (reference run):** mean clip 2.06 s; 2.18 turns/s; predicted
L = 2.18 × 2.16 ≈ 4.7; measured mean 5.2, max 8.

**What to notice:** a 10% match from one line of arithmetic, and the max is
well above the mean: capacity must cover peaks, not averages.

### Self-test

1. 300,000 cars driving, 6 turns per car per hour, 3 s per ASR stream. Concurrent streams?
2. Why is "requests per second" the wrong sizing unit for the ASR tier?

<details><summary>Answer</summary>

1. λ = 300,000 × 6 / 3600 = 500 turns/s; L = 500 × 3 = 1,500 concurrent streams.
2. Each request holds a stream (and model state) for seconds. Capacity is
   bounded by how many streams are open at once, so the unit is concurrent
   streams; requests per second only becomes meaningful through W.
</details>

---

## 5.2 Find the knee

**Goal:** measure the concurrency where latency stops being flat. That number
(minus a margin) drives admission limits and autoscaling.

**Predict:** at how many concurrent cars will p95 double on your machine?

**Steps**

```bash
python loadtest/loadgen.py --steps 1,4,8,16,24 --step-seconds 45 --csv loadtest/results.csv
```

Optional chart:
```bash
python -c "
import csv; rows=list(csv.DictReader(open('loadtest/results.csv')))
for r in rows: print(f\"{r['cars']:>3} cars  p95 {r['p95_ms']:>4} ms  \" + '#' * (int(r['p95_ms'])//20))"
```

**Expected result (two reference runs, 2-vCPU VM):**

| Cars | p95 run 1 (ms) | p95 run 2 (ms) | Turns/s |
|---|---|---|---|
| 1 | 111 | 214 | 0.28 |
| 4 | 146 | 189 | 1.0 |
| 8 | 161 | 183 | 1.9 |
| 16 | 313 | 308 | 3.9-4.1 |
| 24 | 419 | 485 | 5.7 |

The knee is between 8 and 16 cars. Note run 2's 1-car p95: 9 samples are too
few for a p95, so a single slow turn decides it. Report sample counts with percentiles.

### Self-test

1. Turns per second kept rising after the knee. So why is 16 cars "over capacity"?
2. Your scaling threshold is "8 streams per pod". Where does the 8 come from?

<details><summary>Answer</summary>

1. Throughput rises because work is queued, not dropped; each turn just waits
   longer. Capacity for a real-time system is "load at which the latency SLO
   still holds", not "load before errors".
2. From the knee: the last step where p95 was flat, minus a safety margin for
   noisy neighbours, traffic bursts and the time autoscaling takes to add pods.
</details>

---

## 5.3 Admission control: fail fast instead of slowing everyone

**Predict:** cap ASR at 3 concurrent streams and send 8 cars. What happens to
the accepted turns' latency, and what do the rejected cars experience?

**Steps**

```bash
pkill -f vcl.asr_server; sleep 1
ASR_MAX_STREAMS=3 nohup python -m vcl.asr_server > /tmp/vcl/asr.log 2>&1 &
sleep 8
python loadtest/loadgen.py --steps 8 --step-seconds 25 --csv /tmp/a.csv
grep -c '"status":"asr_busy"' /tmp/vcl/gateway.log
```

**Expected result (reference run):**
```
 cars  turns  turns/s    p50    p95    p99 act_p95 reconn  status
    8     61     2.17     90    127    135     125      0  {'ok': 26, 'asr_busy': 34, 'asr_unavailable': 1}
```

**What to notice:** accepted turns kept p95 at 127 ms. Rejected turns got
`error: asr_busy, fallback: on_device` within milliseconds, and the car can
still execute vehicle commands with its embedded recognizer (module 3.5).

**Read:** the first lines of `AsrService.Recognize` in `vcl/asr_server.py`.

### Self-test

1. Without the cap, what would 8 cars on a 3-stream budget do to everyone's latency?
2. Where else in the system is there an admission limit?

<details><summary>Answer</summary>

1. Every stream would slow down together; past the knee, queueing grows
   without bound, and every driver's p95 breaks the SLO instead of a few being
   told "busy" quickly.
2. `GATEWAY_MAX_SESSIONS` on the gateway (refuses with `busy`, close code
   1013), the TTS worker pool (bounded queue), and the HTTP client timeouts to
   NLU. Restore ASR afterwards: `pkill -f vcl.asr_server; nohup python -m vcl.asr_server > /tmp/vcl/asr.log 2>&1 &`.
</details>

---

## 5.4 Profile your machine

**Goal:** turn "this laptop" into numbers you can scale: streams per core,
real-time factor, memory per model.

**Steps** (stop the services first, so they don't compete):

```bash
make stop-local
python sizing/profile_models.py --threads 1,2 --streams 1,2,4,8,16,24,32
```

**Expected result (reference run, 2 vCPUs):**
```
  ASR model memory (fresh process): {'model_mb': 134.4, 'runtime_mb': 35.3}
  ASR threads=1 streams=  1  load= 0.07  OK   batch~1.0
  ASR threads=1 streams=  4  load= 0.16  OK   batch~4.0
  ASR threads=1 streams= 16  load= 0.54  OK   batch~16.0
  ASR threads=1 streams= 24  load= 0.78  HOT  batch~24.0
  ASR threads=1 streams= 32  load= 1.03  FALLS BEHIND  batch~32.0
  ...
  TTS threads=1  RTF=0.054  -> 18.6 s of speech per compute-second
ASR threads=1: 16 streams per process at load<0.7 (16.0 streams per thread)
ASR threads=2: 16 streams per process at load<0.7 (8.0 streams per thread)
```

"load" = model compute seconds per second of real time for all N streams
together. Below 1.0 the process keeps up with real time; 0.7 leaves headroom.

**What to notice:**

- Batching: 1 stream costs 0.07, 16 streams cost 0.54, about 8× the work for 16× the streams.
- Threads: 2 threads gave no more safe streams than 1 in this run (1.0-1.5× across runs).
  On CPU, more single-thread processes beat more threads per process.
- Memory is small (~170 MB per ASR process): this tier is CPU-bound.

The result is saved to `sizing/profile_<hostname>.json`.

---

## 5.5 Size a 300,000-car fleet

**Steps**

```bash
python sizing/capacity_calculator.py --profile sizing/profile_$(hostname).json --cars 300000
```

(No profile of your own yet? Leave out `--profile` to use the reference one.)

**Expected result (reference profile):**
```
Demand: 500 turns/s at peak (300,000 cars x 6/h)
ASR:  1,500 concurrent streams (lambda x 3.0s) / 16 per 1-core pod -> 94 pods (request 1 cpu, 0.35 GiB)
TTS:  47.2 busy cores (RTF 0.054, 30% cache hits) at 70% target load -> 68 pods (request 1 cpu, 0.3 GiB)
With zone loss tolerance (x1.50) and 25% headroom: ASR 177 pods, TTS 128 pods
Total requests: 305 cores, 100.3 GiB  (GiB per core needed = 0.33)

VM shape   vCPU   GiB  nodes  cpu used  mem used  bound by
D4            4    16    102       75%        6%  cpu
D8            8    32     44       87%        7%  cpu
F8            8    16     44       87%       14%  cpu
E8            8    64     44       87%        4%  cpu
```

**Experiments (predict each, then run):**

1. `--asr-pod-cores 2`: how many ASR pods, and how many cores?
2. `--cache-hit 0.6`: what happens to TTS pods?
3. `--zones 2`: why does the multiplier jump?
4. Why do 4-vCPU nodes need 102 nodes but 8-vCPU nodes only 44?

<details><summary>Answer</summary>

1. Still 94 pods (the reference profile serves 16 streams per pod either way)
   but each requests 2 cores: about twice the CPU for the same work.
2. TTS busy cores scale with (1 − cache hit): 0.4/0.7 of before, so roughly 39 pods instead of 68.
3. Surviving the loss of one zone out of two means each zone must carry 100%
   of peak: ×2 instead of ×1.5 with three zones.
4. Every node reserves capacity for the OS, kubelet and agents (0.5 vCPU in
   the calculator). On small nodes that overhead is a bigger share, so more
   nodes are needed; it is also more pods per node to place and fewer large holes.
</details>

---

## 5.6 Choose the machine (CPU vs GPU, and which shape)

**Goal:** a decision procedure you can apply to any model.

**Steps**

1. **Classify the bottleneck** of each model with your profile:
   - compute per audio second (small streaming ASR/TTS) → CPU, compute-optimized;
   - GPU compute with batching (large encoders) → inference GPU;
   - GPU memory and bandwidth (LLM weights + KV cache) → large-memory GPU.
2. **Compute cost per stream**, not cost per VM:
   ```
   streams per VM  = safe streams per core × usable cores per VM      (CPU)
                   = safe streams per GPU × GPUs per VM               (GPU)
   cost per 1,000 turns = VM price per hour / (streams per VM × 3600 / W) × 1000
   ```
   Take prices from the Azure pricing page for your region (they change; don't
   memorize them). For a GPU, you need a GPU profile; this lab's CPU models
   don't need one.
3. **Pick the shape** whose binding resource ends up near the target and whose
   other resource isn't stranded (5.5: every shape is CPU-bound, so the cheapest
   per vCPU, compute-optimized, wins).
4. **Confirm** by running `profile_models.py` and the step load test *on the
   candidate VM*.

### Self-test

1. A 2 GB LLM serves 40 concurrent requests on an 80 GB GPU before latency breaks. Memory is 30% used. What's the bottleneck and the next step?
2. Why do real-time tiers run at 60-75% and batch jobs at ~90%?

<details><summary>Answer</summary>

1. Not memory. Likely compute or memory bandwidth per token, or the batcher's
   limits. Next: profile tokens/s and time to first token against batch size;
   consider MIG or several model replicas per GPU, quantization, or a smaller
   GPU type with better cost per stream.
2. Queueing: waiting time grows as ρ/(1−ρ). At 70% the wait is about 2.3
   service times, at 90% about 9. Real-time traffic can't absorb that; batch
   jobs only care about throughput.
</details>

### Interview drill

> "How would you choose the VM type for the speech tier, and how many?"

<details><summary>Model answer</summary>

"Measure first. I profile each model on the candidate VM: safe streams per
core at 70% load, memory per process. For my streaming ASR, 16 streams per
core with about 170 MB per process, so CPU binds and memory barely matters.
Little's law gives concurrency: 300,000 cars at 6 turns an hour and 3 s per
stream is 1,500 streams, about 94 single-core pods, then ×1.5 to survive a
zone loss and 25% autoscaling headroom. Bin-packing shows every shape is
CPU-bound, so compute-optimized nodes strand the least memory. Then I confirm
with a step load test on that exact VM before committing to reserved capacity."
</details>

**Finish:** `make run-local` again if you continue to module 6. Journal
sentence, for example: *"Little's law sizes it, the knee caps it, admission
control protects it, the profile chooses the machine."*
