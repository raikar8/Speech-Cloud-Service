"""Small pure pieces: TTS clause split, session store, timing helper, loadgen percentiles, WAV checks."""
import asyncio
import json
import os
import subprocess
import sys
import time
import wave

import pytest

from tests.conftest import ROOT
from vcl.gateway import Turn, ms
from vcl.session_store import SessionStore
from vcl.tts_server import split_clauses


@pytest.mark.parametrize("text,expected", [
    ("Okay.", ["Okay."]),
    ("Okay, setting the temperature to 22 degrees.", ["Okay,", "setting the temperature to 22 degrees."]),
    ("One. Two! Three?", ["One.", "Two!", "Three?"]),
    ("  no punctuation  ", ["no punctuation"]),
    ("3.5 degrees", ["3.5 degrees"]),   # no split inside a number
])
def test_split_clauses(text, expected):
    assert split_clauses(text) == expected


def test_ms_helper():
    assert ms(1.0, 1.25) == 250
    assert ms(None, 1.0) is None and ms(1.0, None) is None


def test_memory_session_store_roundtrip():
    async def run():
        s = SessionStore(None)
        assert s.backend == "memory"
        assert await s.get("a") == {}
        await s.update("a", celsius=22, last_intent="x", ignored=None)
        got = await s.get("a")
        got["mutated"] = "1"                      # callers can't mutate the store
        return got, await s.get("a")
    got, again = asyncio.run(run())
    assert got["celsius"] == "22" and got["last_intent"] == "x" and "ignored" not in got
    assert "mutated" not in again


def test_redis_down_degrades_instead_of_failing():
    async def run():
        s = SessionStore("redis://127.0.0.1:1/0")   # nothing listens on port 1
        t0 = time.perf_counter()
        got = await s.get("a")
        await s.update("a", celsius=21)             # must not raise
        return got, time.perf_counter() - t0
    got, took = asyncio.run(run())
    assert got == {} and took < 3


def test_turn_events_carry_turn_id():
    sent = []

    class FakeSession:
        codec, consent_audio = "pcm16", False

        async def send_json(self, obj):
            sent.append(obj)

        async def safe_send(self, obj):
            sent.append(obj)

    t = Turn(FakeSession(), "t-1")
    asyncio.run(t.send({"type": "final", "text": "x"}))
    asyncio.run(t.safe_send({"type": "error", "code": "timeout"}))
    assert all(e["turn_id"] == "t-1" for e in sent)


def test_turn_ignores_audio_after_end_of_speech():
    import types
    t = Turn(types.SimpleNamespace(codec="pcm16", consent_audio=False), "t-2")
    t.audio(b"\x00\x00")
    t.end_of_speech()
    t.audio(b"\x01\x00")          # late frame: dropped
    t.end_of_speech()             # second EOS: no-op
    items = [t.audio_q.get_nowait() for _ in range(t.audio_q.qsize())]
    assert items == [b"\x00\x00", None]


def test_loadgen_percentile():
    from loadgen import pct
    assert pct([], 95) is None
    assert pct([10], 50) == 10
    assert pct(list(range(1, 101)), 50) == 50
    assert pct(list(range(1, 101)), 95) == 95


def test_virtual_car_rejects_wrong_wav_format(tmp_path):
    from virtual_car import read_wav
    p = tmp_path / "stereo.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00" * 64)
    with pytest.raises(SystemExit):
        read_wav(str(p))


def test_bundled_test_audio_is_16k_mono():
    audio = os.path.join(ROOT, "clients", "audio")
    files = [f for f in os.listdir(audio) if f.endswith(".wav")]
    assert len(files) >= 8
    for f in files:
        with wave.open(os.path.join(audio, f)) as w:
            assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000), f


def test_capacity_calculator_math():
    out = subprocess.run(
        [sys.executable, "sizing/capacity_calculator.py", "--profile", "sizing/profile_example_2vcpu.json",
         "--cars", "50000", "--turns-per-hour", "6", "--speech-s", "3", "--vm", "F8:8:16"],
        cwd=ROOT, capture_output=True, text=True, check=True).stdout
    assert "83 turns/s" in out                 # 50,000 x 6 / 3600
    assert "250 concurrent streams" in out     # Little's law: 83.3 x 3 s
    assert "16 pods" in out                    # 250 / 16 streams per pod, rounded up
    profile = json.load(open(os.path.join(ROOT, "sizing", "profile_example_2vcpu.json")))
    assert profile["asr"]["per_threads"]["1"]["max_streams_at_target"] == 16


def test_drain_endpoint_refuses_non_local_callers():
    from fastapi.testclient import TestClient

    import vcl.gateway as gw
    r = TestClient(gw.app).post("/admin/drain")   # TestClient's client host is "testclient"
    assert r.status_code == 403
    assert gw.S.draining is False                 # nothing changed
