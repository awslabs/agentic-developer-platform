package worker

import (
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

// More parents than the per-job page budget must resume, including a second
// page for a parent. Two identical complete scans establish window completion.
func TestStoryRefreshResumesNestedParents(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	for _, provider := range []string{"github", "gitlab"} {
		t.Run(provider, func(t *testing.T) {
			source := collection.Source{Tool: provider, CellID: "cell", TenantID: "tenant", ProjectID: "project", ConnectionID: "connection", Scope: "42"}
			current := SourceContext{Handle: "selected", Purpose: "collection", Expires: time.Now().Add(time.Hour), Provider: provider, TenantID: "tenant", PolicyEnvelope: json.RawMessage(`{"audience":"private"}`)}
			calls := 0
			visited := map[string]int{}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				switch r.URL.Path {
				case "/internal/v1/collection-jobs/tenant/job/renew":
					w.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
				case "/internal/v1/connector-contexts/selected":
					json.NewEncoder(w).Encode(current)
				case "/internal/v1/connector-contexts/selected/page":
					calls++
					q := r.URL.Query()
					kind, parent, page := q.Get("kind"), q.Get("parent_id"), q.Get("page")
					visited[kind+":"+parent+":"+page]++
					rows := []json.RawMessage{}
					number := "iid"
					if provider == "github" {
						number = "number"
					}
					complete := true
					switch kind {
					case "story_issue":
						for i := 101; i <= 109; i++ {
							rows = append(rows, json.RawMessage(fmt.Sprintf(`{"id":%d,"%s":%d,"project_id":42,"state":"closed","updated_at":"2026-10-02T00:00:00Z"}`, i, number, i-100)))
						}
					case "story_event":
						if parent == "104" {
							complete = page == "2"
							rows = append(rows, json.RawMessage(fmt.Sprintf(`{"id":104%s,"state":"closed","event":"closed","created_at":"2026-10-03T00:00:00Z"}`, page)))
						}
					case "story_merge":
						id, _ := strconv.Atoi(parent)
						rows = append(rows, json.RawMessage(fmt.Sprintf(`{"id":%d,"%s":%d,"project_id":42,"head":{},"state":"closed","updated_at":"2026-10-03T00:00:00Z"}`, id+100, number, id)))
					case "story_review", "story_note":
						if q.Get("story_number") == "" {
							t.Error("lost issue number across continuation")
						}
						rows = append(rows, json.RawMessage(fmt.Sprintf(`{"id":%s1,"state":"APPROVED","body":"Reviewed","created_at":"2026-10-04T00:00:00Z","submitted_at":"2026-10-04T00:00:00Z"}`, parent)))
					default:
						t.Errorf("unexpected kind %s", kind)
					}
					var body []byte
					if kind == "story_issue" {
						body, _ = json.Marshal(rows)
					} else {
						body, _ = json.Marshal(map[string]any{"parent_id": parent, "records": rows})
					}
					json.NewEncoder(w).Encode(map[string]any{"payload": body, "complete": complete, "private": false})
				default:
					t.Errorf("unexpected path %s", r.URL.Path)
				}
			}))
			defer server.Close()
			writer := sql.OpenDB(nativeReadConnector{})
			defer writer.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }, JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt", Fence: 1, PageSize: 100, WindowEnd: time.Now().UTC()}, Contexts: map[collection.Source]SourceContext{source: current}}
			job := collection.Job{Sources: []collection.Source{source}, PageSize: 100, PageLimit: 5, StoryHistory: true, Cutoff: time.Date(2026, 9, 1, 0, 0, 0, 0, time.UTC)}
			saved := map[collection.NativeKey]collection.BatchItem{}
			cursor := ""
			for slice := 0; slice < 20; slice++ {
				history := []collection.BatchItem{}
				for _, item := range saved {
					history = append(history, item)
				}
				before := calls
				_, items, next, err := collectWindow(t.Context(), gateway, writer, source, job, 7, cursor, true, history...)
				if err != nil {
					t.Fatalf("slice %d: %v cursor=%s", slice, err, cursor)
				}
				if calls-before > 5 || len(next) > 512 {
					t.Fatalf("unbounded continuation: calls=%d cursor bytes=%d", calls-before, len(next))
				}
				for key, item := range items {
					saved[key] = item
				}
				cursor = next
				if cursor == "" {
					break
				}
			}
			if cursor != "" || len(saved) != 29 || calls != 58 {
				t.Fatalf("incomplete traversal: records=%d calls=%d cursor=%s", len(saved), calls, cursor)
			}
			for page, count := range visited {
				if count != 2 {
					t.Errorf("page %s visited %d times; want two stable passes", page, count)
				}
			}
		})
	}
}
