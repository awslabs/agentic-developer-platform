package worker

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func TestPickupBoundsCellAndIdleResponse(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	requests := 0
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		requests++
		if request.URL.Path != "/internal/v1/collection-jobs/pickup" || request.Method != http.MethodPost {
			test.Error("pickup entered an unexpected route")
		}
		var body map[string]string
		if json.NewDecoder(request.Body).Decode(&body) != nil || len(body) != 1 || body["cell_id"] != "registered-cell" {
			test.Error("pickup sent unbounded work selection")
		}
		if requests == 1 {
			_, _ = response.Write([]byte(`{"job":null}`))
		} else {
			_, _ = response.Write([]byte(`{"job":{"job_id":"stored-job","tenant_id":"stored-tenant"}}`))
		}
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
	if _, err := gateway.Pickup(test.Context(), ""); err == nil || requests != 0 {
		test.Fatal("empty cell identifier reached Gateway")
	}
	if job, err := gateway.Pickup(test.Context(), "registered-cell"); err != nil || job != nil {
		test.Fatalf("idle pickup returned work: %+v %v", job, err)
	}
	if job, err := gateway.Pickup(test.Context(), "registered-cell"); err != nil || job == nil || job.JobID != "stored-job" || job.TenantID != "stored-tenant" {
		test.Fatalf("pickup did not preserve stored identifiers: %+v %v", job, err)
	}
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "false")
	if _, err := gateway.Pickup(test.Context(), "registered-cell"); err == nil || requests != 2 {
		test.Fatal("disabled pickup reached Gateway")
	}
}

type deniedGeneration struct{ reads int }

func (generation *deniedGeneration) CurrentGeneration(context.Context, string) (int64, string, error) {
	generation.reads++
	return 1, "collecting", nil
}

func TestRevokedCollectionNeverReadsProvider(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	renewals, pages := 0, 0
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		if request.URL.Path == "/internal/v1/collection-jobs/tenant/job/renew" {
			renewals++
			response.WriteHeader(http.StatusConflict)
			return
		}
		pages++
		response.WriteHeader(http.StatusInternalServerError)
	}))
	defer server.Close()
	source := collection.Source{Tool: "gitlab", TenantID: "tenant", CellID: "cell"}
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
		JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt", Fence: 1},
		Contexts: map[collection.Source]SourceContext{source: {Handle: "handle"}}}
	generation := &deniedGeneration{}
	_, err := collection.FetchFencedPage(test.Context(), source, 1, gateway, generation,
		func(context.Context) (collection.NativePage, error) {
			pages++
			return collection.NativePage{Complete: true}, nil
		})
	if !errors.Is(err, collection.ErrUnauthorized) || renewals != 1 || pages != 0 || generation.reads != 0 {
		test.Fatalf("revocation crossed source boundary: %v, renewals=%d pages=%d generation reads=%d", err, renewals, pages, generation.reads)
	}
}
