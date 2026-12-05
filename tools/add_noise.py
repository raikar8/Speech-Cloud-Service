"""Mix road-like noise into the test clips at a chosen SNR.

Cabin noise is dominated by low frequencies (tyres, engine, wind), so the
default noise is brown-ish: white noise through a one-pole low-pass, which
puts most energy below a few hundred Hz. SNR is computed over the whole clip.

    python tools/add_noise.py --snr 10 --out /tmp/audio_snr10
    python tools/asr_eval.py --audio-dir /tmp/audio_snr10 --realtime

Writes the noisy WAVs plus a copy of transcripts.json to --out.
"""
from __future__ import annotations

import argparse
import glob
import os
import shutil
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def road_noise(n: int, rng: np.random.Generator, alpha: float) -> np.ndarray:
    white = rng.standard_normal(n)
    out = np.empty(n)
    acc = 0.0
    for i, w in enumerate(white):          # y[n] = alpha*y[n-1] + (1-alpha)*x[n]
        acc = alpha * acc + (1 - alpha) * w
        out[i] = acc
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--snr", type=float, required=True, help="signal-to-noise ratio in dB")
    ap.add_argument("--src", default=os.path.join(ROOT, "clients", "audio"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--colour", choices=["road", "white"], default="road")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    rng = np.random.default_rng(args.seed)
    for path in sorted(glob.glob(os.path.join(args.src, "*.wav"))):
        with wave.open(path) as w:
            x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64)
        noise = road_noise(len(x), rng, 0.97) if args.colour == "road" else rng.standard_normal(len(x))
        p_sig = np.mean(x ** 2)
        noise *= np.sqrt(p_sig / (np.mean(noise ** 2) * 10 ** (args.snr / 10)))
        y = np.clip(x + noise, -32768, 32767).astype(np.int16)
        with wave.open(os.path.join(args.out, os.path.basename(path)), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(y.tobytes())
    shutil.copy(os.path.join(args.src, "transcripts.json"), args.out)
    print(f"wrote {args.out} at {args.snr} dB SNR ({args.colour} noise)")


if __name__ == "__main__":
    main()
