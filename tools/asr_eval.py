"""Measure ASR accuracy (WER) and finalization latency directly on the ASR service.

Talks gRPC to vcl.asr_server (no gateway, no NLU, no TTS), so you can change
one ASR setting at a time and see exactly what it does to accuracy and latency.

    python tools/asr_eval.py                               # all clips in clients/audio
    python tools/asr_eval.py --target 127.0.0.1:50051 --realtime
    python tools/asr_eval.py --runs 3                      # repeat to see the noise
    python tools/asr_eval.py --realtime --json /tmp/asr.json   # input for the CI quality gate
    python tools/asr_eval.py --codec opus --bitrate 16000     # WER after Opus compression (2b)
    python tools/asr_eval.py --hotwords "JAZZ/DRIVER WINDOW"  # contextual biasing (2b; ASR_HOTWORDS=1)

Entity error rate: share of the entity phrases in clients/audio/expected.json
("JAZZ", "AIRPORT", "MOTHER", ...) missing from the hypothesis. Overall WER
hides these, and they are what makes a command fail.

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


def entity_misses(entities: list[str], hyp: str) -> int:
    h = " " + " ".join(normalize(hyp)) + " "
    return sum(1 for e in entities if f" {' '.join(normalize(e))} " not in h)


async def recognize(stub, pcm: bytes, realtime: bool, hotwords: str = "") -> tuple[str, float, int]:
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

    md = [("x-hotwords", hotwords)] if hotwords else None
    async for ev in stub.Recognize(chunks(), metadata=md):
        if ev.kind == voice_pb2.AsrEvent.PARTIAL:
            partials += 1
        else:
            return ev.text, (time.perf_counter() - t_eos) * 1000, partials
    return "", float("nan"), partials


def load_items(audio_dir: str) -> list[dict]:
    refs = json.load(open(os.path.join(audio_dir, "transcripts.json")))
    exp_path = os.path.join(audio_dir, "expected.json")
    exp = json.load(open(exp_path)) if os.path.exists(exp_path) else {}
    items = []
    for name, ref_text in refs.items():
        path = os.path.join(audio_dir, f"{name}.wav")
        if os.path.exists(path):
            items.append({"name": name, "path": path, "ref": ref_text,
                          "entities": exp.get(name, {}).get("entities", [])})
    return items


async def evaluate(target: str, items: list[dict], realtime: bool = False, codec: str = "pcm16",
                   bitrate: int = 24000, hotwords: str = "", runs: int = 1, quiet: bool = False) -> dict:
    """Run every item through ASR; return totals plus the model version the server reported."""
    channel = grpc.aio.insecure_channel(target, options=[("grpc.enable_http_proxy", 0)])
    try:  # a cold model load can take a while: wait instead of failing
        await asyncio.wait_for(channel.channel_ready(), timeout=120)
    except asyncio.TimeoutError:
        raise SystemExit(f"ASR not reachable at {target} - is vcl.asr_server running?")
    stub = voice_pb2_grpc.AsrStub(channel)
    errors = words = ent_miss = ent_total = 0
    up_bytes = audio_bytes = 0
    lat: list[float] = []
    if not quiet:
        print(f"{'clip':<18} {'WER':>5} {'final ms':>9} {'partials':>8}  hypothesis")
    for _ in range(runs):
        for it in items:
            with wave.open(it["path"]) as w:
                pcm = w.readframes(w.getnframes())
            audio_bytes += len(pcm)
            if codec == "opus":
                from vcl.codec import roundtrip
                pcm, sent = roundtrip(pcm, bitrate)
                up_bytes += sent
            else:
                up_bytes += len(pcm)
            hyp, ms, partials = await recognize(stub, pcm, realtime, hotwords)
            ref = normalize(it["ref"])
            e = word_errors(ref, normalize(hyp))
            errors, words = errors + e, words + len(ref)
            m = entity_misses(it.get("entities", []), hyp)
            ent_miss, ent_total = ent_miss + m, ent_total + len(it.get("entities", []))
            lat.append(ms)
            if not quiet:
                print(f"{it['name'][:18]:<18} {e / len(ref):>5.0%} {ms:>9.0f} {partials:>8}  {hyp}"
                      + ("   <- entity missed" if m else ""))
    # Which model answered? The server reports it in initial metadata (workbook 7c).
    call = stub.Recognize(iter([voice_pb2.AudioChunk(end_of_speech=True)]))
    version = dict(await call.initial_metadata() or ()).get("x-model-version", "")
    call.cancel()
    await channel.close()
    if not words:
        raise SystemExit("no items to evaluate")
    return {"wer": round(errors / words, 4), "errors": errors, "words": words,
            "entity_error_rate": round(ent_miss / ent_total, 4) if ent_total else None,
            "entity_misses": ent_miss, "entities": ent_total,
            "final_ms_median": round(statistics.median(lat), 1), "final_ms_max": round(max(lat), 1),
            "realtime": realtime, "codec": codec, "bitrate": bitrate if codec == "opus" else None,
            "uplink_kbit_s": round(up_bytes * 8 / (audio_bytes / 32000) / 1000, 1),
            "hotwords": hotwords, "asr_version": version, "items": len(items) * runs}


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", default=os.getenv("ASR_TARGET", "127.0.0.1:50051"))
    ap.add_argument("--audio-dir", default=os.path.join(ROOT, "clients", "audio"))
    ap.add_argument("--realtime", action="store_true", help="pace audio like a microphone")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--codec", choices=["pcm16", "opus"], default="pcm16")
    ap.add_argument("--bitrate", type=int, default=24000, help="Opus bitrate, bit/s")
    ap.add_argument("--hotwords", default="", help="slash-separated biasing phrases")
    ap.add_argument("--json", help="also write a summary here (input for scripts/quality_gate.py)")
    args = ap.parse_args()
    r = await evaluate(args.target, load_items(args.audio_dir), args.realtime, args.codec,
                       args.bitrate, args.hotwords, args.runs)
    ent = f" | entity errors {r['entity_misses']}/{r['entities']}" if r["entities"] else ""
    print(f"\nWER {r['wer']:.1%} ({r['errors']}/{r['words']} words){ent} | final latency "
          f"median {r['final_ms_median']:.0f} ms, max {r['final_ms_max']:.0f} ms | uplink "
          f"{r['uplink_kbit_s']} kbit/s ({r['codec']})")
    if args.json:
        with open(args.json, "w") as f:
            json.dump(r, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
