"""Check the Compose observability stack after some traffic (make up, then make smoke).

    python scripts/check_observability.py
    python scripts/check_observability.py --trace-id <trace_id from a turn.completed log line>

Verifies, through each tool's HTTP API:
  Prometheus  every voice service is scraped (target health = up) and turns were counted
  Jaeger      traces exist for gateway, asr, nlu and tts; with --trace-id, that one
              turn's trace contains spans from all four services (log -> trace correlation)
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


def get_ndjson(url: str) -> list:
    """Jaeger v3 streams results as one JSON object per line."""
    with urllib.request.urlopen(url, timeout=10) as r:
        body = r.read().decode()
    try:
        return [json.loads(body)]
    except json.JSONDecodeError:
        return [json.loads(line) for line in body.splitlines() if line.strip()]


def service_names(obj) -> set[str]:
    """All resource service.name values anywhere in an OTLP JSON document."""
    found: set[str] = set()
    if isinstance(obj, dict):
        if obj.get("key") == "service.name":
            v = obj.get("value", {})
            found.add(v.get("stringValue") or v.get("string_value") or "")
        for v in obj.values():
            found |= service_names(v)
    elif isinstance(obj, list):
        for v in obj:
            found |= service_names(v)
    return found - {""}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prometheus", default="http://localhost:9090")
    ap.add_argument("--jaeger", default="http://localhost:16686")
    ap.add_argument("--grafana", default="http://localhost:3000")
    ap.add_argument("--trace-id", default="", help="trace_id from a gateway turn.completed log line")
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

    # Jaeger (v2 serves the v3 API; older images serve /api/services)
    try:
        services = set(get(f"{args.jaeger}/api/v3/services").get("services") or [])
    except urllib.error.HTTPError:
        services = set(get(f"{args.jaeger}/api/services").get("data") or [])
    for svc in ("gateway", "asr", "nlu", "tts"):
        check(f"jaeger has traces from {svc}", svc in services, ", ".join(sorted(services)) or "none")
    if args.trace_id:
        try:
            docs = get_ndjson(f"{args.jaeger}/api/v3/traces/{args.trace_id}")
        except urllib.error.HTTPError:
            docs = [get(f"{args.jaeger}/api/traces/{args.trace_id}")]
        in_trace = service_names(docs) or {
            p.get("serviceName") for d in docs for t in d.get("data", []) for p in t.get("processes", {}).values()}
        check("the turn's trace spans gateway, asr, nlu, tts",
              {"gateway", "asr", "nlu", "tts"} <= in_trace, ", ".join(sorted(in_trace)) or "none")
    else:
        print("SKIP  trace correlation: pass --trace-id from a turn.completed log line")

    # Grafana
    found = get(f"{args.grafana}/api/search?query=" + urllib.parse.quote("Speech Cloud Service"))
    check("grafana dashboard provisioned", any(d.get("uid") == "speech-cloud" for d in found),
          ", ".join(d.get("title", "?") for d in found) or "none")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
