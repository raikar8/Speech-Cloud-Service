"""Unit tests for workbook 7c (turn records, lake, mining, datasets, features) and 2b (codec, biasing)."""
import json
import os
import sys
import wave

import numpy as np
import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from mlops import dataset, ingest, mine  # noqa: E402
from vcl import turn_record as tr  # noqa: E402


def rec(**kw):
    base = {"schema_version": 1, "region": "eu", "ts_start": 1796500000.0, "ts_end": 1796500002.0,
            "session_id": "s1", "turn_id": "t1", "vehicle": "v1", "status": "ok", "route": "fast_path",
            "intent": "media.play", "asr_version": "a1", "frontend": "f1", "network": "lte",
            "codec": "pcm16", "audio_ms": 2000, "uplink_bytes": 64000, "consent_audio": False,
            "captured": False, "eos_to_first_audio_ms": 200, "asr_final_ms": 80, "noise_db": 60}
    return {**base, **kw}


def test_vehicle_hash_is_stable_and_not_the_id():
    h = tr.vehicle_hash("VIN123")
    assert h == tr.vehicle_hash("VIN123") and "VIN123" not in h and len(h) == 16


def test_redact_numbers_and_email():
    assert tr.redact("call 0176 1234 5678 or a@b.de") == "call <NUMBER> or <EMAIL>"
    assert tr.redact("set it to twenty two") == "set it to twenty two"


def test_capture_needs_consent_and_targets_failures():
    cap = tr.AudioCapture("/tmp/x", sample_rate=0.0, retention_days=90)
    assert not cap.wanted(False, "timeout", "")
    assert cap.wanted(True, "timeout", "")
    assert cap.wanted(True, "ok", "fallback")
    assert not cap.wanted(True, "ok", "fast_path")


def test_file_sink_writes_jsonl(tmp_path):
    import asyncio
    sink = tr.sink_from_url(f"file://{tmp_path}/t.jsonl")
    asyncio.run(sink.emit(rec()))
    assert json.loads((tmp_path / "t.jsonl").read_text())["turn_id"] == "t1"


def test_ingest_rejects_transcripts_and_bad_types(tmp_path):
    out = ingest.write([rec(), rec(turn_id="t2", text="call my mother"), rec(turn_id=3)], str(tmp_path))
    assert out == {"accepted": 1, "rejected": 2, "files": 1}
    bad = (tmp_path / "_rejected").glob("*.jsonl").__next__().read_text()
    assert "forbidden" in bad and "turn_id is int" in bad


def test_mining_finds_repeats_by_timing_and_length(tmp_path):
    rows = [rec(turn_id="a", ts_start=0.0, ts_end=2.0, asr_version="bad"),
            rec(turn_id="b", ts_start=3.0, ts_end=5.0, asr_version="bad", audio_ms=2200),  # repeat of a
            rec(turn_id="c", ts_start=30.0, ts_end=32.0, asr_version="bad", audio_ms=900),
            rec(turn_id="d", ts_start=0.0, ts_end=2.0, session_id="s2", asr_version="good")]
    ingest.write([{**r, "ts_start": 1796500000 + r["ts_start"], "ts_end": 1796500000 + r["ts_end"]}
                  for r in rows], str(tmp_path))
    con = mine.connect(str(tmp_path), window=3)
    rep = dict(con.execute("SELECT turn_id, repeated FROM turns").fetchall())
    assert rep == {"a": True, "b": False, "c": False, "d": False}
    by = {r["asr_version"]: r for r in mine.table(con, mine.QUERIES["by_asr_version"])}
    assert by["bad"]["repeat_pct"] == pytest.approx(33.3) and by["good"]["repeat_pct"] == 0


def _capture(root, turn, vehicle, pcm):
    d = os.path.join(root, "region=eu", "date=2026-12-06")
    os.makedirs(d, exist_ok=True)
    with wave.open(f"{d}/{turn}.wav", "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000), w.writeframes(pcm)
    import hashlib
    json.dump({"turn_id": turn, "vehicle": vehicle, "region": "eu", "captured_at": "2026-12-06T00:00:00",
               "retain_until": "2027-03-06", "audio_sha256": hashlib.sha256(pcm).hexdigest()},
              open(f"{d}/{turn}.json", "w"))


def test_dataset_digest_lineage_and_forget(tmp_path):
    caps, root = str(tmp_path / "caps"), str(tmp_path / "ds")
    _capture(caps, "t1", "v1", b"\x01\x00" * 100)
    _capture(caps, "t2", "v2", b"\x02\x00" * 100)
    _capture(caps, "t3", "v2", b"\x03\x00" * 100)  # unlabelled: must not enter the set
    labels = tmp_path / "labels.jsonl"
    labels.write_text("\n".join(json.dumps({"turn_id": t, "transcript": "PLAY JAZZ"}) for t in ("t1", "t2")))
    args = type("A", (), {"root": root, "name": "eval", "captures": caps, "labels": str(labels), "vehicle": "v2"})
    dataset.build(args)
    m = dataset.load(root, "eval")
    assert m["version"] == "v1" and len(m["items"]) == 2 and m["digest"].startswith("sha256:")
    dataset.build(args)
    assert dataset.load(root, "eval")["parent"] == "v1"
    dataset.forget(args)
    for v in ("v1", "v2"):
        m = dataset.load(root, "eval", v)
        assert [i["vehicle"] for i in m["items"]] == ["v1"] and m["redactions"][0]["vehicle"] == "v2"
    assert not any("t2" in f or "t3" in f for _, _, fs in os.walk(caps) for f in fs)
    log = json.loads(open(os.path.join(root, "deletion_log.jsonl")).read())
    assert log["vehicle"] == "v2" and len(log["dataset_versions"]) == 2


def test_hotword_parsing_rejects_junk():
    from vcl.asr_server import parse_hotwords
    assert parse_hotwords("jazz/ Anita /DROP TABLE;/" + "A" * 50) == "JAZZ/ANITA"
    assert parse_hotwords("") is None
    assert parse_hotwords("/".join(["X"] * 500)).count("/") == 99


def test_opus_roundtrip_is_small_and_close():
    from vcl.codec import roundtrip
    t = np.arange(16000) / 16000
    x = (0.3 * np.sin(2 * np.pi * 440 * t) * 32767).astype(np.int16)
    dec, sent = roundtrip(x.tobytes(), bitrate=24000)
    assert sent < len(x.tobytes()) / 8                       # >8x smaller than PCM
    y = np.frombuffer(dec, np.int16)[:len(x)]
    assert abs(len(dec) // 2 - len(x)) < 1600                 # about the same duration
    rms = lambda a: float(np.sqrt(np.mean(a[2000:14000].astype(float) ** 2)))
    assert 0.5 < rms(y) / rms(x) < 1.5                       # the signal survives, at about the same level
