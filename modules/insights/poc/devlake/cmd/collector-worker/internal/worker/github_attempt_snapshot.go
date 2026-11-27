package worker

import (
	"context"
	"database/sql"
	"encoding/json"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func sealGithubAttempt(ctx context.Context, transaction *sql.Tx, source collection.Source, generation int64,
	group githubAttemptGroup, items []collection.BatchItem) error {
	if transaction == nil || generation < 1 || source.Tool != "github" ||
		len(items) < 1 || len(items) > 101 || len(group.records) < 1 || len(group.records) > 101 {
		return collection.ErrIncomplete
	}
	var pipelineCount int
	payloads := make([][]byte, 0, len(items))
	for _, item := range items {
		if item.Key.Kind == "cicd_pipelines" {
			pipelineCount++
		} else if item.Key.Kind != "cicd_tasks" {
			return collection.ErrIncomplete
		}
		payload, err := json.Marshal(item)
		if err != nil || len(payload) > 8*1024*1024 {
			return collection.ErrIncomplete
		}
		payloads = append(payloads, payload)
	}
	if pipelineCount != 1 {
		return collection.ErrIncomplete
	}
	rawRecords, err := json.Marshal(group.records)
	if err != nil || len(rawRecords) > 140000000 {
		return collection.ErrIncomplete
	}
	_, err = transaction.ExecContext(ctx,
		"SELECT devlake_meta.seal_github_attempt($1, $2, $3, $4::bigint, $5, $6::bytea, $7::bytea[])",
		source.CellID, generation, collection.SourceCheckpointKey(source), group.runID, group.attempt, rawRecords, payloads)
	if err != nil {
		return collection.ErrIncomplete
	}
	return nil
}
