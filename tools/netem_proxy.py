"""A tiny network emulator: put it between the car and the gateway.

Adds one-way delay and jitter to every chunk in both directions (keeping TCP
order), and can cut all connections periodically to imitate a tunnel or a
cell handover. Pure Python, so it works the same on Windows/WSL, macOS and
Linux (no `tc netem`, no root).

    python tools/netem_proxy.py --listen 8090 --target 127.0.0.1:8080 --delay-ms 60 --jitter-ms 20
    python clients/virtual_car.py --url ws://localhost:8090/v1/voice clients/audio/set_temp_22.wav

    python tools/netem_proxy.py --listen 8090 --target 127.0.0.1:8080 --cut-every-s 20   # tunnels
"""
from __future__ import annotations

import argparse
import asyncio
import random
import time

CONNS: set[asyncio.StreamWriter] = set()


async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, delay_s: float, jitter_s: float):
    """Forward bytes with delay + jitter; release order is preserved like real TCP."""
    q: asyncio.Queue = asyncio.Queue()
    last_release = 0.0

    async def sender():
        while True:
            release, data = await q.get()
            if data is None:
                break
            wait = release - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            writer.write(data)
            await writer.drain()
        writer.close()

    task = asyncio.create_task(sender())
    try:
        while data := await reader.read(65536):
            release = time.monotonic() + delay_s + random.uniform(-jitter_s, jitter_s)
            last_release = max(last_release, release)   # no reordering inside one TCP stream
            q.put_nowait((last_release, data))
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        q.put_nowait((0, None))
        try:
            await task
        except ConnectionError:
            pass


async def handle(client_r, client_w, host: str, port: int, delay_s: float, jitter_s: float):
    try:
        server_r, server_w = await asyncio.open_connection(host, port)
    except OSError:
        client_w.close()
        return
    CONNS.update({client_w, server_w})
    try:
        await asyncio.gather(pump(client_r, server_w, delay_s, jitter_s),
                             pump(server_r, client_w, delay_s, jitter_s))
    finally:
        CONNS.difference_update({client_w, server_w})


async def cutter(every_s: float):
    while True:
        await asyncio.sleep(every_s)
        n = len(CONNS) // 2
        for w in list(CONNS):
            w.transport.abort()          # like losing signal: no close handshake
        print(f"[netem] cut {n} connection(s)", flush=True)


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--listen", type=int, default=8090)
    ap.add_argument("--target", default="127.0.0.1:8080")
    ap.add_argument("--delay-ms", type=float, default=50, help="one-way delay")
    ap.add_argument("--jitter-ms", type=float, default=0)
    ap.add_argument("--cut-every-s", type=float, default=0, help="abort all connections every N s")
    args = ap.parse_args()
    host, port = args.target.rsplit(":", 1)
    server = await asyncio.start_server(
        lambda r, w: handle(r, w, host, int(port), args.delay_ms / 1000, args.jitter_ms / 1000),
        "0.0.0.0", args.listen)
    print(f"[netem] :{args.listen} -> {args.target}  delay {args.delay_ms}±{args.jitter_ms} ms one way"
          + (f", cut every {args.cut_every_s}s" if args.cut_every_s else ""), flush=True)
    if args.cut_every_s:
        asyncio.create_task(cutter(args.cut_every_s))
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
