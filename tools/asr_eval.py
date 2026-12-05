"""Measure ASR accuracy (WER) and finalization latency directly on the ASR service.

Talks gRPC to vcl.asr_server (no gateway, no NLU, no TTS), so you can change
one ASR setting at a time and see exactly what it does to accuracy and latency.

    python tools/asr_eval.py                               # all clips in clients/audio
    python tools/asr_eval.py --target 127.0.0.1:50051 --realtime
    python tools/asr_eval.py --runs 3                      # repeat to see the noise
    python tools/asr_eval.py --realtime --json /tmp/asr.json   # input for the CI quality gate

Reference transcripts: clients/audio/transcripts.json (name -> sentence).
WER = (substitutions + deletions + insertions) / reference words.
"final latency" = end-of-speech message sent -> FINAL event received.
Use --realtime for a meaningful latency: without it the whole clip arrives at
once, so the "final latency" also includes decoding the entire utterance.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
import wave

import grpc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from vcl import voice_pb2, voice_pb2_grpc  # noqa: E402

FRAME_BYTES = 16000 * 2 * 20 // 1000


def normalize(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9' ]", " ", text.lower()).split()


def word_errors(ref: list[str], hyp: list[str]) -> int:
    """Levenshtein distance over words."""
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h))
        prev = cur
    return prev[-1]


async def recognize(stub, pcm: bytes, realtime: bool) -> tuple[str, float, int]:
    t_eos = 0.0
    partials = 0

    async def chunks():
        nonlocal t_eos
        t0 = time.perf_counter()
        for i, off in enumerate(range(0, len(pcm), FRAME_BYTES)):
            yield voice_pb2.AudioChunk(pcm16=pcm[off:off + FRAME_BYTES], sample_rate=16000)
            if realtime:
                delay = t0 + (i + 1) * 0.02 - time.perf_counter()
                if delay > 0:
                    await asyncio.sleep(delay)
        t_eos = time.perf_counter()
        yield voice_pb2.AudioChunk(end_of_speech=True)

    async for ev in stub.Recognize(chunks()):
        if ev.kind == voice_pb2.AsrEvent.PARTIAL:
            partials += 1
        else:
            return ev.text, (time.perf_counter() - t_eos) * 1000, partials
    return "", float("nan"), partials


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", default=os.getenv("ASR_TARGET", "127.0.0.1:50051"))
    ap.add_argument("--audio-dir", default=os.path.join(ROOT, "clients", "audio"))
    ap.add_argument("--realtime", action="store_true", help="pace audio like a microphone")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--json", help="also write a summary here (input for scripts/quality_gate.py)")
    args = ap.parse_args()

    refs = json.load(open(os.path.join(args.audio_dir, "transcripts.json")))
    channel = grpc.aio.insecure_channel(args.target, options=[("grpc.enable_http_proxy", 0)])
    try:  # a cold model load can take a while: wait instead of failing
        await asyncio.wait_for(channel.channel_ready(), timeout=120)
    except asyncio.TimeoutError:
        raise SystemExit(f"ASR not reachable at {args.target} - is vcl.asr_server running?")
    stub = voice_pb2_grpc.AsrStub(channel)
    errors = words = 0
    lat: list[float] = []
    print(f"{'clip':<18} {'WER':>5} {'final ms':>9} {'partials':>8}  hypothesis")
    for _ in range(args.runs):
        for name, ref_text in refs.items():
            path = os.path.join(args.audio_dir, f"{name}.wav")
            if not os.path.exists(path):
                continue
            with wave.open(path) as w:
                pcm = w.readframes(w.getnframes())
            hyp, ms, partials = await recognize(stub, pcm, args.realtime)
            ref = normalize(ref_text)
            e = word_errors(ref, normalize(hyp))
            errors, words = errors + e, words + len(ref)
            lat.append(ms)
            print(f"{name:<18} {e / len(ref):>5.0%} {ms:>9.0f} {partials:>8}  {hyp}")
    print(f"\nWER {errors / words:.1%} ({errors}/{words} words) | final latency "
          f"median {statistics.median(lat):.0f} ms, max {max(lat):.0f} ms")
    if args.json:
        with open(args.json, "w") as f:
            json.dump({"wer": round(errors / words, 4), "errors": errors, "words": words,
                       "final_ms_median": round(statistics.median(lat), 1),
                       "final_ms_max": round(max(lat), 1), "realtime": args.realtime}, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
