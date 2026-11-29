package worker

import (
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/sourceapi"
)

// A run and its jobs form one native attempt. Defer the whole attempt when
// any member changed after the scan window, rather than exporting orphan jobs
// or an incomplete job list. The next refresh observes it under a newer window.
func githubWindowExclusions(records []sourceapi.Record, until time.Time) map[string]bool {
	blocked := map[string]bool{}
	identity := func(record sourceapi.Record) string {
		parts := strings.SplitN(record.ID, ":", 3)
		if len(parts) < 2 {
			return ""
		}
		return parts[0] + ":" + parts[1]
	}
	for _, record := range records {
		if record.Updated != nil && record.Updated.After(until) {
			blocked[identity(record)] = true
		}
	}
	excluded := map[string]bool{}
	for _, record := range records {
		if blocked[identity(record)] {
			excluded[record.ID] = true
		}
	}
	return excluded
}

type githubAttemptGroup struct {
	runID   string
	attempt int
	records []collection.NativeRecord
	run     bool
}

func githubAttemptGroups(records []collection.NativeRecord) ([]githubAttemptGroup, error) {
	if len(records) == 0 || len(records) > 1000 {
		return nil, collection.ErrIncomplete
	}
	groups := map[string]*githubAttemptGroup{}
	for _, record := range records {
		parts := strings.Split(record.Key.NativeID, ":")
		if len(parts) != 2 && len(parts) != 3 ||
			record.Key.Kind != "workflow_run" && record.Key.Kind != "workflow_job" ||
			record.Key.Kind == "workflow_run" && len(parts) != 2 ||
			record.Key.Kind == "workflow_job" && len(parts) != 3 {
			return nil, collection.ErrIncomplete
		}
		for _, part := range parts {
			value, err := strconv.ParseUint(part, 10, 63)
			if err != nil || value == 0 || strconv.FormatUint(value, 10) != part {
				return nil, collection.ErrIncomplete
			}
		}
		attempt, _ := strconv.Atoi(parts[1])
		if attempt > 5 {
			return nil, collection.ErrIncomplete
		}
		key := parts[0] + ":" + parts[1]
		group := groups[key]
		if group == nil {
			group = &githubAttemptGroup{runID: parts[0], attempt: attempt}
			groups[key] = group
		}
		if record.Key.Kind == "workflow_run" {
			if group.run {
				return nil, collection.ErrIncomplete
			}
			group.run = true
			group.records = append([]collection.NativeRecord{record}, group.records...)
		} else {
			if len(group.records) >= 101 {
				return nil, collection.ErrIncomplete
			}
			group.records = append(group.records, record)
		}
	}
	ordered := make([]githubAttemptGroup, 0, len(groups))
	for _, group := range groups {
		if !group.run || len(group.records) > 101 {
			return nil, collection.ErrIncomplete
		}
		ordered = append(ordered, *group)
	}
	sort.Slice(ordered, func(left, right int) bool {
		leftID, _ := strconv.ParseUint(ordered[left].runID, 10, 63)
		rightID, _ := strconv.ParseUint(ordered[right].runID, 10, 63)
		if leftID != rightID {
			return leftID < rightID
		}
		return ordered[left].attempt < ordered[right].attempt
	})
	return ordered, nil
}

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
