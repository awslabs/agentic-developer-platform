package worker

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestGatewayAdmitBoundsExpandedContextClaims(t *testing.T) {
	for _, scenario := range []struct {
		name           string
		providers      []string
		foreign        bool
		stale          bool
		wrongKind      bool
		valid          bool
		feed           string
		feedGeneration int64
		refresh        bool
	}{
		{name: "native pair", providers: []string{"github", "jira"}, valid: true},
		{name: "nine distinct grants", providers: []string{"github", "jira", "sonarqube", "jenkins", "argocd", "gitlab", "pagerduty", "linear", "slack"}, valid: true},
		{name: "duplicate grant context", providers: []string{"github", "github"}},
		{name: "foreign tenant", providers: []string{"github", "jira"}, foreign: true},
		{name: "stale source generation", providers: []string{"github", "jira"}, stale: true},
		{name: "wrong native kind", providers: []string{"github", "jira"}, wrongKind: true},
		{name: "unsupported provider", providers: []string{"github", "unknown"}},
		{name: "too many contexts", providers: []string{"github", "jira", "sonarqube", "jenkins", "argocd", "gitlab", "pagerduty", "linear", "slack", "github"}},
		{name: "versioned story", providers: []string{"github"}, valid: true, feed: "repository.story_history.v1", feedGeneration: 1, refresh: true},
		{name: "versioned deployments", providers: []string{"github"}, valid: true, feed: "repository.deployments.v1", feedGeneration: 1, refresh: true},
		{name: "wrong generation", providers: []string{"github"}, feed: "repository.story_history.v1", feedGeneration: 2, refresh: true},
		{name: "wrong feed", providers: []string{"github"}, feed: "backlog.issue_snapshot.v1", feedGeneration: 1, refresh: true},
		{name: "non-refresh feed", providers: []string{"github"}, feed: "repository.story_history.v1", feedGeneration: 1},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
			t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
			requested := make([]json.RawMessage, 0, len(scenario.providers))
			for _, provider := range scenario.providers {
				requested = append(requested, json.RawMessage(`{"provider":"`+provider+`"}`))
			}
			if scenario.name == "too many contexts" {
				for len(requested) <= 20 {
					requested = append(requested, json.RawMessage(`{"provider":"github"}`))
				}
			}
			resolved, pages := 0, 0
			server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
				response.Header().Set("Content-Type", "application/json")
				switch {
				case strings.HasSuffix(request.URL.Path, "/claim"):
					_ = json.NewEncoder(response).Encode(Claim{JobID: "job", TenantID: "tenant", AttemptID: "attempt", Fence: 1,
						Contexts: requested, SourceRefresh: scenario.refresh, StoryHistory: scenario.feed == "repository.story_history.v1",
						FeedMode: scenario.feed, FeedGeneration: scenario.feedGeneration})
				case strings.HasSuffix(request.URL.Path, "/resolve"):
					resolved++
					var body struct {
						Provider string `json:"provider"`
					}
					_ = json.NewDecoder(request.Body).Decode(&body)
					_ = json.NewEncoder(response).Encode(map[string]string{"handle": body.Provider})
				case strings.HasPrefix(request.URL.Path, "/internal/v1/connector-contexts/") && !strings.HasSuffix(request.URL.Path, "/page"):
					provider := strings.TrimPrefix(request.URL.Path, "/internal/v1/connector-contexts/")
					tenant := "tenant"
					if scenario.foreign && provider == "jira" {
						tenant = "foreign"
					}
					generation := 1
					if scenario.stale && provider == "jira" {
						generation = 0
					}
					scopeKinds := map[string]string{
						"github": "repository", "jira": "tracker", "sonarqube": "quality_project", "jenkins": "ci_job",
						"argocd": "deployment_application", "gitlab": "repository", "pagerduty": "incident_service",
						"linear": "tracker_team", "slack": "communication_channel",
					}
					selectedKind := scopeKinds[provider]
					if scenario.wrongKind && provider == "jira" {
						selectedKind = "repository"
					}
					_ = json.NewEncoder(response).Encode(map[string]any{
						"context_version": 1, "tenant_id": tenant, "project_id": "project", "cell_id": "cell",
						"provider": provider, "attempt_id": "attempt", "lease_fence": 1, "module_generation": 1,
						"binding_id": provider + "-binding", "binding_revision": 1, "source_generation": generation,
						"grant_id": provider + "-grant", "consumer": "worker", "purpose": "collection",
						"expires_at":        time.Now().Add(time.Hour),
						"source_selections": []any{map[string]string{"tenant_id": tenant, "project_id": "project", "source_connection_id": provider + "-connection", "record_id": provider + "-native", "record_type": selectedKind, "record_revision": "r1"}},
					})
				default:
					pages++
					response.WriteHeader(http.StatusNotFound)
				}
			}))
			defer server.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
			job, err := gateway.Admit(t.Context(), "tenant", "job", "claim_key_at_least_16")
			if scenario.valid && (err != nil || len(job.Sources) != len(scenario.providers) || len(gateway.Contexts) != len(scenario.providers)) {
				t.Fatalf("scoped claim: %v, sources %d contexts %d", err, len(job.Sources), len(gateway.Contexts))
			}
			if scenario.valid && scenario.feed != "" && job.Sources[0].FeedMode != scenario.feed {
				t.Fatalf("feed identity lost during admission: %+v", job.Sources[0])
			}
			if !scenario.valid && err == nil {
				t.Fatalf("invalid claim admitted: %+v", job)
			}
			if pages != 0 || scenario.name == "too many contexts" && resolved != 0 {
				t.Fatalf("denied claim reached provider or resolution: pages %d resolutions %d", pages, resolved)
			}
		})
	}
}

