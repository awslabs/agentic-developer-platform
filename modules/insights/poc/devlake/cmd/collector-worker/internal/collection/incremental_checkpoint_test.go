package collection

import (
	"bytes"
	"context"
	"database/sql"
	"database/sql/driver"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"
)

type persistedReplayFixture struct {
	seals   sealState
	domain  domainFixture
	batches map[string]PreparedBatch
}

type persistedReplayConnector struct{ fixture *persistedReplayFixture }
type persistedReplayConnection struct{ fixture *persistedReplayFixture }
type persistedReplayTransaction struct{ fixture *persistedReplayFixture }

func (connector persistedReplayConnector) Connect(context.Context) (driver.Conn, error) {
	return persistedReplayConnection{connector.fixture}, nil
}
func (connector persistedReplayConnector) Driver() driver.Driver { return connector }
func (connector persistedReplayConnector) Open(string) (driver.Conn, error) {
	return persistedReplayConnection{connector.fixture}, nil
}
func (connection persistedReplayConnection) Prepare(string) (driver.Stmt, error) {
	return nil, errors.New("unavailable")
}
func (connection persistedReplayConnection) Close() error { return nil }
func (connection persistedReplayConnection) Begin() (driver.Tx, error) {
	return persistedReplayTransaction{connection.fixture}, nil
}
func (connection persistedReplayConnection) BeginTx(context.Context, driver.TxOptions) (driver.Tx, error) {
	return connection.Begin()
}
func (connection persistedReplayConnection) CheckNamedValue(*driver.NamedValue) error { return nil }
func (connection persistedReplayConnection) QueryContext(ctx context.Context, query string, arguments []driver.NamedValue) (driver.Rows, error) {
	if query == "SELECT cursor_value, batch_id::text FROM devlake_meta.collection_checkpoints WHERE cell_id = $1 AND source_key = $2" {
		if len(arguments) != 2 || arguments[0].Value != "cell" {
			return nil, errors.New("wrong checkpoint cell")
		}
		var latest storedSeal
		for _, sealed := range connection.fixture.seals.stored {
			if sealed.generation > latest.generation {
				latest = sealed
			}
		}
		var updates []CheckpointUpdate
		if err := json.Unmarshal(latest.checkpoints, &updates); err != nil && latest.generation != 0 {
			return nil, err
		}
		for _, update := range updates {
			if update.SourceKey == arguments[1].Value {
				return &checkpointRows{cursor: update.NextCursor, batchID: latest.batchID}, nil
			}
		}
		return &checkpointRows{}, nil
	}
	return (sealConnection{&connection.fixture.seals}).QueryContext(ctx, query, arguments)
}
func (transaction persistedReplayTransaction) Commit() error {
	pending := transaction.fixture.seals.pending
	if err := (sealTransaction{&transaction.fixture.seals}).Commit(); err != nil {
		return err
	}
	if pending != nil {
		transaction.fixture.domain.batches = append(transaction.fixture.domain.batches,
			transaction.fixture.batches[pending.batchID])
	}
	return nil
}
func (transaction persistedReplayTransaction) Rollback() error {
	return (sealTransaction{&transaction.fixture.seals}).Rollback()
}

