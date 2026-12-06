"""Virtual car: behaves like a head unit talking to the cloud.

- opens ONE WebSocket and keeps it for all turns
- streams PCM16 in 20 ms frames, paced in real time (like a microphone)
- sends end_of_speech when the audio ends (stands in for car-side VAD)
- measures latency on the CAR side: end of speech -> first audio byte
- saves the spoken reply to clients/out/<name>_reply.wav

    python clients/virtual_car.py clients/audio/set_temp_22.wav clients/audio/warmer.wav
    python clients/virtual_car.py --barge-in-ms 300 clients/audio/navigate_airport.wav
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import uuid
import wave

import websockets

FRAME_MS = 20
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_encoder(codec: str, bitrate: int = 24000):
    """codec 'opus': the head unit compresses audio before the cellular uplink (workbook 2b)."""
    if codec != "opus":
        return None
    import sys
    sys.path.insert(0, ROOT)
    from vcl.codec import OpusEncoder
    return OpusEncoder(bitrate)


def read_wav(path: str) -> bytes:
    with wave.open(path, "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, 16000):
            raise SystemExit(f"{path}: need mono 16-bit 16 kHz WAV")
        return w.readframes(w.getnframes())


def write_wav(path: str, pcm: bytes, sr: int) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)


async def stream_audio(ws, pcm: bytes, realtime: bool, encoder=None) -> None:
    step = 16000 * 2 * FRAME_MS // 1000
    t0 = time.perf_counter()
    for i, off in enumerate(range(0, len(pcm), step)):
        frame = pcm[off:off + step]
        if encoder is None:
            await ws.send(frame)
        else:
            for packet in encoder.encode(frame):
                await ws.send(packet)
        if realtime:  # pace against the wall clock, not by sleeping a fixed amount
            delay = t0 + (i + 1) * FRAME_MS / 1000 - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)


async def run_turn(ws, wav_path: str, realtime: bool = True, barge_in_ms: int | None = None,
                   quiet: bool = False, server_endpointing: bool = False,
                   codec: str = "pcm16", context: dict | None = None) -> dict:
    """One wake-word-to-reply interaction. Returns client-side measurements.

    server_endpointing=True: the car never sends end_of_speech; it keeps
    streaming silence and the ASR server decides when the driver stopped.
    """
    pcm = read_wav(wav_path)
    turn_id = uuid.uuid4().hex[:8]
    await ws.send(json.dumps({"type": "start_turn", "turn_id": turn_id, "context": context or {}}))
    encoder = make_encoder(codec)  # one encoder per turn: Opus is stateful
    await stream_audio(ws, pcm, realtime, encoder)
    if encoder is not None:
        for packet in encoder.encode(bytes(640)):  # flush the last partial frame
            await ws.send(packet)
    t_eos = time.perf_counter()          # the driver stopped talking (end of the clip)
    silence_task = None
    if server_endpointing:
        silence = bytes(16000 * 2 * 3)   # up to 3 s of silence, like a live microphone
        silence_task = asyncio.create_task(stream_audio(ws, silence, realtime=True, encoder=encoder))
    else:
        await ws.send(json.dumps({"type": "end_of_speech"}))

    result = {"turn_id": turn_id, "status": "no_reply", "final": "", "action": None,
              "eos_to_first_audio_ms": None, "eos_to_action_ms": None, "server": {}}
    audio, sr = bytearray(), 16000
    tts_started = False  # ignore late audio from a previous (barged-in) turn
    while True:
        msg = await asyncio.wait_for(ws.recv(), timeout=35)
        now = time.perf_counter()
        if isinstance(msg, bytes):
            if not tts_started:
                continue
            if result["eos_to_first_audio_ms"] is None:
                result["eos_to_first_audio_ms"] = round((now - t_eos) * 1000)
                if barge_in_ms is not None:
                    await asyncio.sleep(barge_in_ms / 1000)
                    await ws.send(json.dumps({"type": "cancel"}))  # driver interrupts
                    result["status"] = "barged_in"
                    return result
            audio.extend(msg)
            continue
        ev = json.loads(msg)
        kind = ev["type"]
        if ev.get("turn_id") not in (None, turn_id):
            continue  # stale event from a turn we already abandoned
        if kind == "partial" and not quiet:
            print(f"   partial : {ev['text']}")
        elif kind == "final":
            result["final"] = ev["text"]
            result["eos_to_final_ms"] = round((now - t_eos) * 1000)
            if silence_task:
                silence_task.cancel()
        elif kind == "action":
            result["action"] = ev["action"]
            result["eos_to_action_ms"] = round((now - t_eos) * 1000)
        elif kind == "tts_start":
            sr, tts_started = ev["sample_rate"], True
        elif kind in ("error", "busy", "goaway"):
            result["status"] = ev.get("code") or ev.get("reason") or kind
            if kind != "error":
                return result
        elif kind == "turn_done":
            result["status"] = ev["status"]
            result["server"] = ev["timings"]
            result["reply_audio_s"] = round(len(audio) / 2 / sr, 2)
            result["_audio"], result["_sr"] = bytes(audio), sr
            return result


def hello_message(device_id: str, session_id: str | None = None, codec: str = "pcm16",
                  consent: bool = False, biasing: list[str] | None = None,
                  car_sw: str = "lab-1.0", frontend: str = "aec-lab-1") -> dict:
    return {"type": "hello", "device_id": device_id, "session_id": session_id, "car_sw": car_sw,
            "frontend": frontend, "locale": "en-US", "codec": codec,
            "consent": {"audio": consent}, "biasing": biasing or []}


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("wavs", nargs="+")
    ap.add_argument("--url", default=os.getenv("GATEWAY_URL", "ws://localhost:8080/v1/voice"))
    ap.add_argument("--fast", action="store_true", help="send audio as fast as possible (not realistic)")
    ap.add_argument("--session-id", default=None,
                    help="resume an earlier session (context comes back from Redis)")
    ap.add_argument("--server-endpointing", action="store_true",
                    help="never send end_of_speech; let the ASR server detect the end of the turn")
    ap.add_argument("--barge-in-ms", type=int, default=None,
                    help="cancel the reply this many ms after its first audio byte")
    ap.add_argument("--codec", choices=["pcm16", "opus"], default="pcm16",
                    help="uplink audio format (workbook 2b)")
    ap.add_argument("--consent", action="store_true",
                    help="the driver allows audio to be kept for improving the service (workbook 7c)")
    ap.add_argument("--biasing", default="",
                    help="phrases to bias ASR towards, slash-separated, e.g. 'JAZZ/ANITA' (workbook 2b)")
    args = ap.parse_args()
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
    os.makedirs(out_dir, exist_ok=True)

    async with websockets.connect(args.url, max_size=None) as ws:
        hello = json.loads(await ws.recv())
        if hello["type"] != "ready":
            raise SystemExit(f"gateway refused: {hello}")
        await ws.send(json.dumps(hello_message("virtual-car-1", args.session_id, args.codec,
                                               args.consent, [p for p in args.biasing.split("/") if p])))
        session = json.loads(await ws.recv())["session_id"]
        print(f"connected, session {session}")
        for path in args.wavs:
            name = os.path.splitext(os.path.basename(path))[0]
            print(f"\n>> {name}")
            r = await run_turn(ws, path, realtime=not args.fast, barge_in_ms=args.barge_in_ms,
                               server_endpointing=args.server_endpointing, codec=args.codec,
                               context={"speed_band": "50-80", "noise_db": 62, "network": "lte"})
            print(f"   final   : {r['final']}")
            if r["action"]:
                print(f"   action  : {r['action']['name']} {r['action']['args']}  "
                      f"(+{r['eos_to_action_ms']} ms after end of speech)")
            print(f"   status  : {r['status']}")
            print(f"   car-side end-of-speech -> final transcript: {r.get('eos_to_final_ms')} ms")
            print(f"   car-side end-of-speech -> first audio: {r['eos_to_first_audio_ms']} ms")
            if r["server"]:
                print(f"   server timings: {r['server']}")
            if r.get("_audio"):
                out = os.path.join(out_dir, f"{name}_reply.wav")
                write_wav(out, r["_audio"], r["_sr"])
                print(f"   reply audio: {r['reply_audio_s']} s -> {out}")
        await ws.send(json.dumps({"type": "bye"}))


if __name__ == "__main__":
    asyncio.run(main())
