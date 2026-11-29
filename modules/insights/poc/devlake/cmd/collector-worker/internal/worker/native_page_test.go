package worker

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/core/models/common"
)

type nativeReadConnector struct{ generation int64 }
type nativeReadConn struct{ generation int64 }
type nativeReadRows struct {
	used       bool
	generation int64
}
type checkpointReadConnector struct {
	cursor string
	reads  int
}
type checkpointReadConn struct {
	nativeReadConn
	store *checkpointReadConnector
}
type checkpointReadRows struct {
	cursor string
	used   bool
}

func (store *checkpointReadConnector) Connect(context.Context) (driver.Conn, error) {
	return checkpointReadConn{store: store}, nil
}
func (*checkpointReadConnector) Driver() driver.Driver { return nativeReadDriver{} }
func (connection checkpointReadConn) QueryContext(ctx context.Context, query string, arguments []driver.NamedValue) (driver.Rows, error) {
	if query == "SELECT cursor_value FROM devlake_meta.collection_checkpoints WHERE cell_id = $1 AND source_key = $2" {
		if len(arguments) != 2 || arguments[0].Value != "cell" || arguments[1].Value != collection.SourceCheckpointKey(collection.Source{
			CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "gitlab", ConnectionID: "connection", Scope: "7",
		}) {
			return nil, errors.New("unscoped checkpoint read")
		}
		connection.store.reads++
		return &checkpointReadRows{cursor: connection.store.cursor}, nil
	}
	return connection.nativeReadConn.QueryContext(ctx, query, arguments)
}
func (*checkpointReadRows) Columns() []string { return []string{"cursor_value"} }
func (*checkpointReadRows) Close() error      { return nil }
func (rows *checkpointReadRows) Next(values []driver.Value) error {
	if rows.used {
		return io.EOF
	}
	rows.used = true
	values[0] = rows.cursor
	return nil
}

func (connector nativeReadConnector) Connect(context.Context) (driver.Conn, error) {
	return nativeReadConn{generation: connector.generation}, nil
}
func (nativeReadConnector) Driver() driver.Driver { return nativeReadDriver{} }

type nativeReadDriver struct{}

func (nativeReadDriver) Open(string) (driver.Conn, error)  { return nativeReadConn{}, nil }
func (nativeReadConn) Prepare(string) (driver.Stmt, error) { return nil, errors.New("no statements") }
func (nativeReadConn) Close() error                        { return nil }
func (nativeReadConn) Begin() (driver.Tx, error)           { return nil, errors.New("no transactions") }
func (connection nativeReadConn) QueryContext(_ context.Context, query string, arguments []driver.NamedValue) (driver.Rows, error) {
	if query != "SELECT generation, state FROM devlake_meta.collection_generations WHERE cell_id = $1" ||
		len(arguments) != 1 || arguments[0].Value != "cell" {
		return nil, errors.New("unscoped generation query")
	}
	return &nativeReadRows{generation: connection.generation}, nil
}
func (*nativeReadRows) Columns() []string { return []string{"generation", "state"} }
func (*nativeReadRows) Close() error      { return nil }
func (rows *nativeReadRows) Next(values []driver.Value) error {
	if rows.used {
		return io.EOF
	}
	rows.used = true
	if rows.generation == 0 {
		rows.generation = 7
	}
	values[0], values[1] = rows.generation, "collecting"
	return nil
}

