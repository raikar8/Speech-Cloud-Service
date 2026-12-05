"""Turn a measured profile into a fleet sizing and a machine-shape choice.

Method (the part to explain in an interview):
  1. Demand:   lambda = peak active cars x turns per car per hour / 3600
  2. Concurrency (Little's law): L = lambda x W   (W = how long each turn holds the resource)
  3. Supply:   measured streams per core at a safe load target (profile_models.py)
  4. Cores = L / streams_per_core ; pods = cores / cores_per_pod
  5. Bin-pack pods onto candidate VM shapes using BOTH cpu and memory,
     and pick the shape that strands the least of either.
  6. Add redundancy: survive the loss of one zone (N+1 per zone) and keep
     warm headroom for the autoscaler's reaction time.

    python sizing/capacity_calculator.py --profile sizing/profile_<your-host>.json --cars 50000
    python sizing/capacity_calculator.py --cars 300000 --turns-per-hour 6 \
        --vm "D8:8:32,F8:8:16,E8:8:64" --perf-factor 1.3

VM shapes are "name:vCPU:GiB[:price_per_hour]". The ratios mirror Azure
families (general purpose ~1:4 GiB per vCPU, compute optimized ~1:2,
memory optimized ~1:8); put real SKUs and your negotiated prices in.
--perf-factor scales the measured per-core speed to the target CPU
(measure on the real VM; do not trust this guess for decisions).
"""
from __future__ import annotations

import argparse
import json
import math

