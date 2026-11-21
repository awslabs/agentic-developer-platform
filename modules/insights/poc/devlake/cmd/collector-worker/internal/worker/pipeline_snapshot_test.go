package worker

import (
	"crypto/sha256"
	"encoding/hex"
	"testing"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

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
