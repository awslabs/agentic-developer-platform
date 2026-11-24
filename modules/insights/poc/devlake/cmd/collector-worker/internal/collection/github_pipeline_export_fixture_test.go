package collection

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"os"
	"testing"

	"github.com/apache/devlake/core/models/common"
	"github.com/apache/devlake/core/models/domainlayer"
	"github.com/apache/devlake/core/models/domainlayer/devops"
)

func TestGithubPipelineExportPythonFixture(test *testing.T) {
	for _, mode := range []string{"", "pipeline.runs.v1"} {
		test.Run(mode, func(test *testing.T) {
			testGithubPipelineExportPythonFixture(test, mode)
		})
	}
}

func testGithubPipelineExportPythonFixture(test *testing.T, mode string) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	source := expandedSource("github", "opaque-github")
	source.Scope, source.GrantID, source.Consumer = "42", "export-grant", "insights"
	source.FeedMode = mode
	var items []BatchItem
	for _, kind := range []string{"repository", "issue", "pull_request"} {
		items = append(items, BatchItem{
			Key: NativeKey{CellID: source.CellID, TenantID: source.TenantID, ProjectID: source.ProjectID,
				Tool: source.Tool, ConnectionID: source.ConnectionID, Scope: source.Scope, Kind: kind, NativeID: "42"},
			Revision: "record-r2", NativeBytes: []byte(`{"id":42}`), NormalizedBytes: []byte(`{"id":42}`),
			PolicyVersion: "policy-7", FieldMapVersion: "devlake-pinned", SchemaVersion: "schema-v2",
		})
	}
	pipeline := &devops.CICDPipeline{DomainEntity: domainlayer.DomainEntity{Id: "github:GithubRun:1:42:91"},
		Name: "mixed-export-run", Status: "DONE", Result: "SUCCESS", OriginalStatus: "COMPLETED", OriginalResult: "SUCCESS"}
	pipeline.RawDataOrigin = common.RawDataOrigin{RawDataTable: "_raw_github_api_runs", RawDataParams: `{"connectionId":1}`, RawDataId: 21}
	runItem, err := NativeDomainBatchItem(source, 1, "attempt-1", pipeline,
		json.RawMessage(`{"id":91,"run_attempt":1,"repository":{"id":42},"status":"completed","conclusion":"success"}`),
		"policy-7", "github-actions-v1", "schema-v2")
	if err != nil {
		test.Fatal(err)
	}
	runItem.Key.NativeID = "github:GithubRun:opaque-github:42:91:1"
	task := &devops.CICDTask{DomainEntity: domainlayer.DomainEntity{Id: "github:GithubJob:1:91:501"},
		PipelineId: pipeline.Id, Name: "mixed-export-job", Status: "DONE", Result: "SUCCESS"}
	task.RawDataOrigin = common.RawDataOrigin{RawDataTable: "_raw_github_api_jobs", RawDataParams: `{"connectionId":1}`, RawDataId: 22}
	jobItem, err := NativeDomainBatchItem(source, 1, "job-1", task,
		json.RawMessage(`{"id":501,"run_id":91,"run_attempt":1,"status":"completed","conclusion":"success"}`),
		"policy-7", "github-actions-v1", "schema-v2")
	if err != nil {
		test.Fatal(err)
	}
	jobItem.Key.NativeID = "github:GithubJob:opaque-github:42:91:1:501"
	items = append(items, runItem, jobItem)
	sources := []Source{source}
	batch, err := PrepareSourceBatch("12345678-1234-1234-1234-123456789012", "cell", 2, items, sources)
	if err != nil {
		test.Fatal(err)
	}
	state := &sealState{stored: map[string]storedSeal{}}
	reader := sql.OpenDB(sealConnector{state})
	defer reader.Close()
	storeExportFixture(batch, state, len(batch.Items))
	exported, err := ExportAuthorizedPage(context.Background(), reader, batch.CellID, batch.BatchID,
		sources, "", MaxExportPageItems, MaxExportPageBytes, &policyFixture{})
	if err != nil {
		test.Fatal(err)
	}
	encoded, err := json.Marshal(exported)
	if err != nil {
		test.Fatal(err)
	}
	filename := "testdata/github-pipeline-export.json"
	if mode != "" {
		filename = "testdata/github-pipeline-feed-export.json"
	}
	fixture, err := os.ReadFile(filename)
	if err != nil || !bytes.Equal(bytes.TrimSpace(fixture), encoded) {
		test.Fatalf("%s must match the real sealed exporter: %v\n%s", filename, err, encoded)
	}
}
