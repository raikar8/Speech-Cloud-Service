"""NLU: number parsing, rule fast path, LLM route and fallback."""
import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

import vcl.nlu_service as nlu
from vcl.nlu_service import fast_path, parse_number


@pytest.mark.parametrize("text,expected", [
    ("set the temperature to 22", 22),
    ("set the temperature to twenty two degrees", 22),
    ("twenty degrees", 20),
    ("nineteen", 19),
    ("thirty five", 35),
    ("seventy", 70),
    ("no number here", None),
])
def test_parse_number(text, expected):
    assert parse_number(text) == expected


# ASR output is upper case; the NLU must handle it as-is.
@pytest.mark.parametrize("text,intent,args", [
    ("SET THE TEMPERATURE TO TWENTY TWO DEGREES", "climate.set_temperature", {"zone": "driver", "celsius": 22}),
    ("TURN ON THE AIR CONDITIONING", "climate.toggle", {"device": "air conditioning", "on": True}),
    ("TURN OFF THE HEATING", "climate.toggle", {"device": "heating", "on": False}),
    ("OPEN THE DRIVER WINDOW", "body.window", {"op": "open", "target": "window"}),
    ("OPENED THE DRIVER WINDOW", "body.window", {"op": "open", "target": "window"}),
    ("CLOSE THE SUNROOF", "body.window", {"op": "close", "target": "sunroof"}),
    ("NAVIGATE TO THE AIRPORT", "nav.set_destination", {"query": "the airport"}),
    ("PLEASE CALL MY MOTHER", "phone.call", {"contact": "my mother"}),
    ("PLAY SOME JAZZ MUSIC", "media.play", {"query": "some jazz music"}),
])
def test_fast_path_intents(text, intent, args):
    r = fast_path(text, {})
    assert r is not None, text
    assert r["intent"] == intent
    assert r["action"]["args"] == args
    assert r["reply"]


def test_temperature_out_of_range_is_not_a_command():
    assert fast_path("set the temperature to 5 degrees", {}) is None


def test_relative_temperature_uses_context():
    r = fast_path("MAKE IT A BIT WARMER", {"celsius": "22"})
    assert r["intent"] == "climate.adjust_temperature"
    assert r["action"]["args"]["celsius"] == 23
    assert fast_path("MAKE IT A BIT COLDER", {"celsius": "22"})["action"]["args"]["celsius"] == 21


def test_relative_temperature_without_context_falls_through():
    assert fast_path("MAKE IT A BIT WARMER", {}) is None


def test_open_question_has_no_fast_path():
    assert fast_path("WHAT IS THE TALLEST MOUNTAIN IN THE WORLD", {}) is None


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(nlu, "OLLAMA_URL", "")
    return TestClient(nlu.app)


def test_endpoint_fast_path(client):
    r = client.post("/v1/nlu", json={"text": "CALL MOM"}).json()
    assert r["route"] == "fast_path" and r["intent"] == "phone.call"


def test_endpoint_fallback_without_llm(client):
    r = client.post("/v1/nlu", json={"text": "why is the sky blue"}).json()
    assert r["route"] == "fallback" and r["action"] is None
    assert "climate" in r["reply"]


def test_endpoint_empty_text(client):
    r = client.post("/v1/nlu", json={"text": "  "}).json()
    assert r["route"] == "fallback" and "didn't catch" in r["reply"]


def test_endpoint_exposes_metrics(client):
    client.post("/v1/nlu", json={"text": "CALL MOM"})
    body = client.get("/metrics/").text
    assert "nlu_requests_total" in body


def test_llm_route_success(monkeypatch):
    monkeypatch.setattr(nlu, "OLLAMA_URL", "http://llm.test")

    async def fake_post(url, json):
        assert url == "http://llm.test/api/chat" and json["stream"] is False
        return httpx.Response(200, json={"message": {"content": " Mount Everest. "}},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(nlu._http, "post", fake_post)
    r = TestClient(nlu.app).post("/v1/nlu", json={"text": "tallest mountain?"}).json()
    assert r["route"] == "llm" and r["reply"] == "Mount Everest." and r["action"] is None


def test_llm_failure_degrades_to_fallback(monkeypatch):
    monkeypatch.setattr(nlu, "OLLAMA_URL", "http://llm.test")

    async def boom(url, json):
        raise httpx.ConnectTimeout("down")

    monkeypatch.setattr(nlu._http, "post", boom)
    r = TestClient(nlu.app).post("/v1/nlu", json={"text": "tallest mountain?"}).json()
    assert r["route"] == "fallback"


def test_llm_path_is_skipped_when_not_configured(monkeypatch):
    monkeypatch.setattr(nlu, "OLLAMA_URL", "")
    assert asyncio.run(nlu.llm_path("anything")) is None
