package worker

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/sourceapi"
	"github.com/apache/devlake/core/models/common"
)

func collectAndProcessNative(ctx context.Context, gateway *Gateway, writer *sql.DB, source collection.Source,
	job collection.Job, generation int64) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, error) {
	result, items, _, err := collectAndProcessNativeWindow(ctx, gateway, writer, source, job, generation, "", false)
	return result, items, err
}

func collectAndProcessNativeWindow(ctx context.Context, gateway *Gateway, writer *sql.DB, source collection.Source,
	job collection.Job, generation int64, cursor string, refresh bool) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, string, error) {
	raw, _, next, err := collectWindow(ctx, gateway, writer, source, job, generation, cursor, refresh)
	if err != nil {
		return collection.Reconciled{}, nil, "", traceError("native_process_24", err)
	}
	if len(raw.Allowed) == 0 {
		return raw, map[collection.NativeKey]collection.BatchItem{}, next, nil
	}
	var converted []collection.BatchItem
	_, _, err = stageAndProcessNativeRows(ctx, writer, source, generation, gateway, raw.Allowed,
		func(ctx context.Context, transaction *sql.Tx, nativeID uint64, origins map[collection.NativeKey]common.RawDataOrigin) error {
			if err := seedNativeScope(ctx, transaction, source, nativeID, raw.Allowed, origins); err != nil {
				return err
			}
			if err := invokeNativeTasks(ctx, transaction, source, nativeID); err != nil {
				return err
			}
			var err error
			converted, err = readNativeDomainRows(ctx, transaction, source, nativeID, raw.Allowed, origins,
				fmt.Sprint(gateway.Contexts[source].PolicyRevision))
			return err
		})
	if err != nil {
		return collection.Reconciled{}, nil, "", traceError("native_process_41", err)
	}
	result := collection.Reconciled{Allowed: make([]collection.NativeRecord, 0, len(converted))}
	items := make(map[collection.NativeKey]collection.BatchItem, len(converted))
	for _, item := range converted {
		if _, exists := items[item.Key]; exists {
			return collection.Reconciled{}, nil, "", traceError("native_process_47", collection.ErrIncomplete)
		}
		items[item.Key] = item
		result.Allowed = append(result.Allowed, collection.NativeRecord{Key: item.Key, Revision: item.Revision, Payload: item.NativeBytes})
	}
	return result, items, next, nil
}

func collectAndProcessStory(ctx context.Context, gateway *Gateway, writer, reader *sql.DB, source collection.Source,
	job collection.Job, generation int64) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, error) {
	current, items, _, err := collectAndProcessStoryWindow(ctx, gateway, writer, reader, source, job, generation, "", false)
	return current, items, err
}

