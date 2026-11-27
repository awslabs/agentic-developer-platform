package collection

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"github.com/jackc/pgx/v5/pgconn"
)

type CheckpointUpdate struct {
	SourceKey      string  `json:"source_key"`
	ExpectedCursor *string `json:"expected_cursor"`
	NextCursor     string  `json:"next_cursor"`
}

func SourceCheckpointKey(source Source) string {
	generation := int64(0)
	if source.FeedMode != "" {
		generation = source.BindingGeneration
	}
	encoded, _ := json.Marshal(struct {
		CellID            string
		TenantID          string
		ProjectID         string
		Tool              string
		ConnectionID      string
		Scope             string
		FeedMode          string `json:",omitempty"`
		BindingGeneration int64  `json:",omitempty"`
	}{source.CellID, source.TenantID, source.ProjectID, source.Tool, source.ConnectionID, source.Scope, source.FeedMode, generation})
	return string(encoded)
}

func SealPreparedBatch(ctx context.Context, db *sql.DB, sources []Source, authority Authority,
	batch PreparedBatch, checkpoints []CheckpointUpdate) (string, error) {
	return PersistAndSealPreparedBatch(ctx, db, sources, authority, batch, checkpoints, nil)
}

func PersistAndSealPreparedBatch(ctx context.Context, db *sql.DB, sources []Source, authority Authority,
	batch PreparedBatch, checkpoints []CheckpointUpdate, persist func(*sql.Tx) error) (string, error) {
	if err := CheckFlags(); err != nil {
		return "", err
	}
	if db == nil || authority == nil || !validEvidenceSources(sources) ||
		len(checkpoints) != len(sources) ||
		VerifyPreparedBatch(batch) != nil {
		return "", ErrBatch
	}
	for _, source := range sources {
		if expandedEvidenceTool(source.Tool) && (len(batch.SourceKeys) != len(sources) || len(batch.SourceBindings) != len(sources)) {
			return "", ErrBatch
		}
	}
	allowed := make(map[NativeKey]bool, len(sources))
	checkpointKeys := make(map[string]bool, len(sources))
	for index, source := range sources {
		if source.CellID != batch.CellID || source.TenantID == "" || source.ProjectID == "" ||
			!supportedEvidenceTool(source.Tool) || source.ConnectionID == "" || source.Scope == "" ||
			source.TenantID != sources[0].TenantID || source.ProjectID != sources[0].ProjectID ||
			checkpoints[index].SourceKey != SourceCheckpointKey(source) ||
			checkpoints[index].NextCursor == "" || checkpointKeys[checkpoints[index].SourceKey] {
			return "", ErrBatch
		}
		checkpointKeys[checkpoints[index].SourceKey] = true
		if len(batch.SourceBindings) > 0 && batch.SourceBindings[checkpoints[index].SourceKey] !=
			(ObservationBinding{source.BindingID, source.BindingGeneration, source.BindingRevision}) {
			return "", ErrBatch
		}
		allowed[NativeKey{CellID: source.CellID, TenantID: source.TenantID, ProjectID: source.ProjectID,
			Tool: source.Tool, ConnectionID: source.ConnectionID, Scope: source.Scope}] = true
		if err := currentSource(ctx, source, authority); err != nil {
			return "", err
		}
	}
	for _, item := range batch.Items {
		key := item.Key
		key.Kind, key.NativeID = "", ""
		if !allowed[key] {
			return "", ErrBatch
		}
	}
	checkpointPayload, err := json.Marshal(checkpoints)
	for _, key := range batch.SourceKeys {
		if !checkpointKeys[key] {
			return "", ErrBatch
		}
	}
	if err != nil {
		return "", ErrBatch
	}
	items := make([][]byte, len(batch.ItemPayloads))
	for index, payload := range batch.ItemPayloads {
		items[index] = bytes.Clone(payload)
	}
	manifest := bytes.Clone(batch.ManifestPayload)
	transaction, err := db.BeginTx(ctx, nil)
	if err != nil {
		return "", ErrBatch
	}
	defer transaction.Rollback()
	if persist != nil {
		if _, err := transaction.ExecContext(ctx, "SELECT devlake_meta.lock_generation($1, $2)", batch.CellID, batch.Generation); err != nil {
			return "", ErrBatch
		}
		if err := persist(transaction); err != nil {
			return "", batchDatabaseError("persist", err)
		}
	}
	var returned []byte
	if err := transaction.QueryRowContext(ctx,
		"SELECT devlake_meta.seal_batch($1, $2, $3, $4::bytea[], $5::bytea, $6::jsonb)",
		batch.CellID, batch.Generation, batch.BatchID, items, manifest, checkpointPayload).Scan(&returned); err != nil {
		return "", batchDatabaseError("seal", err)
	}
	if hex.EncodeToString(returned) != batch.ContentSHA256 {
		return "", ErrBatch
	}
	if err := CheckFlags(); err != nil {
		return "", err
	}
	for _, source := range sources {
		if err := currentSource(ctx, source, authority); err != nil {
			return "", err
		}
	}
	if err := transaction.Commit(); err != nil {
		return "", ErrBatch
	}
	return batch.ContentSHA256, nil
}

// BatchDatabaseError reports only bounded SQL codes and known schema invariants.
// Driver messages, SQL detail and native payloads never leave the process.
type BatchDatabaseError struct{ stage string }

func (e *BatchDatabaseError) Error() string           { return "collection_batch_" + e.stage }
func (e *BatchDatabaseError) Unwrap() error           { return ErrBatch }
func (e *BatchDatabaseError) DiagnosticStage() string { return e.stage }
func batchDatabaseError(operation string, err error) error {
	stage := operation + "_database"
	var pg *pgconn.PgError
	if errors.As(err, &pg) {
		switch pg.Code {
		case "40001", "42501", "23505", "23503", "23514", "P0001":
			stage += "_" + pg.Code
		}
		switch pg.Message {
		case "invalid feed-qualified source coverage":
			stage += "_feed_coverage"
		case "expanded native record requires scoped raw origin without inferred links":
			stage += "_raw_origin"
		case "checkpoint changed":
			stage += "_checkpoint"
		case "sealed batch conflict":
			stage += "_batch_conflict"
		case "batch item identity or digest mismatch":
			stage += "_identity"
		}
	}
	return &BatchDatabaseError{stage: stage}
}
