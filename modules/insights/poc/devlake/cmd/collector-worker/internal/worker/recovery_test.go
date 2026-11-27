package worker

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func TestReceiptRecoveryValidation(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	for _, scenario := range []string{"success", "empty", "reclaimed", "wrong-origin", "pending", "running", "failed", "cancelled", "expired", "wrong-job", "wrong-tenant", "wrong-batch", "missing-items", "negative-items", "too-many-items", "missing-attempt", "missing-fence", "bad-digest", "missing-receipt"} {
		test.Run(scenario, func(test *testing.T) {
			receipt := map[string]any{"batch_id": batchIdentity("job", "attempt"), "content_digest": strings.Repeat("a", 64), "items": 5}
			stored := map[string]any{"job_id": "job", "tenant_id": "tenant", "state": "succeeded", "attempt_id": "attempt", "lease_fence": 1, "receipt": receipt}
			switch scenario {
			case "empty":
				receipt["items"] = 0
			case "reclaimed":
				receipt["batch_attempt_id"] = "original"
				receipt["batch_id"] = batchIdentity("job", "original")
			case "wrong-origin":
				receipt["batch_attempt_id"] = "original"
			case "pending", "running", "failed", "cancelled", "expired":
				stored["state"], stored["receipt"] = scenario, nil
			case "wrong-job":
				stored["job_id"] = "other-job"
			case "wrong-tenant":
				stored["tenant_id"] = "other-tenant"
			case "wrong-batch":
				receipt["batch_id"] = batchIdentity("job", "other-attempt")
			case "missing-items":
				delete(receipt, "items")
			case "negative-items":
				receipt["items"] = -1
			case "too-many-items":
				receipt["items"] = 100001
			case "missing-attempt":
				delete(stored, "attempt_id")
			case "missing-fence":
				delete(stored, "lease_fence")
			case "bad-digest":
				receipt["content_digest"] = strings.Repeat("A", 64)
			case "missing-receipt":
				delete(stored, "receipt")
			}
			server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
				if request.Method != "POST" || request.URL.Path != "/internal/v1/collection-jobs/tenant/job/receipt" {
					test.Error("unexpected recovery request")
				}
				_ = json.NewEncoder(response).Encode(stored)
			}))
			defer server.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
			result, err := gateway.Recover(test.Context(), "tenant", "job", "original_claim_key")
			switch scenario {
			case "success", "empty", "reclaimed":
				if err != nil || result == nil || result.BatchID != receipt["batch_id"] || result.Items != receipt["items"] || result.ContentDigest != receipt["content_digest"] {
					test.Fatalf("receipt changed: %+v %v", result, err)
				}
			case "pending", "running":
				if err != nil || result != nil {
					test.Fatalf("active job prevented ordinary claim: %+v %v", result, err)
				}
			default:
				if err == nil || result != nil {
					test.Fatal("invalid terminal receipt accepted")
				}
			}
		})
	}
}

