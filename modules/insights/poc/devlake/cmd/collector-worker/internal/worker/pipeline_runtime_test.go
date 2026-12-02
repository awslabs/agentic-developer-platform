package worker

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"database/sql/driver"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/celldb"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

type emptySealedConnector struct {
	batch  collection.PreparedBatch
	cursor string
}
type emptySealedConnection struct {
	batch  collection.PreparedBatch
	cursor string
}

func TestPipelineSelectionMatchesEverySource(t *testing.T) {
	for _, scenario := range []struct {
		tools []string
		want  bool
	}{
		{[]string{"gitlab"}, true},
		{[]string{"jenkins"}, true},
		{[]string{"gitlab", "gitlab"}, true},
		{[]string{"jenkins", "gitlab"}, true},
		{[]string{"github"}, true},
		{[]string{"github", "gitlab"}, true},
		{[]string{"gitlab", "jira"}, false},
	} {
		sources := make([]collection.Source, len(scenario.tools))
		for index, tool := range scenario.tools {
			sources[index].Tool = tool
		}
		if pipelineSelection(sources) != scenario.want {
			t.Fatalf("pipeline selection %v: want %t", scenario.tools, scenario.want)
		}
	}
}

type emptySealedTx struct{}
type emptySealedRows struct {
	batch    collection.PreparedBatch
	manifest bool
	read     bool
	index    int
}

func (connector emptySealedConnector) Connect(context.Context) (driver.Conn, error) {
	return emptySealedConnection{connector.batch, connector.cursor}, nil
}
func (connector emptySealedConnector) Driver() driver.Driver { return connector }
func (connector emptySealedConnector) Open(string) (driver.Conn, error) {
	return emptySealedConnection{connector.batch, connector.cursor}, nil
}
func (connection emptySealedConnection) Prepare(string) (driver.Stmt, error) {
	return nil, errors.New("unavailable")
}
func (connection emptySealedConnection) Close() error              { return nil }
func (connection emptySealedConnection) Begin() (driver.Tx, error) { return emptySealedTx{}, nil }
func (connection emptySealedConnection) BeginTx(context.Context, driver.TxOptions) (driver.Tx, error) {
	return emptySealedTx{}, nil
}
func (emptySealedTx) Commit() error   { return nil }
func (emptySealedTx) Rollback() error { return nil }
func (connection emptySealedConnection) QueryContext(_ context.Context, query string, args []driver.NamedValue) (driver.Rows, error) {
	if len(args) != 2 || args[0].Value != connection.batch.CellID {
		return nil, errors.New("wrong sealed batch")
	}
	if strings.Contains(query, "FROM devlake_meta.collection_checkpoints WHERE") {
		if connection.cursor == "" || args[1].Value != connection.batch.SourceKeys[0] {
			return nil, errors.New("unscoped checkpoint")
		}
		return &checkpointSealedRows{cursor: connection.cursor, batchID: connection.batch.BatchID}, nil
	}
	if args[1].Value != connection.batch.BatchID {
		return nil, errors.New("wrong sealed batch")
	}
	if strings.Contains(query, "FROM devlake_meta.collection_batch_manifests WHERE") {
		return &emptySealedRows{batch: connection.batch, manifest: true}, nil
	}
	if strings.Contains(query, "FROM devlake_meta.collection_batch_items AS item") {
		return &emptySealedRows{batch: connection.batch}, nil
	}
	return nil, errors.New("unexpected SQL read")
}
func (rows *emptySealedRows) Columns() []string {
	if rows.manifest {
		return []string{"manifest_payload", "content_digest", "generation", "item_count"}
	}
	return []string{"item_payload", "payload_digest"}
}
func (rows *emptySealedRows) Close() error { return nil }
func (rows *emptySealedRows) Next(values []driver.Value) error {
	if rows.manifest {
		if rows.read {
			return io.EOF
		}
		rows.read = true
		digest, _ := hex.DecodeString(rows.batch.ContentSHA256)
		values[0], values[1], values[2], values[3] = rows.batch.ManifestPayload, digest, rows.batch.Generation, int64(len(rows.batch.Items))
		return nil
	}
	if rows.index >= len(rows.batch.ItemPayloads) {
		return io.EOF
	}
	payload := rows.batch.ItemPayloads[rows.index]
	digest := sha256.Sum256(payload)
	values[0], values[1] = payload, digest[:]
	rows.index++
	return nil
}

type checkpointSealedRows struct {
	cursor  string
	batchID string
	read    bool
}

func (*checkpointSealedRows) Columns() []string { return []string{"cursor_value", "batch_id"} }
func (*checkpointSealedRows) Close() error      { return nil }
func (rows *checkpointSealedRows) Next(values []driver.Value) error {
	if rows.read {
		return io.EOF
	}
	rows.read = true
	values[0], values[1] = rows.cursor, rows.batchID
	return nil
}

