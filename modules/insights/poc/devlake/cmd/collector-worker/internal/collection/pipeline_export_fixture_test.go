package collection

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"os"
	"testing"
)

func TestPipelineExportPythonFixture(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	sources := []Source{expandedSource("gitlab", "opaque-gitlab"), expandedSource("jenkins", "opaque-jenkins")}
	for index := range sources {
		sources[index].GrantID, sources[index].Consumer = "export-grant", "insights"
	}
	items := []BatchItem{
		pipelineItem(test, sources[0], "gitlab:GitlabPipeline:1:7", "failed", ""),
		pipelineItem(test, sources[1], "jenkins:JenkinsBuild:1:api#7", "false", "UNSTABLE"),
	}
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
	fixture, err := os.ReadFile("testdata/pipeline-export.json")
	if err != nil || !bytes.Equal(bytes.TrimSpace(fixture), encoded) {
		test.Fatalf("pipeline-export.json must match the real sealed exporter: %v\n%s", err, encoded)
	}
}
