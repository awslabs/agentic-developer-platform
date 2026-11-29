package worker

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/sourceapi"
)

func TestGithubRefreshWindowKeepsRunAndJobsTogether(t *testing.T) {
	until := time.Date(2026, 11, 29, 10, 0, 0, 0, time.UTC)
	later := until.Add(time.Minute)
	records := []sourceapi.Record{
		{Kind: "workflow_run", ID: "91:1", Updated: &later},
		{Kind: "workflow_job", ID: "91:1:101", Updated: &until},
		{Kind: "workflow_run", ID: "92:1", Updated: &until},
		{Kind: "workflow_job", ID: "92:1:102", Updated: &later},
		{Kind: "workflow_run", ID: "93:1", Updated: &until},
		{Kind: "workflow_job", ID: "93:1:103"},
	}
	excluded := githubWindowExclusions(records, until)
	var allowed []collection.NativeRecord
	for index, record := range records {
		if excluded[record.ID] != (index < 4) {
			t.Fatalf("attempt crossed the scan window: %s excluded=%v", record.ID, excluded)
		}
		if !excluded[record.ID] {
			allowed = append(allowed, collection.NativeRecord{Key: collection.NativeKey{Kind: record.Kind, NativeID: record.ID}})
		}
	}
	groups, err := githubAttemptGroups(allowed)
	if err != nil || len(groups) != 1 || len(groups[0].records) != 2 {
		t.Fatalf("window produced an incomplete attempt: %+v %v", groups, err)
	}
	if got := githubWindowExclusions(records, later); len(got) != 0 {
		t.Fatalf("next window did not recover deferred attempts: %v", got)
	}
}

func TestPipelineSnapshotPreservesUnchangedRecordsAndRemovals(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	source := collection.Source{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "gitlab", ConnectionID: "connection", Scope: "scope"}
	first := collection.NativeRecord{Key: collection.NativeKey{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "gitlab", ConnectionID: "connection", Scope: "scope", Kind: "pipeline", NativeID: "1"}, Revision: "old", Payload: []byte(`{"id":1}`)}
	second := first
	second.Key.NativeID = "2"
	second.Payload = []byte(`{"id":2}`)
	previous := map[collection.NativeKey]collection.RecordState{}
	for _, record := range []collection.NativeRecord{first, second} {
		digest := sha256.Sum256(record.Payload)
		previous[record.Key] = collection.RecordState{Revision: record.Revision, SHA256: hex.EncodeToString(digest[:])}
	}
	updated := second
	updated.Revision, updated.Payload = "new", []byte(`{"id":2,"status":"done"}`)
	for _, scenario := range []struct {
		name              string
		current           []collection.NativeRecord
		upserts, removals int
	}{
		{"unchanged refresh", []collection.NativeRecord{first, second}, 2, 0},
		{"partial update", []collection.NativeRecord{first, updated}, 2, 0},
		{"removal", []collection.NativeRecord{first}, 1, 1},
		{"complete empty source", nil, 0, 2},
	} {
		test.Run(scenario.name, func(test *testing.T) {
			current := collection.Reconciled{Allowed: scenario.current}
			delta, err := collection.PlanIncremental(source, 3, "old", "new", previous, current, true)
			if err != nil {
				test.Fatal(err)
			}
			snapshot, err := pipelineSnapshotPlan(source, delta, current)
			if err != nil {
				test.Fatal(err)
			}
			upserts, removals := 0, 0
			for _, change := range snapshot.Changes {
				if change.Action == "upsert" {
					upserts++
				} else {
					removals++
				}
				if scenario.name == "partial update" && change.Key == updated.Key && change.Revision != "new" {
					test.Fatal("snapshot retained the old revision")
				}
			}
			if upserts != scenario.upserts || removals != scenario.removals {
				test.Fatalf("snapshot has %d upserts and %d removals", upserts, removals)
			}
		})
	}
}

func TestGithubAttemptGroupsKeepJobsWithTheirRunBeforeNativeConversion(t *testing.T) {
	record := func(kind, id string) collection.NativeRecord {
		return collection.NativeRecord{Key: collection.NativeKey{Kind: kind, NativeID: id}}
	}
	records := []collection.NativeRecord{
		record("workflow_job", "91:2:301"), record("workflow_run", "100:1"),
		record("workflow_run", "91:2"), record("workflow_job", "91:1:300"),
		record("workflow_run", "91:1"),
	}
	groups, err := githubAttemptGroups(records)
	if err != nil || len(groups) != 3 {
		t.Fatalf("lost run or attempt group: %+v %v", groups, err)
	}
	for index, id := range []string{"91:1", "91:2", "100:1"} {
		if groups[index].records[0].Key.NativeID != id || groups[index].records[0].Key.Kind != "workflow_run" {
			t.Fatalf("native run must precede its jobs: %+v", groups[index])
		}
	}
	if groups[0].records[1].Key.NativeID != "91:1:300" || groups[1].records[1].Key.NativeID != "91:2:301" {
		t.Fatal("job crossed an attempt boundary")
	}
	for _, invalid := range [][]collection.NativeRecord{
		{record("workflow_job", "91:1:300")},
		{record("workflow_run", "91:1"), record("workflow_run", "91:1")},
		{record("workflow_run", "91:0")},
		{record("workflow_run", "91:6")},
		{record("workflow_run", "091:1")},
		{record("workflow_run", "91:1"), record("workflow_job", "91:2:300")},
	} {
		if _, err := githubAttemptGroups(invalid); !errors.Is(err, collection.ErrIncomplete) {
			t.Fatalf("unpaired or malformed attempt accepted: %+v %v", invalid, err)
		}
	}
}
