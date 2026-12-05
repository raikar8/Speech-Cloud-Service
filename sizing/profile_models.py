"""Measure what one machine can actually serve - the input to machine selection.

Run it on each candidate machine (your laptop, an Azure D-series VM, an
F-series VM, a GPU VM...) and compare the numbers, not the spec sheets.

ASR: N streams are fed audio in 160 ms chunks and decoded together in one
     batched process, the same way vcl/asr_server.py does it. For each
     (threads, N) we report the compute load: model seconds per second of
     wall-clock audio. Load < 1.0 means the process keeps up with real time;
     we keep a headroom target (default 0.7) so latency stays flat.
TTS: real-time factor (RTF) per clause and audio-seconds produced per
     compute-second for each thread count.
Memory: resident memory after loading each model and per extra ASR stream.

    python sizing/profile_models.py                  # quick
    python sizing/profile_models.py --threads 1,2,4 --streams 1,2,4,8,16,32
Writes sizing/profile_<hostname>.json for sizing/capacity_calculator.py.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import platform
import resource
import socket
import sys
import time
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("MODELS_DIR", os.path.join(ROOT, "models"))

CHUNK_S = 0.16


def rss_mb() -> float:
    """Current resident set size in MB (Linux /proc; falls back to peak RSS)."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


_MEM_CHILD = r"""
import os, sys, json
sys.path.insert(0, %r)
from sizing.profile_models import rss_mb
base = rss_mb()
import vcl.asr_server as asr, vcl.tts_server as tts
after_import = rss_mb()
if %r == "asr":
    m = asr.build_recognizer(); asr.warm_up(m)
else:
    m = tts.build_tts(); m.generate("Warm up.", sid=0, speed=1.0)
print(json.dumps({"model_mb": rss_mb() - after_import, "runtime_mb": after_import - base}))
"""


def model_memory_mb(kind: str) -> dict:
    """Load one model in a fresh process so freed memory from earlier runs can't hide its size."""
    import subprocess
    out = subprocess.run([sys.executable, "-c", _MEM_CHILD % (ROOT, kind)], capture_output=True,
                         text=True, check=True, env={**os.environ, "PYTHONPATH": ROOT})
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("{\"model_mb")][-1]
    return {k: round(v, 1) for k, v in json.loads(line).items()}


def load_audio() -> list[np.ndarray]:
    clips = []
    for p in sorted(glob.glob(os.path.join(ROOT, "clients", "audio", "*.wav"))):
        with wave.open(p) as w:
            clips.append(np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768)
    if not clips:
        raise SystemExit("no WAVs - run: python scripts/make_test_audio.py")
    return clips


def profile_asr(threads: list[int], streams: list[int], clips: list[np.ndarray], target: float) -> dict:
    import vcl.asr_server as asr
    audio = np.concatenate(clips)[: int(16000 * 8)]  # 8 s of speech per stream
    chunk = int(16000 * CHUNK_S)
    out = {"per_threads": {}, "memory": model_memory_mb("asr")}
    print(f"  ASR model memory (fresh process): {out['memory']}")
    for t in threads:
        asr.NUM_THREADS = t
        rec = asr.build_recognizer()
        asr.warm_up(rec)
        rows = []
        for n in streams:
            mem0 = rss_mb()
            ss = [rec.create_stream() for _ in range(n)]
            compute = 0.0
            batch_sizes = []
            for off in range(0, len(audio), chunk):
                for s in ss:
                    s.accept_waveform(16000, audio[off:off + chunk])
                t0 = time.perf_counter()
                while True:
                    ready = [s for s in ss if rec.is_ready(s)]
                    if not ready:
                        break
                    batch_sizes.append(len(ready))
                    rec.decode_streams(ready)
                compute += time.perf_counter() - t0
            load = compute / (len(audio) / 16000)  # model-seconds per audio-second (all N streams)
            per_stream_mb = max(0.0, (rss_mb() - mem0) / n)
            rows.append({"streams": n, "load": round(load, 3), "keeps_up": load < 1.0,
                         "mean_batch": round(float(np.mean(batch_sizes)), 1),
                         "mem_per_stream_mb": round(per_stream_mb, 2)})
            print(f"  ASR threads={t} streams={n:>3}  load={load:5.2f}  "
                  f"{'OK ' if load < target else 'HOT' if load < 1 else 'FALLS BEHIND'}  "
                  f"batch~{rows[-1]['mean_batch']}")
            del ss
            if load > 1.2:
                break
        ok = [r["streams"] for r in rows if r["load"] < target]
        out["per_threads"][str(t)] = {
            "rows": rows,
            "max_streams_at_target": max(ok) if ok else 0,
            "streams_per_thread": round((max(ok) if ok else 0) / t, 2),
        }
        del rec
    return out


def profile_tts(threads: list[int]) -> dict:
    import vcl.tts_server as tts_mod
    text = ["Okay, setting the temperature to twenty two degrees.",
            "Starting navigation to the airport.",
            "Sorry, I can help with climate, windows, navigation, calls and music."]
    out = {"per_threads": {}, "memory": model_memory_mb("tts")}
    print(f"  TTS model memory per worker instance (fresh process): {out['memory']}")
    for t in threads:
        tts_mod.THREADS_PER_WORKER = t
        tts = tts_mod.build_tts()
        tts.generate("Warm up.", sid=0, speed=1.0)
        compute = audio_s = 0.0
        for _ in range(2):
            for s in text:
                t0 = time.perf_counter()
                a = tts.generate(s, sid=0, speed=1.0)
                compute += time.perf_counter() - t0
                audio_s += len(a.samples) / a.sample_rate
        rtf = compute / audio_s
        out["per_threads"][str(t)] = {"rtf": round(rtf, 3),
                                      "audio_s_per_compute_s": round(1 / rtf, 1)}
        print(f"  TTS threads={t}  RTF={rtf:.3f}  -> {1 / rtf:.1f} s of speech per compute-second")
        del tts
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--threads", default="1,2")
    ap.add_argument("--streams", default="1,2,4,8,16,24,32")
    ap.add_argument("--target-load", type=float, default=0.7,
                    help="max fraction of real time the ASR process may spend computing")
    args = ap.parse_args()
    threads = [int(x) for x in args.threads.split(",")]
    streams = [int(x) for x in args.streams.split(",")]
    host = {"hostname": socket.gethostname(), "cpu_count": os.cpu_count(),
            "machine": platform.machine(), "processor": platform.processor() or platform.machine()}
    print(f"host: {host}")
    clips = load_audio()
    print("ASR (streaming, batched)")
    asr_res = profile_asr(threads, streams, clips, args.target_load)
    print("TTS")
    tts_res = profile_tts(threads)
    result = {"host": host, "target_load": args.target_load, "asr": asr_res, "tts": tts_res}
    path = os.path.join(ROOT, "sizing", f"profile_{host['hostname']}.json")
    with open(path, "w") as f:
        json.dump(result, f, indent=2)
    print(f"\nwritten {path}")
    for t, r in asr_res["per_threads"].items():
        print(f"ASR threads={t}: {r['max_streams_at_target']} streams per process at load<{args.target_load} "
              f"({r['streams_per_thread']} streams per thread)")
    print(f"ASR memory {asr_res['memory']}, TTS memory per instance {tts_res['memory']}")


if __name__ == "__main__":
    main()
