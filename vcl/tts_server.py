"""Streaming TTS microservice (gRPC, server streaming).

Architecture points this file demonstrates:

1. Time to first audio, not total synthesis time. Text is split into clauses
   and each clause is streamed as soon as it is synthesized, in ~100 ms
   chunks. The car starts playing while later clauses are still being made.

2. A bounded worker pool. TTS_WORKERS model instances; requests wait for a
   free instance. Queue wait time is exported as a metric, because that is
   the first number that grows when this tier needs to scale.

3. A phrase cache. Confirmations like "Okay." repeat constantly in a car;
   caching their audio removes model work entirely.
"""
from __future__ import annotations

import asyncio
import os
import queue
import re
import signal
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import grpc
import numpy as np
import sherpa_onnx
from prometheus_client import Counter, Gauge, Histogram, start_http_server

from . import voice_pb2, voice_pb2_grpc
from .telemetry import LATENCY_BUCKETS, extract_context, log_event, setup, tracer

log = setup("tts")

MODELS_DIR = os.getenv("MODELS_DIR", "models")
VOICE_DIR = os.getenv("TTS_MODEL_DIR", f"{MODELS_DIR}/vits-piper-en_US-amy-low")
TTS_VERSION = os.getenv("TTS_MODEL_VERSION") or os.path.basename(VOICE_DIR.rstrip("/"))
PORT = int(os.getenv("TTS_PORT", "50052"))
METRICS_PORT = int(os.getenv("METRICS_PORT", "9102"))
WORKERS = int(os.getenv("TTS_WORKERS", "2"))
THREADS_PER_WORKER = int(os.getenv("TTS_NUM_THREADS", "1"))
CACHE_SIZE = int(os.getenv("TTS_CACHE_SIZE", "256"))
CHUNK_MS = 100

INFLIGHT = Gauge("tts_inflight_requests", "Synthesize() calls in progress on this pod")
QUEUE_WAIT = Histogram("tts_queue_wait_seconds", "Wait for a free TTS worker", buckets=LATENCY_BUCKETS)
FIRST_CHUNK = Histogram("tts_first_chunk_seconds", "Request start to first audio chunk", buckets=LATENCY_BUCKETS)
SYNTH = Histogram("tts_clause_synthesis_seconds", "Model time per clause", buckets=LATENCY_BUCKETS)
CACHE_HITS = Counter("tts_cache_hits_total", "Clauses served from the phrase cache")
CACHE_MISSES = Counter("tts_cache_misses_total", "Clauses synthesized by the model")

_CLAUSE_RE = re.compile(r"(?<=[.!?;:,])\s+")


def split_clauses(text: str) -> list[str]:
    parts = [p.strip() for p in _CLAUSE_RE.split(text.strip()) if p.strip()]
    return parts or [text.strip()]


def build_tts() -> sherpa_onnx.OfflineTts:
    d = VOICE_DIR
    onnx = next(f for f in os.listdir(d) if f.endswith(".onnx"))
    cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                model=f"{d}/{onnx}", tokens=f"{d}/tokens.txt", data_dir=f"{d}/espeak-ng-data"),
            num_threads=THREADS_PER_WORKER,
        ),
        max_num_sentences=1,
    )
    return sherpa_onnx.OfflineTts(cfg)


class TtsService(voice_pb2_grpc.TtsServicer):
    def __init__(self):
        # One model instance per worker thread: no shared mutable model state.
        self.instances: "queue.Queue[sherpa_onnx.OfflineTts]" = queue.Queue()
        for _ in range(WORKERS):
            self.instances.put(build_tts())
        probe = self.instances.get()
        self.sample_rate = probe.sample_rate
        probe.generate("Ready.", sid=0, speed=1.0)  # warm-up
        self.instances.put(probe)
        self.pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="tts")
        self.cache: "OrderedDict[tuple, bytes]" = OrderedDict()

    def _synthesize_blocking(self, clause: str, speed: float, enqueued: float) -> bytes:
        QUEUE_WAIT.observe(time.perf_counter() - enqueued)
        tts = self.instances.get()
        try:
            t0 = time.perf_counter()
            audio = tts.generate(clause, sid=0, speed=speed)
            SYNTH.observe(time.perf_counter() - t0)
        finally:
            self.instances.put(tts)
        pcm = np.clip(np.asarray(audio.samples, dtype=np.float32), -1.0, 1.0)
        return (pcm * 32767).astype(np.int16).tobytes()

    async def _clause_pcm(self, clause: str, speed: float) -> bytes:
        key = (clause.lower(), round(speed, 2))
        if key in self.cache:
            CACHE_HITS.inc()
            self.cache.move_to_end(key)
            return self.cache[key]
        CACHE_MISSES.inc()
        loop = asyncio.get_running_loop()
        pcm = await loop.run_in_executor(
            self.pool, self._synthesize_blocking, clause, speed, time.perf_counter())
        self.cache[key] = pcm
        if len(self.cache) > CACHE_SIZE:
            self.cache.popitem(last=False)
        return pcm

    async def Synthesize(self, request, context):
        ctx = extract_context(context.invocation_metadata() or ())
        await context.send_initial_metadata((("x-model-version", TTS_VERSION),))
        t0 = time.perf_counter()
        speed = request.speed or 1.0
        chunk_bytes = int(self.sample_rate * CHUNK_MS / 1000) * 2
        INFLIGHT.inc()
        first = True
        with tracer().start_as_current_span("tts.synthesize", context=ctx) as span:
            try:
                clauses = split_clauses(request.text)
                span.set_attribute("tts.clauses", len(clauses))
                # Start the next clause while the current one is being streamed.
                nxt = asyncio.ensure_future(self._clause_pcm(clauses[0], speed))
                for i in range(len(clauses)):
                    pcm = await nxt
                    if i + 1 < len(clauses):
                        nxt = asyncio.ensure_future(self._clause_pcm(clauses[i + 1], speed))
                    for off in range(0, len(pcm), chunk_bytes):
                        if first:
                            FIRST_CHUNK.observe(time.perf_counter() - t0)
                            first = False
                        yield voice_pb2.TtsChunk(pcm16=pcm[off:off + chunk_bytes],
                                                 sample_rate=self.sample_rate)
                yield voice_pb2.TtsChunk(sample_rate=self.sample_rate, last=True)
            finally:
                INFLIGHT.dec()


async def serve() -> None:
    t0 = time.perf_counter()
    service = TtsService()
    log_event(log, "tts.model_loaded", voice_dir=VOICE_DIR, workers=WORKERS,
              sample_rate=service.sample_rate, load_ms=round((time.perf_counter() - t0) * 1000))
    start_http_server(METRICS_PORT)
    server = grpc.aio.server()
    voice_pb2_grpc.add_TtsServicer_to_server(service, server)
    server.add_insecure_port(f"[::]:{PORT}")
    await server.start()
    log_event(log, "tts.listening", port=PORT, metrics_port=METRICS_PORT)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    log_event(log, "tts.draining")
    await server.stop(grace=float(os.getenv("TTS_DRAIN_GRACE_S", "15")))


if __name__ == "__main__":
    asyncio.run(serve())