// A polling worker reuses its Gateway. Omitted JSON fields belong to the new
// job, and must never inherit a prior feed's continuation or collection mode.
func TestGatewayAdmitSequentialJobsDoNotInheritClaim(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	claims := []map[string]any{
		{"source_refresh": true, "continuation_cursor": "pipeline-page-2", "feed_mode": "pipeline.runs.v1", "feed_generation": 1},
		{"source_refresh": true, "story_history": true, "feed_mode": "repository.story_history.v1", "feed_generation": 1},
		{"source_refresh": true, "feed_mode": "repository.deployments.v1", "feed_generation": 1},
		{},
	}
	index := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasSuffix(r.URL.Path, "/claim"):
			body := map[string]any{"job_id": "job", "tenant_id": "tenant", "attempt_id": "attempt", "lease_fence": 1, "contexts": []any{map[string]string{"provider": "gitlab"}}}
			for k, v := range claims[index] {
				body[k] = v
			}
			_ = json.NewEncoder(w).Encode(body)
		case strings.HasSuffix(r.URL.Path, "/resolve"):
			_ = json.NewEncoder(w).Encode(map[string]string{"handle": "selected"})
		case r.Method == "GET":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"context_version": 1, "tenant_id": "tenant", "project_id": "project", "cell_id": "cell",
				"provider": "gitlab", "attempt_id": "attempt", "lease_fence": 1, "module_generation": 1,
				"binding_id": "binding", "binding_revision": 1, "source_generation": 1,
				"grant_id": "grant", "consumer": "worker", "purpose": "collection", "expires_at": time.Now().Add(time.Hour),
				"source_selections": []any{map[string]string{"tenant_id": "tenant", "project_id": "project", "source_connection_id": "connection", "record_id": "8", "record_type": "repository", "record_revision": "r1"}},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
	for index = range claims {
		job, err := gateway.Admit(t.Context(), "tenant", "job", "claim-key")
		if err != nil {
			t.Fatalf("job %d admission: %v", index, err)
		}
		if index > 0 && gateway.Claim.ContinuationCursor != "" {
			t.Fatalf("job %d inherited cursor %q", index, gateway.Claim.ContinuationCursor)
		}
		if job.StoryHistory != (index == 1) {
			t.Fatalf("job %d inherited story mode", index)
		}
		if index == 3 && (gateway.Claim.SourceRefresh || gateway.Claim.FeedMode != "" || gateway.Claim.FeedGeneration != 0 || job.Sources[0].FeedMode != "") {
			t.Fatal("ordinary job inherited feed state")
		}
	}
}
