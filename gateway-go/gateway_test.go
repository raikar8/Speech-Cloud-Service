package main

import (
	"encoding/json"
	"io"
	"log/slog"
	"net"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/raikar8/speech-cloud-service/gateway-go/stubs"
)

func listen(t *testing.T) net.Listener {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	return l
}

// newStack starts stub backends and a gateway; returns the ws URL and the gateway.
func newStack(t *testing.T, maxSessions int) (string, *Gateway) {
	t.Helper()
	a, tt, n := listen(t), listen(t), listen(t)
	stop := stubs.Start(a, tt, n)
	t.Cleanup(stop)
	cfg := Config{ASRTarget: a.Addr().String(), TTSTarget: tt.Addr().String(),
		NLUURL: "http://" + n.Addr().String(), LBPolicy: "pick_first", MaxSessions: maxSessions,
		TurnTimeout: 10 * time.Second, DrainTimeout: 2 * time.Second}
	g, err := NewGateway(cfg, slog.New(slog.NewJSONHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(g.Routes())
	t.Cleanup(srv.Close)
	return "ws" + strings.TrimPrefix(srv.URL, "http") + "/v1/voice", g
}

func dialCar(t *testing.T, url string) (*websocket.Conn, map[string]any) {
	t.Helper()
	c, _, err := websocket.DefaultDialer.Dial(url, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { c.Close() })
	var first map[string]any
	if err := c.ReadJSON(&first); err != nil {
		t.Fatal(err)
	}
	return c, first
}

// turn plays one command and collects events until turn_done.
func turn(t *testing.T, c *websocket.Conn, id string) (events []map[string]any, audioBytes int) {
	t.Helper()
	must := func(err error) {
		if err != nil {
			t.Fatal(err)
		}
	}
	must(c.WriteJSON(map[string]any{"type": "start_turn", "turn_id": id}))
	for i := 0; i < 50; i++ { // 1 s of audio in 20 ms frames
		must(c.WriteMessage(websocket.BinaryMessage, make([]byte, 640)))
	}
	must(c.WriteJSON(map[string]any{"type": "end_of_speech"}))
	_ = c.SetReadDeadline(time.Now().Add(10 * time.Second))
	for {
		kind, data, err := c.ReadMessage()
		must(err)
		if kind == websocket.BinaryMessage {
			audioBytes += len(data)
			continue
		}
		var ev map[string]any
		must(json.Unmarshal(data, &ev))
		events = append(events, ev)
		if ev["type"] == "turn_done" {
			return
		}
	}
}

func types(events []map[string]any) []string {
	out := []string{}
	for _, e := range events {
		out = append(out, e["type"].(string))
	}
	return out
}

func TestTurnEndToEnd(t *testing.T) {
	url, _ := newStack(t, 10)
	c, first := dialCar(t, url)
	if first["type"] != "ready" {
		t.Fatalf("first message %v", first)
	}
	_ = c.WriteJSON(map[string]any{"type": "hello", "device_id": "go-test", "session_id": "s-1"})
	var hello map[string]any
	_ = c.ReadJSON(&hello)
	if hello["session_id"] != "s-1" {
		t.Fatalf("hello not honoured: %v", hello)
	}
	events, audio := turn(t, c, "t-1")
	got := strings.Join(types(events), ",")
	if got != "partial,final,action,reply_text,tts_start,turn_done" {
		t.Fatalf("event order %s", got)
	}
	for _, e := range events {
		if e["turn_id"] != "t-1" {
			t.Fatalf("event without turn_id: %v", e)
		}
	}
	if audio != 32000 {
		t.Fatalf("audio bytes %d", audio)
	}
	done := events[len(events)-1]
	if done["status"] != "ok" {
		t.Fatalf("status %v", done)
	}
	tm := done["timings"].(map[string]any)
	if tm["eos_to_action_ms"].(float64) > tm["eos_to_first_audio_ms"].(float64) {
		t.Fatalf("action must be sent before audio: %v", tm)
	}
	action := events[2]["action"].(map[string]any)
	if action["name"] != "climate.set_temperature" {
		t.Fatalf("action %v", action)
	}
}

func TestAdmissionControl(t *testing.T) {
	url, _ := newStack(t, 1)
	_, first := dialCar(t, url)
	if first["type"] != "ready" {
		t.Fatal(first)
	}
	c2, busy := dialCar(t, url)
	if busy["type"] != "busy" || busy["reason"] != "capacity" {
		t.Fatalf("expected busy, got %v", busy)
	}
	_, _, err := c2.ReadMessage()
	if ce, ok := err.(*websocket.CloseError); !ok || ce.Code != 1013 {
		t.Fatalf("expected close 1013, got %v", err)
	}
}

func TestBargeInThenNextTurn(t *testing.T) {
	url, _ := newStack(t, 10)
	c, _ := dialCar(t, url)
	_ = c.WriteJSON(map[string]any{"type": "start_turn", "turn_id": "old"})
	_ = c.WriteJSON(map[string]any{"type": "cancel"})
	events, _ := turn(t, c, "new")
	for _, e := range events {
		if e["turn_id"] == "old" {
			continue // stale events are allowed on the wire; the car filters by turn_id
		}
		if e["turn_id"] != "new" {
			t.Fatalf("unexpected event %v", e)
		}
	}
	if events[len(events)-1]["status"] != "ok" {
		t.Fatalf("next turn failed: %v", events[len(events)-1])
	}
}

func TestDrainSendsGoaway(t *testing.T) {
	url, g := newStack(t, 10)
	c, _ := dialCar(t, url)
	res := g.Drain()
	var ev map[string]any
	_ = c.SetReadDeadline(time.Now().Add(3 * time.Second))
	if err := c.ReadJSON(&ev); err != nil || ev["type"] != "goaway" {
		t.Fatalf("expected goaway, got %v %v", ev, err)
	}
	if res["drained"] != true {
		t.Fatalf("drain result %v", res)
	}
	_, busy := dialCar(t, url)
	if busy["reason"] != "draining" {
		t.Fatalf("new car during drain: %v", busy)
	}
}
