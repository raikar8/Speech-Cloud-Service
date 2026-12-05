"""Create spoken in-car commands as 16 kHz WAV files for the virtual car.

Uses a different local voice (lessac) than the TTS service (amy), so the
"driver" and the assistant don't sound the same. No microphone needed. Record your own commands later and
drop them in clients/audio/ - real voices make the ASR numbers honest.

    python scripts/make_test_audio.py
"""
from __future__ import annotations

import os
import sys
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TTS_WORKERS", "1")

import vcl.tts_server as tts_server  # noqa: E402

COMMANDS = {
    "set_temp_22": "Set the temperature to twenty two degrees.",
    "warmer": "Make it a bit warmer.",
    "navigate_airport": "Navigate to the airport.",
    "call_mother": "Please call my mother.",
    "play_jazz": "Play some jazz music.",
    "open_window": "Open the driver window.",
    "turn_on_ac": "Turn on the air conditioning.",
    "open_question": "What is the tallest mountain in the world?",
}
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "clients", "audio")


def to_16k(x: np.ndarray, sr: int) -> np.ndarray:
    if sr == 16000:
        return x
    try:
        from math import gcd

        from scipy.signal import resample_poly
        g = gcd(16000, sr)
        return resample_poly(x, 16000 // g, sr // g).astype(np.float32)
    except ImportError:  # crude fallback, fine for test prompts
        t_new = np.arange(int(len(x) * 16000 / sr)) / 16000
        return np.interp(t_new, np.arange(len(x)) / sr, x).astype(np.float32)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=OUT, help="output folder (default: clients/audio, the committed "
                    "reference set; synthesis is not bit-exact, so regenerating changes the clips)")
    args = ap.parse_args()
    out = args.out
    os.makedirs(out, exist_ok=True)
    models = os.getenv("MODELS_DIR", "models")
    tts_server.VOICE_DIR = os.getenv("TEST_VOICE_DIR", f"{models}/vits-piper-en_US-lessac-medium")
    tts = tts_server.build_tts()
    sr = 16000
    lead = np.zeros(int(0.3 * sr), dtype=np.float32)   # silence before speech
    tail = np.zeros(int(0.25 * sr), dtype=np.float32)  # silence before the car's VAD fires
    for name, text in COMMANDS.items():
        audio = np.asarray(tts.generate(text, sid=0, speed=1.0).samples, dtype=np.float32)
        audio = to_16k(audio, tts.sample_rate)
        pcm = (np.clip(np.concatenate([lead, audio, tail]), -1, 1) * 32767).astype(np.int16)
        path = os.path.join(out, f"{name}.wav")
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm.tobytes())
        print(f"{path}  {len(pcm) / sr:.2f}s  '{text}'")
    import json
    with open(os.path.join(out, "transcripts.json"), "w") as f:
        json.dump(COMMANDS, f, indent=2)  # references for tools/asr_eval.py


if __name__ == "__main__":
    main()
