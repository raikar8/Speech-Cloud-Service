"""Workbook 2b (Opus uplink, contextual biasing) and 7c (turn records, consented capture)."""
from __future__ import annotations

import asyncio
import glob
import json
import os

import pytest
import websockets

from tests.conftest import ROOT
from virtual_car import hello_message, run_turn

AUDIO = os.path.join(ROOT, "clients", "audio")
pytestmark = pytest.mark.integration


async def turn(port, clip, **hello):
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/v1/voice", max_size=None)
    try:
        await ws.recv()
        await ws.send(json.dumps(hello_message("itest-car", **hello)))
        ready = json.loads(await ws.recv())
        r = await run_turn(ws, os.path.join(AUDIO, f"{clip}.wav"), realtime=False, quiet=True,
                           codec=hello.get("codec", "pcm16"), context={"speed_band": "0", "network": "5g"})
        return ready, r
    finally:
        await ws.close()


@pytest.fixture(scope="module")
def data_gw(stack, tmp_path_factory):
    d = tmp_path_factory.mktemp("data")
    asr = stack.asr(ASR_HOTWORDS=1)
    port = stack.gateway(asr, stack.tts_target, stack.nlu_url, TURN_SINK=f"file://{d}/turns.jsonl",
                         CAPTURE_DIR=f"{d}/captures", CAPTURE_SAMPLE_RATE=1.0, REGION="test-eu")
    return port, d


def records(d, n, timeout=10.0):
    async def wait():
        for _ in range(int(timeout * 10)):
            path = os.path.join(d, "turns.jsonl")
            if os.path.exists(path):
                rows = [json.loads(x) for x in open(path)]
                if len(rows) >= n:
                    return rows
            await asyncio.sleep(0.1)
        raise AssertionError("turn records did not arrive")
    return asyncio.run(wait())


def test_opus_uplink_works_and_is_about_ten_times_smaller(data_gw):
    port, d = data_gw
    ready, r = asyncio.run(turn(port, "set_temp_22", codec="opus"))
    assert ready["codec"] == "opus" and r["status"] == "ok"
    assert r["action"]["args"]["celsius"] == 22
    rec = [x for x in records(d, 1) if x["codec"] == "opus"][-1]
    kbit_s = rec["uplink_bytes"] * 8 / rec["audio_ms"]
    assert 8 < kbit_s < 40, kbit_s                      # PCM16 would be 256


def test_turn_record_has_versions_and_no_text(data_gw):
    port, d = data_gw
    asyncio.run(turn(port, "navigate_airport"))
    rec = records(d, 2)[-1]
    assert rec["asr_version"].startswith("sherpa-onnx") and "modified_beam_search" in rec["asr_version"]
    assert rec["tts_version"] and rec["nlu_version"].startswith("rules-1")
    assert rec["vehicle"] != "itest-car" and len(rec["vehicle"]) == 16
    assert rec["speed_band"] == "0" and rec["network"] == "5g" and rec["region"] == "test-eu"
    assert not {"text", "final", "transcript", "device_id"} & set(rec)
    assert "AIRPORT" not in json.dumps(rec).upper()


def test_audio_is_captured_only_with_consent(data_gw):
    port, d = data_gw
    asyncio.run(turn(port, "call_mother", consent=False))
    asyncio.run(turn(port, "turn_on_ac", consent=True))
    rows = records(d, 4)
    no, yes = rows[-2], rows[-1]
    assert no["captured"] is False and yes["captured"] is True
    sides = [json.load(open(p)) for p in glob.glob(f"{d}/captures/region=test-eu/*/*.json")]
    assert [s["turn_id"] for s in sides] == [yes["turn_id"]]
    assert sides[0]["retain_until"] > sides[0]["captured_at"][:10]


def test_biasing_fixes_an_entity(data_gw):
    port, _ = data_gw
    _, plain = asyncio.run(turn(port, "play_jazz"))
    _, biased = asyncio.run(turn(port, "play_jazz", biasing=["JAZZ"]))
    assert "JARZ" in plain["final"] and "JAZZ" in biased["final"]
