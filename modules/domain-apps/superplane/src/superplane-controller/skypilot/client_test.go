package skypilot

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// newTestServer creates an httptest.Server and returns both the server
// and a Client pointing at it.
func newTestServer(t *testing.T, handler http.Handler) (*httptest.Server, *Client) {
	t.Helper()
	ts := httptest.NewServer(handler)
	t.Cleanup(ts.Close)
	client := NewClient(ts.URL)
	return ts, client
}

// --- Health ---

func TestHealth_Success(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/health", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("expected GET, got %s", r.Method)
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(HealthResponse{
			Status:  "healthy",
			Version: "0.12.0",
		})
	})
	_, client := newTestServer(t, mux)

	resp, err := client.Health(context.Background())
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if resp.Status != "healthy" {
		t.Errorf("expected status=healthy, got %s", resp.Status)
	}
	if resp.Version != "0.12.0" {
		t.Errorf("expected version=0.12.0, got %s", resp.Version)
	}
}

func TestHealth_ServerError(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/health", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte("internal error"))
	})
	_, client := newTestServer(t, mux)

	_, err := client.Health(context.Background())
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	var apiErr *APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("expected *APIError, got %T: %v", err, err)
	}
	if apiErr.StatusCode != 500 {
		t.Errorf("expected status 500, got %d", apiErr.StatusCode)
	}
}

// --- Launch ---

func TestLaunch_Success(t *testing.T) {
	requestID := "12345678-1234-1234-1234-123456789abc"
	mux := http.NewServeMux()
	mux.HandleFunc("/launch", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("expected POST, got %s", r.Method)
		}
		if ct := r.Header.Get("Content-Type"); ct != "application/json" {
			t.Errorf("expected Content-Type application/json, got %s", ct)
		}

		var req LaunchRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Fatalf("decode request: %v", err)
		}
		if req.ClusterName != "test-cluster" {
			t.Errorf("expected cluster_name=test-cluster, got %s", req.ClusterName)
		}

		w.Header().Set("X-Skypilot-Request-ID", requestID)
		_ = json.NewEncoder(w).Encode(nil)
	})
	_, client := newTestServer(t, mux)

	idle := 120
	reqID, err := client.Launch(context.Background(), LaunchRequest{
		ClusterName:           "test-cluster",
		IdleMinutesToAutostop: &idle,
		Envs:                  map[string]string{"FOO": "bar"},
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if reqID != requestID {
		t.Errorf("expected request_id=%s, got %s", requestID, reqID)
	}
}

// --- Status ---

func TestStatus_RefusesUntrustedResultWithoutSubmittingRequest(t *testing.T) {
	mux := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("legacy status call must not schedule an untracked request")
	})
	_, client := newTestServer(t, mux)
	if clusters, err := client.Status(context.Background(), "my-cluster"); err == nil || clusters != nil {
		t.Fatalf("obsolete synchronous status must refuse: clusters=%v err=%v", clusters, err)
	}
}

// --- Down ---

func TestDown_Success(t *testing.T) {
	requestID := "abcdefab-1234-1234-1234-123456789abc"
	mux := http.NewServeMux()
	mux.HandleFunc("/down", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("expected POST, got %s", r.Method)
		}

		var req DownRequest
		_ = json.NewDecoder(r.Body).Decode(&req)
		if req.ClusterName != "doomed-cluster" {
			t.Errorf("unexpected cluster name: %v", req.ClusterName)
		}
		if !req.Purge {
			t.Error("expected purge=true")
		}

		w.Header().Set("X-Skypilot-Request-ID", requestID)
		_ = json.NewEncoder(w).Encode(nil)
	})
	_, client := newTestServer(t, mux)

	reqID, err := client.Down(context.Background(), []string{"doomed-cluster"}, true)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if reqID != requestID {
		t.Errorf("expected request_id=%s, got %s", requestID, reqID)
	}
}

