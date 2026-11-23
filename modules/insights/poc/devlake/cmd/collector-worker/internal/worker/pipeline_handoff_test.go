package worker

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func TestSealedPublicationHandoffRejectsCollectionOnlyAndRevokedContexts(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	receipt := Result{BatchID: batchIdentity("job", "attempt"), ContentDigest: strings.Repeat("a", 64), Items: 0}
	purpose, revoked := "export", false
	contextAttempt := "attempt"
	publication, acknowledged := 0, 0
	var destination string
	server := httptest.NewTLSServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		response.Header().Set("Content-Type", "application/json")
		var result any
		switch request.URL.Path {
		case "/internal/v1/collection-jobs/tenant/job/export":
			result = map[string]any{"receipt": receipt, "cell_id": "cell", "publication_token": strings.Repeat("t", 43),
				"publication_url": destination, "contexts": []any{
					map[string]string{"provider": "gitlab", "operation_id": "export-child-gitlab", "attempt_id": "attempt"},
					map[string]string{"provider": "jenkins", "operation_id": "export-child-jenkins", "attempt_id": "attempt"}}}
		case "/internal/v1/connector-contexts/resolve":
			var selection map[string]string
			if json.NewDecoder(request.Body).Decode(&selection) != nil {
				test.Error("invalid context selection")
			}
			result = map[string]string{"handle": selection["provider"]}
		case "/internal/v1/connector-contexts/gitlab", "/internal/v1/connector-contexts/jenkins":
			if revoked {
				response.WriteHeader(http.StatusForbidden)
				return
			}
			provider := strings.TrimPrefix(request.URL.Path, "/internal/v1/connector-contexts/")
			result = map[string]any{"context_version": 1, "tenant_id": "tenant", "project_id": "project", "cell_id": "cell",
				"grant_id": "export-" + provider, "operation_id": "export-child-" + provider, "attempt_id": contextAttempt, "purpose": purpose,
				"audience": "shared", "binding_id": "binding-" + provider, "binding_revision": 1, "source_generation": 2,
				"provider": provider, "consumer": "worker", "lease_fence": 1, "module_generation": 1, "routing_revision": 1,
				"policy_revision": 1, "policy_envelope": map[string]string{"visibility": "shared"}, "expires_at": time.Now().Add(5 * time.Minute),
				"source_selections": []any{map[string]string{"tenant_id": "tenant", "project_id": "project", "source_connection_id": "connection-" + provider,
					"record_id": "scope-" + provider, "record_type": map[string]string{"gitlab": "repository", "jenkins": "ci_job"}[provider], "record_revision": "rev"}}}
		case "/internal/v1/pipelines/publish":
			if request.Header.Get("Authorization") != "Bearer "+strings.Repeat("t", 43) || request.URL.Query().Get("tenant_id") != "tenant" || request.URL.Query().Get("job_id") != "job" {
				test.Error("publisher did not receive scoped handoff")
			}
			var body struct {
				Generation int64                             `json:"generation"`
				Pages      []collection.AuthorizedExportPage `json:"pages"`
			}
			if json.NewDecoder(request.Body).Decode(&body) != nil || body.Generation != 2 || len(body.Pages) != 1 {
				test.Error("bounded export was not forwarded")
			}
			publication++
			result = map[string]string{"dataset_version": strings.Repeat("b", 64)}
		case "/internal/v1/collection-jobs/tenant/job/published":
			var body struct {
				AttemptID string `json:"attempt_id"`
				Fence     int    `json:"lease_fence"`
				Version   string `json:"dataset_version"`
			}
			if json.NewDecoder(request.Body).Decode(&body) != nil || body.AttemptID != "attempt" || body.Fence != 1 || body.Version != strings.Repeat("b", 64) {
				test.Error("pointer acknowledgement lost its fence")
			}
			acknowledged++
			result = map[string]string{"dataset_version": body.Version}
		default:
			test.Errorf("unexpected callback: %s", request.URL.Path)
			response.WriteHeader(http.StatusNotFound)
			return
		}
		_ = json.NewEncoder(response).Encode(result)
	}))
	defer server.Close()
	destination = server.URL + "/internal/v1/pipelines/publish"
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
		JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{TenantID: "tenant", JobID: "job", AttemptID: "attempt", Fence: 1}}
	if _, _, err := gateway.Export(context.Background(), receipt); err != nil {
		test.Fatal(err)
	}
	for source := range gateway.Contexts {
		if _, err := gateway.CurrentSource(context.Background(), source); err != nil {
			test.Fatal(err)
		}
	}
	if err := gateway.Publish(context.Background(), destination, strings.Repeat("t", 43), 2, []collection.AuthorizedExportPage{{Page: collection.ExportPage{Complete: true}}}); err != nil {
		test.Fatal(err)
	}
	if publication != 1 || acknowledged != 1 {
		test.Fatal("publication did not reach receiver and acknowledgement")
	}
	gateway.Claim.StoryHistory = true
	if err := gateway.Publish(context.Background(), destination, strings.Repeat("t", 43), 2, nil); err == nil {
		test.Fatal("story handoff reached pipeline endpoint")
	}
	if _, _, err := gateway.Export(context.Background(), receipt); err == nil {
		test.Fatal("story export accepted pipeline endpoint")
	}
	if publication != 1 {
		test.Fatal("story export reached pipeline publisher")
	}
	gateway.Claim.StoryHistory = false
	contextAttempt = "foreign-attempt"
	if _, _, err := gateway.Export(context.Background(), receipt); err == nil {
		test.Fatal("context from another continuation authorized export")
	}
	contextAttempt = "attempt"
	purpose = "collection"
	if _, _, err := gateway.Export(context.Background(), receipt); err == nil {
		test.Fatal("collection-only context authorized export")
	}
	purpose = "export"
	revoked = true
	if _, _, err := gateway.Export(context.Background(), receipt); err == nil {
		test.Fatal("revoked export context authorized publication")
	}
	if publication != 1 {
		test.Fatal("denied export reached publication")
	}
}