func TestCollectReadsOnlyCurrentSelectedNativePages(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	for _, revoke := range []bool{false, true} {
		name := "current"
		if revoke {
			name = "revoked_after_first_page"
		}
		t.Run(name, func(t *testing.T) {
			source := collection.Source{Tool: "sonarqube", CellID: "cell", TenantID: "tenant", ProjectID: "project", ConnectionID: "connection", Scope: "api"}
			current := SourceContext{Handle: "selected", Purpose: "collection", Expires: time.Now().Add(5 * time.Minute), Provider: "sonarqube", TenantID: "tenant", PolicyEnvelope: json.RawMessage(`{}`)}
			pages := 0
			server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
				response.Header().Set("Content-Type", "application/json")
				switch request.URL.Path {
				case "/internal/v1/collection-jobs/tenant/job/renew":
					_, _ = response.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
				case "/internal/v1/connector-contexts/selected":
					value := current
					if revoke && pages > 0 {
						value.Provider = "foreign"
					}
					_ = json.NewEncoder(response).Encode(value)
				case "/internal/v1/connector-contexts/selected/page":
					if request.URL.Query().Get("limit") != "100" || request.URL.Query().Get("page") != "1" || pages >= 2 {
						t.Errorf("unexpected native page request: %s", request.URL)
					}
					kind := request.URL.Query().Get("kind")
					var body []byte
					switch kind {
					case "project":
						body = []byte(`{"component":{"key":"api","name":"Project"}}`)
					case "issue":
						body = []byte(`{"issues":[{"key":"ISSUE-1","project":"api","message":"Native issue","status":"OPEN","creationDate":"2026-10-01T00:00:00Z","updateDate":"2026-10-02T00:00:00Z"}]}`)
					default:
						t.Errorf("foreign native kind: %s", kind)
					}
					pages++
					_ = json.NewEncoder(response).Encode(map[string]any{"payload": body, "complete": true, "private": false})
				default:
					t.Errorf("unexpected gateway path: %s", request.URL.Path)
				}
			}))
			defer server.Close()
			writer := sql.OpenDB(nativeReadConnector{})
			defer writer.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
				JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt", Fence: 1, PageSize: 100},
				Contexts: map[collection.Source]SourceContext{source: current}}
			job := collection.Job{Sources: []collection.Source{source}, PageSize: 100, PageLimit: 5,
				Cutoff: time.Date(2026, 9, 1, 0, 0, 0, 0, time.UTC)}
			seen, items, err := collect(t.Context(), gateway, writer, source, job, 7)
			if revoke {
				if !errors.Is(err, collection.ErrUnauthorized) || pages != 1 || len(seen.Allowed) != 0 {
					t.Fatalf("revoked source issued a second page: pages=%d err=%v", pages, err)
				}
			} else if err != nil || pages != 2 || len(items) != 2 || len(seen.Allowed) != 2 ||
				seen.Allowed[1].Key.Kind != "issue" || seen.Allowed[1].Key.Scope != "api" {
				t.Fatalf("selected native pages lost: pages=%d allowed=%v items=%v err=%v", pages, seen.Allowed, len(items), err)
			}
		})
	}
}

