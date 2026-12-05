"""Hybrid arbitration: when the car uses embedded ASR/NLU, cloud NLU, or an LLM.

This runs in the HEAD UNIT. On wake word the car starts BOTH paths at once:
embedded ASR + NLU on the device, and (if online) the audio stream to the
cloud. At end of speech it decides which result to act on. The rules, in
priority order:

  1. Privacy / offline / cloud unhealthy  -> embedded only.
  2. Vehicle-control intent, embedded confidence high  -> act on-device now
     (fastest, works in tunnels, deterministic). Cloud result is ignored.
  3. Needs cloud knowledge (POI search, weather, open questions, long
     dictation, a language not on the device)  -> wait for the cloud.
  4. Cloud too slow (deadline: ~0.7 s for vehicle commands, ~3 s for info)  -> embedded if confident
     enough, else a clear "I can't do that right now" (never a guess).
  5. In the cloud: deterministic NLU first; LLM only when no intent fits
     (open-ended, multi-step, ambiguous). LLM actions are validated against
     a whitelist and value ranges before the car executes anything.

    python clients/hybrid_arbiter.py      # runs the scenario table below
"""
from __future__ import annotations

from dataclasses import dataclass, field

# Intents the device can execute entirely on its own (closed grammar, offline).
VEHICLE_DOMAINS = {"climate", "body", "media", "phone", "seat", "lights"}
# Intents that only make sense with cloud data or a large model.
CLOUD_DOMAINS = {"nav.poi_search", "weather", "chat", "dictation", "calendar", "news"}

HIGH_CONF = 0.85        # act on-device without waiting
LOW_CONF = 0.60         # acceptable on-device result when the cloud can't answer
# How long after end of speech we wait for the cloud. A vehicle command the
# device could do itself must not wait long; an information request may wait
# longer (play a short "thinking" earcon) because there is no local answer.
DEADLINE_MS = {"vehicle": 700, "info": 3000}
LLM_ALLOWED_ACTIONS = {"climate.set_temperature": ("celsius", 16, 30),
                       "media.volume": ("level", 0, 30)}


@dataclass
class EmbeddedResult:
    text: str
    intent: str              # e.g. "climate.set_temperature", "none"
    confidence: float
    slots: dict = field(default_factory=dict)

    @property
    def domain(self) -> str:
        return self.intent.split(".")[0]


@dataclass
class CloudResult:
    text: str
    intent: str
    route: str                # "fast_path" | "llm" | "fallback"
    latency_ms: int           # end of speech -> result at the car
    action: dict | None = None


@dataclass
class Context:
    online: bool = True
    cloud_healthy: bool = True        # circuit breaker closed, no recent busy/goaway
    privacy_mode: bool = False        # user opted out of cloud voice
    language_on_device: bool = True


@dataclass
class Decision:
    source: str      # "embedded" | "cloud" | "none"
    reason: str
    action: dict | None = None


def needs_cloud(emb: EmbeddedResult) -> bool:
    return emb.intent in CLOUD_DOMAINS or emb.domain in {"nav", "chat", "weather"} or emb.intent == "none"


def validate_llm_action(action: dict | None) -> bool:
    """An LLM may only trigger whitelisted vehicle actions with in-range values."""
    if action is None:
        return True
    rule = LLM_ALLOWED_ACTIONS.get(action.get("name", ""))
    if not rule:
        return False
    slot, lo, hi = rule
    value = action.get("args", {}).get(slot)
    return isinstance(value, (int, float)) and lo <= value <= hi


def decide(emb: EmbeddedResult, cloud: CloudResult | None, ctx: Context) -> Decision:
    """Pick the result to act on. `cloud` is None if it hasn't arrived by the deadline."""
    vehicle = emb.domain in VEHICLE_DOMAINS
    emb_action = {"name": emb.intent, "args": emb.slots} if vehicle else None

    # 1. Cloud not usable at all.
    if ctx.privacy_mode or not ctx.online or not ctx.cloud_healthy:
        why = "privacy mode" if ctx.privacy_mode else ("offline" if not ctx.online else "cloud unhealthy")
        if vehicle and emb.confidence >= LOW_CONF:
            return Decision("embedded", f"{why}; on-device vehicle command is good enough", emb_action)
        return Decision("none", f"{why}; the device can't handle this request")

    # 2. Vehicle control the device is sure about: act now, don't wait.
    if vehicle and emb.confidence >= HIGH_CONF:
        return Decision("embedded", "vehicle command, high on-device confidence", emb_action)

    # 3/4. Everything else prefers the cloud, within the deadline.
    deadline = DEADLINE_MS["vehicle" if vehicle else "info"]
    if cloud is not None and cloud.latency_ms <= deadline:
        if cloud.route == "llm" and not validate_llm_action(cloud.action):
            return Decision("none", "LLM proposed an action outside the whitelist or range")
        return Decision("cloud", f"cloud answered in time via {cloud.route}", cloud.action)

    if vehicle and emb.confidence >= LOW_CONF:
        return Decision("embedded", f"cloud slower than {deadline} ms; on-device result is good enough", emb_action)
    if not ctx.language_on_device or needs_cloud(emb):
        return Decision("none", "needs the cloud, which did not answer in time")
    return Decision("none", "low confidence everywhere: ask the driver to repeat")


SCENARIOS = [
    ("Set temp 22, online",
     EmbeddedResult("set temperature to 22", "climate.set_temperature", 0.93, {"celsius": 22}),
     CloudResult("set the temperature to 22", "climate.set_temperature", "fast_path", 180,
                 {"name": "climate.set_temperature", "args": {"celsius": 22}}), Context()),
    ("Set temp 22, in a tunnel",
     EmbeddedResult("set temperature to 22", "climate.set_temperature", 0.71, {"celsius": 22}),
     None, Context(online=False)),
    ("Find a vegetarian restaurant",
     EmbeddedResult("find a vegetarian restaurant", "nav.poi_search", 0.80),
     CloudResult("find a vegetarian restaurant nearby", "nav.poi_search", "fast_path", 420,
                 {"name": "nav.show_results", "args": {"count": 5}}), Context()),
    ("Open question, LLM",
     EmbeddedResult("why is the sky blue", "none", 0.30),
     CloudResult("why is the sky blue", "chat.answer", "llm", 650), Context()),
    ("LLM tries an out-of-range action",
     EmbeddedResult("make it really cold", "climate.adjust", 0.55),
     CloudResult("make it really cold", "climate.set_temperature", "llm", 600,
                 {"name": "climate.set_temperature", "args": {"celsius": 5}}), Context()),
    ("Cloud overloaded, mumbled command",
     EmbeddedResult("open the uh window", "body.window", 0.64, {"op": "open"}),
     None, Context(cloud_healthy=False)),
    ("Weather, cloud takes 1.4 s",
     EmbeddedResult("what's the weather tomorrow", "weather", 0.88),
     CloudResult("what's the weather tomorrow", "weather", "fast_path", 1400), Context()),
    ("Window command, cloud takes 1.2 s",
     EmbeddedResult("open the window a bit", "body.window", 0.75, {"op": "open"}),
     CloudResult("open the window a bit", "body.window", "fast_path", 1200,
                 {"name": "body.window", "args": {"op": "open"}}), Context()),
    ("Privacy mode, play jazz",
     EmbeddedResult("play jazz", "media.play", 0.90, {"query": "jazz"}), None, Context(privacy_mode=True)),
]

if __name__ == "__main__":
    for name, emb, cloud, ctx in SCENARIOS:
        d = decide(emb, cloud, ctx)
        print(f"{name:<36} -> {d.source:<9} {d.reason}")