func TestCompletedEmptyBatchReachesPublisherThroughDirectAndPollingRecovery(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	sources := []collection.Source{}
	for _, provider := range []string{"gitlab", "jenkins"} {
		sources = append(sources, collection.Source{Tool: provider, TenantID: "tenant", ProjectID: "project", CellID: "cell",
			ConnectionID: "connection-" + provider, BindingID: "binding-" + provider, BindingGeneration: 2, BindingRevision: 1,
			GrantID: "export-" + provider, Consumer: "worker", Scope: "scope-" + provider})
	}
	batch, err := collection.PrepareSourceBatch(batchIdentity("job", "attempt"), "cell", 2, nil, sources)
	if err != nil {
		test.Fatal(err)
	}
	receipt := Result{BatchID: batch.BatchID, ContentDigest: batch.ContentSHA256, Items: 0}
	opened, published, acknowledged, pickups := 0, 0, 0, 0
	var destination string
	ctx, cancel := context.WithCancel(test.Context())
	defer cancel()
	server := httptest.NewTLSServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		response.Header().Set("Content-Type", "application/json")
		var result any
		switch request.URL.Path {
		case "/internal/v1/collection-jobs/pickup":
			pickups++
			if pickups == 1 {
				result = map[string]any{"job": map[string]any{"job_id": "job", "tenant_id": "tenant", "recovery": true,
					"attempt_id": "attempt", "lease_fence": 1, "receipt": receipt}}
			} else {
				result = map[string]any{"job": nil}
				cancel()
			}
		case "/internal/v1/collection-jobs/tenant/job/receipt":
			result = map[string]any{"job_id": "job", "tenant_id": "tenant", "state": "succeeded", "attempt_id": "attempt",
				"lease_fence": 1, "publication_required": true, "receipt": receipt}
		case "/internal/v1/collection-jobs/tenant/job/export":
			result = map[string]any{"receipt": receipt, "cell_id": "cell", "publication_token": strings.Repeat("t", 43),
				"publication_url": destination, "contexts": []any{
					map[string]string{"provider": "gitlab", "operation_id": "child-gitlab", "attempt_id": "renewed-export-attempt"},
					map[string]string{"provider": "jenkins", "operation_id": "child-jenkins", "attempt_id": "renewed-export-attempt"}}}
		case "/internal/v1/connector-contexts/resolve":
			var selection map[string]string
			if json.NewDecoder(request.Body).Decode(&selection) != nil {
				test.Error("invalid context request")
			}
			result = map[string]string{"handle": selection["provider"]}
		case "/internal/v1/connector-contexts/gitlab", "/internal/v1/connector-contexts/jenkins":
			provider := strings.TrimPrefix(request.URL.Path, "/internal/v1/connector-contexts/")
			kind := map[string]string{"gitlab": "repository", "jenkins": "ci_job"}[provider]
			result = map[string]any{"context_version": 1, "tenant_id": "tenant", "project_id": "project", "cell_id": "cell",
				"grant_id": "export-" + provider, "operation_id": "child-" + provider, "attempt_id": "renewed-export-attempt", "purpose": "export",
				"binding_id": "binding-" + provider, "binding_revision": 1, "source_generation": 2, "provider": provider,
				"consumer": "worker", "lease_fence": 1, "module_generation": 1, "routing_revision": 1, "policy_revision": 1,
				"expires_at":  time.Now().Add(5 * time.Minute),
				"destination": map[string]string{"database_ref": "db", "role_ref": "role", "object_prefix": "pipeline/"},
				"source_selections": []any{map[string]string{"tenant_id": "tenant", "project_id": "project",
					"source_connection_id": "connection-" + provider, "record_id": "scope-" + provider,
					"record_type": kind, "record_revision": "rev"}}}
		case "/internal/v1/pipelines/publish":
			var body struct {
				Generation int                               `json:"generation"`
				Pages      []collection.AuthorizedExportPage `json:"pages"`
			}
			if json.NewDecoder(request.Body).Decode(&body) != nil || body.Generation != 2 || len(body.Pages) != 1 ||
				!body.Pages[0].Page.Complete || len(body.Pages[0].Page.Items) != 0 || body.Pages[0].Page.ManifestSHA256 != batch.ContentSHA256 {
				test.Error("receiver did not get the exact complete sealed export")
			}
			published++
			result = map[string]string{"dataset_version": strings.Repeat("b", 64)}
		case "/internal/v1/collection-jobs/tenant/job/published":
			var acknowledgement struct {
				AttemptID string `json:"attempt_id"`
				Fence     int    `json:"lease_fence"`
			}
			if json.NewDecoder(request.Body).Decode(&acknowledgement) != nil || acknowledgement.AttemptID != "attempt" || acknowledgement.Fence != 1 {
				test.Error("renewed export lost the original job fence")
			}
			acknowledged++
			result = map[string]string{"dataset_version": strings.Repeat("b", 64)}
		default:
			test.Errorf("unexpected callback %s", request.URL.Path)
			response.WriteHeader(404)
			return
		}
		_ = json.NewEncoder(response).Encode(result)
	}))
	defer server.Close()
	destination = server.URL + "/internal/v1/pipelines/publish"
	config := Config{CellID: "cell", TenantID: "tenant", JobID: "job", ClaimKey: "original-key",
		Cells: []Cell{{ID: "cell", DatabaseRef: "db", RoleRef: "role", Writer: "writer", Reader: "reader", ResourceID: "db-resource"}}}
	open := func(options celldb.Config) (*sql.DB, error) {
		if options.Username != "reader" {
			test.Error("publication requested provider/write authority")
		}
		opened++
		return sql.OpenDB(emptySealedConnector{batch: batch}), nil
	}
	newGateway := func() *Gateway {
		return &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil }}
	}
	got, err := Run(test.Context(), config, newGateway(), open)
	if err != nil || got != receipt || published != 1 || acknowledged != 1 {
		test.Fatalf("direct recovery failed: %+v %v", got, err)
	}
	config.TenantID, config.JobID, config.ClaimKey = "", "", ""
	if err := Poll(ctx, config, newGateway(), open, time.Millisecond); err != nil {
		test.Fatal(err)
	}
	if published != 2 || acknowledged != 2 || opened != 2 {
		test.Fatalf("polling did not publish and acknowledge: %d/%d/%d", opened, published, acknowledged)
	}
}
