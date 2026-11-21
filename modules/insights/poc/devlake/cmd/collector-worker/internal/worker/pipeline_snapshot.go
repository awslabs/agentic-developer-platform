package worker

import "github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"

func pipelineSnapshotPlan(source collection.Source, delta collection.DeltaPlan, current collection.Reconciled) (collection.DeltaPlan, error) {
	snapshot, err := collection.PlanIncremental(source, delta.Generation, delta.PreviousCursor, delta.ProposedCursor,
		map[collection.NativeKey]collection.RecordState{}, current, true)
	if err != nil {
		return collection.DeltaPlan{}, err
	}
	for _, change := range delta.Changes {
		if change.Action == "delete" {
			snapshot.Changes = append(snapshot.Changes, change)
		}
	}
	return snapshot, nil
}