func TestCommittedReceiptAfterLostAcknowledgementDoesNotReopenCell(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	want := Result{BatchID: batchIdentity("job", "attempt"), ContentDigest: strings.Repeat("a", 64), Items: 2}
	committed := false
	finishes := 0
	recoveries := 0
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		switch request.URL.Path {
		case "/internal/v1/collection-jobs/tenant/job/finish":
			finishes++
			if request.Method != http.MethodPost {
				test.Error("finish was not a POST")
			}
			var body struct {
				State         string `json:"state"`
				BatchID       string `json:"batch_id"`
				ContentDigest string `json:"content_digest"`
				Items         int    `json:"items"`
			}
			if json.NewDecoder(request.Body).Decode(&body) != nil || body.State != "succeeded" ||
				body.BatchID != want.BatchID || body.ContentDigest != want.ContentDigest || body.Items != want.Items {
				test.Error("committed receipt differs from sealed result")
			}
			committed = true
			response.WriteHeader(http.StatusServiceUnavailable)
		case "/internal/v1/collection-jobs/tenant/job/receipt":
			recoveries++
			if !committed || request.Method != http.MethodPost {
				test.Error("receipt read preceded its commit")
			}
			_ = json.NewEncoder(response).Encode(map[string]any{
				"job_id": "job", "tenant_id": "tenant", "state": "succeeded",
				"attempt_id": "attempt", "lease_fence": 1, "receipt": want,
			})
		default:
			test.Errorf("replay entered another worker route: %s", request.URL.Path)
			response.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	client := server.Client()
	failed := &Gateway{URL: server.URL, Client: client, Sign: func(*http.Request, []byte) error { return nil },
		Claim: Claim{AttemptID: "attempt", Fence: 1}, JobPath: "/internal/v1/collection-jobs/tenant/job"}
	if err := failed.Finish(test.Context(), "succeeded", want); err == nil {
		test.Fatal("lost acknowledgement was accepted as a success")
	}
	for retry := 0; retry < 2; retry++ {
		restarted := &Gateway{URL: server.URL, Client: client, Sign: func(*http.Request, []byte) error { return nil }}
		result, err := Run(test.Context(), Config{TenantID: "tenant", JobID: "job", ClaimKey: "original-claim"}, restarted, nil)
		if err != nil || result != want || restarted.Claim.AttemptID != "" || len(restarted.Contexts) != 0 {
			test.Fatalf("replay did not recover the committed immutable receipt: %+v, %v", result, err)
		}
	}
	if finishes != 1 || recoveries != 2 {
		test.Fatalf("replayed sealed result was finished again: finishes=%d recoveries=%d", finishes, recoveries)
	}
}

func TestStoryRecoveryRequiresReaderBeforePublication(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	want := Result{BatchID: batchIdentity("job", "attempt"), ContentDigest: strings.Repeat("a", 64), Items: 1}
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		if request.URL.Path != "/internal/v1/collection-jobs/tenant/job/receipt" {
			test.Errorf("recovery continued without a durable reader: %s", request.URL.Path)
			response.WriteHeader(http.StatusNotFound)
			return
		}
		_ = json.NewEncoder(response).Encode(map[string]any{
			"job_id": "job", "tenant_id": "tenant", "state": "succeeded", "attempt_id": "attempt", "lease_fence": 1,
			"receipt": want, "publication_required": true, "story_history": true,
		})
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
	result, err := Run(test.Context(), Config{TenantID: "tenant", JobID: "job", ClaimKey: "original-claim"}, gateway, nil)
	if !errors.Is(err, ErrWork) || result != want || !gateway.PublicationRequired || !gateway.RecoveredClaim.StoryHistory {
		test.Fatalf("unpublished story receipt was acknowledged without a reader: %+v %v", result, err)
	}
}

func TestPickupRecoversAcknowledgmentLoss(test *testing.T) {
	if sealedBatchAttempt("job", "job", "original", "sealed") != "original" ||
		sealedBatchAttempt("job", "foreign", "original", "sealed") != "" ||
		sealedBatchAttempt("job", "job", "original", "collecting") != "" ||
		sealedBatchAttempt("job", "job", "", "sealed") != "" {
		test.Fatal("sealed generation was not limited to the original logical operation")
	}
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	want := Result{BatchID: batchIdentity("job", "original"), ContentDigest: strings.Repeat("a", 64), Items: 2, BatchAttemptID: "original"}
	var finishes, receipts int
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		switch request.URL.Path {
		case "/internal/v1/collection-jobs/tenant/job/finish":
			finishes++
			var body struct {
				AttemptID      string `json:"attempt_id"`
				Fence          int    `json:"lease_fence"`
				BatchID        string `json:"batch_id"`
				BatchAttemptID string `json:"batch_attempt_id"`
			}
			if json.NewDecoder(request.Body).Decode(&body) != nil || body.AttemptID != "successor" ||
				body.Fence != 2 || body.BatchID != want.BatchID || body.BatchAttemptID != "original" {
				test.Error("recovered batch was not finished under the new lease")
			}
			response.WriteHeader(http.StatusServiceUnavailable)
		case "/internal/v1/collection-jobs/tenant/job/receipt":
			receipts++
			_ = json.NewEncoder(response).Encode(map[string]any{
				"job_id": "job", "tenant_id": "tenant", "state": "succeeded", "attempt_id": "successor", "lease_fence": 2, "receipt": want,
			})
		default:
			test.Errorf("recovery started another generation: %s", request.URL.Path)
			response.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
		Claim: Claim{AttemptID: "successor", Fence: 2}, JobPath: "/internal/v1/collection-jobs/tenant/job"}
	if err := gateway.Finish(test.Context(), "succeeded", want); err == nil {
		test.Fatal("completion acknowledgement was not lost")
	}
	restarted := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
	for range 2 {
		got, err := Run(test.Context(), Config{TenantID: "tenant", JobID: "job", ClaimKey: "successor-claim-key"}, restarted, nil)
		if err != nil || got != want {
			test.Fatalf("restart did not recover sealed origin: %+v %v", got, err)
		}
	}
	if finishes != 1 || receipts != 2 {
		test.Fatalf("completion replayed: %d finishes and %d receipts", finishes, receipts)
	}
}

func TestGatewayCommittedReceiptRecovery(test *testing.T) {
	fixture := os.Getenv("DEVLAKE_S03_RECOVERY_FIXTURE")
	if fixture == "" {
		test.Skip("requires gateway test bridge with real Product work lifecycle")
	}
	var config struct {
		URL                 string `json:"url"`
		ClaimKey            string `json:"claim_key"`
		Claim               Claim  `json:"claim"`
		PublicationRequired bool   `json:"publication_required"`
	}
	if err := json.Unmarshal([]byte(fixture), &config); err != nil {
		test.Fatal(err)
	}
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	gateway := &Gateway{URL: config.URL, Client: http.DefaultClient, Sign: func(*http.Request, []byte) error { return nil }, Claim: config.Claim,
		JobPath: "/internal/v1/collection-jobs/" + config.Claim.TenantID + "/" + config.Claim.JobID}
	want := Result{BatchID: batchIdentity(config.Claim.JobID, config.Claim.AttemptID), ContentDigest: strings.Repeat("a", 64), Items: 5}
	if err := gateway.Finish(test.Context(), "succeeded", want); err == nil {
		test.Fatal("bridge did not lose the committed finish response")
	}
	restarted := &Gateway{URL: config.URL, Client: http.DefaultClient, Sign: func(*http.Request, []byte) error { return nil }}
	for retry := 0; retry < 2; retry++ {
		got, err := Run(test.Context(), Config{TenantID: config.Claim.TenantID, JobID: config.Claim.JobID, ClaimKey: config.ClaimKey}, restarted, nil)
		if got != want || restarted.PublicationRequired != config.PublicationRequired ||
			config.PublicationRequired && !errors.Is(err, ErrWork) || !config.PublicationRequired && err != nil {
			test.Fatalf("restart failed to recover original receipt without cell access: %+v %v", got, err)
		}
		if restarted.Claim.AttemptID != "" || len(restarted.Contexts) != 0 {
			test.Fatal("receipt recovery reopened source authority")
		}
	}
}

func TestSelectedSharedJiraWorkUsesNativeToolOnlyAfterScopeValidation(test *testing.T) {
	for _, selected := range []struct {
		provider, scope, expected string
	}{
		{"github", "42", "github"},
		{"jira", "91", "jira"},
		{"atlassian-mcp", "100:91", "jira"},
		{"sonarqube", "selected", "sonarqube"},
		{"jenkins", "selected", "jenkins"},
		{"argocd", "selected", "argocd"},
		{"gitlab", "selected", "gitlab"},
		{"pagerduty", "selected", "pagerduty"},
		{"linear", "selected", "linear"},
		{"slack", "selected", "slack"},
	} {
		tool, err := sourceTool(selected.provider, selected.scope)
		if err != nil || tool != selected.expected {
			test.Fatalf("selected provider %s lost tool identity: %v", selected.provider, err)
		}
	}
	for _, selected := range []struct{ provider, scope string }{
		{"atlassian-mcp", "91"}, {"atlassian-mcp", "100:091"}, {"atlassian-mcp", "200:0"},
		{"atlassian-mcp", "100:91:other"}, {"other-provider", "91"}, {"jira", ""},
	} {
		if tool, err := sourceTool(selected.provider, selected.scope); err == nil || tool != "" {
			test.Fatalf("unsupported provider or selected scope admitted: %s", selected.provider)
		}
	}
}

func TestGatewayAdmitRefusesDuplicateResolvedSources(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	for _, scenario := range []string{"same-handle", "same-source"} {
		test.Run(scenario, func(test *testing.T) {
			resolved := 0
			server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
				response.Header().Set("Content-Type", "application/json")
				switch request.URL.Path {
				case "/internal/v1/collection-jobs/tenant/job/claim":
					_ = json.NewEncoder(response).Encode(map[string]any{
						"job_id": "job", "tenant_id": "tenant", "attempt_id": "attempt", "lease_fence": 1,
						"page_size": 100, "page_limit": 5,
						"contexts": []any{map[string]string{"source": "first"}, map[string]string{"source": "second"}},
					})
				case "/internal/v1/connector-contexts/resolve":
					resolved++
					handle := "first"
					if scenario == "same-source" && resolved == 2 {
						handle = "second"
					}
					_ = json.NewEncoder(response).Encode(map[string]string{"handle": handle})
				case "/internal/v1/connector-contexts/first", "/internal/v1/connector-contexts/second":
					_ = json.NewEncoder(response).Encode(map[string]any{
						"context_version": 1, "tenant_id": "tenant", "project_id": "project", "cell_id": "cell",
						"attempt_id": "attempt", "lease_fence": 1, "module_generation": 1,
						"purpose": "collection", "expires_at": time.Now().Add(time.Minute).UTC().Format(time.RFC3339),
						"provider": "github", "binding_id": "binding", "binding_revision": 1,
						"source_generation": 1, "grant_id": "grant", "consumer": "collector",
						"source_selections": []any{map[string]string{
							"tenant_id": "tenant", "project_id": "project", "source_connection_id": "connection",
							"record_id": "42", "record_type": "repository", "record_revision": "revision",
						}},
					})
				default:
					test.Errorf("unexpected broker request: %s", request.URL.Path)
					http.NotFound(response, request)
				}
			}))
			defer server.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
			job, err := gateway.Admit(test.Context(), "tenant", "job", "claim-key")
			if err == nil || len(job.Sources) != 0 || resolved != 2 || gateway.Contexts != nil {
				test.Fatalf("duplicate resolved source admitted or partial contexts retained: %+v %v", job.Sources, err)
			}
		})
	}
}