func TestPersistedIncrementalReopensCommittedCheckpointAfterLostAcknowledgement(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	start := time.Date(2026, 10, 1, 0, 0, 0, 0, time.UTC)
	seed, sources := domainBatches(t, start)
	selected := make([]BatchItem, 0, len(sources))
	for _, source := range sources {
		for _, item := range seed[0].Items {
			if belongsToSources(item.Key, []Source{source}) {
				selected = append(selected, item)
			}
		}
	}
	first, err := PrepareSourceBatch("aaaaaaaa-bbbb-cccc-dddd-000000000001", "cell", 1,
		selected, sources)
	if err != nil {
		t.Fatal(err)
	}
	fixture := &persistedReplayFixture{batches: map[string]PreparedBatch{first.BatchID: first}}
	reader := sql.OpenDB(domainConnector{&fixture.domain})
	defer reader.Close()
	openWriter := func() *sql.DB { return sql.OpenDB(persistedReplayConnector{fixture}) }
	writer := openWriter()
	if cursor, err := ReadVerifiedCheckpoint(context.Background(), writer, reader, sources[0]); err != nil || cursor != nil {
		t.Fatalf("uncommitted continuation exposed: %v %v", cursor, err)
	}
	updates := make([]CheckpointUpdate, len(sources))
	for index, source := range sources {
		current := Reconciled{Allowed: []NativeRecord{{Key: first.Items[index].Key,
			Revision: first.Items[index].Revision, Payload: first.Items[index].NativeBytes}}}
		plan, update, err := PlanPersistedIncremental(context.Background(), writer, reader, sources, source, 1,
			&fixtureAuthority{}, &fixtureGeneration{generation: 1, state: "collecting"},
			current, "cursor-1", false, start, start.Add(24*time.Hour))
		if err != nil || len(plan.Changes) != 1 || update.ExpectedCursor != nil || len(fixture.seals.stored) != 0 {
			t.Fatalf("uncommitted cursor advanced: %+v, %+v, %v", plan, update, err)
		}
		updates[index] = update
	}
	if _, err := SealPreparedBatch(context.Background(), writer, sources, &fixtureAuthority{}, first, updates); err != nil {
		t.Fatal(err)
	}
	writer.Close()
	writer = openWriter()
	defer writer.Close()
	if cursor, err := ReadVerifiedCheckpoint(context.Background(), writer, reader, sources[0]); err != nil ||
		cursor == nil || *cursor != "cursor-1" {
		t.Fatalf("sealed continuation was not readable after restart: %v %v", cursor, err)
	}
	if _, err := SealPreparedBatch(context.Background(), writer, sources, &fixtureAuthority{}, first, updates); err != nil {
		t.Fatalf("lost acknowledgement replay rejected: %v", err)
	}
	if fixture.seals.commits != 2 || len(fixture.seals.stored) != 1 || len(fixture.domain.batches) != 1 {
		t.Fatal("replayed acknowledgement created another sealed batch")
	}
	changed := seed[1].Items[0]
	plan := func() (DeltaPlan, CheckpointUpdate, error) {
		return PlanPersistedIncremental(context.Background(), writer, reader, sources, sources[0], 2,
			&fixtureAuthority{}, &fixtureGeneration{generation: 2, state: "collecting"},
			Reconciled{Allowed: []NativeRecord{{Key: changed.Key, Revision: changed.Revision, Payload: changed.NativeBytes}}},
			"cursor-2", false, start, start.Add(24*time.Hour))
	}
	for range 2 {
		planned, update, err := plan()
		if err != nil || planned.PreviousCursor != "cursor-1" || len(planned.Changes) != 1 ||
			planned.Changes[0].Action != "upsert" || !bytes.Equal(planned.Changes[0].NativeBytes, changed.NativeBytes) ||
			update.ExpectedCursor == nil || *update.ExpectedCursor != "cursor-1" || update.NextCursor != "cursor-2" {
			t.Fatalf("restart did not replay committed checkpoint: %+v, %+v, %v", planned, update, err)
		}
	}
	fixture.domain.batches = nil
	if cursor, err := ReadVerifiedCheckpoint(context.Background(), writer, reader, sources[0]); !errors.Is(err, ErrIncomplete) || cursor != nil {
		t.Fatalf("orphaned continuation accepted without sealed batch: %v %v", cursor, err)
	}
	if _, _, err := plan(); !errors.Is(err, ErrIncomplete) {
		t.Fatalf("committed cursor advanced without independently readable sealed batch: %v", err)
	}
}

