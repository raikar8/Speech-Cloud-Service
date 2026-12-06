// Package stubs provides instant fake ASR, TTS and NLU backends, so a
// benchmark measures the gateway and nothing else (workbook 5b).
package stubs

import (
	"encoding/json"
	"io"
	"net"
	"net/http"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/metadata"

	pb "github.com/raikar8/speech-cloud-service/gateway-go/voicepb"
)

const Transcript = "SET THE TEMPERATURE TO TWENTY TWO DEGREES"

type asr struct{ pb.UnimplementedAsrServer }

// Recognize reads audio until end_of_speech, sends one partial on the way and a final at the end.
func (asr) Recognize(stream pb.Asr_RecognizeServer) error {
	_ = grpc.SendHeader(stream.Context(), metadata.Pairs("x-model-version", "stub-asr"))
	n := 0
	for {
		c, err := stream.Recv()
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		n++
		if n == 10 {
			_ = stream.Send(&pb.AsrEvent{Kind: pb.AsrEvent_PARTIAL, Text: "SET THE"})
		}
		if c.EndOfSpeech {
			break
		}
	}
	return stream.Send(&pb.AsrEvent{Kind: pb.AsrEvent_FINAL, Text: Transcript})
}

type tts struct{ pb.UnimplementedTtsServer }

// Synthesize streams 1 s of silence in 100 ms chunks, then the last marker.
func (tts) Synthesize(_ *pb.TtsRequest, stream pb.Tts_SynthesizeServer) error {
	_ = grpc.SendHeader(stream.Context(), metadata.Pairs("x-model-version", "stub-tts"))
	chunk := make([]byte, 3200)
	for i := 0; i < 10; i++ {
		if err := stream.Send(&pb.TtsChunk{Pcm16: chunk, SampleRate: 16000}); err != nil {
			return err
		}
	}
	return stream.Send(&pb.TtsChunk{SampleRate: 16000, Last: true})
}

// NLU answers every request like the fast path does for "set the temperature to 22".
func NLU() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/nlu", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"intent": "climate.set_temperature", "slots": map[string]any{"celsius": 22},
			"action": map[string]any{"type": "vehicle", "name": "climate.set_temperature",
				"args": map[string]any{"zone": "driver", "celsius": 22}},
			"reply": "Setting the driver temperature to 22 degrees.", "route": "fast_path", "nlu_version": "stub"})
	})
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte(`{"ok":true}`)) })
	return mux
}

// Start serves ASR and TTS on gRPC listeners and NLU on HTTP. It returns a stop function.
func Start(asrL, ttsL, nluL net.Listener) func() {
	a, t := grpc.NewServer(), grpc.NewServer()
	pb.RegisterAsrServer(a, asr{})
	pb.RegisterTtsServer(t, tts{})
	h := &http.Server{Handler: NLU(), ReadHeaderTimeout: 5 * time.Second}
	go func() { _ = a.Serve(asrL) }()
	go func() { _ = t.Serve(ttsL) }()
	go func() { _ = h.Serve(nluL) }()
	return func() { a.Stop(); t.Stop(); _ = h.Close() }
}
