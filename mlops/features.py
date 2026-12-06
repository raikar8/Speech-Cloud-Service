"""Per-vehicle features: computed offline from the lake, served online from Redis (workbook 7c).

    python -m mlops.features compute                     # print features from the lake
    python -m mlops.features materialize --redis redis://localhost:6379/0
    python -m mlops.features check --redis redis://localhost:6379/0   # online == offline?

The ONE function compute() is used for both training data and serving, so
the model never sees a feature computed differently online than offline
(training/serving skew), which is the problem a feature store exists to solve.

Features from tier-1 metadata, for every vehicle:
  turns_total, failure_rate, top_intent, median_noise_db
Feature from tier-2 data, only for vehicles whose drivers consented:
  biasing  entity phrases this vehicle actually used (from labelled captures),
           sent to ASR as hotwords on the next session (workbook 2b)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os

import duckdb

FEATURES_VERSION = "f1"


def compute(lake: str, labels: str | None, captures: str | None, catalog: list[str]) -> dict[str, dict]:
    con = duckdb.connect()
    # top_intent breaks ties by name: mode() picks an arbitrary winner on ties,
    # which made online and offline values differ (the skew check caught it).
    rows = con.execute(f"""
        WITH t AS (SELECT * FROM read_parquet('{lake}/turns/**/*.parquet', hive_partitioning = true)),
        ic AS (SELECT vehicle, intent, count(*) AS n FROM t
               WHERE intent NOT IN ('', 'none') GROUP BY 1, 2),
        top AS (SELECT vehicle, arg_min(intent, (-n, intent)) AS top_intent FROM ic GROUP BY 1)
        SELECT t.vehicle, count(*) AS turns_total,
               round(avg((status <> 'ok' OR route = 'fallback')::INT), 3) AS failure_rate,
               any_value(top.top_intent) AS top_intent,
               median(noise_db) AS median_noise_db
        FROM t LEFT JOIN top USING (vehicle)
        GROUP BY t.vehicle ORDER BY t.vehicle""").fetchall()
    feats = {v: {"turns_total": str(n), "failure_rate": str(fr), "top_intent": ti or "",
                 "median_noise_db": str(nd), "biasing": ""} for v, n, fr, ti, nd in rows}
    if labels and captures and os.path.exists(labels):
        from mlops.label import captured
        owner = {c["turn_id"]: c["vehicle"] for c in captured(captures)}
        used: dict[str, set] = {}
        for line in open(labels):
            lab = json.loads(line)
            v = owner.get(lab["turn_id"])
            if v:
                text = f" {lab['transcript'].upper()} "
                used.setdefault(v, set()).update(e for e in catalog if f" {e} " in text)
        for v, ents in used.items():
            if v in feats:
                feats[v]["biasing"] = "/".join(sorted(ents))
    stamp = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    for f in feats.values():
        f["features_version"], f["computed_at"] = FEATURES_VERSION, stamp
    return feats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["compute", "materialize", "check"])
    ap.add_argument("--lake", default="lake")
    ap.add_argument("--labels", default="data/labels.jsonl")
    ap.add_argument("--captures", default="data/captures")
    ap.add_argument("--redis", default=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    ap.add_argument("--ttl-days", type=int, default=7)
    ap.add_argument("--audio-dir", default="clients/audio")
    a = ap.parse_args()
    exp = json.load(open(os.path.join(a.audio_dir, "expected.json")))
    catalog = sorted({e for k, v in exp.items() if not k.startswith("_") for e in v.get("entities", [])})
    feats = compute(a.lake, a.labels, a.captures, catalog)
    if a.cmd == "compute":
        for v, f in feats.items():
            print(v, json.dumps(f))
        return
    import redis
    r = redis.from_url(a.redis, decode_responses=True)
    if a.cmd == "materialize":
        with r.pipeline() as p:
            for v, f in feats.items():
                p.delete(f"features:{v}")
                p.hset(f"features:{v}", mapping=f)
                p.expire(f"features:{v}", a.ttl_days * 86400)
            p.execute()
        with_bias = sum(1 for f in feats.values() if f["biasing"])
        print(f"materialized {len(feats)} vehicles ({with_bias} with biasing phrases), "
              f"version {FEATURES_VERSION}, TTL {a.ttl_days} days")
        return
    skew = 0
    for v, f in feats.items():
        online = r.hgetall(f"features:{v}")
        diff = [k for k in f if k != "computed_at" and online.get(k) != f[k]]
        if diff:
            skew += 1
            print(f"SKEW {v}: {diff}")
    print(f"checked {len(feats)} vehicles: {skew} with online/offline skew")
    raise SystemExit(1 if skew else 0)


if __name__ == "__main__":
    main()