func TestPersistedIncrementalPlansFromSealedHistoryWithoutAdvancingCursor(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	start := time.Date(2026, 10, 1, 0, 0, 0, 0, time.UTC)
	batches, sources := domainBatches(t, start)
	sealedReader := sql.OpenDB(domainConnector{&domainFixture{batches: batches}})
	defer sealedReader.Close()
	checkpoint := &receiptConnector{sourceKey: SourceCheckpointKey(sources[0]), cursor: "cursor-1", batchID: batches[1].BatchID}
	writer := sql.OpenDB(checkpoint)
	defer writer.Close()
	generation := &fixtureGeneration{generation: 3, state: "collecting"}
	var changed NativeRecord
	for _, item := range batches[1].Items {
		if item.Key.Kind == "issue" {
			changed = NativeRecord{Key: item.Key, Revision: "r3", Payload: []byte(`{"title":"third"}`)}
		}
	}
	current := Reconciled{Allowed: []NativeRecord{changed}}
	plan := func(authority Authority, full bool) (DeltaPlan, CheckpointUpdate, error) {
		return PlanPersistedIncremental(context.Background(), writer, sealedReader, sources, sources[0], 3,
			authority, generation, current, "cursor-2", full, start, start.Add(24*time.Hour))
	}
	for range 2 {
		planned, update, err := plan(&fixtureAuthority{}, false)
		if err != nil || len(planned.Changes) != 1 || planned.Changes[0].Key != changed.Key ||
			planned.Changes[0].Action != "upsert" || !bytes.Equal(planned.Changes[0].NativeBytes, changed.Payload) ||
			planned.PreviousCursor != "cursor-1" || update.ExpectedCursor == nil ||
			*update.ExpectedCursor != "cursor-1" || update.NextCursor != "cursor-2" ||
			update.SourceKey != SourceCheckpointKey(sources[0]) || checkpoint.cursor != "cursor-1" {
			t.Fatalf("replayed plan advanced or invented cursor: %+v, %+v, %v", planned, update, err)
		}
	}
	if planned, _, err := plan(&fixtureAuthority{}, true); err != nil || len(planned.Changes) < 2 || checkpoint.cursor != "cursor-1" {
		t.Fatalf("complete deletion not planned without advancing cursor: %+v, %v", planned, err)
	}
	current = Reconciled{Allowed: []NativeRecord{changed}}
	for _, item := range batches[1].Items {
		if item.Key.Kind == "pull_request" {
			current.Exclusions = []Exclusion{{Key: item.Key, Reason: "private"}}
			break
		}
	}
	if planned, _, err := plan(&fixtureAuthority{}, false); err != nil || len(planned.Changes) != 2 || checkpoint.cursor != "cursor-1" {
		t.Fatalf("policy exclusion not planned without advancing cursor: %+v, %v", planned, err)
	}
	current.Exclusions = nil
	generation.generation = 4
	if _, _, err := plan(&fixtureAuthority{}, false); !errors.Is(err, ErrGenerationFenced) {
		t.Fatalf("stale generation planned: %v", err)
	}
	generation.generation = 3
	if _, _, err := plan(&expiringAuthority{revokeAt: 6}, false); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("revoked source planned: %v", err)
	}
}

func TestVerifiedCheckpointDiagnosticsKeepInvalidEvidenceClosed(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	batches, sources := domainBatches(t, time.Date(2026, 10, 1, 0, 0, 0, 0, time.UTC))
	const privateCursor = "private-cursor-and-payload"
	for _, scenario := range []struct {
		name, stage string
	}{
		{"missing database", "checkpoint_context"},
		{"query unavailable", "checkpoint_query"},
		{"invalid reference", "checkpoint_reference"},
		{"missing sealed evidence", "checkpoint_sealed_batch"},
		{"foreign source", "checkpoint_source"},
		{"no checkpoint", ""},
		{"verified checkpoint", ""},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			source := sources[0]
			if scenario.name == "foreign source" {
				source.Scope = "private-foreign-scope"
			}
			fixture := &domainFixture{batches: batches}
			if scenario.name == "missing sealed evidence" {
				fixture.batches = nil
			}
			reader := sql.OpenDB(domainConnector{fixture})
			defer reader.Close()
			checkpoint := &receiptConnector{sourceKey: SourceCheckpointKey(source), cursor: privateCursor, batchID: batches[0].BatchID}
			if scenario.name == "invalid reference" {
				checkpoint.batchID = "private-invalid-batch"
			}
			if scenario.name == "no checkpoint" {
				checkpoint.cursor = ""
			}
			writer := sql.OpenDB(checkpoint)
			defer writer.Close()
			selectedWriter := writer
			if scenario.name == "missing database" {
				selectedWriter = nil
			}
			if scenario.name == "query unavailable" {
				writer.Close()
			}
			cursor, err := ReadVerifiedCheckpoint(context.Background(), selectedWriter, reader, source)
			if scenario.stage == "" {
				if err != nil || (scenario.name == "no checkpoint" && cursor != nil) ||
					(scenario.name == "verified checkpoint" && (cursor == nil || *cursor != privateCursor)) {
					t.Fatalf("valid continuation changed: %v", err)
				}
				return
			}
			var diagnostic interface{ DiagnosticStage() string }
			if cursor != nil || !errors.Is(err, ErrIncomplete) || !errors.As(err, &diagnostic) || diagnostic.DiagnosticStage() != scenario.stage {
				t.Fatalf("invalid evidence was accepted or lost diagnostic %s: %v", scenario.stage, err)
			}
			if strings.Contains(err.Error(), "private-") {
				t.Fatal("checkpoint details leaked into diagnostics")
			}
		})
	}
}
