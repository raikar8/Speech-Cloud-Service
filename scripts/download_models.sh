#!/usr/bin/env bash
# Download the open-source models into ./models (about 450 MB total).
# They are mounted read-only into containers/pods, like a model repository
# (on Azure this becomes Azure Files / Blob storage or a node-local cache).
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p models
BASE=https://github.com/k2-fsa/sherpa-onnx/releases/download

fetch() {  # fetch <release> <name>
  if [ -d "models/$2" ]; then echo "ok   models/$2"; return; fi
  echo "get  $2"
  curl -fL --retry 3 -o "models/$2.tar.bz2" "$BASE/$1/$2.tar.bz2"
  tar xjf "models/$2.tar.bz2" -C models
  rm "models/$2.tar.bz2"
}

fetch asr-models sherpa-onnx-streaming-zipformer-en-2023-06-26   # streaming ASR (~310 MB)
fetch tts-models vits-piper-en_US-amy-low                        # assistant voice, 16 kHz
fetch tts-models vits-piper-en_US-lessac-medium                  # "driver" voice for test audio
echo "models ready in ./models"
