"""Locust virtual cars - same behaviour as loadgen.py, in the format Azure
Load Testing runs (it supports JMeter and Locust scripts).

Local:
    locust -f loadtest/locustfile.py --headless -u 8 -r 2 -t 2m --host ws://localhost:8080
Azure Load Testing: upload this file plus the WAVs in clients/audio as test
files, set GATEWAY_HOST as an environment variable.

Reported "requests":
    WS  eos_to_first_audio   car-side end of speech -> first TTS audio byte
    WS  eos_to_action        car-side end of speech -> vehicle action received
Failures are turns that ended in busy/asr_busy/timeout/... so the Locust
failure rate is your fleet-visible error rate.
"""
from __future__ import annotations

import glob
import json
import os
import random
import time
import uuid

from locust import User, between, events, task
from websocket import create_connection

AUDIO_DIR = os.getenv("AUDIO_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                "..", "clients", "audio"))
FRAME_BYTES = 16000 * 2 * 20 // 1000  # 20 ms of PCM16 @ 16 kHz


def _load_wavs() -> list[bytes]:
    import wave
    out = []
    for p in sorted(glob.glob(os.path.join(AUDIO_DIR, "*.wav"))):
        with wave.open(p, "rb") as w:
            out.append(w.readframes(w.getnframes()))
    return out


WAVS = _load_wavs()


def _fire(name: str, ms: float | None, exc: Exception | None = None) -> None:
    events.request.fire(request_type="WS", name=name, response_time=ms or 0,
                        response_length=0, exception=exc, context={})


class VirtualCar(User):
    wait_time = between(0.5, 2.0)  # think time between turns
    host = os.getenv("GATEWAY_HOST", "ws://localhost:8080")

    def on_start(self) -> None:
        self.ws = create_connection(f"{self.host}/v1/voice", timeout=35)
        hello = json.loads(self.ws.recv())
        if hello["type"] != "ready":
            raise RuntimeError(f"gateway refused: {hello}")

    def on_stop(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass

    @task
    def speak(self) -> None:
        pcm = random.choice(WAVS)
        turn_id = uuid.uuid4().hex[:8]
        self.ws.send(json.dumps({"type": "start_turn", "turn_id": turn_id}))
        t0 = time.perf_counter()
        for i, off in enumerate(range(0, len(pcm), FRAME_BYTES)):
            self.ws.send_binary(pcm[off:off + FRAME_BYTES])
            delay = t0 + (i + 1) * 0.02 - time.perf_counter()
            if delay > 0:
                time.sleep(delay)  # gevent-patched: real-time pacing without blocking other cars
        t_eos = time.perf_counter()
        self.ws.send(json.dumps({"type": "end_of_speech"}))

        first_audio = action = None
        tts_started = False
        while True:
            msg = self.ws.recv()
            now = time.perf_counter()
            if isinstance(msg, bytes):
                if tts_started and first_audio is None:
                    first_audio = (now - t_eos) * 1000
                continue
            ev = json.loads(msg)
            if ev.get("turn_id") not in (None, turn_id):
                continue
            kind = ev["type"]
            if kind == "action":
                action = (now - t_eos) * 1000
            elif kind == "tts_start":
                tts_started = True
            elif kind in ("busy", "goaway"):
                _fire("eos_to_first_audio", None, RuntimeError(kind))
                self.on_start()  # reconnect (lands on another pod)
                return
            elif kind == "turn_done":
                if ev["status"] == "ok":
                    _fire("eos_to_first_audio", first_audio)
                    if action is not None:
                        _fire("eos_to_action", action)
                else:
                    _fire("eos_to_first_audio", None, RuntimeError(ev["status"]))
                return
