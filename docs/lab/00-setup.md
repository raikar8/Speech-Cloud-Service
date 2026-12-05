# Module 0: Setup

**Goal:** a working lab on your laptop, proven by the test suite, and a mental
map of which file does what.

**Time:** 1-2 hours (mostly downloads).

## 0.1 Install the tools

**Windows (recommended path):** everything runs inside WSL2 Ubuntu.

1. Install WSL2 and Ubuntu 24.04 from PowerShell (admin): `wsl --install -d Ubuntu-24.04`, then reboot.
2. Install Docker Desktop and enable *Settings → Resources → WSL integration → Ubuntu-24.04*.
3. Give WSL enough memory: create `%UserProfile%\.wslconfig` with
   ```ini
   [wsl2]
   memory=8GB
   processors=4
   ```
   then `wsl --shutdown` and reopen Ubuntu.
4. Inside Ubuntu:
   ```bash
   sudo apt update && sudo apt install -y python3.12-venv python3-pip make git curl
   ```

**macOS / Linux:** Python 3.12, `make`, `git`, Docker (Desktop, Colima or native).

**For module 7 only:** install [kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation),
[kubectl](https://kubernetes.io/docs/tasks/tools/) and [helm](https://helm.sh/docs/intro/install/)
from their official pages.

**Check:**
```bash
python3 --version        # 3.12.x
docker version           # client AND server sections both print
make --version
```

> Keep the repository inside the Linux filesystem (`~/...`), not under `/mnt/c/...`.
> File access across the Windows boundary is slow, and kind can't mount it reliably.

## 0.2 Clone, install, download models

```bash
cd ~
git clone https://github.com/raikar8/Speech-Cloud-Service.git
cd Speech-Cloud-Service
make setup && . .venv/bin/activate     # Python venv + all dependencies
make models                            # ~450 MB from GitHub releases
```

**Expected:**
```
get  sherpa-onnx-streaming-zipformer-en-2023-06-26
get  vits-piper-en_US-amy-low
get  vits-piper-en_US-lessac-medium
models ready in ./models
```

Every new terminal: `cd ~/Speech-Cloud-Service && . .venv/bin/activate`.

The eight test commands in `clients/audio/` are committed: they are the
reference set all expected results in this workbook come from. Don't run
`make audio` unless you want a different set (synthesis isn't bit-exact, so
regenerated clips give slightly different numbers); to experiment, write
elsewhere: `python scripts/make_test_audio.py --out /tmp/my_audio`.

## 0.3 Prove it works

```bash
make test
```

**Expected (reference run):**
```
................................................................................
80 passed in 28s
```

64 unit tests run in about a second. The 16 integration tests start real ASR,
TTS, NLU and gateway processes on random ports, stream real audio through them,
and stop them again.

**If something fails:** read the first error, not the last. Each service the
integration tests started wrote its log here:
```bash
ls /tmp/pytest-of-$USER/pytest-current/logs*/     # asr-<port>.log, gateway-<port>.log, ...
```
The most common causes are missing models (`make models`) and an old Python (need 3.12).

## 0.4 Map the system

Open these files side by side and answer the self-test. You'll come back to
them in every module.

| File | Role |
|---|---|
| `proto/voice.proto` | the internal contracts: `Asr.Recognize` (bidirectional stream), `Tts.Synthesize` (server stream) |
| `vcl/gateway.py` | the only service a car talks to; the docstring at the top is the car protocol |
| `vcl/asr_server.py` | streaming ASR with a batcher thread |
| `vcl/nlu_service.py` | intents: rules first, LLM optional, fallback |
| `vcl/tts_server.py` | clause-by-clause streaming TTS |
| `vcl/session_store.py` | dialog context in Redis |
| `clients/virtual_car.py` | behaves like a head unit |
| `clients/hybrid_arbiter.py` | head-unit decision: embedded vs cloud vs LLM |

### Self-test

1. Which RPC type does ASR use, and why not a unary call per chunk?
2. Which service holds state that would be lost if its pod restarted mid-turn?
3. What does the gateway send to the car *before* any audio?

<details><summary>Answer</summary>

1. A bidirectional stream: audio chunks go up and partial/final events come
   back on the same call, and the recognizer keeps decoder state for the call.
   A unary call per chunk would lose that state and pay request overhead every 20 ms.
2. ASR: the decoder state of an in-progress utterance lives in that pod's
   memory. The gateway also holds the open connection. Dialog *context*
   survives because it is in Redis.
3. The `action` message (for example `climate.set_temperature`), so the car can
   act before the spoken confirmation even starts.
</details>

### Interview drill

> "Walk me through the services in your voice backend and what each one owns."

<details><summary>Model answer (about 45 s)</summary>

"Four services behind one car-facing gateway. The gateway terminates one
long-lived WebSocket per car and orchestrates each turn. ASR is a gRPC
bidirectional stream per utterance; it owns decoder state, so a turn is pinned
to one pod. NLU is stateless HTTP: rules for vehicle commands, an LLM only for
open questions. TTS streams audio clause by clause. Dialog context lives in
Redis, so every pod is disposable. Each piece scales on its own bottleneck:
connections for the gateway, active streams for ASR, queue wait for TTS."
</details>