func TestSelectedJiraIssueWindowsResumeAtPageCap(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	source := collection.Source{Tool: "jira", CellID: "cell", TenantID: "tenant", ProjectID: "project",
		ConnectionID: "connection", Scope: "100:91", BindingGeneration: 2, FeedMode: "backlog.issue_snapshot.v1"}
	current := SourceContext{Handle: "selected", Purpose: "collection", Expires: time.Now().Add(5 * time.Minute),
		Provider: "atlassian-mcp", TenantID: "tenant", PolicyEnvelope: json.RawMessage(`{}`)}
	window := 0
	requests := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		response.Header().Set("Content-Type", "application/json")
		switch request.URL.Path {
		case "/internal/v1/collection-jobs/tenant/job/renew":
			_, _ = response.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
		case "/internal/v1/connector-contexts/selected":
			_ = json.NewEncoder(response).Encode(current)
		case "/internal/v1/connector-contexts/selected/page":
			kind, page := request.URL.Query().Get("kind"), request.URL.Query().Get("page")
			requests = append(requests, kind+":"+page)
			if request.URL.Query().Get("limit") != "10" {
				t.Errorf("unbounded Jira request: %s", request.URL)
			}
			var payload string
			complete := true
			switch kind + ":" + page {
			case "board:1":
				payload = `{"id":91,"name":"Selected board"}`
			case "issue:1":
				payload = `{"issues":[{"id":"7","fields":{"project":{"id":"100"},"summary":"First","status":{"name":"To Do"},"security":null,"created":"2026-10-01T00:00:00Z","updated":"2026-10-02T00:00:00Z"}}]}`
				if window == 1 {
					payload = `{"issues":[{"id":"7","fields":{"project":{"id":"100"},"summary":"First","status":{"name":"Done"},"security":null,"created":"2026-10-01T00:00:00Z","updated":"2026-10-04T00:00:00Z"}}]}`
				}
				complete = false
			case "issue:2":
				payload = `{"issues":[{"id":"8","fields":{"project":{"id":"100"},"summary":"Second","status":{"name":"To Do"},"security":null,"created":"2026-10-01T00:00:00Z","updated":"2026-10-03T00:00:00Z"}}]}`
			default:
				t.Errorf("unexpected Jira page: %s", request.URL)
			}
			_ = json.NewEncoder(response).Encode(map[string]any{"payload": []byte(payload), "complete": complete, "private": false})
		default:
			t.Errorf("unexpected Gateway route: %s", request.URL.Path)
			response.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	writer := sql.OpenDB(nativeReadConnector{})
	defer writer.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
		JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt", Fence: 1, PageSize: 10,
			WindowEnd: time.Date(2026, 11, 1, 0, 0, 0, 0, time.UTC)},
		Contexts: map[collection.Source]SourceContext{source: current}}
	job := collection.Job{Sources: []collection.Source{source}, PageSize: 10, PageLimit: 1,
		Cutoff: time.Date(2026, 9, 1, 0, 0, 0, 0, time.UTC)}
	cursor := ""
	for window = 0; window < 2; window++ {
		for page := 0; page < 3; page++ {
			seen, items, next, err := collectWindow(t.Context(), gateway, writer, source, job, 7, cursor, true)
			if err != nil || len(seen.Allowed) != len(items) || next == "" {
				t.Fatalf("Jira page %d window %d lost continuation: %+v, %v", page, window, seen, err)
			}
			if page == 1 {
				issue := seen.Allowed[0]
				want := "2026-10-02T00:00:00Z"
				status := "todo"
				if window == 1 {
					want = "2026-10-04T00:00:00Z"
					status = "done"
				}
				if issue.Key.NativeID != "7" || issue.Key.Scope != "100:91" || issue.Revision != want {
					t.Fatalf("Jira source revision or selected scope lost: %+v", issue)
				}
				var normalized collection.CommonIssue
				if json.Unmarshal(items[issue.Key].NormalizedBytes, &normalized) != nil || normalized.CommonStatus != status ||
					normalized.CreatedAt == nil || normalized.CreatedAt.Format("2006-01-02") != "2026-10-01" ||
					normalized.UpdatedAt == nil || normalized.UpdatedAt.Format(time.RFC3339) != want {
					t.Fatalf("Jira normalized readback lost native state or dates: %+v", normalized)
				}
			}
			if page == 2 && (len(seen.Allowed) != 1 || seen.Allowed[0].Key.NativeID != "8") {
				t.Fatalf("last issue page was missed: %+v", seen)
			}
			cursor = next
		}
	}
	if want := []string{"board:1", "issue:1", "issue:2", "board:1", "issue:1", "issue:2"}; !reflect.DeepEqual(requests, want) {
		t.Fatalf("page cap skipped issues or restarted wrong page: %v", requests)
	}
}

func TestRevokedAndCappedCollection(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	for _, scenario := range []struct {
		name     string
		payload  string
		complete bool
		revoked  bool
		wantErr  error
	}{
		{"capped_nonempty", `[{"id":9,"project_id":7,"status":"success","sha":"revision"}]`, false, false, collection.ErrIncomplete},
		{"incomplete_empty", `[]`, false, false, collection.ErrIncomplete},
		{"complete_empty", `[]`, true, false, nil},
		{"revoked_before_page", `[]`, true, true, collection.ErrUnauthorized},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			source := collection.Source{Tool: "gitlab", CellID: "cell", TenantID: "tenant", ProjectID: "project", ConnectionID: "connection", Scope: "7"}
			current := SourceContext{Handle: "selected", Purpose: "collection", Expires: time.Now().Add(5 * time.Minute), Provider: "gitlab", TenantID: "tenant", PolicyEnvelope: json.RawMessage(`{}`)}
			pages := 0
			server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
				response.Header().Set("Content-Type", "application/json")
				switch request.URL.Path {
				case "/internal/v1/collection-jobs/tenant/job/renew":
					_, _ = response.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
				case "/internal/v1/connector-contexts/selected":
					value := current
					if scenario.revoked {
						value.Provider = "foreign"
					}
					_ = json.NewEncoder(response).Encode(value)
				case "/internal/v1/connector-contexts/selected/page":
					pages++
					if request.URL.Query().Get("kind") != "pipeline_detail" || request.URL.Query().Get("page") != "1" || request.URL.Query().Get("limit") != "10" {
						t.Errorf("unbounded GitLab page: %s", request.URL)
					}
					_ = json.NewEncoder(response).Encode(map[string]any{"payload": []byte(scenario.payload), "complete": scenario.complete, "private": false})
				default:
					t.Errorf("unexpected Gateway route: %s", request.URL.Path)
					response.WriteHeader(http.StatusNotFound)
				}
			}))
			defer server.Close()
			store := &checkpointReadConnector{cursor: "previous-sealed-cursor"}
			writer := sql.OpenDB(store)
			defer writer.Close()
			readback := func() {
				t.Helper()
				cursor, err := collection.ReadSourceCheckpoint(t.Context(), writer, source)
				if err != nil || cursor == nil || *cursor != "previous-sealed-cursor" {
					t.Fatalf("persisted checkpoint changed during incomplete traversal: %v, %v", cursor, err)
				}
			}
			readback()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
				JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt", Fence: 1, PageSize: 100},
				Contexts: map[collection.Source]SourceContext{source: current}}
			job := collection.Job{Sources: []collection.Source{source}, PageSize: 100, PageLimit: 1, Cutoff: time.Now().Add(-24 * time.Hour)}
			result, items, err := collect(t.Context(), gateway, writer, source, job, 7)
			wantPages := 1
			if scenario.revoked {
				wantPages = 0
			}
			if !errors.Is(err, scenario.wantErr) || pages != wantPages || len(result.Allowed) != 0 || len(items) != 0 {
				t.Fatalf("incorrect bounded traversal: pages=%d allowed=%d items=%d err=%v", pages, len(result.Allowed), len(items), err)
			}
			readback()
			if store.reads != 2 {
				t.Fatalf("checkpoint readback was not performed twice: %d", store.reads)
			}
		})
	}
}