func collectAndProcessStoryWindow(ctx context.Context, gateway *Gateway, writer, reader *sql.DB, source collection.Source,
	job collection.Job, generation int64, cursor string, refresh bool) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, string, error) {

	if !job.StoryHistory || source.Tool != "github" && source.Tool != "gitlab" {
		return collection.Reconciled{}, nil, "", traceError("native_process_58", collection.ErrIncomplete)
	}
	var history []collection.BatchItem
	if refresh && cursor != "" {
		stored, err := collection.ReadCollectedDomainHistory(ctx, reader, []collection.Source{source}, gateway, job.Cutoff, time.Now().UTC())
		if err != nil {
			return collection.Reconciled{}, nil, "", err
		}
		history = stored.Items
	}
	raw, normalized, next, err := collectWindow(ctx, gateway, writer, source, job, generation, cursor, refresh, history...)
	if err != nil || len(raw.Allowed) == 0 {
		return raw, normalized, next, traceError("native_process_62", err)
	}
	if err := collection.VerifyStoryRevisions(ctx, reader, source, gateway, normalized); err != nil {
		return collection.Reconciled{}, nil, "", traceError("native_process_65", err)
	}
	parents := make(map[collection.NativeKey]StoryParent)
	for key, item := range normalized {
		if source.Tool != "github" || key.Kind != "story_review" {
			continue
		}
		var review, parent sourceapi.Record
		if json.Unmarshal(item.NormalizedBytes, &review) != nil || review.Story == nil {
			return collection.Reconciled{}, nil, "", traceError("native_process_74", collection.ErrIncomplete)
		}
		parentKey := key
		parentKey.Kind, parentKey.NativeID = "story_merge", review.Story.ParentID
		parentItem, present := normalized[parentKey]
		if !present {
			for _, item := range history {
				if item.Key == parentKey {
					parentItem = item
					break
				}
			}
		}
		if json.Unmarshal(parentItem.NormalizedBytes, &parent) != nil || parent.Story == nil || parent.ID != review.Story.ParentID {
			return collection.Reconciled{}, nil, "", traceError("native_process_79", collection.ErrIncomplete)
		}
		parents[key] = StoryParent{ID: parent.ID, Number: parent.Story.NativeNumber}
	}
	origins, nativeID, err := stageAndProcessNativeRowsWithParents(ctx, writer, source, generation, gateway, raw.Allowed, parents,
		func(ctx context.Context, transaction *sql.Tx, nativeID uint64, origins map[collection.NativeKey]common.RawDataOrigin) error {
			if len(origins) != len(raw.Allowed) {
				return collection.ErrIncomplete
			}
			if err := invokeNativeTasksMode(ctx, transaction, source, nativeID, true); err != nil {
				return err
			}
			for _, record := range raw.Allowed {
				var table string
				switch record.Key.Kind {
				case "story_issue":
					table = "issues"
				case "story_merge":
					table = "pull_requests"
				default:
					continue
				}
				origin := origins[record.Key]
				var count int
				if err := transaction.QueryRowContext(ctx, "SELECT count(*) FROM public."+table+
					" WHERE _raw_data_table = $1 AND _raw_data_params = $2 AND _raw_data_id = $3",
					origin.RawDataTable, origin.RawDataParams, origin.RawDataId).Scan(&count); err != nil || count != 1 {
					return collection.ErrIncomplete
				}
			}
			return nil
		})
	if err != nil || nativeID == 0 {
		return collection.Reconciled{}, nil, "", traceError("native_process_112", collection.ErrIncomplete)
	}
	for _, record := range raw.Allowed {
		origin, exists := origins[record.Key]
		item, selected := normalized[record.Key]
		var decoded sourceapi.Record
		if !exists || !selected || origin.RawDataId == 0 || json.Unmarshal(item.NormalizedBytes, &decoded) != nil ||
			decoded.Story == nil || decoded.Story.SourceID != source.Scope || decoded.ID != record.Key.NativeID ||
			decoded.Kind != record.Key.Kind || decoded.Revision != record.Revision || string(decoded.Raw) != string(record.Payload) {
			return collection.Reconciled{}, nil, "", traceError("native_process_121", collection.ErrIncomplete)
		}
		item.NativeConnectionID = nativeID
		item.RawDataOrigin = &origin
		item.FieldMapVersion = "story-history/1"
		item.PolicyVersion = fmt.Sprint(gateway.Contexts[source].PolicyRevision)
		normalized[record.Key] = item
	}
	return raw, normalized, next, nil
}
func collectAndProcessGithub(ctx context.Context, gateway *Gateway, writer *sql.DB, source collection.Source,
	job collection.Job, generation int64) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, error) {
	result, items, _, err := collectAndProcessGithubWindow(ctx, gateway, writer, source, job, generation, "", false)
	return result, items, traceError("native_process_135", err)
}

func collectAndProcessGithubWindow(ctx context.Context, gateway *Gateway, writer *sql.DB, source collection.Source,
	job collection.Job, generation int64, cursor string, refresh bool) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, string, error) {
	raw, normalized, next, err := collectWindow(ctx, gateway, writer, source, job, generation, cursor, refresh)
	if err != nil {
		return collection.Reconciled{}, nil, "", traceError("native_process_142", err)
	}
	var actions []collection.NativeRecord
	legacy := raw.Allowed[:0:0]
	for _, record := range raw.Allowed {
		switch record.Key.Kind {
		case "workflow_run":
			actions = append(actions, record)
		case "workflow_job":
			actions = append(actions, record)
		default:
			legacy = append(legacy, record)
		}
	}
	if len(actions) == 0 {
		return raw, normalized, next, nil
	}
	groups, err := githubAttemptGroups(actions)
	if err != nil {
		return collection.Reconciled{}, nil, "", traceError("native_process_161", collection.ErrIncomplete)
	}
	var converted []collection.BatchItem
	for _, group := range groups {
		_, _, err = stageAndProcessNativeRows(ctx, writer, source, generation, gateway, group.records,
			func(ctx context.Context, transaction *sql.Tx, nativeID uint64, origins map[collection.NativeKey]common.RawDataOrigin) error {
				if err := seedNativeScope(ctx, transaction, source, nativeID, group.records, origins); err != nil {
					return err
				}
				if err := invokeNativeTasks(ctx, transaction, source, nativeID); err != nil {
					return err
				}
				items, err := readNativeDomainRows(ctx, transaction, source, nativeID, group.records, origins,
					fmt.Sprint(gateway.Contexts[source].PolicyRevision))
				if err != nil {
					return err
				}
				if err := sealGithubAttempt(ctx, transaction, source, generation, group, items); err != nil {
					return err
				}
				converted = append(converted, items...)
				return nil
			})
		if err != nil {
			return collection.Reconciled{}, nil, "", traceError("native_process_185", err)
		}
	}
	raw.Allowed = legacy
	for _, item := range converted {
		if _, exists := normalized[item.Key]; exists {
			return collection.Reconciled{}, nil, "", traceError("native_process_191", collection.ErrIncomplete)
		}
		normalized[item.Key] = item
		raw.Allowed = append(raw.Allowed, collection.NativeRecord{Key: item.Key, Revision: item.Revision, Payload: item.NativeBytes})
	}
	return raw, normalized, next, nil
}