func TestAsyncHandlesRejectAbsentAndMalformedIDs(t *testing.T) {
	for _, header := range []string{"", "12345678", "12345678-1234-1234-1234-123456789abz"} {
		t.Run(header, func(t *testing.T) {
			mux := http.NewServeMux()
			mux.HandleFunc("/launch", func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("X-Skypilot-Request-ID", header)
				_ = json.NewEncoder(w).Encode(map[string]string{"request_id": "12345678-1234-1234-1234-123456789abc"})
			})
			_, client := newTestServer(t, mux)
			if _, err := client.Launch(context.Background(), LaunchRequest{}); err == nil {
				t.Fatal("must reject ambiguous handle without retrying the launch")
			}
		})
	}
}

func TestRequestStatusExactIdentityAndFailure(t *testing.T) {
	requestID := "12345678-1234-1234-1234-123456789abc"
	for _, fixture := range []struct {
		name   string
		ids    []string
		status string
		valid  bool
	}{
		{"waiting", []string{requestID}, "WAITING", true},
		{"failed", []string{requestID}, "FAILED", true},
		{"collision", []string{requestID, "12345678-1234-1234-1234-123456789abd"}, "SUCCEEDED", false},
		{"prefix", []string{"12345678-1234-1234-1234-123456789abd"}, "SUCCEEDED", false},
		{"invalid status", []string{requestID}, "UNKNOWN", false},
	} {
		t.Run(fixture.name, func(t *testing.T) {
			mux := http.NewServeMux()
			mux.HandleFunc("/api/status", func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Query().Get("request_ids") != requestID || r.URL.Query().Get("all_status") != "true" {
					t.Errorf("unexpected status query: %s", r.URL.RawQuery)
				}
				var results []map[string]string
				for _, id := range fixture.ids {
					results = append(results, map[string]string{"request_id": id, "status": fixture.status})
				}
				_ = json.NewEncoder(w).Encode(results)
			})
			_, client := newTestServer(t, mux)
			status, err := client.RequestStatus(context.Background(), requestID)
			if (err == nil) != fixture.valid || (fixture.valid && status != fixture.status) {
				t.Fatalf("status=%q error=%v", status, err)
			}
		})
	}
}

func TestRequestStatusRejectsMalformedIDWithoutNetwork(t *testing.T) {
	_, client := newTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("malformed ID reached API")
	}))
	if _, err := client.RequestStatus(context.Background(), "12345678"); err == nil {
		t.Fatal("expected invalid handle refusal")
	}
}

// --- EnabledClouds ---

func TestEnabledClouds_Success(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/enabled_clouds", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("expected GET, got %s", r.Method)
		}

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(EnabledCloudsResponse{
			EnabledClouds: []CloudInfo{
				{Name: "aws", Enabled: true},
				{Name: "gcp", Enabled: false},
				{Name: "nebius", Enabled: true},
			},
		})
	})
	_, client := newTestServer(t, mux)

	clouds, err := client.EnabledClouds(context.Background())
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(clouds) != 3 {
		t.Fatalf("expected 3 clouds, got %d", len(clouds))
	}
	if clouds[0].Name != "aws" || !clouds[0].Enabled {
		t.Errorf("expected aws enabled, got %+v", clouds[0])
	}
}

// --- StreamProgress ---

func TestStreamProgress_Success(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/stream", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("expected GET, got %s", r.Method)
		}
		reqID := r.URL.Query().Get("request_id")
		if reqID != "req-abc-123" {
			t.Errorf("expected request_id=req-abc-123, got %s", reqID)
		}

		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-cache")
		flusher, ok := w.(http.Flusher)
		if !ok {
			t.Fatal("expected Flusher")
		}

		events := []string{
			"id: 1\nevent: message\ndata: Launching cluster...\n\n",
			"id: 2\nevent: message\ndata: Provisioning resources...\n\n",
			"id: 3\nevent: complete\ndata: Cluster is ready\n\n",
		}
		for _, e := range events {
			fmt.Fprint(w, e)
			flusher.Flush()
		}
	})
	_, client := newTestServer(t, mux)

	eventCh, errCh := client.StreamProgress(context.Background(), "req-abc-123")

	var events []StreamEvent
	for ev := range eventCh {
		events = append(events, ev)
	}

	// Check for errors
	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
	default:
	}

	if len(events) != 3 {
		t.Fatalf("expected 3 events, got %d", len(events))
	}
	if events[0].Data != "Launching cluster..." {
		t.Errorf("event 0 data = %q, want %q", events[0].Data, "Launching cluster...")
	}
	if events[0].Event != "message" {
		t.Errorf("event 0 type = %q, want %q", events[0].Event, "message")
	}
	if events[2].Event != "complete" {
		t.Errorf("event 2 type = %q, want %q", events[2].Event, "complete")
	}
	if !events[2].IsTerminal {
		t.Error("expected last event to be terminal")
	}
	if events[0].IsTerminal {
		t.Error("expected first event to NOT be terminal")
	}
}

