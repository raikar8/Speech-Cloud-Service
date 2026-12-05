"""End-to-end behaviour of the running services (real models, real sockets)."""
from __future__ import annotations

import asyncio
import json
import os
import urllib.request

import pytest
import websockets

from tests.conftest import ROOT
from tests.integration.conftest import http_get
from virtual_car import run_turn

AUDIO = os.path.join(ROOT, "clients", "audio")
pytestmark = pytest.mark.integration


def wav(name: str) -> str:
    return os.path.join(AUDIO, f"{name}.wav")


async def connect(port: int, session_id: str | None = None):
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/v1/voice", max_size=None)
    first = json.loads(await ws.recv())
    if first["type"] != "ready":
        return ws, first
    await ws.send(json.dumps({"type": "hello", "device_id": "pytest", "session_id": session_id}))
    return ws, json.loads(await ws.recv())


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- happy path

@pytest.mark.parametrize("name,intent_name,args", [
    ("set_temp_22", "climate.set_temperature", {"zone": "driver", "celsius": 22}),
    ("navigate_airport", "nav.set_destination", {"query": "the airport"}),
    ("turn_on_ac", "climate.toggle", {"device": "air conditioning", "on": True}),
    ("call_mother", "phone.call", {"contact": "my mother"}),
])
def test_command_turn_end_to_end(stack, name, intent_name, args):
    async def go():
        ws, _ = await connect(stack.gw_port)
        try:
            return await run_turn(ws, wav(name), realtime=False, quiet=True)
        finally:
            await ws.close()
    r = run(go())
    assert r["status"] == "ok", r
    assert r["action"] == {"type": r["action"]["type"], "name": intent_name, "args": args}
    assert r["reply_audio_s"] > 0.5                       # real synthesized speech came back
    t = r["server"]
    assert t["eos_to_action_ms"] <= t["eos_to_first_audio_ms"]   # action is sent before audio
    assert t["eos_to_first_audio_ms"] < 2000


def test_open_question_gets_spoken_fallback_without_action(stack):
    async def go():
        ws, _ = await connect(stack.gw_port)
        try:
            return await run_turn(ws, wav("open_question"), realtime=False, quiet=True)
        finally:
            await ws.close()
    r = run(go())
    assert r["status"] == "ok" and r["action"] is None
    assert "TALLEST MOUNTAIN" in r["final"]
    assert r["reply_audio_s"] > 1.0


def test_realtime_streaming_sends_partials_before_final(stack):
    async def go():
        ws, _ = await connect(stack.gw_port)
        partials = []
        try:
            from virtual_car import read_wav, stream_audio
            await ws.send(json.dumps({"type": "start_turn", "turn_id": "rt1"}))
            sender = asyncio.create_task(stream_audio(ws, read_wav(wav("set_temp_22")), realtime=True))
            while True:
                ev = json.loads(await asyncio.wait_for(ws.recv(), 20))
                if ev["type"] == "partial":
                    partials.append((sender.done(), ev["text"]))
                if ev["type"] == "final" or len(partials) > 3:
                    break
            await sender
            return partials
        finally:
            await ws.close()
    partials = run(go())
    # At least one partial arrived while audio was still being streamed.
    assert any(not done for done, _ in partials), partials


# ---------------------------------------------------------------- state

def test_context_survives_reconnect(stack):
    async def go():
        ws, ready = await connect(stack.gw_port)
        sid = ready["session_id"]
        await run_turn(ws, wav("set_temp_22"), realtime=False, quiet=True)
        await ws.close()
        ws2, ready2 = await connect(stack.gw_port, session_id=sid)   # new connection, same session
        try:
            assert ready2["session_id"] == sid
            return await run_turn(ws2, wav("warmer"), realtime=False, quiet=True)
        finally:
            await ws2.close()
    r = run(go())
    assert r["status"] == "ok"
    assert r["action"]["args"]["celsius"] == 23


# ---------------------------------------------------------------- barge-in

def test_barge_in_then_next_turn_is_not_confused_by_stale_events(stack):
    async def go():
        ws, _ = await connect(stack.gw_port)
        try:
            first = await run_turn(ws, wav("open_question"), realtime=False, barge_in_ms=0, quiet=True)
            second = await run_turn(ws, wav("set_temp_22"), realtime=False, quiet=True)
            return first, second
        finally:
            await ws.close()
    first, second = run(go())
    assert first["status"] == "barged_in"
    assert second["status"] == "ok"
    assert second["action"]["name"] == "climate.set_temperature"
    assert second["reply_audio_s"] > 0.5


def test_stale_events_from_an_unread_turn_are_ignored(stack):
    """Deterministic version of the barge-in bug: a whole turn's events sit unread
    in the socket when the next turn starts. Only events with the new turn_id count."""
    async def go():
        from virtual_car import read_wav, stream_audio
        ws, _ = await connect(stack.gw_port)
        try:
            await ws.send(json.dumps({"type": "start_turn", "turn_id": "old"}))
            await stream_audio(ws, read_wav(wav("navigate_airport")), realtime=False)
            await ws.send(json.dumps({"type": "end_of_speech"}))
            await asyncio.sleep(4)          # the server finishes turn "old"; we read nothing
            return await run_turn(ws, wav("set_temp_22"), realtime=False, quiet=True)
        finally:
            await ws.close()
    r = run(go())
    assert "TEMPERATURE" in r["final"], r["final"]
    assert r["action"]["name"] == "climate.set_temperature"


