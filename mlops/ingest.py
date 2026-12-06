"""Ingest turn records into the data lake as partitioned Parquet (workbook 7c).

    python -m mlops.ingest --jsonl data/turns.jsonl
    python -m mlops.ingest --kafka localhost:19092 --topic turns

Layout: lake/turns/region=<r>/date=<YYYY-MM-DD>/part-<id>.parquet
(the same Hive layout works on ADLS Gen2 / Fabric). Records that fail the
schema check go to lake/_rejected/ instead of silently into the lake.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import uuid

import pyarrow as pa
import pyarrow.parquet as pq

REQUIRED = {"schema_version": int, "ts_start": float, "turn_id": str, "session_id": str,
            "vehicle": str, "status": str, "region": str}
# Fields that must never appear in a tier-1 record.
FORBIDDEN = {"text", "transcript", "final", "audio", "pcm16", "device_id"}


def validate(rec: dict) -> str | None:
    for k, t in REQUIRED.items():
        if k not in rec:
            return f"missing {k}"
        if t is float and isinstance(rec[k], int):
            continue
        if not isinstance(rec[k], t):
            return f"{k} is {type(rec[k]).__name__}"
    bad = FORBIDDEN & set(rec)
    return f"forbidden field(s) {sorted(bad)}" if bad else None


def write(records: list[dict], lake: str) -> dict:
    good, bad = [], []
    for r in records:
        (bad if validate(r) else good).append(r)
    parts: dict[tuple, list] = {}
    for r in good:
        day = dt.datetime.fromtimestamp(r["ts_start"], dt.timezone.utc).strftime("%Y-%m-%d")
        parts.setdefault((r["region"], day), []).append(r)
    files = []
    for (region, day), rows in parts.items():
        d = os.path.join(lake, "turns", f"region={region}", f"date={day}")
        os.makedirs(d, exist_ok=True)
        rows = [{k: v for k, v in row.items() if k != "region"} for row in rows]  # region is the partition
        path = os.path.join(d, f"part-{uuid.uuid4().hex[:12]}.parquet")
        pq.write_table(pa.Table.from_pylist(rows), path)
        files.append(path)
    if bad:
        os.makedirs(os.path.join(lake, "_rejected"), exist_ok=True)
        with open(os.path.join(lake, "_rejected", f"{uuid.uuid4().hex[:12]}.jsonl"), "w") as f:
            for r in bad:
                f.write(json.dumps({"reason": validate(r), "record": r}) + "\n")
    return {"accepted": len(good), "rejected": len(bad), "files": len(files)}


async def from_kafka(bootstrap: str, topic: str, idle_s: float) -> list[dict]:
    from aiokafka import AIOKafkaConsumer
    c = AIOKafkaConsumer(topic, bootstrap_servers=bootstrap, group_id="lake-ingest",
                         auto_offset_reset="earliest", enable_auto_commit=False,
                         value_deserializer=lambda v: json.loads(v))
    await c.start()
    out: list[dict] = []
    try:
        while True:
            batch = await c.getmany(timeout_ms=int(idle_s * 1000), max_records=5000)
            if not batch:
                break
            for msgs in batch.values():
                out += [m.value for m in msgs]
        if out:
            await c.commit()  # commit only after the batch is read; written next
    finally:
        await c.stop()
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jsonl")
    ap.add_argument("--kafka", help="bootstrap servers, e.g. localhost:19092")
    ap.add_argument("--topic", default="turns")
    ap.add_argument("--idle-seconds", type=float, default=5)
    ap.add_argument("--lake", default="lake")
    a = ap.parse_args()
    if a.jsonl:
        with open(a.jsonl) as f:
            recs = [json.loads(line) for line in f if line.strip()]
    elif a.kafka:
        recs = asyncio.run(from_kafka(a.kafka, a.topic, a.idle_seconds))
    else:
        ap.error("give --jsonl or --kafka")
    print(json.dumps(write(recs, a.lake)))


if __name__ == "__main__":
    main()
