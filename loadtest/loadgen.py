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
from virtual_car import hello_message, run_turn  # noqa: E402

SPEED_BANDS = ["0", "0-50", "50-80", "80-130"]
NETWORKS = ["5g", "lte", "lte", "3g"]


def turn_context() -> dict:
    """What the car knows about this moment; recorded in the turn record (workbook 7c)."""
    return {"speed_band": random.choice(SPEED_BANDS), "noise_db": random.randint(45, 75),
            "network": random.choice(NETWORKS)}


def mismatch(expected: dict, wav: str, r: dict) -> bool:
    """Did the car do something other than what the driver asked? (only for clips with an action)"""
    want = expected.get(os.path.splitext(os.path.basename(wav))[0], {}).get("action")
    got = (r.get("action") or {}).get("name")
    return bool(want) and r["status"] == "ok" and got != want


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
        self.repeats = 0
        self.errors: dict[str, int] = {}
        self.last_error = ""

    def add(self, r: dict) -> None:
        self.status[r["status"]] = self.status.get(r["status"], 0) + 1
        if r["status"] == "ok" and r["eos_to_first_audio_ms"] is not None:
            self.lat.append(r["eos_to_first_audio_ms"])
        if r.get("eos_to_action_ms") is not None:
            self.action.append(r["eos_to_action_ms"])


async def car(car_id: int, url: str, wavs: list[str], stop_at: float, think: tuple[float, float],
              stats_ref: list, start_delay: float, opts: argparse.Namespace | None = None,
              expected: dict | None = None) -> None:
    opts = opts or argparse.Namespace(codec="pcm16", consent_ratio=0.0, repeat_on_mismatch=False,
                                      biasing="", frontends="aec-lab-1")
    expected = expected or {}
    rng = random.Random(car_id)  # a car keeps its consent choice and front end across reconnects
    consent = rng.random() < opts.consent_ratio
    frontend = rng.choice(opts.frontends.split(","))
    biasing = [p for p in opts.biasing.split("/") if p]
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
                await ws.send(json.dumps(hello_message(f"loadgen-car-{car_id}", codec=opts.codec,
                                                       consent=consent, biasing=biasing,
                                                       frontend=frontend)))
                await ws.recv()
                backoff = 0.5
                while time.time() < stop_at:
                    try:
                        wav = random.choice(wavs)
                        r = await run_turn(ws, wav, realtime=True, quiet=True, codec=opts.codec,
                                           context=turn_context())
                        if opts.repeat_on_mismatch and mismatch(expected, wav, r):
                            # A real driver says it again. This is the implicit failure
                            # label that MLOps mining looks for (workbook 7c).
                            stats_ref[0].add(r)
                            stats_ref[0].repeats += 1
                            await asyncio.sleep(random.uniform(0.6, 1.2))
                            r = await run_turn(ws, wav, realtime=True, quiet=True, codec=opts.codec,
                                               context=turn_context())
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
        except Exception as exc:
            # Count why cars could not talk; a silent failure would read as "no load".
            if str(exc) != "busy":  # busy is already counted from the gateway's reply
                key = f"client_error_{type(exc).__name__}"
                stats_ref[0].errors[key] = stats_ref[0].errors.get(key, 0) + 1
                stats_ref[0].last_error = repr(exc)[:300]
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
    ap.add_argument("--codec", choices=["pcm16", "opus"], default="pcm16", help="uplink audio format (2b)")
    ap.add_argument("--consent-ratio", type=float, default=0.0,
                    help="share of cars whose drivers allow audio capture (7c)")
    ap.add_argument("--repeat-on-mismatch", action="store_true",
                    help="cars repeat a command once when the action is wrong, like drivers (7c)")
    ap.add_argument("--biasing", default="", help="slash-separated phrases every car sends (2b)")
    ap.add_argument("--frontends", default="aec-lab-1",
                    help="comma-separated in-car audio front-end versions in the fleet (7c)")
    args = ap.parse_args()
    exp_path = os.path.join(args.audio_dir, "expected.json")
    expected = json.load(open(exp_path)) if os.path.exists(exp_path) else {}

    wavs = sorted(glob.glob(os.path.join(args.audio_dir, "*.wav")))
    if not wavs:
        raise SystemExit("no WAVs found - run: python scripts/make_test_audio.py")
    think = tuple(float(x) for x in args.think.split(","))
    steps = [int(x) for x in args.steps.split(",")]
    rows = []
    print(f"{'cars':>5} {'turns':>6} {'turns/s':>8} {'p50':>6} {'p95':>6} {'p99':>6} "
          f"{'act_p95':>7} {'reconn':>6} {'repeat':>6}  status")
    for n in steps:
        stats_ref = [Stats()]
        t0 = time.time()
        stop_at = t0 + args.step_seconds
        tasks = [asyncio.create_task(car(i, args.url, wavs, stop_at, think, stats_ref,
                                         random.uniform(0, args.ramp_seconds), args, expected))
                 for i in range(n)]
        await asyncio.gather(*tasks)
        st = stats_ref[0]
        turns = sum(st.status.values())
        dur = time.time() - t0
        row = {"cars": n, "turns": turns, "turns_per_s": round(turns / dur, 2),
               "p50_ms": pct(st.lat, 50), "p95_ms": pct(st.lat, 95), "p99_ms": pct(st.lat, 99),
               "action_p95_ms": pct(st.action, 95), "reconnects": st.reconnects,
               "repeats": st.repeats,
               "status": json.dumps(st.status)}
        rows.append(row)
        print(f"{n:>5} {turns:>6} {row['turns_per_s']:>8} {str(row['p50_ms']):>6} "
              f"{str(row['p95_ms']):>6} {str(row['p99_ms']):>6} {str(row['action_p95_ms']):>7} {st.reconnects:>6} {st.repeats:>6}  {st.status}"
              + (f"  client errors {st.errors}, last: {st.last_error}" if st.errors else ""))
    os.makedirs(os.path.dirname(args.csv) or ".", exist_ok=True)
    with open(args.csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"\nwritten {args.csv}")


if __name__ == "__main__":
    asyncio.run(main())
