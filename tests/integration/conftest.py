"""Starts real services as separate processes on free ports.

Skipped automatically when the models are not downloaded (make models).
Set TEST_REDIS_URL to also exercise Redis (otherwise the in-memory store).
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

from tests.conftest import ROOT

MODELS = os.environ.get("MODELS_DIR", os.path.join(ROOT, "models"))
ASR_DIR = os.path.join(MODELS, "sherpa-onnx-streaming-zipformer-en-2023-06-26")
TTS_DIR = os.path.join(MODELS, "vits-piper-en_US-amy-low")

pytestmark = pytest.mark.integration


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port: int, proc: subprocess.Popen, timeout: float = 90) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"process exited early with {proc.returncode}")
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise TimeoutError(f"port {port} not open after {timeout}s")


class Stack:
    """A set of running services plus helpers to start more variants."""

    def __init__(self, logdir):
        self.logdir = logdir
        self.procs: list[subprocess.Popen] = []

    def start(self, name: str, args: list[str], port: int, **env) -> subprocess.Popen:
        full_env = {**os.environ, "MODELS_DIR": MODELS, "PYTHONPATH": ROOT, "LOG_LEVEL": "INFO",
                    **{k: str(v) for k, v in env.items()}}
        full_env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
        log = open(os.path.join(self.logdir, f"{name}.log"), "w")
        proc = subprocess.Popen([sys.executable, *args], cwd=ROOT, env=full_env,
                                stdout=log, stderr=subprocess.STDOUT)
        self.procs.append(proc)
        wait_port(port, proc)
        return proc

    def asr(self, **env) -> str:
        port = free_port()
        self.start(f"asr-{port}", ["-m", "vcl.asr_server"], port,
                   ASR_PORT=port, METRICS_PORT=free_port(), **env)
        return f"127.0.0.1:{port}"

    def tts(self, **env) -> str:
        port = free_port()
        self.start(f"tts-{port}", ["-m", "vcl.tts_server"], port,
                   TTS_PORT=port, METRICS_PORT=free_port(), TTS_WORKERS=1, **env)
        return f"127.0.0.1:{port}"

    def nlu(self) -> str:
        port = free_port()
        self.start(f"nlu-{port}", ["-m", "uvicorn", "vcl.nlu_service:app", "--port", str(port)], port,
                   OLLAMA_URL="")
        return f"http://127.0.0.1:{port}"

    def gateway(self, asr: str, tts: str, nlu: str, **env) -> int:
        port = free_port()
        redis = os.environ.get("TEST_REDIS_URL", "")
        self.start(f"gateway-{port}", ["-m", "vcl.gateway"], port, GATEWAY_PORT=port,
                   ASR_TARGET=asr, TTS_TARGET=tts, NLU_URL=nlu, REDIS_URL=redis, **env)
        return port

    def stop(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()


@pytest.fixture(scope="session")
def stack(tmp_path_factory):
    if not (os.path.isdir(ASR_DIR) and os.path.isdir(TTS_DIR)):
        pytest.skip("models not downloaded: run `make models`")
    st = Stack(str(tmp_path_factory.mktemp("logs")))
    st.asr_target = st.asr()
    st.tts_target = st.tts()
    st.nlu_url = st.nlu()
    st.gw_port = st.gateway(st.asr_target, st.tts_target, st.nlu_url)
    yield st
    st.stop()


def http_get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
