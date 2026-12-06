"""Voice gateway microservice: the only service a car talks to.

Car <-> gateway protocol (one WebSocket per car, kept open across turns):

  car -> gateway   {"type":"hello","session_id":"...","device_id":"...","car_sw":"...",
                    "frontend":"...","locale":"en-US","codec":"pcm16"|"opus",
                    "consent":{"audio":false},"biasing":["CONTACT NAME", ...]}
                   {"type":"start_turn","turn_id":"...",
                    "context":{"speed_band":"50-80","noise_db":62,"network":"lte"}}
                   <binary>  PCM16 mono 16 kHz, or one Opus packet, per ~20 ms (real-time paced)
                   {"type":"end_of_speech"}                    (car VAD)
                   {"type":"cancel"}                           (barge-in)
                   {"type":"bye"}
  gateway -> car   {"type":"ready","session_id":...}
                   {"type":"partial","text":...} / {"type":"final","text":...}
                   {"type":"action","action":{...}} vehicle command, sent BEFORE audio
                   {"type":"reply_text","text":...}
                   {"type":"tts_start","sample_rate":16000} then <binary> audio chunks
                   {"type":"turn_done","status":...,"timings":{...}}
                   {"type":"error","code":...,"fallback":"on_device"}
                   {"type":"busy",...} / {"type":"goaway",...}

Architecture points this file demonstrates:
  - one long-lived connection per car; one gRPC stream per turn to ASR
  - everything streams: partials while speaking, action before audio,
    TTS audio forwarded chunk by chunk
  - admission control (busy + close 1013) instead of slow degradation
  - graceful drain for rolling updates (POST /admin/drain from preStop)
  - per-turn trace across gateway -> ASR -> NLU -> TTS, one turn.completed log
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager

import grpc
import httpx
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Gauge, Histogram, make_asgi_app

from . import voice_pb2, voice_pb2_grpc
from .session_store import SessionStore
from .telemetry import LATENCY_BUCKETS, inject_headers, log_event, setup, tracer
from .turn_record import REGION, SCHEMA_VERSION, AudioCapture, sink_from_url, vehicle_hash

log = setup("gateway")

ASR_TARGET = os.getenv("ASR_TARGET", "localhost:50051")
TTS_TARGET = os.getenv("TTS_TARGET", "localhost:50052")
NLU_URL = os.getenv("NLU_URL", "http://localhost:8081").rstrip("/")
REDIS_URL = os.getenv("REDIS_URL", "")
# pick_first = one HTTP/2 connection to one backend IP (the classic gRPC hot-spot).
# round_robin with a headless Service / multi-IP DNS = per-call spreading.
GRPC_LB_POLICY = os.getenv("GRPC_LB_POLICY", "pick_first")
MAX_SESSIONS = int(os.getenv("GATEWAY_MAX_SESSIONS", "200"))
TURN_TIMEOUT_S = float(os.getenv("TURN_TIMEOUT_S", "30"))
DRAIN_TIMEOUT_S = float(os.getenv("DRAIN_TIMEOUT_S", "60"))
SAMPLE_RATE = 16000
GATEWAY_VERSION = os.getenv("GATEWAY_VERSION", "py-1")
TURN_SINK = os.getenv("TURN_SINK", "")
MAX_CAPTURE_BYTES = 30 * SAMPLE_RATE * 2  # never buffer more than 30 s of audio per turn

SESSIONS = Gauge("gateway_active_sessions", "Open car WebSocket sessions on this pod")
TURNS_ACTIVE = Gauge("gateway_active_turns", "Turns in progress on this pod")
REJECTED = Counter("gateway_rejected_sessions_total", "Sessions refused", ["reason"])
TURNS = Counter("gateway_turns_total", "Completed turns", ["status", "route"])
BARGE_IN = Counter("gateway_barge_in_total", "Turns cancelled by the car (barge-in)")
E2E = Histogram("gateway_eos_to_first_audio_seconds",
                "End of speech to first TTS audio byte sent to the car", buckets=LATENCY_BUCKETS)
EOS_TO_ACTION = Histogram("gateway_eos_to_action_seconds",
                          "End of speech to vehicle action sent", buckets=LATENCY_BUCKETS)
STAGE = Histogram("gateway_stage_seconds", "Per-stage latency", ["stage"], buckets=LATENCY_BUCKETS)
UPLINK = Counter("gateway_uplink_bytes_total", "Audio bytes received from cars", ["codec"])
CAPTURED = Counter("gateway_captured_turns_total", "Consented turns whose audio was kept")


class State:
    draining = False
    sessions: set["Session"] = set()
    asr: voice_pb2_grpc.AsrStub
    tts: voice_pb2_grpc.TtsStub
    http: httpx.AsyncClient
    store: SessionStore
    sink = None
    capture: AudioCapture | None = None


S = State()


def _channel(target: str) -> grpc.aio.Channel:
    return grpc.aio.insecure_channel(target, options=[
        ("grpc.lb_policy_name", GRPC_LB_POLICY),
        # gRPC honours http_proxy/https_proxy env vars; internal service-to-service
        # traffic must never be routed through a corporate/egress proxy.
        ("grpc.enable_http_proxy", 0),
        ("grpc.keepalive_time_ms", 20000),
        ("grpc.keepalive_permit_without_calls", 1),
    ])


@asynccontextmanager
async def lifespan(_app: FastAPI):
    S.asr = voice_pb2_grpc.AsrStub(_channel(ASR_TARGET))
    S.tts = voice_pb2_grpc.TtsStub(_channel(TTS_TARGET))
    S.http = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=1.0))
    S.store = SessionStore(REDIS_URL or None)
    S.sink = sink_from_url(TURN_SINK)
    S.capture = AudioCapture.from_env()
    log_event(log, "gateway.started", asr=ASR_TARGET, tts=TTS_TARGET, nlu=NLU_URL,
              lb_policy=GRPC_LB_POLICY, session_store=S.store.backend, max_sessions=MAX_SESSIONS,
              turn_sink=TURN_SINK.split("://")[0] or "off", capture=bool(S.capture), region=REGION)
    yield
    await S.http.aclose()


app = FastAPI(title="voice-gateway", lifespan=lifespan)
app.mount("/metrics", make_asgi_app())


def ms(a: float | None, b: float | None) -> int | None:
    return None if a is None or b is None else round((b - a) * 1000)


class Turn:
    def __init__(self, session: "Session", turn_id: str, context: dict | None = None):
        self.session = session
        self.turn_id = turn_id
        self.context = context or {}
        self.ts_start = time.time()
        self.uplink_bytes = 0
        self.pcm_bytes = 0
        self.decoder = None
        if session.codec == "opus":
            from .codec import OpusDecoder
            self.decoder = OpusDecoder()
        # Only consented sessions ever buffer audio, and never more than 30 s.
        self.keep: bytearray | None = bytearray() if session.consent_audio and S.capture else None
        self.audio_q: asyncio.Queue = asyncio.Queue()
        self.t_start = time.perf_counter()
        self.t_eos: float | None = None
        self.done = False
        self.task: asyncio.Task | None = None

    async def send(self, obj: dict) -> None:
        # Every turn event carries turn_id so the car can drop stale events from
        # a turn it already abandoned (barge-in). Audio frames are bounded by
        # tts_start (with turn_id) and turn_done.
        await self.session.send_json({**obj, "turn_id": self.turn_id})

    async def safe_send(self, obj: dict) -> None:
        await self.session.safe_send({**obj, "turn_id": self.turn_id})

    def audio(self, data: bytes) -> None:
        if self.t_eos is not None:
            return
        self.uplink_bytes += len(data)
        UPLINK.labels(self.session.codec).inc(len(data))
        pcm = self.decoder.decode(data) if self.decoder else data
        self.pcm_bytes += len(pcm)
        if self.keep is not None and len(self.keep) + len(pcm) <= MAX_CAPTURE_BYTES:
            self.keep.extend(pcm)
        self.audio_q.put_nowait(pcm)

    def end_of_speech(self) -> None:
        if self.t_eos is None:
            self.t_eos = time.perf_counter()
            self.audio_q.put_nowait(None)

    async def _audio_iter(self):
        while True:
            pcm = await self.audio_q.get()
            if pcm is None:
                yield voice_pb2.AudioChunk(end_of_speech=True)
                return
            yield voice_pb2.AudioChunk(pcm16=pcm, sample_rate=SAMPLE_RATE)

    async def run(self) -> None:
        sess = self.session
        TURNS_ACTIVE.inc()
        status, route, text, intent, endpoint_by = "ok", "", "", "", "car"
        versions = {"asr_version": "", "nlu_version": "", "tts_version": ""}
        t_final = t_nlu = t_action = t_first_audio = t_tts_req = None
        with tracer().start_as_current_span("turn") as span:
            span.set_attribute("session.id", sess.session_id)
            span.set_attribute("turn.id", self.turn_id)
            md = list(inject_headers().items())
            try:
                async with asyncio.timeout(TURN_TIMEOUT_S):
                    # 1) Streaming ASR: partials while the driver is still talking.
                    asr_md = md + ([("x-hotwords", sess.hotwords)] if sess.hotwords else [])
                    call = S.asr.Recognize(self._audio_iter(), metadata=asr_md)
                    versions["asr_version"] = dict(await call.initial_metadata() or ()).get("x-model-version", "")
                    async for ev in call:
                        if ev.kind == voice_pb2.AsrEvent.PARTIAL:
                            await self.send({"type": "partial", "text": ev.text})
                            continue
                        text = ev.text
                        if ev.endpoint_detected and self.t_eos is None:
                            endpoint_by = "server"
                            self.t_eos = time.perf_counter()
                            self.audio_q.put_nowait(None)
                        break
                    call.cancel()
                    t_final = time.perf_counter()
                    await self.send({"type": "final", "text": text})

                    # 2) NLU with session context (Redis).
                    ctx = await S.store.get(sess.session_id)
                    r = await S.http.post(f"{NLU_URL}/v1/nlu", headers=inject_headers(),
                                          json={"text": text, "session_id": sess.session_id,
                                                "context": ctx})
                    r.raise_for_status()
                    nlu = r.json()
                    t_nlu = time.perf_counter()
                    route, intent = nlu["route"], nlu["intent"]
                    versions["nlu_version"] = nlu.get("nlu_version", "")
                    if nlu.get("action"):
                        # The vehicle command goes out before any audio.
                        await self.send({"type": "action", "action": nlu["action"]})
                        t_action = time.perf_counter()
                    await self.send({"type": "reply_text", "text": nlu["reply"]})
                    await S.store.update(sess.session_id, last_intent=intent,
                                         celsius=nlu.get("slots", {}).get("celsius"))

                    # 3) Streaming TTS, forwarded chunk by chunk.
                    t_tts_req = time.perf_counter()
                    try:
                        tts_call = S.tts.Synthesize(voice_pb2.TtsRequest(text=nlu["reply"], speed=1.0), metadata=md)
                        versions["tts_version"] = dict(await tts_call.initial_metadata() or ()).get("x-model-version", "")
                        async for ch in tts_call:
                            if ch.last:
                                break
                            if t_first_audio is None:
                                t_first_audio = time.perf_counter()
                                await self.send({"type": "tts_start", "sample_rate": ch.sample_rate})
                            await sess.send_bytes(ch.pcm16)
                    except grpc.aio.AioRpcError:
                        # Action already executed; the car can speak the reply on-device.
                        status = "tts_unavailable"
                        await self.send({"type": "error", "code": "tts_unavailable",
                                              "fallback": "on_device_tts"})
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except TimeoutError:
                status = "timeout"
                await self.safe_send({"type": "error", "code": "timeout", "fallback": "on_device"})
            except grpc.aio.AioRpcError as e:
                status = "asr_busy" if e.code() == grpc.StatusCode.RESOURCE_EXHAUSTED else "asr_unavailable"
                await self.safe_send({"type": "error", "code": status, "fallback": "on_device"})
            except httpx.HTTPError:
                status = "nlu_unavailable"
                await self.safe_send({"type": "error", "code": status, "fallback": "on_device"})
            finally:
                timings = {
                    "asr_final_ms": ms(self.t_eos, t_final),
                    "nlu_ms": ms(t_final, t_nlu),
                    "tts_first_chunk_ms": ms(t_tts_req, t_first_audio),
                    "eos_to_action_ms": ms(self.t_eos, t_action),
                    "eos_to_first_audio_ms": ms(self.t_eos, t_first_audio),
                    "turn_total_ms": ms(self.t_start, time.perf_counter()),
                }
                span.set_attribute("turn.status", status)
                span.set_attribute("nlu.route", route)
                for k, v in timings.items():
                    if v is not None:
                        span.set_attribute(f"timing.{k}", v)
                if timings["asr_final_ms"] is not None:
                    STAGE.labels("asr_final").observe(timings["asr_final_ms"] / 1000)
                if timings["nlu_ms"] is not None:
                    STAGE.labels("nlu").observe(timings["nlu_ms"] / 1000)
                if timings["tts_first_chunk_ms"] is not None:
                    STAGE.labels("tts_first_chunk").observe(timings["tts_first_chunk_ms"] / 1000)
                if timings["eos_to_action_ms"] is not None:
                    EOS_TO_ACTION.observe(timings["eos_to_action_ms"] / 1000)
                if timings["eos_to_first_audio_ms"] is not None:
                    E2E.observe(timings["eos_to_first_audio_ms"] / 1000)
                TURNS.labels(status, route or "none").inc()
                TURNS_ACTIVE.dec()
                self.done = True
                # One summary event per turn. Note: no transcript text in logs (PII).
                log_event(log, "turn.completed", session_id=sess.session_id, turn_id=self.turn_id,
                          device_id=sess.device_id, status=status, route=route, intent=intent,
                          endpoint_by=endpoint_by, text_chars=len(text), **timings)
                record = self.record(status, route, intent, endpoint_by, text, timings, versions)
                # Never let analytics slow the car: emit in the background.
                asyncio.get_running_loop().create_task(self.publish(record, text))
                if status != "cancelled":
                    await self.safe_send({"type": "turn_done", "status": status, "timings": timings})
                    if S.draining:
                        await sess.goaway()


    def record(self, status, route, intent, endpoint_by, text, timings, versions) -> dict:
        """Tier-1 turn record: metadata only, no audio, no transcript (workbook 7c)."""
        sess, c = self.session, self.context
        return {
            "schema_version": SCHEMA_VERSION, "region": REGION,
            "ts_start": round(self.ts_start, 3), "ts_end": round(time.time(), 3),
            "session_id": sess.session_id, "turn_id": self.turn_id, "vehicle": sess.vehicle,
            "car_sw": sess.car_sw, "frontend": sess.frontend, "locale": sess.locale, "codec": sess.codec,
            "speed_band": str(c.get("speed_band", "")), "noise_db": c.get("noise_db"),
            "network": str(c.get("network", "")),
            "gateway_version": GATEWAY_VERSION, **versions,
            "status": status, "route": route, "intent": intent, "endpoint_by": endpoint_by,
            "words": len(text.split()), "biasing_phrases": sess.hotwords.count("/") + 1 if sess.hotwords else 0,
            "uplink_bytes": self.uplink_bytes, "audio_ms": round(self.pcm_bytes / 2 / SAMPLE_RATE * 1000),
            "consent_audio": sess.consent_audio, **timings,
        }

    async def publish(self, record: dict, text: str) -> None:
        try:
            if self.keep is not None and S.capture.wanted(True, record["status"], record["route"]):
                await S.capture.save(record, bytes(self.keep), text)
                record["captured"] = True
                CAPTURED.inc()
            else:
                record["captured"] = False
            await S.sink.emit(record)
        except Exception as exc:
            log_event(log, "turn_record.failed", error=type(exc).__name__)


class Session:
    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.session_id = uuid.uuid4().hex[:12]
        self.device_id = "anonymous"
        self.vehicle = vehicle_hash(self.device_id)
        self.car_sw = self.frontend = ""
        self.locale = "en-US"
        self.codec = "pcm16"
        self.consent_audio = False
        self.hotwords = ""
        self.turn: Turn | None = None
        self._send_lock = asyncio.Lock()
        self.closed = False

    async def send_json(self, obj: dict) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(obj))

    async def send_bytes(self, data: bytes) -> None:
        async with self._send_lock:
            await self.ws.send_bytes(data)

    async def safe_send(self, obj: dict) -> None:
        try:
            await self.send_json(obj)
        except Exception:
            pass

    @property
    def idle(self) -> bool:
        return self.turn is None or self.turn.done

    async def goaway(self) -> None:
        """Ask the car to reconnect (it will land on another pod)."""
        if self.closed:
            return
        self.closed = True
        await self.safe_send({"type": "goaway", "reason": "draining", "reconnect": True})
        try:
            await self.ws.close(code=1012)  # 1012 = service restart
        except Exception:
            pass

    def _cancel_turn(self) -> None:
        if self.turn and not self.turn.done and self.turn.task:
            self.turn.task.cancel()

    async def run(self) -> None:
        await self.send_json({"type": "ready", "session_id": self.session_id})
        try:
            while True:
                msg = await self.ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    if self.turn and not self.turn.done:
                        self.turn.audio(msg["bytes"])
                    continue
                data = json.loads(msg.get("text") or "{}")
                kind = data.get("type")
                if kind == "hello":
                    self.session_id = data.get("session_id") or self.session_id
                    self.device_id = data.get("device_id", self.device_id)
                    self.vehicle = vehicle_hash(self.device_id)
                    self.car_sw = str(data.get("car_sw", ""))[:40]
                    self.frontend = str(data.get("frontend", ""))[:40]
                    self.locale = str(data.get("locale", "en-US"))[:10]
                    self.codec = "opus" if data.get("codec") == "opus" else "pcm16"
                    self.consent_audio = bool((data.get("consent") or {}).get("audio"))
                    # Biasing phrases: from the car (contacts stay on the phone; only names
                    # come, and are never stored) plus learned per-vehicle features.
                    feats = await S.store.features(self.vehicle)
                    phrases = [str(p) for p in (data.get("biasing") or [])][:50]
                    phrases += [p for p in feats.get("biasing", "").split("/") if p]
                    self.hotwords = "/".join(dict.fromkeys(phrases))[:4000]
                    await self.send_json({"type": "ready", "session_id": self.session_id,
                                          "codec": self.codec})
                elif kind == "start_turn":
                    self._cancel_turn()
                    ctx = data.get("context") if isinstance(data.get("context"), dict) else {}
                    self.turn = Turn(self, str(data.get("turn_id") or uuid.uuid4().hex[:8])[:40], ctx)
                    self.turn.task = asyncio.create_task(self.turn.run())
                elif kind == "end_of_speech" and self.turn:
                    self.turn.end_of_speech()
                elif kind == "cancel":
                    if self.turn and not self.turn.done:
                        BARGE_IN.inc()
                    self._cancel_turn()
                elif kind == "bye":
                    break
        finally:
            self._cancel_turn()
            self.closed = True


@app.websocket("/v1/voice")
async def voice(ws: WebSocket) -> None:
    await ws.accept()
    reason = "draining" if S.draining else ("capacity" if len(S.sessions) >= MAX_SESSIONS else None)
    if reason:
        # Fail fast: the car retries with jittered backoff or uses on-device ASR/NLU.
        REJECTED.labels(reason).inc()
        await ws.send_text(json.dumps({"type": "busy", "reason": reason, "retry_after_ms": 1000}))
        await ws.close(code=1013)  # 1013 = try again later
        return
    sess = Session(ws)
    S.sessions.add(sess)
    SESSIONS.inc()
    try:
        await sess.run()
    finally:
        S.sessions.discard(sess)
        SESSIONS.dec()


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True}


@app.get("/ready")
async def ready() -> JSONResponse:
    if S.draining:
        return JSONResponse({"ready": False, "reason": "draining"}, status_code=503)
    return JSONResponse({"ready": True, "sessions": len(S.sessions)})


@app.post("/admin/drain")
async def drain(request: Request) -> JSONResponse:
    """Called by the Kubernetes preStop hook (localhost only)."""
    if request.client and request.client.host not in ("127.0.0.1", "::1", "localhost"):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    S.draining = True
    start, before = time.perf_counter(), len(S.sessions)
    for sess in list(S.sessions):
        if sess.idle:
            await sess.goaway()
    while S.sessions and time.perf_counter() - start < DRAIN_TIMEOUT_S:
        await asyncio.sleep(0.2)
    log_event(log, "gateway.drained", sessions_before=before, sessions_left=len(S.sessions),
              drain_ms=round((time.perf_counter() - start) * 1000))
    return JSONResponse({"drained": not S.sessions, "sessions_left": len(S.sessions)})


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("GATEWAY_PORT", "8080")),
                ws_ping_interval=20, ws_ping_timeout=20, timeout_graceful_shutdown=30,
                log_level="warning")