func TestRefreshContinuesCappedNativePagesWithoutSkippingEqualTimestamps(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	source := collection.Source{Tool: "gitlab", CellID: "cell", TenantID: "tenant", ProjectID: "project", ConnectionID: "connection",
		Scope: "7", BindingID: "binding", BindingGeneration: 1, BindingRevision: 1, GrantID: "grant", Consumer: "worker"}
	current := SourceContext{Handle: "selected", Purpose: "collection", Expires: time.Now().Add(5 * time.Minute), Provider: "gitlab", TenantID: "tenant", PolicyEnvelope: json.RawMessage(`{}`)}
	requested := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		response.Header().Set("Content-Type", "application/json")
		switch request.URL.Path {
		case "/internal/v1/collection-jobs/tenant/job/renew":
			_, _ = response.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
		case "/internal/v1/connector-contexts/selected":
			_ = json.NewEncoder(response).Encode(current)
		case "/internal/v1/connector-contexts/selected/page":
			page := request.URL.Query().Get("page")
			requested = append(requested, page)
			if request.URL.Query().Get("kind") != "pipeline_detail" || request.URL.Query().Get("limit") != "10" {
				t.Errorf("unbounded feed read: %s", request.URL)
			}
			var number int
			if _, err := fmt.Sscan(page, &number); err != nil || number < 1 || number > 7 {
				t.Errorf("unexpected page cursor: %s", page)
			}
			payload := fmt.Sprintf(`[{"id":%d,"project_id":7,"status":"success","sha":"revision","updated_at":"2026-10-01T00:00:00Z"}]`, number)
			_ = json.NewEncoder(response).Encode(map[string]any{"payload": []byte(payload), "complete": number == 7, "private": false})
		default:
			t.Errorf("unexpected gateway path: %s", request.URL.Path)
			response.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	writer := sql.OpenDB(nativeReadConnector{})
	defer writer.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
		JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt", Fence: 1, PageSize: 100},
		Contexts: map[collection.Source]SourceContext{source: current}}
	job := collection.Job{Sources: []collection.Source{source}, PageSize: 100, PageLimit: 5, Cutoff: time.Now().Add(-24 * time.Hour)}
	first, firstNormalized, next, err := collectWindow(t.Context(), gateway, writer, source, job, 7, "", true)
	var checkpoint pageContinuation
	if err != nil || len(first.Allowed) != 5 || json.Unmarshal([]byte(next), &checkpoint) != nil || checkpoint.Page != 6 || checkpoint.Digest == "" {
		t.Fatalf("capped feed was marked complete: %v %s %v", len(first.Allowed), next, err)
	}
	partialItems := make([]collection.BatchItem, 0, len(first.Allowed))
	for _, record := range first.Allowed {
		partialItems = append(partialItems, nativeManifestFixture(firstNormalized[record.Key]))
	}
	partial, err := collection.PrepareSourceBatch("aaaaaaaa-bbbb-cccc-dddd-000000000001", source.CellID, 7,
		partialItems, []collection.Source{source})
	if err != nil {
		t.Fatalf("partial window did not produce a sealed manifest: %v", err)
	}
	sealed := sql.OpenDB(emptySealedConnector{batch: partial, cursor: next})
	defer sealed.Close()
	stored, err := collection.ReadVerifiedCheckpoint(t.Context(), sealed, sealed, source)
	if err != nil || stored == nil || *stored != next {
		t.Fatalf("restart lost sealed partial cursor: %v %v", stored, err)
	}
	corrupted := partial
	corrupted.ManifestPayload = []byte(`{"invalid":true}`)
	forged := sql.OpenDB(emptySealedConnector{batch: corrupted, cursor: next})
	defer forged.Close()
	if _, err := collection.ReadVerifiedCheckpoint(t.Context(), forged, forged, source); !errors.Is(err, collection.ErrIncomplete) {
		t.Fatalf("unsealed cursor could resume an incomplete feed: %v", err)
	}
	restarted := *gateway
	restarted.Claim.ContinuationCursor = *stored
	restartedWriter := sql.OpenDB(nativeReadConnector{generation: 8})
	defer restartedWriter.Close()
	second, secondNormalized, done, err := collectWindow(t.Context(), &restarted, restartedWriter, source, job, 8, *stored, true)
	if err != nil || len(second.Allowed) != 2 || done == "" || len(requested) != 7 {
		t.Fatalf("resumed feed lost pages: %v %s %v %v", len(second.Allowed), done, requested, err)
	}
	for pass := 0; pass < 2; pass++ {
		_, _, done, err = collectWindow(t.Context(), &restarted, restartedWriter, source, job, 8, done, true)
		if err != nil {
			t.Fatal(err)
		}
	}
	if done != "" || len(requested) != 14 {
		t.Fatalf("unchanged reconciliation did not complete: %s %v", done, requested)
	}
	seen := map[string]bool{}
	for _, item := range append(first.Allowed, second.Allowed...) {
		if seen[item.Key.NativeID] {
			t.Fatal("replayed native ID was admitted twice")
		}
		seen[item.Key.NativeID] = true
	}
	for number := 1; number <= 7; number++ {
		if !seen[fmt.Sprint(number)] {
			t.Fatalf("missing independent native ID %d", number)
		}
	}
	latestItems := make([]collection.BatchItem, 0, len(second.Allowed))
	for _, record := range second.Allowed {
		latestItems = append(latestItems, nativeManifestFixture(secondNormalized[record.Key]))
	}
	completeItems := completedRefreshItems(latestItems, partial.Items, second, secondNormalized)
	complete, err := collection.PrepareSourceBatch("aaaaaaaa-bbbb-cccc-dddd-000000000002", source.CellID, 8,
		completeItems, []collection.Source{source})
	if err != nil {
		t.Fatalf("resumed manifest could not seal: %v", err)
	}
	readback := sql.OpenDB(emptySealedConnector{batch: complete})
	defer readback.Close()
	verified, err := collection.LoadSealedBatch(t.Context(), readback, source.CellID, complete.BatchID)
	if err != nil || len(verified.Items) != 7 {
		t.Fatalf("completed manifest readback lost a window: %d %v", len(verified.Items), err)
	}
	for _, item := range verified.Items {
		if !seen[item.Key.NativeID] {
			t.Fatalf("unexpected native ID in completed manifest: %s", item.Key.NativeID)
		}
		delete(seen, item.Key.NativeID)
	}
	if len(seen) != 0 {
		t.Fatalf("completed manifest omitted fixture IDs: %v", seen)
	}
}

