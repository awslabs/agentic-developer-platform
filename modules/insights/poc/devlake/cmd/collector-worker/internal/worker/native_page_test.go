package worker

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

type nativeReadConnector struct{}
type nativeReadConn struct{}
type nativeReadRows struct{ used bool }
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

func (nativeReadConnector) Connect(context.Context) (driver.Conn, error) {
	return nativeReadConn{}, nil
}
func (nativeReadConnector) Driver() driver.Driver { return nativeReadDriver{} }

type nativeReadDriver struct{}

func (nativeReadDriver) Open(string) (driver.Conn, error)  { return nativeReadConn{}, nil }
func (nativeReadConn) Prepare(string) (driver.Stmt, error) { return nil, errors.New("no statements") }
func (nativeReadConn) Close() error                        { return nil }
func (nativeReadConn) Begin() (driver.Tx, error)           { return nil, errors.New("no transactions") }
func (nativeReadConn) QueryContext(_ context.Context, query string, arguments []driver.NamedValue) (driver.Rows, error) {
	if query != "SELECT generation, state FROM devlake_meta.collection_generations WHERE cell_id = $1" ||
		len(arguments) != 1 || arguments[0].Value != "cell" {
		return nil, errors.New("unscoped generation query")
	}
	return &nativeReadRows{}, nil
}
func (*nativeReadRows) Columns() []string { return []string{"generation", "state"} }
func (*nativeReadRows) Close() error      { return nil }
func (rows *nativeReadRows) Next(values []driver.Value) error {
	if rows.used {
		return io.EOF
	}
	rows.used = true
	values[0], values[1] = int64(7), "collecting"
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
