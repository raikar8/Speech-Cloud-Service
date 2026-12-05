"""Head-unit arbitration: embedded vs cloud NLU vs LLM."""
import pytest

from hybrid_arbiter import (SCENARIOS, CloudResult, Context, EmbeddedResult, decide,
                            validate_llm_action)

EXPECTED = {
    "Set temp 22, online": "embedded",
    "Set temp 22, in a tunnel": "embedded",
    "Find a vegetarian restaurant": "cloud",
    "Open question, LLM": "cloud",
    "LLM tries an out-of-range action": "none",
    "Cloud overloaded, mumbled command": "embedded",
    "Weather, cloud takes 1.4 s": "cloud",
    "Window command, cloud takes 1.2 s": "embedded",
    "Privacy mode, play jazz": "embedded",
}


def test_every_scenario_has_an_expectation():
    assert {name for name, *_ in SCENARIOS} == set(EXPECTED)


@pytest.mark.parametrize("name,emb,cloud,ctx", SCENARIOS, ids=[s[0] for s in SCENARIOS])
def test_scenarios(name, emb, cloud, ctx):
    assert decide(emb, cloud, ctx).source == EXPECTED[name]


def test_confident_vehicle_command_ignores_a_disagreeing_cloud():
    emb = EmbeddedResult("open window", "body.window", 0.9, {"op": "open"})
    cloud = CloudResult("open window", "media.play", "fast_path", 100, {"name": "media.play", "args": {}})
    d = decide(emb, cloud, Context())
    assert d.source == "embedded" and d.action["name"] == "body.window"


def test_privacy_mode_never_uses_the_cloud_even_if_it_answered():
    emb = EmbeddedResult("weather", "weather", 0.95)
    cloud = CloudResult("weather", "weather", "fast_path", 100)
    assert decide(emb, cloud, Context(privacy_mode=True)).source == "none"


def test_low_confidence_vehicle_command_offline_is_not_executed():
    emb = EmbeddedResult("uh window", "body.window", 0.4)
    assert decide(emb, None, Context(online=False)).source == "none"


def test_vehicle_deadline_is_shorter_than_information_deadline():
    emb = EmbeddedResult("set temp", "climate.set_temperature", 0.7, {"celsius": 21})
    late = CloudResult("set temp", "climate.set_temperature", "fast_path", 900,
                       {"name": "climate.set_temperature", "args": {"celsius": 21}})
    assert decide(emb, late, Context()).source == "embedded"
    info = EmbeddedResult("weather", "weather", 0.9)
    assert decide(info, CloudResult("weather", "weather", "fast_path", 900), Context()).source == "cloud"


def test_unsure_everywhere_asks_to_repeat():
    emb = EmbeddedResult("mmm", "none", 0.2)
    d = decide(emb, None, Context())
    assert d.source == "none" and d.action is None


@pytest.mark.parametrize("action,ok", [
    (None, True),
    ({"name": "climate.set_temperature", "args": {"celsius": 21}}, True),
    ({"name": "climate.set_temperature", "args": {"celsius": 16}}, True),
    ({"name": "climate.set_temperature", "args": {"celsius": 5}}, False),
    ({"name": "climate.set_temperature", "args": {"celsius": "21"}}, False),
    ({"name": "body.window", "args": {"op": "open"}}, False),       # not whitelisted for the LLM
    ({"name": "adas.disable", "args": {}}, False),
])
def test_llm_action_guard(action, ok):
    assert validate_llm_action(action) is ok