func TestRefreshReconcilesMutatingOffsetPages(t *testing.T) {
	for _, mutation := range []string{"insert", "delete", "reorder", "newer_activity"} {
		t.Run(mutation, func(t *testing.T) {
			t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
			t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
			source := collection.Source{Tool: "gitlab", CellID: "cell", TenantID: "tenant", ProjectID: "project", ConnectionID: "connection",
				Scope: "7", BindingID: "binding", BindingGeneration: 1, BindingRevision: 1, GrantID: "grant", Consumer: "worker"}
			current := SourceContext{Handle: "selected", Purpose: "collection", Expires: time.Now().Add(5 * time.Minute), Provider: "gitlab", TenantID: "tenant", PolicyEnvelope: json.RawMessage(`{}`)}
			population := []int{}
			for number := 1; number <= 65; number++ {
				population = append(population, number)
			}
			reads := 0
			server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
				response.Header().Set("Content-Type", "application/json")
				switch request.URL.Path {
				case "/internal/v1/collection-jobs/tenant/job/renew":
					_, _ = response.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
				case "/internal/v1/connector-contexts/selected":
					_ = json.NewEncoder(response).Encode(current)
				case "/internal/v1/connector-contexts/selected/page":
					reads++
					var page int
					_, _ = fmt.Sscan(request.URL.Query().Get("page"), &page)
					if request.URL.Query().Get("kind") != "pipeline_detail" || request.URL.Query().Get("limit") != "10" || page < 1 {
						t.Errorf("unbounded request: %s", request.URL)
					}
					end := min(page*10, len(population))
					rows := []map[string]any{}
					for _, number := range population[min((page-1)*10, end):end] {
						updated := "2026-10-01T00:00:00Z"
						if mutation == "newer_activity" && number == 999 {
							updated = time.Now().UTC().Add(time.Hour).Format(time.RFC3339Nano)
						}
						rows = append(rows, map[string]any{"id": number, "project_id": 7, "status": "success", "sha": "revision", "updated_at": updated})
					}
					payload, _ := json.Marshal(rows)
					_ = json.NewEncoder(response).Encode(map[string]any{"payload": payload, "complete": end == len(population), "private": false})
				default:
					t.Errorf("unexpected path: %s", request.URL.Path)
				}
			}))
			defer server.Close()
			writer := sql.OpenDB(nativeReadConnector{})
			defer writer.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
				JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt", Fence: 1, PageSize: 100},
				Contexts: map[collection.Source]SourceContext{source: current}}
			job := collection.Job{Sources: []collection.Source{source}, PageSize: 100, PageLimit: 5, Cutoff: time.Now().Add(-24 * time.Hour)}
			cursor := ""
			var admitted []collection.BatchItem
			for batch := 0; batch < 12; batch++ {
				before := reads
				result, normalized, next, err := collectWindow(t.Context(), gateway, writer, source, job, 7, cursor, true)
				if err != nil || reads-before > 5 || len(next) > 512 {
					t.Fatalf("unbounded or failed reconciliation: reads=%d cursor=%s error=%v", reads-before, next, err)
				}
				admitted = completedRefreshItems(nil, admitted, result, normalized)
				cursor = next
				if batch == 0 {
					switch mutation {
					case "insert", "newer_activity":
						population = append([]int{999}, population...)
					case "delete":
						population = population[1:]
					case "reorder":
						population = append([]int{51}, append(population[:50:50], population[51:]...)...)
					}
				}
				if batch < 3 && cursor == "" {
					t.Fatal("offset-only traversal falsely reported completeness")
				}
				if cursor == "" {
					break
				}
			}
			if cursor != "" {
				t.Fatal("stable source never completed reconciliation")
			}
			seen := map[string]bool{}
			for _, item := range admitted {
				if seen[item.Key.NativeID] {
					t.Fatal("duplicate admission after reconciliation")
				}
				seen[item.Key.NativeID] = true
			}
			for _, number := range population {
				if mutation == "newer_activity" && number == 999 {
					if seen["999"] {
						t.Fatal("newer activity entered the fixed window")
					}
					continue
				}
				if !seen[fmt.Sprint(number)] {
					t.Fatalf("surviving ID %d was skipped", number)
				}
			}
		})
	}
}