func TestGatewayPageRefusesUnboundSourceBeforeBrokerRead(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	reads := 0
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		reads++
		if request.URL.Path != "/internal/v1/connector-contexts/known/page" {
			test.Errorf("unbound source reached broker: %s", request.URL.Path)
		}
		_ = json.NewEncoder(response).Encode(Page{Payload: []byte("native-page"), Complete: true})
	}))
	defer server.Close()
	source := collection.Source{Tool: "github", TenantID: "tenant", ConnectionID: "connection"}
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
		Claim: Claim{PageSize: 100}, Contexts: map[collection.Source]SourceContext{source: {Handle: "known"}}}
	for _, invalid := range []struct {
		source collection.Source
		kind   string
		page   int
		limit  int
	}{
		{collection.Source{Tool: "jira"}, "board", 1, 50},
		{source, "", 1, 50},
		{source, "repository", 0, 50},
		{source, "repository", 1, 0},
		{source, "repository", 1, 101},
	} {
		if _, err := gateway.Page(test.Context(), invalid.source, invalid.kind, invalid.page, invalid.limit); err == nil {
			test.Fatal("unbound or unbounded page reached broker")
		}
	}
	if reads != 0 {
		test.Fatal("rejected page made a broker request")
	}
	page, err := gateway.Page(test.Context(), source, "repository", 1, 50)
	if err != nil || string(page.Payload) != "native-page" || !page.Complete || reads != 1 {
		test.Fatalf("bound page did not reach broker exactly once: %+v %v", page, err)
	}
}

