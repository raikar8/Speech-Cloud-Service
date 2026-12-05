"""Streaming ASR microservice (gRPC, bidirectional streaming).

Architecture points this file demonstrates:

1. Stateful streams. Each Recognize() RPC owns a recognizer stream whose
   decoder state lives in this process. The gateway keeps one RPC per turn,
   so a turn never moves between pods; the next turn can go anywhere.

2. Cross-stream batching. A single background thread owns the model. Every
   few milliseconds it collects every stream that has enough audio buffered
   and decodes them together with decode_streams(). This is the same idea as
   Triton's sequence batcher on a GPU: one model step serves many cars.

3. Admission control. Above ASR_MAX_STREAMS the RPC is rejected immediately
   with RESOURCE_EXHAUSTED instead of letting every stream get slower.

4. Warm-up before ready. The gRPC port opens only after the model is loaded
   and one dummy decode has run, so a Kubernetes readiness probe on the port
   is truthful.
"""
from __future__ import annotations

import asyncio
import os
import signal
import threading
import time

import grpc
import numpy as np
import sherpa_onnx
from prometheus_client import Counter, Gauge, Histogram, start_http_server

from . import voice_pb2, voice_pb2_grpc
from .telemetry import LATENCY_BUCKETS, extract_context, log_event, setup, tracer

log = setup("asr")

MODELS_DIR = os.getenv("MODELS_DIR", "models")
MODEL_DIR = os.getenv("ASR_MODEL_DIR", f"{MODELS_DIR}/sherpa-onnx-streaming-zipformer-en-2023-06-26")
PORT = int(os.getenv("ASR_PORT", "50051"))
METRICS_PORT = int(os.getenv("METRICS_PORT", "9101"))
MAX_STREAMS = int(os.getenv("ASR_MAX_STREAMS", "32"))
NUM_THREADS = int(os.getenv("ASR_NUM_THREADS", "2"))
IDLE_SLEEP_S = float(os.getenv("ASR_BATCH_INTERVAL_MS", "5")) / 1000
# Server-side endpointing: declare end of turn after this much trailing silence.
ENDPOINT_SILENCE_S = float(os.getenv("ASR_ENDPOINT_SILENCE_S", "0.8"))
SAMPLE_RATE = 16000
# Silence appended after end-of-speech so the model's right context (look-ahead)
# can flush the last word. Too little = last word cut off; too much = extra
# decode time before the final. Tune it per model; measure, don't guess.
TAIL_PADDING = np.zeros(int(float(os.getenv("ASR_TAIL_PADDING_S", "0.6")) * SAMPLE_RATE), dtype=np.float32)

ACTIVE = Gauge("asr_active_streams", "Open Recognize() streams on this pod")
REJECTED = Counter("asr_rejected_total", "Streams rejected by admission control")
BATCH = Histogram("asr_batch_size", "Streams decoded per model step", buckets=(1, 2, 4, 8, 16, 32, 64))
STEP = Histogram("asr_decode_step_seconds", "Wall time of one batched decode step",
                 buckets=(0.001, 0.0025, 0.005, 0.01, 0.02, 0.04, 0.08, 0.16, 0.32))
FINAL_LAT = Histogram("asr_final_latency_seconds",
                      "End of speech (car VAD) to final transcript", buckets=LATENCY_BUCKETS)
AUDIO_SECONDS = Counter("asr_audio_seconds_total", "Seconds of audio received")


def _pick(d: str, prefix: str, prefer_int8: bool) -> str:
    files = sorted(f for f in os.listdir(d) if f.startswith(prefix) and f.endswith(".onnx"))
    int8 = [f for f in files if ".int8." in f]
    fp32 = [f for f in files if ".int8." not in f]
    chosen = (int8 or fp32) if prefer_int8 else (fp32 or int8)
    return f"{d}/{chosen[0]}"


def build_recognizer() -> sherpa_onnx.OnlineRecognizer:
    d = MODEL_DIR
    # int8 encoder/joiner: ~4x smaller and faster on CPU; small fp32 decoder.
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=f"{d}/tokens.txt",
        encoder=_pick(d, "encoder", True),
        decoder=_pick(d, "decoder", False),
        joiner=_pick(d, "joiner", True),
        num_threads=NUM_THREADS,
        sample_rate=SAMPLE_RATE,
        feature_dim=80,
        decoding_method="greedy_search",
        enable_endpoint_detection=True,
        rule1_min_trailing_silence=2.4,
        rule2_min_trailing_silence=ENDPOINT_SILENCE_S,
        rule3_min_utterance_length=20.0,
    )


class Slot:
    """One utterance being recognized. Only the batcher thread touches `stream`."""

    def __init__(self, recognizer, loop: asyncio.AbstractEventLoop):
        self.stream = recognizer.create_stream()
        self.loop = loop
        self.events: asyncio.Queue = asyncio.Queue()
        self._pending: list[np.ndarray] = []
        self._lock = threading.Lock()
        self.eos_requested = False
        self.eos_time: float | None = None
        self.input_finished = False
        self.last_text = ""
        self.done = False

    # Called from the asyncio thread.
    def push(self, samples: np.ndarray) -> None:
        with self._lock:
            self._pending.append(samples)

    def request_eos(self) -> None:
        with self._lock:
            self.eos_requested = True
            self.eos_time = time.perf_counter()

    # Called from the batcher thread.
    def drain_pending(self, recognizer) -> None:
        with self._lock:
            chunks, self._pending = self._pending, []
            eos = self.eos_requested
        for c in chunks:
            self.stream.accept_waveform(SAMPLE_RATE, c)
        if eos and not self.input_finished:
            self.stream.accept_waveform(SAMPLE_RATE, TAIL_PADDING)
            self.stream.input_finished()
            self.input_finished = True

    def emit(self, kind: int, text: str, endpoint: bool = False) -> None:
        ev = voice_pb2.AsrEvent(kind=kind, text=text, endpoint_detected=endpoint)
        self.loop.call_soon_threadsafe(self.events.put_nowait, ev)