func nativeManifestFixture(item collection.BatchItem) collection.BatchItem {
	var nativeID uint64
	_, _ = fmt.Sscan(item.Key.NativeID, &nativeID)
	item.NativeConnectionID = 1
	item.RawDataOrigin = &common.RawDataOrigin{RawDataTable: "_raw_gitlab_pipeline_detail",
		RawDataParams: `{"connectionId":1}`, RawDataId: nativeID}
	return item
}

func TestCompletedRefreshManifestIncludesPriorSealedWindow(t *testing.T) {
	key := func(id string) collection.NativeKey {
		return collection.NativeKey{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "gitlab",
			ConnectionID: "connection", Scope: "7", Kind: "issue", NativeID: id}
	}
	prior := []collection.BatchItem{{Key: key("earlier")}, {Key: key("updated")}, {Key: key("excluded")}}
	latest := collection.BatchItem{Key: key("updated"), Revision: "new"}
	remaining := collection.BatchItem{Key: key("last")}
	current := collection.Reconciled{Allowed: []collection.NativeRecord{{Key: key("updated")}, {Key: key("last")}},
		Exclusions: []collection.Exclusion{{Key: key("excluded")}}}
	got := completedRefreshItems([]collection.BatchItem{latest}, prior, current,
		map[collection.NativeKey]collection.BatchItem{key("updated"): latest, key("last"): remaining})
	observed := map[string]collection.BatchItem{}
	for _, item := range got {
		if _, duplicate := observed[item.Key.NativeID]; duplicate {
			t.Fatal("completed manifest repeated a native ID")
		}
		observed[item.Key.NativeID] = item
	}
	if len(observed) != 3 || observed["earlier"].Key.NativeID != "earlier" ||
		observed["last"].Key.NativeID != "last" || observed["updated"].Revision != "new" {
		t.Fatalf("completed manifest lost or superseded a sealed window: %+v", observed)
	}
}

