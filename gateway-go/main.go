// Voice gateway in Go: the same car protocol as vcl/gateway.py (workbook 5b).
//
// Why a Go version exists: the gateway is I/O-bound and holds one long-lived
// WebSocket per car. Go keeps each idle connection in a small goroutine stack
// and a few KB of buffers, uses every core in one process, and ships as one
// static binary. The model servers stay as they are (Python + ONNX Runtime).
//
// Implemented: hello/ready, start_turn, PCM16 audio, end_of_speech, cancel
// (barge-in), bye; partial/final/action/reply_text/tts_start/audio/turn_done;
// admission control (busy + 1013); /ready, /healthz, /metrics, /admin/drain
// (goaway + 1012); one turn.completed JSON log line per turn.
// Not implemented (Python gateway only): Opus uplink, Redis session store
// (context is per pod, in memory), turn records, audio capture, tracing.
package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/gorilla/websocket"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/keepalive"
	"google.golang.org/grpc/status"

	pb "github.com/raikar8/speech-cloud-service/gateway-go/voicepb"
)

const sampleRate = 16000

type Config struct {
	ASRTarget, TTSTarget, NLUURL, LBPolicy string
	MaxSessions                            int
	TurnTimeout, DrainTimeout              time.Duration
}

func env(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func envFloat(k string, def float64) float64 {
	if f, err := strconv.ParseFloat(os.Getenv(k), 64); err == nil {
		return f
	}
	return def
}

func configFromEnv() Config {
	return Config{
		ASRTarget:    env("ASR_TARGET", "localhost:50051"),
		TTSTarget:    env("TTS_TARGET", "localhost:50052"),
		NLUURL:       strings.TrimRight(env("NLU_URL", "http://localhost:8081"), "/"),
		LBPolicy:     env("GRPC_LB_POLICY", "pick_first"),
		MaxSessions:  int(envFloat("GATEWAY_MAX_SESSIONS", 200)),
		TurnTimeout:  time.Duration(envFloat("TURN_TIMEOUT_S", 30) * float64(time.Second)),
		DrainTimeout: time.Duration(envFloat("DRAIN_TIMEOUT_S", 60) * float64(time.Second)),
	}
}

// ---------------------------------------------------------------- metrics

var latencyBuckets = []float64{.025, .05, .075, .1, .15, .2, .3, .4, .5, .75, 1, 1.5, 2, 3, 5}

type metrics struct {
	sessions, turnsActive prometheus.Gauge
	rejected, turns       *prometheus.CounterVec
	bargeIn               prometheus.Counter
	e2e                   prometheus.Histogram
}

func newMetrics(reg prometheus.Registerer) *metrics {
	m := &metrics{
		sessions:    prometheus.NewGauge(prometheus.GaugeOpts{Name: "gateway_active_sessions", Help: "Open car WebSocket sessions on this pod"}),
		turnsActive: prometheus.NewGauge(prometheus.GaugeOpts{Name: "gateway_active_turns", Help: "Turns in progress on this pod"}),
		rejected:    prometheus.NewCounterVec(prometheus.CounterOpts{Name: "gateway_rejected_sessions_total", Help: "Sessions refused"}, []string{"reason"}),
		turns:       prometheus.NewCounterVec(prometheus.CounterOpts{Name: "gateway_turns_total", Help: "Completed turns"}, []string{"status", "route"}),
		bargeIn:     prometheus.NewCounter(prometheus.CounterOpts{Name: "gateway_barge_in_total", Help: "Turns cancelled by the car"}),
		e2e: prometheus.NewHistogram(prometheus.HistogramOpts{Name: "gateway_eos_to_first_audio_seconds",
			Help: "End of speech to first TTS audio byte sent to the car", Buckets: latencyBuckets}),
	}
	reg.MustRegister(m.sessions, m.turnsActive, m.rejected, m.turns, m.bargeIn, m.e2e)
	return m
}

// ---------------------------------------------------------------- gateway

type Gateway struct {
	cfg      Config
	asr      pb.AsrClient
	tts      pb.TtsClient
	http     *http.Client
	log      *slog.Logger
	m        *metrics
	reg      *prometheus.Registry
	draining atomic.Bool

	mu       sync.Mutex
	sessions map[*Session]struct{}
	context  map[string]map[string]string // dialog context per session_id (in memory, per pod)
}

func dial(target, lb string) (*grpc.ClientConn, error) {
	opts := []grpc.DialOption{
		grpc.WithTransportCredentials(insecure.NewCredentials()),
		grpc.WithNoProxy(), // internal traffic must never go through an egress proxy
		grpc.WithKeepaliveParams(keepalive.ClientParameters{Time: 20 * time.Second, PermitWithoutStream: true}),
	}
	if lb == "round_robin" {
		opts = append(opts, grpc.WithDefaultServiceConfig(`{"loadBalancingConfig":[{"round_robin":{}}]}`))
	}
	return grpc.NewClient(target, opts...)
}

func NewGateway(cfg Config, log *slog.Logger) (*Gateway, error) {
	ac, err := dial(cfg.ASRTarget, cfg.LBPolicy)
	if err != nil {
		return nil, err
	}
	tc, err := dial(cfg.TTSTarget, cfg.LBPolicy)
	if err != nil {
		return nil, err
	}
	reg := prometheus.NewRegistry()
	reg.MustRegister(prometheus.NewGoCollector(), prometheus.NewProcessCollector(prometheus.ProcessCollectorOpts{}))
	tr := http.DefaultTransport.(*http.Transport).Clone()
	tr.Proxy = nil
	tr.MaxIdleConnsPerHost = 256
	return &Gateway{
		cfg: cfg, asr: pb.NewAsrClient(ac), tts: pb.NewTtsClient(tc),
		http: &http.Client{Timeout: 8 * time.Second, Transport: tr},
		log:  log, m: newMetrics(reg), reg: reg,
		sessions: map[*Session]struct{}{}, context: map[string]map[string]string{},
	}, nil
}

var upgrader = websocket.Upgrader{
	ReadBufferSize:  1024,
	WriteBufferSize: 1024,
	// Idle connections hold no write buffer: it is taken from the pool per write.
	WriteBufferPool: &sync.Pool{},
	CheckOrigin:     func(*http.Request) bool { return true },
}

func (g *Gateway) Routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/voice", g.voice)
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) { writeJSON(w, 200, map[string]any{"ok": true}) })
	mux.HandleFunc("/ready", func(w http.ResponseWriter, _ *http.Request) {
		if g.draining.Load() {
			writeJSON(w, 503, map[string]any{"ready": false, "reason": "draining"})
			return
		}
		writeJSON(w, 200, map[string]any{"ready": true, "sessions": g.sessionCount()})
	})
	mux.HandleFunc("/admin/drain", g.drainHandler)
	mux.Handle("/metrics", promhttp.HandlerFor(g.reg, promhttp.HandlerOpts{}))
	mux.Handle("/metrics/", promhttp.HandlerFor(g.reg, promhttp.HandlerOpts{}))
	return mux
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func (g *Gateway) sessionCount() int {
	g.mu.Lock()
	defer g.mu.Unlock()
	return len(g.sessions)
}

