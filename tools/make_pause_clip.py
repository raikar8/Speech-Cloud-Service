"""Join two test clips with an exact mid-sentence pause (for endpointing experiments).

    python tools/make_pause_clip.py set_temp_22 turn_on_ac --pause 0.6 --out /tmp/pause.wav

Leading/trailing silence of each clip is trimmed (energy threshold), so the
pause between the words is exactly --pause seconds; 0.3 s of silence is kept
before the first word and 0.25 s after the last, like the other test clips.
"""
from __future__ import annotations

import argparse
import os
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name: str) -> np.ndarray:
    with wave.open(os.path.join(ROOT, "clients", "audio", f"{name}.wav")) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def trim(x: np.ndarray, frame: int = 160, thresh: float = 0.02) -> np.ndarray:
    frames = x[: len(x) // frame * frame].reshape(-1, frame).astype(np.float64)
    rms = np.sqrt((frames ** 2).mean(axis=1))
    active = np.where(rms > thresh * 32768 * 0.1)[0]
    return x[active[0] * frame:(active[-1] + 1) * frame]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("first")
    ap.add_argument("second")
    ap.add_argument("--pause", type=float, required=True, help="silence between the two, seconds")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    z = lambda s: np.zeros(int(s * 16000), dtype=np.int16)  # noqa: E731
    y = np.concatenate([z(0.3), trim(load(args.first)), z(args.pause), trim(load(args.second)), z(0.25)])
    with wave.open(args.out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(y.tobytes())
    print(f"wrote {args.out}: {len(y) / 16000:.2f} s, pause {args.pause} s")


if __name__ == "__main__":
    main()