func TestGatewayAdmitNormalizesSelectedSharedBoard(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	for _, scenario := range []struct {
		provider, scope string
		valid           bool
	}{
		{"atlassian-mcp", "100:91", true},
		{"atlassian-mcp", "100:091", false},
		{"unreviewed-provider", "100:91", false},
	} {
		test.Run(scenario.provider+"-"+scenario.scope, func(test *testing.T) {
			resolved := 0
			server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
				response.Header().Set("Content-Type", "application/json")
				switch request.URL.Path {
				case "/internal/v1/collection-jobs/tenant/job/claim":
					_ = json.NewEncoder(response).Encode(map[string]any{
						"job_id": "job", "tenant_id": "tenant", "attempt_id": "attempt", "lease_fence": 1,
						"page_size": 100, "page_limit": 5, "contexts": []any{map[string]string{"source": "github"}, map[string]string{"source": "jira"}},
					})
				case "/internal/v1/connector-contexts/resolve":
					resolved++
					_ = json.NewEncoder(response).Encode(map[string]string{"handle": []string{"first", "second"}[resolved-1]})
				case "/internal/v1/connector-contexts/first", "/internal/v1/connector-contexts/second":
					github := request.URL.Path == "/internal/v1/connector-contexts/first"
					provider, scope := scenario.provider, scenario.scope
					recordType := "tracker"
					if github {
						provider, scope = "github", "42"
						recordType = "repository"
					}
					_ = json.NewEncoder(response).Encode(map[string]any{
						"context_version": 1, "tenant_id": "tenant", "project_id": "project", "cell_id": "cell",
						"attempt_id": "attempt", "lease_fence": 1, "module_generation": 1,
						"purpose": "collection", "expires_at": time.Now().Add(time.Minute).UTC().Format(time.RFC3339),
						"provider": provider, "binding_id": "binding", "binding_revision": 1,
						"source_generation": 1, "grant_id": "grant", "consumer": "collector",
						"source_selections": []any{map[string]string{
							"tenant_id": "tenant", "project_id": "project", "source_connection_id": "connection",
							"record_id": scope, "record_type": recordType, "record_revision": "revision",
						}},
					})
				default:
					http.NotFound(response, request)
				}
			}))
			defer server.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
			job, err := gateway.Admit(test.Context(), "tenant", "job", "claim-key")
			if scenario.valid {
				if err != nil || len(job.Sources) != 2 || job.Sources[1].Tool != "jira" ||
					job.Sources[1].Scope != "100:91" || gateway.Contexts[job.Sources[1]].Provider != "atlassian-mcp" {
					test.Fatalf("shared source not bound to native Jira tool and original provider: %v", err)
				}
			} else if err == nil || len(job.Sources) != 0 {
				test.Fatal("unreviewed provider or malformed selected scope admitted")
			}
		})
	}
}
