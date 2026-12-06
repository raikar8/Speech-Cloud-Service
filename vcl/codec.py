"""Opus for the car uplink (workbook 2b).

Raw 16 kHz PCM16 costs 256 kbit/s while the driver speaks. Opus at about
24 kbit/s carries wideband speech with little loss for ASR, about 10x less
cellular data. The car encodes 20 ms frames; the gateway decodes back to
PCM16 before ASR, so ASR and the protocol to it do not change.

Uses PyAV (FFmpeg bindings with libopus) so no system packages are needed.
"""
from __future__ import annotations

import numpy as np

SAMPLE_RATE = 16000
FRAME_SAMPLES = 320  # 20 ms


class OpusDecoder:
    """One per car turn: Opus packets in, PCM16 mono 16 kHz bytes out."""

    def __init__(self) -> None:
        import av
        self._av = av
        self._dec = av.CodecContext.create("libopus", "r")
        self._dec.sample_rate = SAMPLE_RATE
        self._dec.layout = "mono"
        self._dec.open()
        # libopus decodes at 48 kHz; resample to what the ASR model expects.
        self._res = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)

    def decode(self, packet: bytes) -> bytes:
        out = []
        for frame in self._dec.decode(self._av.Packet(packet)):
            for r in self._res.resample(frame):
                out.append(r.to_ndarray().tobytes())
        return b"".join(out)


class OpusEncoder:
    """Car side: PCM16 bytes in, one Opus packet per 20 ms frame out."""

    def __init__(self, bitrate: int = 24000) -> None:
        import av
        self._av = av
        self._enc = av.CodecContext.create("libopus", "w")
        self._enc.sample_rate = SAMPLE_RATE
        self._enc.layout = "mono"
        self._enc.format = "s16"
        self._enc.bit_rate = bitrate
        self._enc.open()
        self._buf = np.zeros(0, dtype=np.int16)

    def encode(self, pcm: bytes) -> list[bytes]:
        self._buf = np.concatenate([self._buf, np.frombuffer(pcm, dtype=np.int16)])
        packets = []
        while len(self._buf) >= FRAME_SAMPLES:
            chunk, self._buf = self._buf[:FRAME_SAMPLES], self._buf[FRAME_SAMPLES:]
            frame = self._av.AudioFrame.from_ndarray(chunk.reshape(1, -1), format="s16", layout="mono")
            frame.sample_rate = SAMPLE_RATE
            packets += [bytes(p) for p in self._enc.encode(frame)]
        return packets


def roundtrip(pcm: bytes, bitrate: int = 24000) -> tuple[bytes, int]:
    """Encode and decode a whole clip. Returns (decoded PCM16, encoded bytes)."""
    enc, dec = OpusEncoder(bitrate), OpusDecoder()
    packets = enc.encode(pcm + bytes(FRAME_SAMPLES * 2))  # pad so the last frame is flushed
    return b"".join(dec.decode(p) for p in packets), sum(len(p) for p in packets)
