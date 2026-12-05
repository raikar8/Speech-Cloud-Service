"""Check the Compose observability stack after some traffic (make up, then make smoke).

    python scripts/check_observability.py

Verifies, through each tool's HTTP API:
  Prometheus  every voice service is scraped (target health = up) and turns were counted
  Jaeger      traces exist for gateway, asr, nlu and tts, and one turn spans all four
  Grafana     the provisioned "Speech Cloud Service" dashboard exists
Exit code 0 only if every check passes.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request


def get(url: str):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prometheus", default="http://localhost:9090")
    ap.add_argument("--jaeger", default="http://localhost:16686")
    ap.add_argument("--grafana", default="http://localhost:3000")
    args = ap.parse_args()
    ok = True

    def check(name: str, passed: bool, detail: str) -> None:
        nonlocal ok
        ok &= passed
        print(f"{'PASS' if passed else 'FAIL'}  {name}: {detail}")

    # Prometheus
    targets = get(f"{args.prometheus}/api/v1/targets")["data"]["activeTargets"]
    health = {}
    for t in targets:
        health.setdefault(t["labels"]["job"], []).append(t["health"])
    for job in ("gateway", "asr", "tts", "nlu"):
        states = health.get(job, [])
        check(f"prometheus scrapes {job}", bool(states) and all(s == "up" for s in states), str(states))
    q = urllib.parse.quote("sum(gateway_turns_total)")
    res = get(f"{args.prometheus}/api/v1/query?query={q}")["data"]["result"]
    turns = float(res[0]["value"][1]) if res else 0
    check("prometheus counted turns", turns > 0, f"sum(gateway_turns_total) = {turns:.0f}")

    # Jaeger
    services = set(get(f"{args.jaeger}/api/services").get("data") or [])
    for svc in ("gateway", "asr", "nlu", "tts"):
        check(f"jaeger has traces from {svc}", svc in services, ", ".join(sorted(services)) or "none")
    traces = get(f"{args.jaeger}/api/traces?service=gateway&operation=turn&limit=20").get("data") or []
    best = max((len({p["serviceName"] for p in t["processes"].values()}) for t in traces), default=0)
    check("one turn trace spans 4 services", best >= 4, f"max services in a turn trace = {best}")

    # Grafana
    found = get(f"{args.grafana}/api/search?query=" + urllib.parse.quote("Speech Cloud Service"))
    check("grafana dashboard provisioned", any(d.get("uid") == "speech-cloud" for d in found),
          ", ".join(d.get("title", "?") for d in found) or "none")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