# Per-pod resource requests used for bin-packing (cpu cores, memory GiB).
# Memory = model + runtime + per-stream state + safety margin.


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="sizing/profile_example_2vcpu.json")
    ap.add_argument("--cars", type=int, default=50000, help="peak cars actively driving")
    ap.add_argument("--turns-per-hour", type=float, default=6, help="voice turns per driving car per hour")
    ap.add_argument("--speech-s", type=float, default=3.0, help="ASR stream hold time per turn (speech + endpointing)")
    ap.add_argument("--reply-s", type=float, default=2.5, help="seconds of TTS audio per reply")
    ap.add_argument("--cache-hit", type=float, default=0.3, help="fraction of TTS served from phrase cache")
    ap.add_argument("--asr-pod-cores", type=int, default=1, help="cores (threads) per ASR pod")
    ap.add_argument("--tts-pod-cores", type=int, default=1)
    ap.add_argument("--perf-factor", type=float, default=1.0, help="target core speed / profiled core speed")
    ap.add_argument("--zones", type=int, default=3)
    ap.add_argument("--headroom", type=float, default=0.25, help="extra warm capacity for scale-up lag")
    ap.add_argument("--vm", default="D4:4:16,D8:8:32,F8:8:16,E8:8:64")
    args = ap.parse_args()

    prof = json.load(open(args.profile))
    asr_rows = prof["asr"]["per_threads"]
    key = str(args.asr_pod_cores) if str(args.asr_pod_cores) in asr_rows else "1"
    asr_streams_per_pod = asr_rows[key]["max_streams_at_target"] * args.perf_factor
    tts_key = str(args.tts_pod_cores) if str(args.tts_pod_cores) in prof["tts"]["per_threads"] else "1"
    tts_rtf = prof["tts"]["per_threads"][tts_key]["rtf"] / args.perf_factor
    target = prof["target_load"]
    asr_mem = prof["asr"]["memory"]
    tts_mem = prof["tts"]["memory"]

    lam = args.cars * args.turns_per_hour / 3600
    asr_streams = lam * args.speech_s                                   # Little's law
    tts_busy_cores = lam * args.reply_s * (1 - args.cache_hit) * tts_rtf  # compute-seconds per second
    asr_pods = math.ceil(asr_streams / asr_streams_per_pod)
    tts_pods = math.ceil(tts_busy_cores / (target * args.tts_pod_cores))

    def gib(mb: float) -> float:
        return mb / 1024

    asr_pod = {"cpu": args.asr_pod_cores,
               "mem": round(gib(asr_mem["model_mb"] + asr_mem["runtime_mb"]) * 1.5 + 0.1, 2)}
    tts_pod = {"cpu": args.tts_pod_cores,
               "mem": round(gib((tts_mem["model_mb"] + tts_mem["runtime_mb"]) * args.tts_pod_cores) * 1.5 + 0.1, 2)}

    print(f"Demand: {lam:,.0f} turns/s at peak ({args.cars:,} cars x {args.turns_per_hour}/h)")
    print(f"ASR:  {asr_streams:,.0f} concurrent streams (lambda x {args.speech_s}s) / "
          f"{asr_streams_per_pod:.0f} per {args.asr_pod_cores}-core pod -> {asr_pods} pods "
          f"(request {asr_pod['cpu']} cpu, {asr_pod['mem']} GiB)")
    print(f"TTS:  {tts_busy_cores:,.1f} busy cores (RTF {tts_rtf:.3f}, {args.cache_hit:.0%} cache hits) "
          f"at {target:.0%} target load -> {tts_pods} pods (request {tts_pod['cpu']} cpu, {tts_pod['mem']} GiB)")

    # Redundancy: lose one zone and still carry peak, plus autoscaling headroom.
    zone_factor = args.zones / (args.zones - 1) if args.zones > 1 else 1.0
    factor = zone_factor * (1 + args.headroom)
    asr_total = math.ceil(asr_pods * factor)
    tts_total = math.ceil(tts_pods * factor)
    print(f"With zone loss tolerance (x{zone_factor:.2f}) and {args.headroom:.0%} headroom: "
          f"ASR {asr_total} pods, TTS {tts_total} pods")
    need_cpu = asr_total * asr_pod["cpu"] + tts_total * tts_pod["cpu"]
    need_mem = asr_total * asr_pod["mem"] + tts_total * tts_pod["mem"]
    print(f"Total requests: {need_cpu} cores, {need_mem:,.1f} GiB  "
          f"(GiB per core needed = {need_mem / need_cpu:.2f})\n")

    print(f"{'VM shape':<10}{'vCPU':>5}{'GiB':>6}{'nodes':>7}{'cpu used':>10}{'mem used':>10}  bound by   cost/h")
    sys_cpu, sys_mem = 0.5, 1.5  # kubelet, OS, daemonsets (log/metrics agents) per node
    for spec in args.vm.split(","):
        parts = spec.split(":")
        name, vcpu, mem = parts[0], int(parts[1]), float(parts[2])
        price = float(parts[3]) if len(parts) > 3 else None
        cpu_alloc, mem_alloc = vcpu - sys_cpu, mem - sys_mem
        # First-fit bin packing of the pod mix.
        nodes: list[list[float]] = []
        pods = [asr_pod] * asr_total + [tts_pod] * tts_total
        for p in sorted(pods, key=lambda x: -x["mem"]):
            for n in nodes:
                if n[0] >= p["cpu"] and n[1] >= p["mem"]:
                    n[0] -= p["cpu"]
                    n[1] -= p["mem"]
                    break
            else:
                nodes.append([cpu_alloc - p["cpu"], mem_alloc - p["mem"]])
        k = len(nodes)
        cpu_used = need_cpu / (k * vcpu)
        mem_used = need_mem / (k * mem)
        bound = "cpu" if cpu_used >= mem_used else "memory"
        cost = f"{k * price:,.2f}" if price is not None else "-"
        print(f"{name:<10}{vcpu:>5}{mem:>6.0f}{k:>7}{cpu_used:>10.0%}{mem_used:>10.0%}  {bound:<9}  {cost}")
    print("\nPick the shape whose bound resource is near full and the other is not badly stranded;"
          "\nthen confirm on the real VM with profile_models.py + loadtest before committing.")


if __name__ == "__main__":
    main()
