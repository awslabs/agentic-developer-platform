package worker

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func TestLeaseRenewsDuringProcessingAndStopsBeforeFinish(t *testing.T) {
	var calls atomic.Int32
	renewed := make(chan struct{})
	ctx, stop, cleanup := keepLease(context.Background(), time.Millisecond, func(context.Context) error {
		if calls.Add(1) == 3 {
			close(renewed)
		}
		return nil
	})
	defer cleanup()
	select {
	case <-renewed:
	case <-time.After(time.Second):
		t.Fatal("local processing did not retain its lease")
	}
	if err := stop(); err != nil || ctx.Err() != nil {
		t.Fatalf("successful stop must leave context usable for Finish: %v", err)
	}
	before := calls.Load()
	time.Sleep(5 * time.Millisecond)
	if calls.Load() != before {
		t.Fatal("renewal continued after stop")
	}
	if err := stop(); err != nil {
		t.Fatal(err)
	}
}

func TestLeaseLossCancelsProcessing(t *testing.T) {
	denied := errors.New("lease rejected")
	ctx, stop, cleanup := keepLease(context.Background(), time.Millisecond, func(context.Context) error { return denied })
	defer cleanup()
	select {
	case <-ctx.Done():
	case <-time.After(time.Second):
		t.Fatal("lease loss did not cancel processing")
	}
	if err := stop(); !errors.Is(err, denied) {
		t.Fatalf("lease loss must prevent Finish/publication: %v", err)
	}
}

func TestLeaseStopCancelsAndJoinsInflightRenewal(t *testing.T) {
	started, ended := make(chan struct{}), make(chan struct{})
	ctx, stop, cleanup := keepLease(context.Background(), time.Millisecond, func(ctx context.Context) error {
		close(started)
		<-ctx.Done()
		close(ended)
		return ctx.Err()
	})
	defer cleanup()
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("renewal did not start")
	}
	if err := stop(); err != nil || ctx.Err() != nil {
		t.Fatalf("intentional stop was treated as lost authority: %v", err)
	}
	select {
	case <-ended:
	default:
		t.Fatal("stop did not join renewal")
	}
}

func TestLeaseParentCancellationStopsProcessing(t *testing.T) {
	parent, cancel := context.WithCancel(context.Background())
	ctx, stop, cleanup := keepLease(parent, time.Hour, func(context.Context) error {
		t.Error("unexpected renewal")
		return nil
	})
	defer cleanup()
	cancel()
	if err := stop(); !errors.Is(err, context.Canceled) || ctx.Err() == nil {
		t.Fatalf("parent cancellation lost: %v", err)
	}
}

func TestLeaseRenewalWaitsForProviderRead(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	reading, release, renewed := make(chan struct{}), make(chan struct{}), make(chan struct{}, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/job/renew" {
			select {
			case renewed <- struct{}{}:
			default:
			}
			_, _ = w.Write([]byte(`{}`))
			return
		}
		close(reading)
		<-release
		_ = json.NewEncoder(w).Encode(map[string]any{"payload": []byte(`[]`), "complete": true, "private": true})
	}))
	defer server.Close()
	source := collection.Source{Tool: "gitlab"}
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
		Claim: Claim{PageSize: 10}, Contexts: map[collection.Source]SourceContext{source: {Handle: "source"}}}
	pageDone := make(chan error, 1)
	go func() {
		_, err := gateway.Page(context.Background(), source, "pipeline", 1, 10)
		pageDone <- err
	}()
	<-reading
	_, stop, cleanup := keepLease(context.Background(), time.Millisecond, func(ctx context.Context) error {
		return gateway.renewLease(ctx, "/job/renew", map[string]any{})
	})
	defer cleanup()
	time.Sleep(10 * time.Millisecond)
	select {
	case <-renewed:
		t.Error("renewal changed context during provider read")
	default:
	}
	close(release)
	if err := <-pageDone; err != nil {
		t.Fatal(err)
	}
	select {
	case <-renewed:
	case <-time.After(time.Second):
		t.Fatal("renewal did not resume after provider read")
	}
	if err := stop(); err != nil {
		t.Fatal(err)
	}
}
