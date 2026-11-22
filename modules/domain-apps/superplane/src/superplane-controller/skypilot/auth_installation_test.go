package skypilot

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestServiceTokenIsAttachedAndNeverFollowsRedirect(t *testing.T) {
	leaked := false
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { leaked = true }))
	defer other.Close()
	first := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer private-service-token" {
			t.Error("service token absent")
		}
		http.Redirect(w, r, other.URL, http.StatusTemporaryRedirect)
	}))
	defer first.Close()
	client := NewClient(first.URL, WithServiceToken("private-service-token"))
	if _, err := client.Health(context.Background()); err == nil {
		t.Error("redirect treated as health")
	}
	if leaked {
		t.Fatal("service credential followed redirect")
	}
}

func TestRequestStatusUsesServiceTokenAndRefusesDenials(t *testing.T) {
	requestID := "12345678-1234-1234-1234-123456789abc"
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer private-service-token" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_ = json.NewEncoder(w).Encode([]map[string]string{{"request_id": requestID, "status": "FAILED"}})
	}))
	defer server.Close()
	for _, token := range []string{"", "wrong-token", "private-service-token"} {
		client := NewClient(server.URL, WithServiceToken(token))
		status, err := client.RequestStatus(context.Background(), requestID)
		if token == "private-service-token" {
			if err != nil || status != "FAILED" {
				t.Fatalf("status=%q error=%v", status, err)
			}
		} else if err == nil || status != "" {
			t.Fatalf("missing/wrong token accepted: status=%q error=%v", status, err)
		}
	}
}

func TestStreamProgressAuthenticatesAndRejectsNonEventResponse(t *testing.T) {
	requestID := "12345678-1234-1234-1234-123456789abc"
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer private-service-token" {
			t.Error("stream request did not authenticate")
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte("null"))
	}))
	defer server.Close()
	client := NewClient(server.URL, WithServiceToken("private-service-token"))
	events, errors := client.StreamProgress(context.Background(), requestID)
	for range events {
		t.Fatal("JSON response must not be interpreted as an SSE success")
	}
	if err := <-errors; err == nil || !strings.Contains(err.Error(), "unsupported") {
		t.Fatalf("expected explicit format refusal, got %v", err)
	}
}
