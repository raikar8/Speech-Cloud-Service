"""Probe the TTS service directly: time to first audio chunk vs total synthesis.

    python tools/tts_probe.py "Okay, setting the temperature to twenty two degrees."
    python tools/tts_probe.py --repeat 2 "Okay."          # second call = phrase cache hit

Shows why streaming matters: the car can start playing after the FIRST chunk,
long before the whole reply has been synthesized.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time

import grpc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from vcl import voice_pb2, voice_pb2_grpc  # noqa: E402


async def probe(stub, text: str) -> None:
    t0 = time.perf_counter()
    first = None
    nbytes, sr, chunks = 0, 16000, 0
    async for ch in stub.Synthesize(voice_pb2.TtsRequest(text=text, speed=1.0)):
        if ch.last:
            break
        if first is None:
            first = time.perf_counter() - t0
        nbytes += len(ch.pcm16)
        sr = ch.sample_rate
        chunks += 1
    total = time.perf_counter() - t0
    audio_s = nbytes / 2 / sr
    print(f"first chunk {first * 1000:6.0f} ms | all audio {total * 1000:6.0f} ms | "
          f"{audio_s:4.2f} s of speech in {chunks} chunks | RTF {total / audio_s:.3f}")


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("text")
    ap.add_argument("--target", default=os.getenv("TTS_TARGET", "127.0.0.1:50052"))
    ap.add_argument("--repeat", type=int, default=1)
    args = ap.parse_args()
    channel = grpc.aio.insecure_channel(args.target, options=[("grpc.enable_http_proxy", 0)])
    await asyncio.wait_for(channel.channel_ready(), timeout=120)
    stub = voice_pb2_grpc.TtsStub(channel)
    for _ in range(args.repeat):
        await probe(stub, args.text)


if __name__ == "__main__":
    asyncio.run(main())
