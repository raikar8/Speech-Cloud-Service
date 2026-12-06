"""Mine the turn records: where does the fleet fail, and which turns should humans label?

    python -m mlops.mine                       # report on lake/turns
    python -m mlops.mine --json /tmp/mine.json --candidates mining/candidates.csv

Implicit failure label = a REPEAT: the same driver speaks again within
--repeat-window seconds, with an utterance of similar length (+-30%). No
transcript needed, so it works on tier-1 metadata for 100% of the fleet.
"""
from __future__ import annotations

import argparse
import json
import os

import duckdb

TURNS = """
WITH t AS (
  SELECT *, LEAD(ts_start) OVER w AS next_start, LEAD(audio_ms) OVER w AS next_audio_ms
  FROM read_parquet('{lake}/turns/**/*.parquet', hive_partitioning = true)
  WINDOW w AS (PARTITION BY session_id ORDER BY ts_start)
)
SELECT *,
  (next_start IS NOT NULL AND next_start - ts_end <= {window}
   AND next_audio_ms BETWEEN audio_ms * 0.7 AND audio_ms * 1.3) AS repeated,
  (status <> 'ok' OR route = 'fallback') AS failed
FROM t
"""


def connect(lake: str, window: float) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(f"CREATE VIEW turns AS {TURNS.format(lake=lake, window=window)}")
    return con


def table(con, sql: str) -> list[dict]:
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def show(title: str, rows: list[dict]) -> None:
    print(f"\n## {title}")
    if not rows:
        print("(none)")
        return
    cols = list(rows[0])
    w = {c: max(len(c), *(len(str(r[c])) for r in rows)) for c in cols}
    print("  ".join(c.ljust(w[c]) for c in cols))
    for r in rows:
        print("  ".join(str(r[c]).ljust(w[c]) for c in cols))


QUERIES = {
    "fleet": """SELECT count(*) AS turns, count(DISTINCT vehicle) AS vehicles,
                count(DISTINCT session_id) AS sessions,
                round(100 * avg(failed::INT), 1) AS failed_pct,
                round(100 * avg(repeated::INT), 1) AS repeat_pct,
                round(100 * avg(consent_audio::INT), 1) AS consent_pct,
                sum(captured::INT) AS captured FROM turns""",
    "by_asr_version": """SELECT asr_version, count(*) AS turns,
                round(100 * avg(repeated::INT), 1) AS repeat_pct,
                round(100 * avg(failed::INT), 1) AS failed_pct,
                round(quantile_cont(eos_to_first_audio_ms, 0.95)) AS p95_first_audio_ms,
                round(median(asr_final_ms)) AS median_asr_final_ms
                FROM turns GROUP BY 1 ORDER BY 1""",
    "by_frontend": """SELECT frontend, count(*) AS turns, round(100 * avg(repeated::INT), 1) AS repeat_pct,
                round(100 * avg(failed::INT), 1) AS failed_pct FROM turns GROUP BY 1 ORDER BY 1""",
    "by_context": """SELECT network, count(*) AS turns,
                round(quantile_cont(eos_to_first_audio_ms, 0.95)) AS p95_first_audio_ms,
                round(100 * avg(failed::INT), 1) AS failed_pct FROM turns GROUP BY 1 ORDER BY 1""",
    "uplink": """SELECT codec, count(*) AS turns,
                round(sum(uplink_bytes) * 8 / nullif(sum(audio_ms), 0), 1) AS kbit_per_s_of_speech,
                round(avg(uplink_bytes) / 1024, 1) AS avg_kib_per_turn FROM turns GROUP BY 1 ORDER BY 1""",
    "status": """SELECT status, route, count(*) AS turns FROM turns GROUP BY 1, 2 ORDER BY 3 DESC""",
}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lake", default="lake")
    ap.add_argument("--repeat-window", type=float, default=10.0, help="seconds")
    ap.add_argument("--json", help="write all tables as JSON (for CI checks)")
    ap.add_argument("--candidates", help="CSV of captured turns worth labelling first")
    a = ap.parse_args()
    con = connect(a.lake, a.repeat_window)
    out = {name: table(con, sql) for name, sql in QUERIES.items()}
    for name, rows in out.items():
        show(name, rows)
    if a.candidates:
        os.makedirs(os.path.dirname(a.candidates) or ".", exist_ok=True)
        con.execute(f"""COPY (SELECT turn_id, vehicle, asr_version, frontend, status, route,
                        repeated, failed FROM turns WHERE captured AND (repeated OR failed)
                        ORDER BY repeated DESC, ts_start) TO '{a.candidates}' (HEADER)""")
        n = con.execute(f"SELECT count(*) FROM read_csv_auto('{a.candidates}')").fetchone()[0]
        print(f"\n{n} labelling candidates (captured AND (repeated OR failed)) -> {a.candidates}")
        out["candidates"] = n
    if a.json:
        with open(a.json, "w") as f:
            json.dump(out, f, indent=1, default=str)


if __name__ == "__main__":
    main()
