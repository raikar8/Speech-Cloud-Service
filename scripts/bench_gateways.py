"""Python vs Go gateway, measured the same way (workbook 5b).

Both gateways talk to the same instant stub backends (gateway-go/bin/stubs),
so every number is the gateway's own cost. Each gateway is pinned to ONE CPU
core (taskset), stubs and the load client get the other cores.

    (cd gateway-go && make build)
    python scripts/bench_gateways.py --json /tmp/bench.json

Measures, per gateway:
  startup_ms           process start -> /ready answers 200
  kb_per_idle_conn     RSS growth per open, idle car connection (N connections)
  idle_cpu_pct         CPU while holding the N idle connections (pings included)
  cpu_ms_per_turn      gateway CPU time / completed turns, under load
  latency              car-side end of speech -> first audio byte, p50/p95/p99,
                       at increasing numbers of cars (stubs answer instantly,
                       so this is the gateway's added latency + local network)
  max_turns_per_s      fast mode: cars send audio as fast as possible
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import time
import urllib.request

import websockets

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "clients"))
from virtual_car import run_turn  # noqa: E402

CLIP = os.path.join(ROOT, "clients", "audio", "set_temp_22.wav")
TICKS = os.sysconf("SC_CLK_TCK")
NCPU = os.cpu_count() or 2


def cpu_s(pid: int) -> float:
    with open(f"/proc/{pid}/stat") as f:
        parts = f.read().rsplit(")", 1)[1].split()
    return (int(parts[11]) + int(parts[12])) / TICKS  # utime + stime


def rss_kb(pid: int) -> int:
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    return 0


def pct(v: list[float], p: float) -> float | None:
    if not v:
        return None
    s = sorted(v)
    return s[max(0, min(len(s) - 1, int(round(p / 100 * len(s) + 0.5)) - 1))]


def pinned(core: str) -> list[str]:
    return ["taskset", "-c", core] if shutil.which("taskset") and NCPU > 1 else []


def wait_ready(port: int, timeout: float = 30) -> float:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=1) as r:
                if r.status == 200:
                    return (time.perf_counter() - t0) * 1000
        except Exception:
            time.sleep(0.02)
    raise TimeoutError(f"gateway on {port} not ready")


async def idle_connections(port: int, n: int) -> list:
    conns = []
    sem = asyncio.Semaphore(200)

    async def one(i):
        async with sem:
            ws = await websockets.connect(f"ws://127.0.0.1:{port}/v1/voice", max_size=None,
                                          ping_interval=None, open_timeout=30)
            await ws.recv()
            await ws.send(json.dumps({"type": "hello", "device_id": f"idle-{i}"}))
            await ws.recv()
            conns.append(ws)
    await asyncio.gather(*(one(i) for i in range(n)))
    return conns


async def load(port: int, cars: int, seconds: float, realtime: bool) -> dict:
    lat: list[float] = []
    status: dict[str, int] = {}
    stop = time.time() + seconds

    async def car(i):
        async with websockets.connect(f"ws://127.0.0.1:{port}/v1/voice", max_size=None) as ws:
            await ws.recv()
            await ws.send(json.dumps({"type": "hello", "device_id": f"bench-{i}"}))
            await ws.recv()
            await asyncio.sleep(i * 0.01)
            while time.time() < stop:
                r = await run_turn(ws, CLIP, realtime=realtime, quiet=True)
                status[r["status"]] = status.get(r["status"], 0) + 1
                if r["status"] == "ok" and r["eos_to_first_audio_ms"] is not None:
                    lat.append(r["eos_to_first_audio_ms"])
    t0 = time.perf_counter()
    await asyncio.gather(*(car(i) for i in range(cars)), return_exceptions=True)
    turns = sum(status.values())
    return {"cars": cars, "turns": turns, "turns_per_s": round(turns / (time.perf_counter() - t0), 1),
            "p50_ms": pct(lat, 50), "p95_ms": pct(lat, 95), "p99_ms": pct(lat, 99), "status": status}


def bench(name: str, cmd: list[str], env: dict, port: int, a) -> dict:
    proc = subprocess.Popen(pinned(a.gateway_cores) + cmd, cwd=ROOT, env={**os.environ, **env},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        out = {"gateway": name, "startup_ms": round(wait_ready(port))}
        pid = proc.pid  # taskset execs the gateway, so this PID is the gateway itself
        time.sleep(1)
        base = rss_kb(pid)
        loop = asyncio.new_event_loop()
        conns = loop.run_until_complete(idle_connections(port, a.idle_conns))
        time.sleep(3)
        c0 = cpu_s(pid)
        time.sleep(a.idle_seconds)
        out["idle_cpu_pct"] = round((cpu_s(pid) - c0) / a.idle_seconds * 100, 2)
        out["rss_base_mb"] = round(base / 1024, 1)
        out["rss_idle_mb"] = round(rss_kb(pid) / 1024, 1)
        out["kb_per_idle_conn"] = round((rss_kb(pid) - base) / a.idle_conns, 1)
        async def close_all():
            await asyncio.gather(*(c.close() for c in conns))
        loop.run_until_complete(close_all())
        time.sleep(2)
        out["load"] = []
        for cars in a.cars:
            c0 = cpu_s(pid)
            r = loop.run_until_complete(load(port, cars, a.seconds, realtime=True))
            r["cpu_ms_per_turn"] = round((cpu_s(pid) - c0) * 1000 / max(r["turns"], 1), 2)
            out["load"].append(r)
            print(f"  {name:<14} {cars:>4} cars: {r['turns']:>5} turns  p50 {r['p50_ms']} p95 {r['p95_ms']} "
                  f"p99 {r['p99_ms']} ms  cpu/turn {r['cpu_ms_per_turn']} ms  {r['status']}", flush=True)
        c0 = cpu_s(pid)
        fast = loop.run_until_complete(load(port, a.fast_cars, a.seconds, realtime=False))
        fast["cpu_ms_per_turn"] = round((cpu_s(pid) - c0) * 1000 / max(fast["turns"], 1), 2)
        out["fast"] = fast
        print(f"  {name:<14} fast mode, {a.fast_cars} cars: {fast['turns_per_s']} turns/s  "
              f"p95 {fast['p95_ms']} ms  cpu/turn {fast['cpu_ms_per_turn']} ms", flush=True)
        loop.close()
        return out
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--idle-conns", type=int, default=2000)
    ap.add_argument("--idle-seconds", type=float, default=20)
    ap.add_argument("--cars", type=lambda s: [int(x) for x in s.split(",")], default=[10, 50, 200])
    ap.add_argument("--fast-cars", type=int, default=50)
    ap.add_argument("--seconds", type=float, default=30)
    ap.add_argument("--gateway-cores", default="0")
    ap.add_argument("--json")
    a = ap.parse_args()
    stubs = os.path.join(ROOT, "gateway-go", "bin", "stubs")
    gw_go = os.path.join(ROOT, "gateway-go", "bin", "gateway")
    for b in (stubs, gw_go):
        if not os.path.exists(b):
            raise SystemExit(f"missing {b}: run (cd gateway-go && make build)")
    other = ",".join(str(i) for i in range(1, NCPU)) or "0"
    st = subprocess.Popen((["taskset", "-c", other] if pinned("0") else []) +
                          [stubs, "-asr", "127.0.0.1:50061", "-tts", "127.0.0.1:50062", "-nlu", "127.0.0.1:8091"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)
    common = {"ASR_TARGET": "127.0.0.1:50061", "TTS_TARGET": "127.0.0.1:50062",
              "NLU_URL": "http://127.0.0.1:8091", "GATEWAY_MAX_SESSIONS": "100000", "REDIS_URL": "",
              "TURN_SINK": "", "CAPTURE_DIR": "", "OTEL_EXPORTER_OTLP_ENDPOINT": ""}
    print(f"gateways pinned to core(s) {a.gateway_cores} of {NCPU}; stubs and client on the others")
    results = []
    try:
        results.append(bench("python", [sys.executable, "-m", "vcl.gateway"],
                             {**common, "GATEWAY_PORT": "8180", "PYTHONPATH": ROOT}, 8180, a))
        results.append(bench("go", [gw_go], {**common, "GATEWAY_PORT": "8181",
                                             "GOMAXPROCS": str(len(a.gateway_cores.split(",")))}, 8181, a))
    finally:
        st.send_signal(signal.SIGTERM)
        st.wait()
    print("\n| | python | go |\n|---|---|---|")
    p, g = results
    rows = [("startup to ready, ms", "startup_ms"), ("RSS at start, MB", "rss_base_mb"),
            (f"RSS with {a.idle_conns} idle cars, MB", "rss_idle_mb"),
            ("KB per idle connection", "kb_per_idle_conn"), ("CPU % holding idle cars", "idle_cpu_pct")]
    for label, k in rows:
        print(f"| {label} | {p[k]} | {g[k]} |")
    for lp, lg in zip(p["load"], g["load"]):
        print(f"| {lp['cars']} cars: p50 / p95 / p99 ms | {lp['p50_ms']} / {lp['p95_ms']} / {lp['p99_ms']} | "
              f"{lg['p50_ms']} / {lg['p95_ms']} / {lg['p99_ms']} |")
        print(f"| {lp['cars']} cars: CPU ms per turn | {lp['cpu_ms_per_turn']} | {lg['cpu_ms_per_turn']} |")
    print(f"| fast mode: turns/s on one core | {p['fast']['turns_per_s']} | {g['fast']['turns_per_s']} |")
    if a.json:
        json.dump({"cores": NCPU, "gateway_cores": a.gateway_cores, "results": results}, open(a.json, "w"), indent=1)


if __name__ == "__main__":
    main()
