"""Turn records and consented audio capture (workbook 7c).

Tier 1, every turn: a TURN RECORD. Metadata only: pseudonymous ids, the
version of every component, context, timings and outcome. No audio, no
transcript. Small, cheap to keep, safe to analyse widely.

Tier 2, only with the driver's consent: AUDIO + a redacted transcript,
sampled (random share + every failed turn), written under the car's region,
with a retention date. Lineage starts here: datasets list these turn ids.

Sinks (TURN_SINK):  ""  off  |  file:///path/turns.jsonl  |  kafka://host:9092/topic
On Azure the Kafka sink points at Event Hubs (Kafka protocol, SASL).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import os
import random
import re
import wave

SCHEMA_VERSION = 1
REGION = os.getenv("REGION", "lab-local")
HASH_SALT = os.getenv("TURN_HASH_SALT", "lab-salt-change-me").encode()


def vehicle_hash(device_id: str) -> str:
    """Pseudonymous, stable per vehicle, not reversible without the salt (kept in Key Vault)."""
    return hmac.new(HASH_SALT, device_id.encode(), hashlib.sha256).hexdigest()[:16]


_PHONE = re.compile(r"\b\d[\d\s-]{5,}\d\b")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")


def redact(text: str) -> str:
    """Minimal PII redaction before storage. Production adds NER for names and addresses."""
    return _EMAIL.sub("<EMAIL>", _PHONE.sub("<NUMBER>", text))


class NullSink:
    async def emit(self, record: dict) -> None:
        return None


class FileSink:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def _write(self, line: str) -> None:
        with open(self.path, "a") as f:
            f.write(line + "\n")

    async def emit(self, record: dict) -> None:
        await asyncio.to_thread(self._write, json.dumps(record, separators=(",", ":")))


class KafkaSink:
    """Fire-and-forget: a slow or down broker must never slow a turn."""

    def __init__(self, bootstrap: str, topic: str):
        self.bootstrap, self.topic = bootstrap, topic
        self._producer = None
        self._lock = asyncio.Lock()

    async def _get(self):
        async with self._lock:
            if self._producer is None:
                from aiokafka import AIOKafkaProducer
                p = AIOKafkaProducer(bootstrap_servers=self.bootstrap, linger_ms=50,
                                     value_serializer=lambda v: json.dumps(v).encode())
                await p.start()
                self._producer = p
        return self._producer

    async def emit(self, record: dict) -> None:
        try:
            p = await asyncio.wait_for(self._get(), timeout=2)
            # Key by vehicle: one vehicle's turns stay ordered in one partition.
            await p.send(self.topic, record, key=record["vehicle"].encode())
        except Exception:
            self._producer = None  # retry the connection on the next record


def sink_from_url(url: str):
    if not url:
        return NullSink()
    if url.startswith("file://"):
        return FileSink(url[len("file://"):])
    if url.startswith("kafka://"):
        hostport, _, topic = url[len("kafka://"):].partition("/")
        return KafkaSink(hostport, topic or "turns")
    raise ValueError(f"unknown TURN_SINK {url!r}")


class AudioCapture:
    """Decides whether a consented turn's audio is kept, and writes it with a sidecar."""

    def __init__(self, root: str, sample_rate: float, retention_days: int):
        self.root, self.sample_rate, self.retention_days = root, sample_rate, retention_days

    @classmethod
    def from_env(cls) -> "AudioCapture | None":
        root = os.getenv("CAPTURE_DIR", "")
        if not root:
            return None
        return cls(root, float(os.getenv("CAPTURE_SAMPLE_RATE", "0.05")),
                   int(os.getenv("CAPTURE_RETENTION_DAYS", "90")))

    def wanted(self, consent: bool, status: str, route: str) -> bool:
        if not consent:
            return False
        targeted = status != "ok" or route in ("fallback", "llm")
        return targeted or random.random() < self.sample_rate

    def _write(self, record: dict, pcm: bytes, transcript: str) -> str:
        now = dt.datetime.now(dt.timezone.utc)
        d = os.path.join(self.root, f"region={REGION}", f"date={now:%Y-%m-%d}")
        os.makedirs(d, exist_ok=True)
        base = os.path.join(d, record["turn_id"])
        with wave.open(base + ".wav", "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm)
        side = {"turn_id": record["turn_id"], "vehicle": record["vehicle"], "region": REGION,
                "captured_at": now.isoformat(),
                "retain_until": (now + dt.timedelta(days=self.retention_days)).date().isoformat(),
                "transcript_redacted": redact(transcript),
                "audio_sha256": hashlib.sha256(pcm).hexdigest(),
                "frontend": record.get("frontend"), "asr_version": record.get("asr_version"),
                "status": record["status"], "route": record["route"]}
        with open(base + ".json", "w") as f:
            json.dump(side, f, indent=1)
        return base + ".wav"

    async def save(self, record: dict, pcm: bytes, transcript: str) -> str:
        return await asyncio.to_thread(self._write, record, pcm, transcript)