# ---------------------------------------------------------------- failure handling

def test_admission_control_rejects_fast_with_on_device_fallback(stack):
    asr1 = stack.asr(ASR_MAX_STREAMS=1)
    port = stack.gateway(asr1, stack.tts_target, stack.nlu_url)

    async def car(delay):
        await asyncio.sleep(delay)
        ws, _ = await connect(port)
        try:
            return await run_turn(ws, wav("set_temp_22"), realtime=True, quiet=True)
        finally:
            await ws.close()

    async def go():
        return await asyncio.gather(car(0), car(0.2), car(0.4))

    results = run(go())
    statuses = sorted(r["status"] for r in results)
    assert "ok" in statuses and "asr_busy" in statuses, statuses


def test_nlu_down_returns_error_with_fallback(stack):
    port = stack.gateway(stack.asr_target, stack.tts_target, "http://127.0.0.1:1")

    async def go():
        ws, _ = await connect(port)
        try:
            return await run_turn(ws, wav("set_temp_22"), realtime=False, quiet=True)
        finally:
            await ws.close()
    r = run(go())
    assert r["status"] == "nlu_unavailable"


def test_tts_down_still_delivers_the_action(stack):
    port = stack.gateway(stack.asr_target, "127.0.0.1:1", stack.nlu_url)

    async def go():
        ws, _ = await connect(port)
        try:
            return await run_turn(ws, wav("set_temp_22"), realtime=False, quiet=True)
        finally:
            await ws.close()
    r = run(go())
    assert r["status"] == "tts_unavailable"
    assert r["action"]["name"] == "climate.set_temperature"


def test_asr_down_returns_error(stack):
    port = stack.gateway("127.0.0.1:1", stack.tts_target, stack.nlu_url)

    async def go():
        ws, _ = await connect(port)
        try:
            return await run_turn(ws, wav("set_temp_22"), realtime=False, quiet=True)
        finally:
            await ws.close()
    assert run(go())["status"] == "asr_unavailable"


def test_capacity_limit_on_gateway_sessions(stack):
    port = stack.gateway(stack.asr_target, stack.tts_target, stack.nlu_url, GATEWAY_MAX_SESSIONS=1)

    async def go():
        ws1, r1 = await connect(port)
        ws2, r2 = await connect(port)
        await ws1.close()
        await ws2.close()
        return r1, r2
    r1, r2 = run(go())
    assert r1["type"] == "ready"
    assert r2 == {"type": "busy", "reason": "capacity", "retry_after_ms": 1000}


# ---------------------------------------------------------------- drain

def test_graceful_drain(stack):
    port = stack.gateway(stack.asr_target, stack.tts_target, stack.nlu_url, DRAIN_TIMEOUT_S=20)

    async def go():
        idle, _ = await connect(port)
        busy, _ = await connect(port)
        turn = asyncio.create_task(run_turn(busy, wav("set_temp_22"), realtime=True, quiet=True))
        await asyncio.sleep(1.0)                      # the busy car is mid-utterance

        def drain():
            req = urllib.request.Request(f"http://127.0.0.1:{port}/admin/drain", method="POST")
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        drain_task = asyncio.create_task(asyncio.to_thread(drain))

        idle_msg = json.loads(await asyncio.wait_for(idle.recv(), 10))
        with pytest.raises(websockets.ConnectionClosed) as closed:
            await asyncio.wait_for(idle.recv(), 10)

        await asyncio.sleep(0.2)
        late, late_msg = await connect(port)
        ready_status, _ = await asyncio.to_thread(http_get, f"http://127.0.0.1:{port}/ready")

        busy_result = await turn
        busy_after = json.loads(await asyncio.wait_for(busy.recv(), 10))
        drained = await drain_task
        return idle_msg, closed.value.rcvd.code, late_msg, ready_status, busy_result, busy_after, drained

    idle_msg, code, late_msg, ready_status, busy_result, busy_after, drained = run(go())
    assert idle_msg["type"] == "goaway" and code == 1012
    assert late_msg["type"] == "busy" and late_msg["reason"] == "draining"
    assert ready_status == 503
    assert busy_result["status"] == "ok"            # the in-flight turn finished normally
    assert busy_after["type"] == "goaway"           # ...and only then was the car moved
    assert drained == {"drained": True, "sessions_left": 0}


# ---------------------------------------------------------------- observability

def test_metrics_are_exposed(stack):
    status, body = http_get(f"http://127.0.0.1:{stack.gw_port}/metrics/")
    assert status == 200
    for name in ("gateway_turns_total", "gateway_eos_to_first_audio_seconds_bucket",
                 "gateway_active_sessions", "gateway_stage_seconds_bucket"):
        assert name in body, name
    status, ready = http_get(f"http://127.0.0.1:{stack.gw_port}/ready")
    assert status == 200 and json.loads(ready)["ready"] is True
