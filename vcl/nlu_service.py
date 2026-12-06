"""NLU / dialog microservice (HTTP JSON).

Routing by complexity, the main cost and latency lever in a car:
  1. fast_path - rules for vehicle commands (climate, windows, media, calls,
     navigation). Sub-millisecond, no GPU, works even when the LLM tier is
     saturated. Most in-car requests are of this kind.
  2. llm       - open questions go to a local LLM through Ollama, if
     OLLAMA_URL is set. Stands in for Azure OpenAI / any hosted LLM.
  3. fallback  - a polite "I can help with..." when no LLM is configured or
     it fails or times out. Degrade, never hang.

The response carries a structured `action` for the car (executed right away)
and `reply` text for TTS. Context from earlier turns arrives from the
gateway (which keeps it in Redis), so "a bit warmer" works on turn 2.
"""
from __future__ import annotations

import os
import re
import time

import httpx
from fastapi import FastAPI, Request
from prometheus_client import Counter, Histogram, make_asgi_app
from pydantic import BaseModel

from .telemetry import LATENCY_BUCKETS, extract_context, log_event, setup, tracer

log = setup("nlu")

OLLAMA_URL = os.getenv("OLLAMA_URL", "").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:0.5b")
LLM_TIMEOUT_S = float(os.getenv("LLM_TIMEOUT_S", "6"))

# Version of the rules + LLM prompt; recorded in every turn record (workbook 7c).
NLU_VERSION = os.getenv("NLU_VERSION", "rules-1;" + (os.getenv("OLLAMA_MODEL", "qwen2.5:0.5b") if os.getenv("OLLAMA_URL") else "no-llm"))
REQS = Counter("nlu_requests_total", "NLU requests by route", ["route"])
LAT = Histogram("nlu_latency_seconds", "NLU latency by route", ["route"], buckets=LATENCY_BUCKETS)

app = FastAPI(title="nlu")
app.mount("/metrics", make_asgi_app())
_http = httpx.AsyncClient(timeout=LLM_TIMEOUT_S)

_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}


def parse_number(text: str) -> int | None:
    m = re.search(r"\b(\d{1,2})\b", text)
    if m:
        return int(m.group(1))
    words = re.findall(r"[a-z]+", text)
    for i, w in enumerate(words):
        if w in _TENS:
            nxt = words[i + 1] if i + 1 < len(words) else ""
            return _TENS[w] + (_UNITS[nxt] if nxt in _UNITS and _UNITS[nxt] < 10 else 0)
        if w in _UNITS:
            return _UNITS[w]
    return None


class NluRequest(BaseModel):
    text: str
    session_id: str = ""
    context: dict = {}


def vehicle(name: str, **args) -> dict:
    return {"type": "vehicle", "name": name, "args": args}


def fast_path(text: str, ctx: dict) -> dict | None:
    t = " " + text.lower().strip() + " "
    if re.search(r"temperature|degrees", t):
        n = parse_number(t)
        if n is not None and 10 <= n <= 35:
            return {"intent": "climate.set_temperature", "slots": {"celsius": n},
                    "action": vehicle("climate.set_temperature", zone="driver", celsius=n),
                    "reply": f"Okay, setting the temperature to {n} degrees."}
    if re.search(r"\b(warmer|colder|cooler)\b", t) and "celsius" in ctx:
        delta = 1 if "warmer" in t else -1
        n = int(ctx["celsius"]) + delta
        return {"intent": "climate.adjust_temperature", "slots": {"celsius": n},
                "action": vehicle("climate.set_temperature", zone="driver", celsius=n),
                "reply": f"Okay, {n} degrees."}
    m = re.search(r"\bturn (on|off) (the )?(ac|a c|air conditioning|heating|heater|fan|seat heating)\b", t)
    if m:
        state, device = m.group(1), m.group(3).replace("a c", "ac")
        return {"intent": "climate.toggle", "slots": {"device": device, "state": state},
                "action": vehicle("climate.toggle", device=device, on=state == "on"),
                "reply": f"Turning {state} the {device}."}
    m = re.search(r"\b(open|close)(ed|d)?\b.*\b(window|windows|sunroof)\b", t)
    if m:  # ASR often hears "open the" as "opened the": accept both
        op, target = m.group(1), m.group(3)
        return {"intent": "body.window", "slots": {"op": op, "target": target},
                "action": vehicle("body.window", op=op, target=target),
                "reply": f"Okay, {'opening' if op == 'open' else 'closing'} the {target}."}
    m = re.search(r"\b(navigate|take me|directions|drive me) (to )?(.+?)\s*$", t)
    if m:
        dest = m.group(3).strip()
        return {"intent": "nav.set_destination", "slots": {"destination": dest},
                "action": {"type": "navigation", "name": "nav.set_destination", "args": {"query": dest}},
                "reply": f"Starting navigation to {dest}."}
    m = re.search(r"\bcall (.+?)\s*$", t)
    if m:
        who = m.group(1).strip()
        return {"intent": "phone.call", "slots": {"contact": who},
                "action": {"type": "phone", "name": "phone.call", "args": {"contact": who}},
                "reply": f"Calling {who}."}
    m = re.search(r"\bplay (.+?)\s*$", t)
    if m:
        what = m.group(1).strip()
        return {"intent": "media.play", "slots": {"query": what},
                "action": {"type": "media", "name": "media.play", "args": {"query": what}},
                "reply": f"Playing {what}."}
    return None


async def llm_path(text: str) -> dict | None:
    if not OLLAMA_URL:
        return None
    try:
        r = await _http.post(f"{OLLAMA_URL}/api/chat", json={
            "model": OLLAMA_MODEL, "stream": False,
            "messages": [
                {"role": "system", "content": "You are an in-car voice assistant. Answer in one or "
                 "two short spoken sentences. No lists, no markdown."},
                {"role": "user", "content": text}],
        })
        r.raise_for_status()
        reply = r.json()["message"]["content"].strip()
        return {"intent": "chat.answer", "slots": {}, "action": None, "reply": reply}
    except Exception as exc:  # timeouts, connection refused, bad JSON
        log_event(log, "nlu.llm_error", error=type(exc).__name__)
        return None


@app.post("/v1/nlu")
async def nlu(req: NluRequest, request: Request) -> dict:
    t0 = time.perf_counter()
    with tracer().start_as_current_span("nlu.understand", context=extract_context(request.headers)) as span:
        result, route = fast_path(req.text, req.context), "fast_path"
        if result is None and req.text.strip():
            result, route = await llm_path(req.text), "llm"
        if result is None:
            route = "fallback"
            result = {"intent": "none", "slots": {}, "action": None,
                      "reply": "Sorry, I can help with climate, windows, navigation, calls and music."
                      if req.text.strip() else "Sorry, I didn't catch that."}
        span.set_attribute("nlu.route", route)
        span.set_attribute("nlu.intent", result["intent"])
    REQS.labels(route).inc()
    LAT.labels(route).observe(time.perf_counter() - t0)
    return {**result, "route": route, "nlu_version": NLU_VERSION}


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True}
