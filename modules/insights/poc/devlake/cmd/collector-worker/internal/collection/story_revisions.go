package collection

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
)

func VerifyStoryRevisions(ctx context.Context, reader *sql.DB, source Source, authority Authority,
	items map[NativeKey]BatchItem) error {
	if reader == nil || authority == nil || !validEvidenceSources([]Source{source}) ||
		(source.Tool != "github" && source.Tool != "gitlab") || len(items) == 0 || len(items) > 1000 {
		return ErrIncomplete
	}
	if err := currentSource(ctx, source, authority); err != nil {
		return err
	}
	keys := make([]string, 0, len(items))
	for key, item := range items {
		if key != item.Key || !validKey(key, source, source.ConnectionID) ||
			item.Revision == "" || len(item.NativeBytes) == 0 || len(item.NormalizedBytes) == 0 {
			return ErrIncomplete
		}
		encoded, err := json.Marshal(key)
		if err != nil {
			return ErrIncomplete
		}
		keys = append(keys, string(encoded))
	}
	transaction, err := reader.BeginTx(ctx, &sql.TxOptions{ReadOnly: true, Isolation: sql.LevelRepeatableRead})
	if err != nil {
		return ErrIncomplete
	}
	defer transaction.Rollback()
	rows, err := transaction.QueryContext(ctx, `SELECT item.item_key, item.item_payload, item.native_payload,
		item.normalized_payload, item.payload_digest
		FROM devlake_meta.collection_batch_items AS item
		JOIN devlake_meta.collection_batch_manifests AS manifest ON manifest.batch_id = item.batch_id
		WHERE manifest.cell_id = $1 AND item.item_key::jsonb = ANY($2::text[]::jsonb[])
		ORDER BY manifest.generation DESC LIMIT 100001`, source.CellID, keys)
	if err != nil {
		return ErrIncomplete
	}
	count, totalBytes := 0, 0
	for rows.Next() {
		var key string
		var payload, native, normalized, digest []byte
		if rows.Scan(&key, &payload, &native, &normalized, &digest) != nil {
			rows.Close()
			return ErrIncomplete
		}
		count++
		totalBytes += len(payload)
		actual := sha256.Sum256(payload)
		if count > 100000 || totalBytes > 64*1024*1024 || !bytes.Equal(actual[:], digest) {
			rows.Close()
			return ErrIncomplete
		}
		var old BatchItem
		if json.Unmarshal(payload, &old) != nil || !bytes.Equal(old.NativeBytes, native) ||
			!bytes.Equal(old.NormalizedBytes, normalized) {
			rows.Close()
			return ErrIncomplete
		}
		candidate, present := items[old.Key]
		var storedKey NativeKey
		if !present || json.Unmarshal([]byte(key), &storedKey) != nil || storedKey != old.Key {
			rows.Close()
			return ErrIncomplete
		}
		if old.RemovalReason == "" && old.Revision == candidate.Revision && old.FieldMapVersion == "story-history/1" &&
			(!bytes.Equal(native, candidate.NativeBytes) || !bytes.Equal(normalized, candidate.NormalizedBytes)) {
			rows.Close()
			return ErrIncomplete
		}
	}
	if rows.Err() != nil || rows.Close() != nil {
		return ErrIncomplete
	}
	if err := currentSource(ctx, source, authority); err != nil {
		return err
	}
	if err := transaction.Commit(); err != nil {
		return ErrIncomplete
	}
	return nil
}
