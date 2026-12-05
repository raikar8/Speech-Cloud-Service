"""Step load test with virtual cars: find the knee.

Each virtual car keeps ONE WebSocket open and loops: speak a random command
(real-time paced) -> wait for the reply -> think -> repeat. Concurrency is
raised in steps; for each step you get p50/p95/p99 of car-side
end-of-speech -> first audio, error/busy counts, and achieved turns/s.

    python loadtest/loadgen.py --steps 2,4,8,16 --step-seconds 60
    python loadtest/loadgen.py --steps 20 --step-seconds 600       # soak
    python loadtest/loadgen.py --steps 50 --ramp-seconds 5          # spike / reconnect storm

The knee is the step where p95 starts climbing sharply while turns/s stops
growing. Your scaling threshold (KEDA, streams per pod) comes from the step
BEFORE the knee, minus a safety margin.

Little's law check: concurrent ASR streams ~= turns/s x seconds of speech per turn.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import glob
import json
import math
import os
import random
import sys
import time

import websockets

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "clients"))
from virtual_car import run_turn  # noqa: E402


def pct(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile: the smallest value with at least p% of samples at or below it."""
    if not values:
        return None
    v = sorted(values)
    k = max(1, math.ceil(p / 100 * len(v)))
    return v[min(k, len(v)) - 1]


class Stats:
    def __init__(self):
        self.lat: list[float] = []
        self.action: list[float] = []
        self.status: dict[str, int] = {}
        self.reconnects = 0

    def add(self, r: dict) -> None:
        self.status[r["status"]] = self.status.get(r["status"], 0) + 1
        if r["status"] == "ok" and r["eos_to_first_audio_ms"] is not None:
            self.lat.append(r["eos_to_first_audio_ms"])
        if r.get("eos_to_action_ms") is not None:
            self.action.append(r["eos_to_action_ms"])


async def car(car_id: int, url: str, wavs: list[str], stop_at: float, think: tuple[float, float],
              stats_ref: list, start_delay: float) -> None:
    await asyncio.sleep(start_delay)
    backoff = 0.5
    while time.time() < stop_at:
        try:
            async with websockets.connect(url, max_size=None, open_timeout=10) as ws:
                hello = json.loads(await ws.recv())
                if hello["type"] != "ready":
                    stats_ref[0].add({"status": f"busy_{hello.get('reason', '')}",
                                      "eos_to_first_audio_ms": None})
                    raise ConnectionError("busy")
                await ws.send(json.dumps({"type": "hello", "device_id": f"loadgen-car-{car_id}"}))
                await ws.recv()
                backoff = 0.5
                while time.time() < stop_at:
                    try:
                        r = await run_turn(ws, random.choice(wavs), realtime=True, quiet=True)
                    except (websockets.ConnectionClosed, OSError, asyncio.TimeoutError):
                        # The connection died mid-turn (tunnel, handover, pod killed): a failed turn.
                        stats_ref[0].add({"status": "connection_lost", "eos_to_first_audio_ms": None})
                        raise
                    stats_ref[0].add(r)
                    if r["status"] in ("goaway", "draining"):
                        break
                    # Think time - but keep listening like a real head unit: a goaway or a
                    # clean close between turns means "reconnect", not "a turn failed".
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=random.uniform(*think))
                        if isinstance(msg, str) and json.loads(msg).get("type") == "goaway":
                            stats_ref[0].reconnects += 1
                            break
                    except asyncio.TimeoutError:
                        pass
                    except websockets.ConnectionClosedOK:
                        stats_ref[0].reconnects += 1
                        break
        except Exception:
            # Jittered exponential backoff: never let a fleet reconnect in lockstep.
            await asyncio.sleep(random.uniform(0, backoff))
            backoff = min(backoff * 2, 8)


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.getenv("GATEWAY_URL", "ws://localhost:8080/v1/voice"))
    ap.add_argument("--audio-dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                        "..", "clients", "audio"))
    ap.add_argument("--steps", default="1,2,4,8", help="concurrent cars per step")
    ap.add_argument("--step-seconds", type=float, default=45)
    ap.add_argument("--ramp-seconds", type=float, default=10, help="spread new cars over this time")
    ap.add_argument("--think", default="0.5,2.0", help="min,max seconds between turns per car")
    ap.add_argument("--csv", default="loadtest/results.csv")
    args = ap.parse_args()

    wavs = sorted(glob.glob(os.path.join(args.audio_dir, "*.wav")))
    if not wavs:
        raise SystemExit("no WAVs found - run: python scripts/make_test_audio.py")
    think = tuple(float(x) for x in args.think.split(","))
    steps = [int(x) for x in args.steps.split(",")]
    rows = []
    print(f"{'cars':>5} {'turns':>6} {'turns/s':>8} {'p50':>6} {'p95':>6} {'p99':>6} "
          f"{'act_p95':>7} {'reconn':>6}  status")
    for n in steps:
        stats_ref = [Stats()]
        t0 = time.time()
        stop_at = t0 + args.step_seconds
        tasks = [asyncio.create_task(car(i, args.url, wavs, stop_at, think, stats_ref,
                                         random.uniform(0, args.ramp_seconds))) for i in range(n)]
        await asyncio.gather(*tasks)
        st = stats_ref[0]
        turns = sum(st.status.values())
        dur = time.time() - t0
        row = {"cars": n, "turns": turns, "turns_per_s": round(turns / dur, 2),
               "p50_ms": pct(st.lat, 50), "p95_ms": pct(st.lat, 95), "p99_ms": pct(st.lat, 99),
               "action_p95_ms": pct(st.action, 95), "reconnects": st.reconnects,
               "status": json.dumps(st.status)}
        rows.append(row)
        print(f"{n:>5} {turns:>6} {row['turns_per_s']:>8} {str(row['p50_ms']):>6} "
              f"{str(row['p95_ms']):>6} {str(row['p99_ms']):>6} {str(row['action_p95_ms']):>7} {st.reconnects:>6}  {st.status}")
    os.makedirs(os.path.dirname(args.csv) or ".", exist_ok=True)
    with open(args.csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"\nwritten {args.csv}")


if __name__ == "__main__":
    asyncio.run(main())
