"""Summarize a Trivy JSON report: counts by type, severity and whether a fix exists.

    trivy image --format json --severity HIGH,CRITICAL IMAGE > trivy.json
    python scripts/trivy_summary.py trivy.json
"""
import collections
import json
import sys

report = json.load(open(sys.argv[1]))
counts: collections.Counter = collections.Counter()
pkgs: dict = collections.defaultdict(set)
for res in report.get("Results", []):
    for v in res.get("Vulnerabilities") or []:
        key = (res.get("Type"), v["Severity"], "fix available" if v.get("FixedVersion") else "no fix yet")
        counts[key] += 1
        pkgs[key].add(v["PkgName"])
print("| type | severity | fix | findings | packages |\n|---|---|---|---|---|")
for key, n in sorted(counts.items()):
    print(f"| {key[0]} | {key[1]} | {key[2]} | {n} | {', '.join(sorted(pkgs[key])[:6])} |")
print(f"\ntotal: {sum(counts.values())}")