func (g *Gateway) voice(w http.ResponseWriter, r *http.Request) {
	conn, err := upgrader.Upgrade(w, r, nil)
	if err != nil {
		return
	}
	reason := ""
	g.mu.Lock()
	if g.draining.Load() {
		reason = "draining"
	} else if len(g.sessions) >= g.cfg.MaxSessions {
		reason = "capacity"
	}
	s := &Session{g: g, conn: conn, id: randHex(6), device: "anonymous"}
	if reason == "" {
		g.sessions[s] = struct{}{}
	}
	g.mu.Unlock()
	if reason != "" {
		// Fail fast: the car retries with jittered backoff or uses on-device ASR/NLU.
		g.m.rejected.WithLabelValues(reason).Inc()
		_ = conn.WriteJSON(map[string]any{"type": "busy", "reason": reason, "retry_after_ms": 1000})
		_ = conn.WriteControl(websocket.CloseMessage, websocket.FormatCloseMessage(1013, ""), time.Now().Add(time.Second))
		conn.Close()
		return
	}
	g.m.sessions.Inc()
	defer func() {
		g.mu.Lock()
		delete(g.sessions, s)
		g.mu.Unlock()
		g.m.sessions.Dec()
	}()
	s.run()
}

func (g *Gateway) drainHandler(w http.ResponseWriter, r *http.Request) {
	host, _, _ := net.SplitHostPort(r.RemoteAddr)
	if host != "127.0.0.1" && host != "::1" {
		writeJSON(w, 403, map[string]any{"error": "forbidden"})
		return
	}
	writeJSON(w, 200, g.Drain())
}