class Batcher:
    """Owns the model; decodes all ready streams together."""

    def __init__(self, recognizer):
        self.rec = recognizer
        self._slots: set[Slot] = set()
        self._lock = threading.Lock()
        threading.Thread(target=self._run, name="asr-batcher", daemon=True).start()

    def add(self, slot: Slot) -> None:
        with self._lock:
            self._slots.add(slot)

    def remove(self, slot: Slot) -> None:
        with self._lock:
            self._slots.discard(slot)

    def _run(self) -> None:
        rec = self.rec
        while True:
            with self._lock:
                slots = [s for s in self._slots if not s.done]
            for s in slots:
                s.drain_pending(rec)
            ready = [s for s in slots if rec.is_ready(s.stream)]
            if ready:
                t0 = time.perf_counter()
                rec.decode_streams([s.stream for s in ready])
                STEP.observe(time.perf_counter() - t0)
                BATCH.observe(len(ready))
            for s in slots:
                self._after_decode(s)
            if not ready:
                time.sleep(IDLE_SLEEP_S)

    def _after_decode(self, s: Slot) -> None:
        rec = self.rec
        text = rec.get_result(s.stream).strip()
        if text != s.last_text:
            s.last_text = text
            s.emit(voice_pb2.AsrEvent.PARTIAL, text)
        if rec.is_endpoint(s.stream) and text:
            # Server-side endpoint: trailing silence after speech.
            s.done = True
            s.emit(voice_pb2.AsrEvent.FINAL, text, endpoint=True)
        elif s.input_finished and not rec.is_ready(s.stream):
            # Car said end-of-speech and all audio is decoded.
            s.done = True
            if s.eos_time is not None:
                FINAL_LAT.observe(time.perf_counter() - s.eos_time)
            s.emit(voice_pb2.AsrEvent.FINAL, text)


class AsrService(voice_pb2_grpc.AsrServicer):
    def __init__(self, recognizer):
        self.rec = recognizer
        self.batcher = Batcher(recognizer)
        self.active = 0

    async def Recognize(self, request_iterator, context):
        if self.active >= MAX_STREAMS:
            REJECTED.inc()
            await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, "asr pod at capacity")
        ctx = extract_context(context.invocation_metadata() or ())
        self.active += 1
        ACTIVE.inc()
        slot = Slot(self.rec, asyncio.get_running_loop())
        self.batcher.add(slot)
        t_start = time.perf_counter()

        async def reader():
            async for chunk in request_iterator:
                if chunk.pcm16:
                    samples = np.frombuffer(chunk.pcm16, dtype=np.int16).astype(np.float32) / 32768.0
                    AUDIO_SECONDS.inc(len(samples) / SAMPLE_RATE)
                    slot.push(samples)
                if chunk.end_of_speech:
                    slot.request_eos()
                    return
            slot.request_eos()  # client half-closed without an explicit EOS

        read_task = asyncio.create_task(reader())
        with tracer().start_as_current_span("asr.recognize", context=ctx) as span:
            try:
                while True:
                    ev = await slot.events.get()
                    yield ev
                    if ev.kind == voice_pb2.AsrEvent.FINAL:
                        span.set_attribute("asr.text_len", len(ev.text))
                        span.set_attribute("asr.endpoint_detected", ev.endpoint_detected)
                        log_event(log, "asr.final", chars=len(ev.text),
                                  endpoint=ev.endpoint_detected,
                                  stream_ms=round((time.perf_counter() - t_start) * 1000))
                        break
            finally:
                read_task.cancel()
                slot.done = True
                self.batcher.remove(slot)
                self.active -= 1
                ACTIVE.dec()


def warm_up(recognizer) -> None:
    s = recognizer.create_stream()
    s.accept_waveform(SAMPLE_RATE, np.zeros(SAMPLE_RATE, dtype=np.float32))
    s.input_finished()
    while recognizer.is_ready(s):
        recognizer.decode_stream(s)


async def serve() -> None:
    t0 = time.perf_counter()
    recognizer = build_recognizer()
    warm_up(recognizer)
    log_event(log, "asr.model_loaded", model_dir=MODEL_DIR,
              load_ms=round((time.perf_counter() - t0) * 1000), max_streams=MAX_STREAMS)
    start_http_server(METRICS_PORT)
    server = grpc.aio.server(options=[
        ("grpc.keepalive_time_ms", 20000),
        ("grpc.keepalive_permit_without_calls", 1),
    ])
    voice_pb2_grpc.add_AsrServicer_to_server(AsrService(recognizer), server)
    server.add_insecure_port(f"[::]:{PORT}")
    await server.start()
    log_event(log, "asr.listening", port=PORT, metrics_port=METRICS_PORT)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    # SIGTERM (pod deletion, scale-in, rolling update): refuse new turns,
    # let in-flight turns finish within the grace period.
    log_event(log, "asr.draining", active_streams=int(ACTIVE._value.get()))
    await server.stop(grace=float(os.getenv("ASR_DRAIN_GRACE_S", "20")))


if __name__ == "__main__":
    asyncio.run(serve())
