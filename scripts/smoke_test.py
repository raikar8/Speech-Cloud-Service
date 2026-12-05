"""Smoke test against a running deployment (local, Compose, kind or AKS).

    python scripts/smoke_test.py --url ws://localhost:8080/v1/voice

Waits for the gateway, runs one command turn and one context turn, and exits
non-zero unless both return the expected vehicle action with spoken audio.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

import websockets

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "clients"))
from virtual_car import run_turn  # noqa: E402


async def connect(url: str, deadline: float):
    while True:
        try:
            ws = await websockets.connect(url, max_size=None, open_timeout=5)
            msg = json.loads(await ws.recv())
            if msg["type"] == "ready":
                return ws
            await ws.close()
        except Exception as exc:  # not up yet
            if time.time() > deadline:
                raise SystemExit(f"gateway not reachable at {url}: {exc}")
        await asyncio.sleep(2)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="ws://localhost:8080/v1/voice")
    ap.add_argument("--wait-s", type=float, default=180)
    args = ap.parse_args()
    ws = await connect(args.url, time.time() + args.wait_s)
    audio = os.path.join(ROOT, "clients", "audio")
    checks = [("set_temp_22", 22), ("warmer", 23)]
    ok = True
    for name, celsius in checks:
        for attempt in range(3):   # first turns may hit pods that are still warming up
            r = await run_turn(ws, os.path.join(audio, f"{name}.wav"), realtime=False, quiet=True)
            if r["status"] == "ok":
                break
            await asyncio.sleep(3)
        got = (r.get("action") or {}).get("args", {}).get("celsius")
        passed = r["status"] == "ok" and got == celsius and r.get("reply_audio_s", 0) > 0.5
        ok &= passed
        print(f"{'PASS' if passed else 'FAIL'} {name}: status={r['status']} final={r['final']!r} "
              f"celsius={got} audio={r.get('reply_audio_s')}s timings={r.get('server')}")
    await ws.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
