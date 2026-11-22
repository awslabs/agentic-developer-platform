package worker

import (
	"context"
	"database/sql"
	"fmt"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/core/models/common"
)

func collectAndProcessNative(ctx context.Context, gateway *Gateway, writer *sql.DB, source collection.Source,
	job collection.Job, generation int64) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, error) {
	raw, _, err := collect(ctx, gateway, writer, source, job, generation)
	if err != nil {
		return collection.Reconciled{}, nil, err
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
		return collection.Reconciled{}, nil, err
	}
	result := collection.Reconciled{Allowed: make([]collection.NativeRecord, 0, len(converted))}
	items := make(map[collection.NativeKey]collection.BatchItem, len(converted))
	for _, item := range converted {
		if _, exists := items[item.Key]; exists {
			return collection.Reconciled{}, nil, collection.ErrIncomplete
		}
		items[item.Key] = item
		result.Allowed = append(result.Allowed, collection.NativeRecord{Key: item.Key, Revision: item.Revision, Payload: item.NativeBytes})
	}
	return result, items, nil
}

func collectAndProcessGithub(ctx context.Context, gateway *Gateway, writer *sql.DB, source collection.Source,
	job collection.Job, generation int64) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, error) {
	raw, normalized, err := collect(ctx, gateway, writer, source, job, generation)
	if err != nil {
		return collection.Reconciled{}, nil, err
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
		return raw, normalized, nil
	}
	groups, err := githubAttemptGroups(actions)
	if err != nil {
		return collection.Reconciled{}, nil, collection.ErrIncomplete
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
			return collection.Reconciled{}, nil, err
		}
	}
	raw.Allowed = legacy
	for _, item := range converted {
		if _, exists := normalized[item.Key]; exists {
			return collection.Reconciled{}, nil, collection.ErrIncomplete
		}
		normalized[item.Key] = item
		raw.Allowed = append(raw.Allowed, collection.NativeRecord{Key: item.Key, Revision: item.Revision, Payload: item.NativeBytes})
	}
	return raw, normalized, nil
}
