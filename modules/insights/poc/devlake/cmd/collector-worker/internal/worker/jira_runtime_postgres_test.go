package worker

import (
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/celldb"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func TestPostgresJiraCompletedPagesToAdmission(test *testing.T) {
	if os.Getenv("DEVLAKE_S03_WRITER_DSN") == "" {
		test.Skip("requires disposable migrated PostgreSQL")
	}
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	now := time.Now().UTC().Add(-time.Minute).Truncate(time.Second)
	created := now.Add(-24 * time.Hour).Format(time.RFC3339)
	updated := now.Add(-2 * time.Hour).Format(time.RFC3339)
	latest := now.Add(-time.Hour).Format(time.RFC3339)
	source := collection.Source{Tool: "jira", CellID: "fixture-cell", TenantID: "tenant-a", ProjectID: "project-a",
		ConnectionID: "source-a", Scope: "100:91", BindingID: "binding-a", BindingGeneration: 1, BindingRevision: 1,
		GrantID: "grant-a", Consumer: "worker", FeedMode: "backlog.issue_snapshot.v1"}
	var receipt Result
	var cursor, jobID, attempt, destination string
	purpose := "collection"
	window, pages, published, acknowledged := 0, 0, 0, 0
	var exports []map[string]any
	server := httptest.NewTLSServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		response.Header().Set("Content-Type", "application/json")
		var output any
		switch {
		case strings.HasSuffix(request.URL.Path, "/receipt"):
			output = map[string]any{"job_id": jobID, "tenant_id": source.TenantID, "state": "pending"}
		case strings.HasSuffix(request.URL.Path, "/claim"):
			output = map[string]any{"job_id": jobID, "tenant_id": source.TenantID, "attempt_id": attempt, "lease_fence": 1,
				"cutoff": now.Add(-48 * time.Hour), "window_end": now, "page_size": 10, "page_limit": 1,
				"source_refresh": true, "continuation_cursor": cursor, "feed_mode": source.FeedMode, "feed_generation": 1,
				"contexts": []any{map[string]string{"provider": "jira"}}}
		case strings.HasSuffix(request.URL.Path, "/resolve"):
			output = map[string]string{"handle": "jira"}
		case request.URL.Path == "/internal/v1/connector-contexts/jira":
			output = map[string]any{"context_version": 1, "tenant_id": source.TenantID, "project_id": source.ProjectID,
				"cell_id": source.CellID, "grant_id": source.GrantID, "operation_id": jobID, "attempt_id": attempt,
				"purpose": purpose, "audience": "private", "binding_id": source.BindingID, "binding_revision": 1,
				"source_generation": 1, "provider": "jira", "consumer": "worker", "lease_fence": 1,
				"module_generation": 1, "routing_revision": 1, "policy_revision": 1,
				"policy_envelope": map[string]string{"visibility": "private"}, "expires_at": now.Add(20 * time.Minute),
				"destination": map[string]string{"database_ref": "db", "role_ref": "role", "object_prefix": "jira/"},
				"source_selections": []any{map[string]string{"tenant_id": source.TenantID, "project_id": source.ProjectID,
					"source_connection_id": source.ConnectionID, "record_type": "tracker", "record_id": source.Scope,
					"record_revision": "selected"}}}
		case strings.HasSuffix(request.URL.Path, "/renew"):
			output = map[string]any{"expires_at": now.Add(20 * time.Minute)}
		case strings.HasSuffix(request.URL.Path, "/page"):
			pages++
			if request.URL.Query().Get("limit") != "10" {
				test.Error("unbounded Jira page")
			}
			var payload string
			complete := true
			switch request.URL.Query().Get("kind") + ":" + request.URL.Query().Get("page") {
			case "board:1":
				payload = `{"id":91,"name":"Selected board"}`
			case "issue:1", "issue:2":
				identifier, status, revision := "8", "To Do", updated
				if request.URL.Query().Get("page") == "1" {
					identifier, complete = "7", false
					if window == 1 {
						status, revision = "Done", latest
					}
				}
				payload = fmt.Sprintf(`{"issues":[{"id":%q,"key":"APP-%s","self":"https://jira.example.test/rest/api/3/issue/%s","fields":{"project":{"id":"100"},"summary":"Issue %s","status":{"name":%q},"security":null,"created":%q,"updated":%q}}]}`,
					identifier, identifier, identifier, identifier, status, created, revision)
			default:
				test.Errorf("unexpected page: %s", request.URL)
			}
			output = map[string]any{"payload": []byte(payload), "complete": complete, "private": false}
		case strings.HasSuffix(request.URL.Path, "/finish"):
			var finished struct {
				Result
				State string `json:"state"`
			}
			if err := json.NewDecoder(request.Body).Decode(&finished); err != nil || finished.State != "succeeded" {
				test.Errorf("collection failed: %+v %v", finished, err)
			}
			receipt = finished.Result
			output = map[string]string{"state": finished.State}
		case strings.HasSuffix(request.URL.Path, "/export"):
			purpose = "export"
			output = map[string]any{"receipt": receipt, "cell_id": source.CellID, "publication_token": strings.Repeat("t", 43),
				"publication_url": destination, "feed_mode": source.FeedMode, "feed_generation": 1,
				"contexts": []any{map[string]string{"operation_id": jobID, "attempt_id": attempt}}}
		case strings.HasSuffix(request.URL.Path, "/derive"):
			var input struct {
				Root collection.QualifiedRef `json:"root"`
			}
			if err := json.NewDecoder(request.Body).Decode(&input); err != nil {
				test.Error(err)
			}
			output = map[string]any{"policy_envelope": collection.ExportPolicyEnvelope{EnvelopeVersion: 1,
				Identity: input.Root, RealmID: "realm", RealmRevision: 1, DescriptorDigest: strings.Repeat("a", 64), Audience: "private",
				RequiredPolicies: []collection.ExportPolicyRequirement{
					{Ref: "project", Revision: 1, Visibility: "private", AudienceExpression: "owner"},
					{Ref: "source", Revision: 1, Visibility: "private", AudienceExpression: "owner"}},
				DependencyIdentities: []collection.QualifiedRef{input.Root},
				DependencyVersions:   []collection.ExportDependencyVersion{{Identity: input.Root, Revision: 1, MetadataDigest: strings.Repeat("b", 64)}}}}
		case request.URL.Path == "/internal/v1/jira-snapshots/publish":
			var body struct {
				Generation int64                             `json:"generation"`
				Pages      []collection.AuthorizedExportPage `json:"pages"`
			}
			if err := json.NewDecoder(request.Body).Decode(&body); err != nil {
				test.Error(err)
			}
			seen := map[string]string{}
			for _, page := range body.Pages {
				for _, item := range page.Page.Items {
					if item.Observation == nil || item.Observation.SourceNativeKey.Kind != "issue" {
						test.Error("board or removal reached issue admission")
						continue
					}
					key := item.Observation.SourceNativeKey
					if _, duplicate := seen[key.NativeID]; duplicate {
						test.Error("duplicate issue in completed publication")
					}
					seen[key.NativeID] = item.Observation.SourceRevision
				}
			}
			want := updated
			if window == 1 {
				want = latest
			}
			if len(seen) != 2 || seen["7"] != want || seen["8"] != updated {
				test.Errorf("completed publication lost earlier pages or revisions: %v", seen)
			}
			exports = append(exports, map[string]any{"source": source, "receipt": receipt, "generation": body.Generation,
				"pages": body.Pages, "start": now.Add(-48 * time.Hour), "end": now, "updated": updated, "latest": latest})
			published++
			output = map[string]string{"dataset_version": strings.Repeat("b", 64)}
		case strings.HasSuffix(request.URL.Path, "/published"):
			acknowledged++
			output = map[string]string{"dataset_version": strings.Repeat("b", 64)}
		default:
			test.Errorf("unexpected route: %s", request.URL)
		}
		if err := json.NewEncoder(response).Encode(output); err != nil {
			test.Error(err)
		}
	}))
	defer server.Close()
	destination = server.URL + "/internal/v1/jira-snapshots/publish"
	schema, err := os.ReadFile(os.Getenv("DEVLAKE_S03_SCHEMA_PATH"))
	if err != nil {
		test.Fatal(err)
	}
	digest := sha256.Sum256(schema)
	buildPath := filepath.Join(test.TempDir(), "build.json")
	build, _ := json.Marshal(map[string]string{"component": "worker", "schema_sha256": hex.EncodeToString(digest[:])})
	if err := os.WriteFile(buildPath, build, 0600); err != nil {
		test.Fatal(err)
	}
	config := Config{TenantID: source.TenantID, ClaimKey: "jira-claim", SchemaPath: os.Getenv("DEVLAKE_S03_SCHEMA_PATH"), BuildManifestPath: buildPath,
		Cells: []Cell{{DatabaseRef: "db", RoleRef: "role", ResourceID: "cluster-FIXTURE123", Writer: "writer", Reader: "reader"}}}
	open := func(config celldb.Config) (*sql.DB, error) {
		if config.Username == "writer" {
			return sql.Open("pgx", os.Getenv("DEVLAKE_S03_WRITER_DSN"))
		}
		return sql.Open("pgx", os.Getenv("DEVLAKE_S03_READER_DSN"))
	}
	for window = 0; window < 2; window++ {
		cursor = ""
		for batch := 0; batch < 6; batch++ {
			jobID = fmt.Sprintf("jira-window-%d-batch-%d", window, batch)
			attempt, config.JobID, purpose = jobID+"-attempt", jobID, "collection"
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
			before := pages
			result, err := Run(test.Context(), config, gateway, open)
			if err != nil || pages-before != 1 {
				test.Fatalf("bounded collection failed: result=%+v pages=%d err=%v", result, pages-before, err)
			}
			cursor = result.ContinuationCursor
			if batch < 5 && (cursor == "" || published != window) {
				test.Fatal("published before stable repeat scan completed")
			}
		}
		if cursor != "" || published != window+1 || acknowledged != published {
			test.Fatalf("completed window was not published and acknowledged: cursor=%s published=%d", cursor, published)
		}
	}
	if directory := os.Getenv("DEVLAKE_JIRA_EXPORT_DIR"); directory != "" {
		data, err := json.Marshal(exports)
		if err != nil {
			test.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(directory, "jira.json"), data, 0600); err != nil {
			test.Fatal(err)
		}
	}
}