// Drain: stop accepting sessions, send goaway to idle cars, wait for the rest.
func (g *Gateway) Drain() map[string]any {
	g.draining.Store(true)
	start := time.Now()
	g.mu.Lock()
	before := len(g.sessions)
	idle := []*Session{}
	for s := range g.sessions {
		if s.idle() {
			idle = append(idle, s)
		}
	}
	g.mu.Unlock()
	for _, s := range idle {
		s.goaway()
	}
	for g.sessionCount() > 0 && time.Since(start) < g.cfg.DrainTimeout {
		time.Sleep(200 * time.Millisecond)
	}
	left := g.sessionCount()
	g.log.Info("gateway.drained", "event", "gateway.drained", "sessions_before", before,
		"sessions_left", left, "drain_ms", time.Since(start).Milliseconds())
	return map[string]any{"drained": left == 0, "sessions_left": left}
}

func (g *Gateway) getContext(sid string) map[string]string {
	g.mu.Lock()
	defer g.mu.Unlock()
	out := map[string]string{}
	for k, v := range g.context[sid] {
		out[k] = v
	}
	return out
}

func (g *Gateway) updateContext(sid string, kv map[string]string) {
	g.mu.Lock()
	defer g.mu.Unlock()
	c := g.context[sid]
	if c == nil {
		c = map[string]string{}
		g.context[sid] = c
	}
	for k, v := range kv {
		c[k] = v
	}
}

