"""Speech Cloud Service: a laptop-sized car voice-assistant backend.

Services (each runs as its own process / container / pod):
  vcl.gateway      WebSocket edge for cars; orchestrates ASR -> NLU -> TTS per turn
  vcl.asr_server   streaming ASR over gRPC, with cross-stream batching
  vcl.nlu_service  intent + slots (rule fast path, optional local LLM via Ollama)
  vcl.tts_server   streaming TTS over gRPC, clause by clause
"""