func TestStreamProgress_ContextCancellation(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/stream", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		flusher, ok := w.(http.Flusher)
		if !ok {
			return
		}
		// Send one event, then wait forever (simulating a slow stream)
		fmt.Fprint(w, "event: message\ndata: Starting...\n\n")
		flusher.Flush()

		// Block until client disconnects
		<-r.Context().Done()
	})
	_, client := newTestServer(t, mux)

	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	eventCh, errCh := client.StreamProgress(ctx, "req-timeout")

	var events []StreamEvent
	for ev := range eventCh {
		events = append(events, ev)
	}

	// Should have received at least the first event
	if len(events) < 1 {
		t.Error("expected at least 1 event before cancellation")
	}

	// Error channel should have context error
	select {
	case err := <-errCh:
		if err != nil && !strings.Contains(err.Error(), "context") {
			t.Errorf("expected context error, got: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Error("timed out waiting for error")
	}
}

func TestStreamProgress_ServerError(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/stream", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte("request not found"))
	})
	_, client := newTestServer(t, mux)

	eventCh, errCh := client.StreamProgress(context.Background(), "bad-id")

	// Drain event channel (should be empty)
	for range eventCh {
		t.Error("unexpected event")
	}

	err := <-errCh
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	if !strings.Contains(err.Error(), "404") {
		t.Errorf("expected 404 in error, got: %v", err)
	}
}

func TestStreamProgress_MultilineData(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/stream", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		flusher, _ := w.(http.Flusher)
		// SSE spec: multiple data lines get joined with newlines
		fmt.Fprint(w, "event: message\ndata: line1\ndata: line2\n\nevent: complete\ndata: done\n\n")
		flusher.Flush()
	})
	_, client := newTestServer(t, mux)

	eventCh, _ := client.StreamProgress(context.Background(), "multi")
	var events []StreamEvent
	for ev := range eventCh {
		events = append(events, ev)
	}

	if len(events) < 1 {
		t.Fatal("expected at least 1 event")
	}
	if events[0].Data != "line1\nline2" {
		t.Errorf("expected multiline data, got %q", events[0].Data)
	}
}

// --- Context Cancellation for non-streaming ---

func TestHealth_ContextCancelled(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/health", func(w http.ResponseWriter, r *http.Request) {
		// Simulate slow response — block until client disconnects.
		<-r.Context().Done()
	})
	_, client := newTestServer(t, mux)

	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()

	_, err := client.Health(ctx)
	if err == nil {
		t.Fatal("expected error due to context cancellation")
	}
}

// --- APIError ---

func TestAPIError_Error(t *testing.T) {
	e := &APIError{StatusCode: 422, Body: `{"detail":"invalid"}`}
	got := e.Error()
	if !strings.Contains(got, "422") || !strings.Contains(got, "invalid") {
		t.Errorf("unexpected error message: %s", got)
	}
}

// --- NewClient options ---

func TestNewClient_Defaults(t *testing.T) {
	c := NewClient("http://localhost:1234/")
	// Trailing slash should be trimmed
	if c.baseURL != "http://localhost:1234" {
		t.Errorf("expected trimmed URL, got %s", c.baseURL)
	}
	if c.httpClient.Timeout != 30*time.Second {
		t.Errorf("expected 30s timeout, got %s", c.httpClient.Timeout)
	}
}

func TestNewClient_WithTimeout(t *testing.T) {
	c := NewClient("http://localhost:1234", WithTimeout(60*time.Second))
	if c.httpClient.Timeout != 60*time.Second {
		t.Errorf("expected 60s timeout, got %s", c.httpClient.Timeout)
	}
}