func randHex(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

// ---------------------------------------------------------------- session

type Session struct {
	g       *Gateway
	conn    *websocket.Conn
	writeMu sync.Mutex
	id      string
	device  string
	closed  atomic.Bool

	turnMu sync.Mutex
	turn   *Turn
}

func (s *Session) sendJSON(v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	s.writeMu.Lock()
	defer s.writeMu.Unlock()
	return s.conn.WriteMessage(websocket.TextMessage, b)
}

func (s *Session) sendBytes(b []byte) error {
	s.writeMu.Lock()
	defer s.writeMu.Unlock()
	return s.conn.WriteMessage(websocket.BinaryMessage, b)
}

func (s *Session) idle() bool {
	s.turnMu.Lock()
	defer s.turnMu.Unlock()
	return s.turn == nil || s.turn.done.Load()
}

// goaway asks the car to reconnect; it will land on another pod.
func (s *Session) goaway() {
	if s.closed.Swap(true) {
		return
	}
	_ = s.sendJSON(map[string]any{"type": "goaway", "reason": "draining", "reconnect": true})
	_ = s.conn.WriteControl(websocket.CloseMessage, websocket.FormatCloseMessage(1012, ""), time.Now().Add(time.Second))
	s.conn.Close()
}

func (s *Session) cancelTurn() {
	s.turnMu.Lock()
	t := s.turn
	s.turnMu.Unlock()
	if t != nil && !t.done.Load() {
		t.cancel()
	}
}

type inMsg struct {
	Type      string `json:"type"`
	SessionID string `json:"session_id"`
	DeviceID  string `json:"device_id"`
	TurnID    string `json:"turn_id"`
}

func (s *Session) run() {
	defer func() {
		s.cancelTurn()
		s.closed.Store(true)
		s.conn.Close()
	}()
	// Keepalive like uvicorn's ws_ping_interval=20: a dead cellular link is noticed.
	s.conn.SetPongHandler(func(string) error { return s.conn.SetReadDeadline(time.Now().Add(60 * time.Second)) })
	_ = s.conn.SetReadDeadline(time.Now().Add(60 * time.Second))
	if s.sendJSON(map[string]any{"type": "ready", "session_id": s.id}) != nil {
		return
	}
	stopPing := make(chan struct{})
	defer close(stopPing)
	go func() {
		t := time.NewTicker(20 * time.Second)
		defer t.Stop()
		for {
			select {
			case <-stopPing:
				return
			case <-t.C:
				_ = s.conn.WriteControl(websocket.PingMessage, nil, time.Now().Add(5*time.Second))
			}
		}
	}()
	for {
		kind, data, err := s.conn.ReadMessage()
		if err != nil {
			return
		}
		_ = s.conn.SetReadDeadline(time.Now().Add(60 * time.Second))
		if kind == websocket.BinaryMessage {
			s.turnMu.Lock()
			t := s.turn
			s.turnMu.Unlock()
			if t != nil && !t.done.Load() {
				t.audio(data)
			}
			continue
		}
		var m inMsg
		if json.Unmarshal(data, &m) != nil {
			continue
		}
		switch m.Type {
		case "hello":
			if m.SessionID != "" {
				s.id = m.SessionID
			}
			if m.DeviceID != "" {
				s.device = m.DeviceID
			}
			_ = s.sendJSON(map[string]any{"type": "ready", "session_id": s.id, "codec": "pcm16"})
		case "start_turn":
			s.cancelTurn()
			id := m.TurnID
			if id == "" {
				id = randHex(4)
			}
			t := newTurn(s, id)
			s.turnMu.Lock()
			s.turn = t
			s.turnMu.Unlock()
			go t.run()
		case "end_of_speech":
			s.turnMu.Lock()
			t := s.turn
			s.turnMu.Unlock()
			if t != nil {
				t.endOfSpeech()
			}
		case "cancel":
			if !s.idle() {
				s.g.m.bargeIn.Inc()
			}
			s.cancelTurn()
		case "bye":
			return
		}
	}
}

// ---------------------------------------------------------------- turn

type Turn struct {
	s      *Session
	id     string
	ctx    context.Context
	cancel context.CancelFunc
	frames chan []byte
	fmu    sync.Mutex // guards frames against send-after-close
	fdone  bool
	tStart time.Time
	tEOS   atomic.Int64 // unix nanos, 0 = not yet
	done   atomic.Bool
}

func newTurn(s *Session, id string) *Turn {
	ctx, cancel := context.WithCancel(context.Background())
	// 30 s of 20 ms frames; beyond that the car is misbehaving and frames are dropped.
	return &Turn{s: s, id: id, ctx: ctx, cancel: cancel, frames: make(chan []byte, 1500), tStart: time.Now()}
}

func (t *Turn) audio(pcm []byte) {
	t.fmu.Lock()
	defer t.fmu.Unlock()
	if t.fdone {
		return
	}
	select {
	case t.frames <- pcm:
	default:
	}
}

func (t *Turn) endOfSpeech() {
	t.fmu.Lock()
	defer t.fmu.Unlock()
	if t.fdone {
		return
	}
	t.fdone = true
	t.tEOS.Store(time.Now().UnixNano())
	close(t.frames)
}

// closeFrames releases the ASR sender goroutine when a turn ends early (barge-in, error).
func (t *Turn) closeFrames() {
	t.fmu.Lock()
	defer t.fmu.Unlock()
	if !t.fdone {
		t.fdone = true
		close(t.frames)
	}
}

func (t *Turn) send(v map[string]any) error {
	v["turn_id"] = t.id // the car drops stale events from an abandoned turn
	return t.s.sendJSON(v)
}

func msSince(fromNanos int64, to time.Time) any {
	if fromNanos == 0 || to.IsZero() {
		return nil
	}
	return to.Sub(time.Unix(0, fromNanos)).Milliseconds()
}

func msBetween(a, b time.Time) any {
	if a.IsZero() || b.IsZero() {
		return nil
	}
	return b.Sub(a).Milliseconds()
}

type nluResult struct {
	Intent string          `json:"intent"`
	Route  string          `json:"route"`
	Reply  string          `json:"reply"`
	Action json.RawMessage `json:"action"`
	Slots  map[string]any  `json:"slots"`
}

func (t *Turn) run() {
	g := t.s.g
	g.m.turnsActive.Inc()
	defer g.m.turnsActive.Dec()
	ctx, cancel := context.WithTimeout(t.ctx, g.cfg.TurnTimeout)
	defer cancel()
	defer t.closeFrames()
	statusStr, route, text, intent, endpointBy := "ok", "", "", "", "car"
	var tFinal, tNLU, tAction, tFirstAudio, tTTSReq time.Time

	err := func() error {
		// 1) Streaming ASR: partials while the driver is still talking.
		asrCtx, asrCancel := context.WithCancel(ctx)
		defer asrCancel()
		stream, err := g.asr.Recognize(asrCtx)
		if err != nil {
			return err
		}
		go func() {
			for pcm := range t.frames {
				if stream.Send(&pb.AudioChunk{Pcm16: pcm, SampleRate: sampleRate}) != nil {
					return
				}
			}
			_ = stream.Send(&pb.AudioChunk{EndOfSpeech: true})
			_ = stream.CloseSend()
		}()
		for {
			ev, err := stream.Recv()
			if err != nil {
				return err
			}
			if ev.Kind == pb.AsrEvent_PARTIAL {
				_ = t.send(map[string]any{"type": "partial", "text": ev.Text})
				continue
			}
			text = ev.Text
			if ev.EndpointDetected && t.tEOS.Load() == 0 {
				endpointBy = "server"
				t.endOfSpeech()
			}
			break
		}
		asrCancel()
		tFinal = time.Now()
		_ = t.send(map[string]any{"type": "final", "text": text})

		// 2) NLU with session context.
		body, _ := json.Marshal(map[string]any{"text": text, "session_id": t.s.id, "context": g.getContext(t.s.id)})
		req, _ := http.NewRequestWithContext(ctx, http.MethodPost, g.cfg.NLUURL+"/v1/nlu", bytes.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		resp, err := g.http.Do(req)
		if err != nil {
			return &nluError{err}
		}
		defer resp.Body.Close()
		var nlu nluResult
		if resp.StatusCode != 200 || json.NewDecoder(resp.Body).Decode(&nlu) != nil {
			return &nluError{errors.New(resp.Status)}
		}
		tNLU = time.Now()
		route, intent = nlu.Route, nlu.Intent
		if len(nlu.Action) > 0 && string(nlu.Action) != "null" {
			// The vehicle command goes out before any audio.
			_ = t.send(map[string]any{"type": "action", "action": nlu.Action})
			tAction = time.Now()
		}
		_ = t.send(map[string]any{"type": "reply_text", "text": nlu.Reply})
		upd := map[string]string{"last_intent": intent}
		if c, ok := nlu.Slots["celsius"]; ok && c != nil {
			upd["celsius"] = strings.TrimSuffix(strconv.FormatFloat(toFloat(c), 'f', -1, 64), ".0")
		}
		g.updateContext(t.s.id, upd)

		// 3) Streaming TTS, forwarded chunk by chunk.
		tTTSReq = time.Now()
		tts, err := g.tts.Synthesize(ctx, &pb.TtsRequest{Text: nlu.Reply, Speed: 1.0})
		if err == nil {
			for {
				ch, rerr := tts.Recv()
				if rerr == io.EOF || (rerr == nil && ch.Last) {
					break
				}
				if rerr != nil {
					err = rerr
					break
				}
				if tFirstAudio.IsZero() {
					tFirstAudio = time.Now()
					_ = t.send(map[string]any{"type": "tts_start", "sample_rate": ch.SampleRate})
				}
				if t.s.sendBytes(ch.Pcm16) != nil {
					return context.Canceled
				}
			}
		}
		if err != nil && ctx.Err() == nil {
			// Action already executed; the car can speak the reply on-device.
			statusStr = "tts_unavailable"
			_ = t.send(map[string]any{"type": "error", "code": "tts_unavailable", "fallback": "on_device_tts"})
		}
		return nil
	}()

	var ne *nluError
	switch {
	case err == nil:
	case errors.Is(t.ctx.Err(), context.Canceled):
		statusStr = "cancelled"
	case errors.Is(ctx.Err(), context.DeadlineExceeded):
		statusStr = "timeout"
		_ = t.send(map[string]any{"type": "error", "code": "timeout", "fallback": "on_device"})
	case errors.As(err, &ne):
		statusStr = "nlu_unavailable"
		_ = t.send(map[string]any{"type": "error", "code": statusStr, "fallback": "on_device"})
	default:
		statusStr = "asr_unavailable"
		if status.Code(err) == codes.ResourceExhausted {
			statusStr = "asr_busy"
		}
		_ = t.send(map[string]any{"type": "error", "code": statusStr, "fallback": "on_device"})
	}

	eos := t.tEOS.Load()
	timings := map[string]any{
		"asr_final_ms":          msSince(eos, tFinal),
		"nlu_ms":                msBetween(tFinal, tNLU),
		"tts_first_chunk_ms":    msBetween(tTTSReq, tFirstAudio),
		"eos_to_action_ms":      msSince(eos, tAction),
		"eos_to_first_audio_ms": msSince(eos, tFirstAudio),
		"turn_total_ms":         time.Since(t.tStart).Milliseconds(),
	}
	if v, ok := timings["eos_to_first_audio_ms"].(int64); ok {
		g.m.e2e.Observe(float64(v) / 1000)
	}
	r := route
	if r == "" {
		r = "none"
	}
	g.m.turns.WithLabelValues(statusStr, r).Inc()
	t.done.Store(true)
	// One summary event per turn. No transcript text in logs (PII).
	g.log.Info("turn.completed", "event", "turn.completed", "session_id", t.s.id, "turn_id", t.id,
		"device_id", t.s.device, "status", statusStr, "route", route, "intent", intent,
		"endpoint_by", endpointBy, "text_chars", len(text), "timings", timings)
	if statusStr != "cancelled" {
		_ = t.send(map[string]any{"type": "turn_done", "status": statusStr, "timings": timings})
		if g.draining.Load() {
			t.s.goaway()
		}
	}
}

type nluError struct{ err error }

func (e *nluError) Error() string { return "nlu: " + e.err.Error() }

func toFloat(v any) float64 {
	switch x := v.(type) {
	case float64:
		return x
	case string:
		f, _ := strconv.ParseFloat(x, 64)
		return f
	}
	return 0
}

// ---------------------------------------------------------------- main

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil)).With("service", "gateway-go")
	cfg := configFromEnv()
	g, err := NewGateway(cfg, log)
	if err != nil {
		log.Error("startup failed", "error", err.Error())
		os.Exit(1)
	}
	srv := &http.Server{Addr: ":" + env("GATEWAY_PORT", "8080"), Handler: g.Routes(), ReadHeaderTimeout: 10 * time.Second}
	go func() {
		sig := make(chan os.Signal, 1)
		signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
		<-sig
		// Same contract as the Python gateway: stop taking cars, drain, then exit.
		g.Drain()
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
	}()
	log.Info("gateway.started", "event", "gateway.started", "asr", cfg.ASRTarget, "tts", cfg.TTSTarget,
		"nlu", cfg.NLUURL, "lb_policy", cfg.LBPolicy, "max_sessions", cfg.MaxSessions)
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Error("server failed", "error", err.Error())
		os.Exit(1)
	}
}