func TestCompletedRefreshPrefersCurrentOriginForUnchangedRecord(t *testing.T) {
	key := collection.NativeKey{Tool: "gitlab", NativeID: "42"}
	prior := collection.BatchItem{Key: key, Revision: "same", NativeConnectionID: 1}
	currentItem := collection.BatchItem{Key: key, Revision: "same", NativeConnectionID: 2}
	got := completedRefreshItems(nil, []collection.BatchItem{prior}, collection.Reconciled{Allowed: []collection.NativeRecord{{Key: key}}}, map[collection.NativeKey]collection.BatchItem{key: currentItem})
	if len(got) != 1 || got[0].NativeConnectionID != 2 {
		t.Fatal("unchanged record reused stale origin")
	}
}

func TestPartialRefreshIncludesUnchangedAuthorizedObservations(t *testing.T) {
	key := collection.NativeKey{Tool: "github", Kind: "deployment_observation", NativeID: "91:101"}
	item := collection.BatchItem{Key: key, Revision: "unchanged", NativeConnectionID: 2}
	current := collection.Reconciled{Allowed: []collection.NativeRecord{{Key: key}}}
	got := completedRefreshItems(nil, nil, current, map[collection.NativeKey]collection.BatchItem{key: item})
	if len(got) != 1 || got[0].Revision != item.Revision || got[0].NativeConnectionID != 2 {
		t.Fatal("partial batch lost unchanged observation or its current authority")
	}
	current.Allowed = nil
	current.Exclusions = []collection.Exclusion{{Key: key}}
	if got := completedRefreshItems(nil, nil, current, map[collection.NativeKey]collection.BatchItem{key: item}); len(got) != 0 {
		t.Fatal("partial batch included excluded observation")
	}
}

func TestGithubPipelineFeedDoesNotScanOrRepublishLegacyStories(t *testing.T) {
	kinds, err := pageKinds("github", 100, "pipeline.runs.v1")
	if err != nil || !reflect.DeepEqual(kinds, []collectionPageKind{{kind: "repository", limit: 100}, {kind: "workflow_run", limit: 1}}) {
		t.Fatalf("pipeline feed scans unrelated story history: %+v %v", kinds, err)
	}
	var retained []collection.BatchItem
	for _, kind := range []string{"repository", "issue", "pull_request", "story_issue", "cicd_pipelines", "cicd_tasks"} {
		retained = append(retained, collection.BatchItem{Key: collection.NativeKey{Kind: kind}, Revision: "sealed"})
	}
	got := githubPipelineItems(retained)
	if len(got) != 3 || got[0].Key.Kind != "repository" || got[1].Key.Kind != "cicd_pipelines" || got[2].Key.Kind != "cicd_tasks" || got[1].Revision != "sealed" {
		t.Fatalf("pipeline refresh lost its evidence or retained stories: %+v", got)
	}
	legacy, err := pageKinds("github", 100)
	if err != nil || len(legacy) != 4 {
		t.Fatal("legacy unscoped collection changed")
	}
}
