package collection

import (
	"encoding/json"
	"testing"
)

func TestFeedCheckpointSeparatesModeAndBindingGeneration(t *testing.T) {
	source := Source{Tool: "github", CellID: "cell", TenantID: "tenant", ProjectID: "project",
		ConnectionID: "connection", Scope: "42", BindingGeneration: 1}
	legacy := SourceCheckpointKey(source)
	for _, mode := range []string{"repository.story_history.v1", "pipeline.runs.v1", "repository.deployments.v1"} {
		source.FeedMode = mode
		first := SourceCheckpointKey(source)
		if first == legacy || !validSourceKey(first, "cell") {
			t.Fatalf("invalid feed checkpoint %q", first)
		}
		source.BindingGeneration = 2
		if next := SourceCheckpointKey(source); next == first || !validSourceKey(next, "cell") {
			t.Fatalf("rebound source reused checkpoint %q", next)
		}
		source.BindingGeneration = 1
	}
	source.FeedMode = "backlog.issue_snapshot.v1"
	if validSourceKey(SourceCheckpointKey(source), "cell") {
		t.Fatal("wrong provider's feed key accepted")
	}
	source.Tool, source.FeedMode = "sonarqube", "pipeline.runs.v1"
	if validSourceKey(SourceCheckpointKey(source), "cell") {
		t.Fatal("unsupported provider's feed key accepted")
	}
	var decoded map[string]any
	if json.Unmarshal([]byte(legacy), &decoded) != nil || len(decoded) != 6 {
		t.Fatalf("legacy checkpoint changed: %q", legacy)
	}
}

func TestFeedQualifiedBatchMatchesNativeRowsWithoutChangingTheirIdentity(t *testing.T) {
	batchID, cellID, items := batchFixture()
	github := Source{CellID: cellID, TenantID: "tenant", ProjectID: "project", Tool: "github",
		ConnectionID: "github-connection", Scope: "repo", BindingID: "github-binding",
		BindingGeneration: 1, BindingRevision: 1, FeedMode: "repository.story_history.v1"}
	jira := Source{CellID: cellID, TenantID: "tenant", ProjectID: "project", Tool: "jira",
		ConnectionID: "jira-connection", Scope: "board", BindingID: "jira-binding",
		BindingGeneration: 1, BindingRevision: 1}
	batch, err := PrepareSourceBatch(batchID, cellID, 1, items, []Source{github, jira})
	if err != nil || VerifyPreparedBatch(batch) != nil || !containsSourceKey(batch.SourceKeys, SourceCheckpointKey(github)) {
		t.Fatalf("feed batch lost its sealed source binding: %v", err)
	}
	if containsSourceKey(batch.SourceKeys, SourceCheckpointKey(Source{CellID: cellID, TenantID: "tenant", ProjectID: "project",
		Tool: "github", ConnectionID: "github-connection", Scope: "repo"})) {
		t.Fatal("feed batch reused an unqualified checkpoint")
	}
}
