package worker

import (
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/sourceapi"
)

func TestQuietStoryRefreshCompletesWithoutInventingRecords(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	for _, tool := range []string{"github", "gitlab"} {
		t.Run(tool, func(t *testing.T) {
			source := collection.Source{Tool: tool, CellID: "cell", TenantID: "tenant", ProjectID: "project", ConnectionID: "connection", Scope: "42"}
			current := SourceContext{Handle: "selected", Purpose: "collection", Expires: time.Now().Add(time.Hour), Provider: tool, TenantID: "tenant", PolicyEnvelope: json.RawMessage(`{"audience":"private"}`)}
			pages := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				switch r.URL.Path {
				case "/internal/v1/collection-jobs/tenant/job/renew":
					w.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
				case "/internal/v1/connector-contexts/selected":
					json.NewEncoder(w).Encode(current)
				case "/internal/v1/connector-contexts/selected/page":
					pages++
					if r.URL.Query().Get("kind") != "story_issue" {
						t.Error("empty issue page must not trigger nested reads")
					}
					json.NewEncoder(w).Encode(map[string]any{"payload": []byte(`[]`), "complete": true, "private": false})
				default:
					t.Errorf("unexpected request %s", r.URL.Path)
				}
			}))
			defer server.Close()
			writer := sql.OpenDB(nativeReadConnector{})
			defer writer.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }, JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt", Fence: 1, PageSize: 100, WindowEnd: time.Now().UTC()}, Contexts: map[collection.Source]SourceContext{source: current}}
			job := collection.Job{Sources: []collection.Source{source}, PageSize: 100, PageLimit: 5, StoryHistory: true, Cutoff: time.Now().UTC().Add(-time.Hour)}
			rows, items, cursor, err := collectAndProcessStoryWindow(t.Context(), gateway, writer, nil, source, job, 7, "", true)
			if err != nil || pages != 1 || len(rows.Allowed) != 0 || len(items) != 0 || cursor != "" {
				t.Fatalf("quiet refresh failed: pages=%d cursor=%s error=%v", pages, cursor, err)
			}
		})
	}
}

func TestPrivateRealmPreservesConfidentialRecordExclusions(t *testing.T) {
	for _, envelope := range []string{`{}`, `{"audience":"shared"}`, `invalid`} {
		if privateCollection(SourceContext{PolicyEnvelope: json.RawMessage(envelope)}) {
			t.Fatal("unverified or shared audience cannot collect private repository data")
		}
	}
	if !privateCollection(SourceContext{PolicyEnvelope: json.RawMessage(`{"audience":"private"}`)}) {
		t.Fatal("private collection realm rejected")
	}
	rows, err := sourceapi.DecodePage("gitlab", "story_issue", "42", []byte(`[{"id":101,"iid":1,"project_id":42,"confidential":true,"title":"Confidential","state":"opened","created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-02T00:00:00Z"}]`), 100, false)
	if err != nil || len(rows) != 1 || !rows[0].Private {
		t.Fatal("record-level confidentiality was lost", err)
	}
}
