"""Release gate for the voice pipeline: block a build that is less accurate or slower.

Unit tests prove the code works; this proves the *product* still works.
Inputs come from tools the lab already has:

    python tools/asr_eval.py --realtime --json /tmp/asr.json
    python loadtest/loadgen.py --steps 6 --step-seconds 60 --csv /tmp/load.csv
    python scripts/quality_gate.py --asr /tmp/asr.json --load /tmp/load.csv

Thresholds live in ci/quality_gates.json (reviewed like code). Exit code 1
on any failed gate, so the CI job turns red and the image is not promoted.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def check_asr(summary: dict, gates: dict) -> list[tuple[str, bool, str]]:
    wer, med = summary["wer"], summary["final_ms_median"]
    extra = []
    if summary.get("entity_error_rate") is not None and "max_entity_error_rate" in gates:
        eer = summary["entity_error_rate"]
        extra.append(("asr.entity_error_rate", eer <= gates["max_entity_error_rate"],
                      f"{eer:.1%} (limit {gates['max_entity_error_rate']:.1%})"))
    return extra + [
        ("asr.wer", wer <= gates["max_wer"], f"{wer:.1%} (limit {gates['max_wer']:.1%})"),
        ("asr.final_ms_median", med <= gates["max_final_ms_median"],
         f"{med:.0f} ms (limit {gates['max_final_ms_median']} ms)"),
    ]


def check_load(rows: list[dict], gates: dict) -> list[tuple[str, bool, str]]:
    """Gate the LAST step of the load test (the highest concurrency)."""
    row = rows[-1]
    status = json.loads(row["status"])
    total = sum(status.values())
    ok_ratio = status.get("ok", 0) / total if total else 0.0
    p95 = float(row["p95_ms"]) if row["p95_ms"] not in ("", "None", None) else float("inf")
    return [
        ("load.p95_ms", p95 <= gates["max_p95_ms"],
         f"{p95:.0f} ms at {row['cars']} cars (limit {gates['max_p95_ms']} ms)"),
        ("load.ok_ratio", ok_ratio >= gates["min_ok_ratio"],
         f"{ok_ratio:.1%} of {total} turns ok (limit {gates['min_ok_ratio']:.0%}) {status}"),
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gates", default=os.path.join(ROOT, "ci", "quality_gates.json"))
    ap.add_argument("--asr", help="summary from tools/asr_eval.py --json")
    ap.add_argument("--load", help="CSV from loadtest/loadgen.py --csv")
    args = ap.parse_args(argv)
    gates = json.load(open(args.gates))
    results: list[tuple[str, bool, str]] = []
    if args.asr:
        results += check_asr(json.load(open(args.asr)), gates["asr"])
    if args.load:
        with open(args.load, newline="") as f:
            results += check_load(list(csv.DictReader(f)), gates["load"])
    if not results:
        ap.error("give --asr and/or --load")
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<22} {detail}")
    failed = [n for n, ok, _ in results if not ok]
    print(f"\nquality gate: {'FAILED ' + ', '.join(failed) if failed else 'passed'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
