package worker

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/celldb"
)

func TestConcurrentPollersDoNotShareActiveClaim(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	directory := test.TempDir()
	config := Config{CellID: "cell", Cells: []Cell{{ID: "cell"}},
		SchemaPath: filepath.Join(directory, "schema.json"), BuildManifestPath: filepath.Join(directory, "build.json")}
	schema := []byte(`{"schema_version":2,"staging":{"status":"ready"}}`)
	digest := sha256.Sum256(schema)
	build, err := json.Marshal(map[string]string{"component": "worker", "schema_sha256": hex.EncodeToString(digest[:])})
	if err != nil {
		test.Fatal(err)
	}
	for path, contents := range map[string][]byte{config.SchemaPath: schema, config.BuildManifestPath: build} {
		if err := os.WriteFile(path, contents, 0600); err != nil {
			test.Fatal(err)
		}
	}
	var pickups atomic.Int32
	ready := make(chan struct{})
	var mutex sync.Mutex
	var activeKey string
	var admitted, rejected int
	ctx, cancel := context.WithTimeout(test.Context(), 5*time.Second)
	defer cancel()
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		switch request.URL.Path {
		case "/internal/v1/collection-jobs/pickup":
			pickup := pickups.Add(1)
			if pickup > 2 {
				_, _ = response.Write([]byte(`{"job":null}`))
				return
			}
			if pickup == 2 {
				close(ready)
			}
			select {
			case <-ready:
			case <-ctx.Done():
				return
			}
			_, _ = response.Write([]byte(`{"job":{"job_id":"job","tenant_id":"tenant"}}`))
		case "/internal/v1/collection-jobs/tenant/job/receipt":
			_, _ = response.Write([]byte(`{"job_id":"job","tenant_id":"tenant","state":"pending","receipt":null}`))
		case "/internal/v1/collection-jobs/tenant/job/claim":
			var body struct {
				ClaimKey string `json:"claim_key"`
			}
			if json.NewDecoder(request.Body).Decode(&body) != nil || len(body.ClaimKey) != 64 {
				test.Error("claim identity is missing or malformed")
			}
			mutex.Lock()
			defer mutex.Unlock()
			defer func() {
				if admitted+rejected == 2 {
					cancel()
				}
			}()
			if activeKey == "" {
				activeKey = body.ClaimKey
			}
			if activeKey != body.ClaimKey {
				rejected++
				response.WriteHeader(http.StatusConflict)
				return
			}
			admitted++
			_, _ = response.Write([]byte(`{}`))
		default:
			test.Errorf("competing poller reached work route: %s", request.URL.Path)
			response.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	open := func(celldb.Config) (*sql.DB, error) {
		test.Error("unadmitted poller opened a database")
		return nil, ErrWork
	}
	finished := make(chan error, 2)
	for range 2 {
		go func() {
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
			finished <- Poll(ctx, config, gateway, open, time.Millisecond)
		}()
	}
	for range 2 {
		if err := <-finished; err != nil {
			test.Fatalf("poller did not wait through a rejected claim until cancellation: %v", err)
		}
	}
	mutex.Lock()
	defer mutex.Unlock()
	if admitted != 1 || rejected != 1 {
		test.Fatalf("independent pollers shared a claim: admitted=%d rejected=%d", admitted, rejected)
	}
}

func TestPollRunsStoredWorkAndDoesNotOpenCellWhileIdle(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	var pickups, receipts, unexpected atomic.Int32
	var claimKey string
	ctx, cancel := context.WithTimeout(test.Context(), 5*time.Second)
	defer cancel()
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		switch request.URL.Path {
		case "/internal/v1/collection-jobs/pickup":
			if pickups.Add(1) <= 2 {
				_, _ = response.Write([]byte(`{"job":{"job_id":"job","tenant_id":"tenant"}}`))
			} else {
				_, _ = response.Write([]byte(`{"job":null}`))
				if pickups.Load() == 4 {
					cancel()
				}
			}
		case "/internal/v1/collection-jobs/tenant/job/receipt":
			receipts.Add(1)
			var body struct {
				ClaimKey string `json:"claim_key"`
			}
			if json.NewDecoder(request.Body).Decode(&body) != nil || len(body.ClaimKey) != 64 {
				test.Error("pickup did not derive stable claim identity")
			}
			if claimKey != "" && claimKey != body.ClaimKey {
				test.Error("one poller changed claim identity while retrying the same job")
			}
			claimKey = body.ClaimKey
			_ = json.NewEncoder(response).Encode(map[string]any{
				"job_id": "job", "tenant_id": "tenant", "state": "succeeded", "attempt_id": "attempt", "lease_fence": 1,
				"receipt": map[string]any{"batch_id": batchIdentity("job", "attempt"), "content_digest": strings.Repeat("a", 64), "items": 0},
			})
		default:
			unexpected.Add(1)
			response.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
	config := Config{CellID: "cell", Cells: []Cell{{ID: "cell"}}}
	open := func(celldb.Config) (*sql.DB, error) {
		test.Fatal("idle or recovered collection opened a database")
		return nil, ErrWork
	}
	if err := Poll(ctx, config, gateway, open, time.Millisecond); err != nil {
		test.Fatal(err)
	}
	if pickups.Load() != 4 || receipts.Load() != 2 || unexpected.Load() != 0 {
		test.Fatalf("unexpected pickup/receipt/provider requests: %d/%d/%d", pickups.Load(), receipts.Load(), unexpected.Load())
	}
	config.Cells[0].ID = "foreign"
	if err := Poll(test.Context(), config, gateway, open, time.Millisecond); err == nil {
		test.Fatal("foreign cell was allowed to poll")
	}
	config.Cells[0].ID = "cell"
	config.JobID = "per-job-override"
	if err := Poll(test.Context(), config, gateway, open, time.Millisecond); err == nil {
		test.Fatal("per-job configuration was allowed in automatic mode")
	}
}

func TestDisabledPickupWaitsWithoutProviderReads(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "false")
	var requests atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		count := requests.Add(1)
		if request.URL.Path != "/internal/v1/collection-jobs/pickup" {
			test.Errorf("disabled worker entered provider route: %s", request.URL.Path)
		}
		if count == 1 {
			response.WriteHeader(http.StatusServiceUnavailable)
			_, _ = response.Write([]byte(`{"detail":{"code":"feature_disabled"}}`))
		} else {
			_, _ = response.Write([]byte(`{"job":null}`))
		}
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
	config := Config{CellID: "cell", Cells: []Cell{{ID: "cell"}}}
	open := func(celldb.Config) (*sql.DB, error) {
		test.Fatal("disabled or idle pickup opened the cell")
		return nil, ErrWork
	}
	ctx, cancel := context.WithTimeout(test.Context(), 10*time.Millisecond)
	defer cancel()
	if err := Poll(ctx, config, gateway, open, time.Millisecond); err != nil || requests.Load() != 0 {
		test.Fatalf("locally disabled pickup used gateway: %v, %d requests", err, requests.Load())
	}
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	ctx, cancel = context.WithTimeout(test.Context(), 30*time.Millisecond)
	defer cancel()
	if err := Poll(ctx, config, gateway, open, time.Millisecond); err != nil || requests.Load() < 2 {
		test.Fatalf("remote disable did not wait for re-enable: %v, %d requests", err, requests.Load())
	}
}

func TestPollContinuesAfterRejectedJob(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	ctx, cancel := context.WithTimeout(test.Context(), time.Second)
	defer cancel()
	pickups := 0
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		if request.URL.Path == "/internal/v1/collection-jobs/pickup" {
			pickups++
			if pickups == 1 {
				_, _ = response.Write([]byte(`{"job":{"job_id":"expired","tenant_id":"tenant"}}`))
			} else {
				_, _ = response.Write([]byte(`{"job":null}`))
				cancel()
			}
		} else {
			response.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
	config := Config{CellID: "cell", Cells: []Cell{{ID: "cell"}}}
	open := func(celldb.Config) (*sql.DB, error) {
		test.Fatal("rejected job opened a database")
		return nil, ErrWork
	}
	if err := Poll(ctx, config, gateway, open, time.Millisecond); err != nil || pickups != 2 {
		test.Fatalf("one rejected job stopped ongoing pickup: %v, pickups=%d", err, pickups)
	}
}
