package worker

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"encoding/json"
	"errors"
	"fmt"
	"testing"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

type attemptSealDriver struct{ committed, sealed int }
type attemptSealConn struct{ state *attemptSealDriver }
type attemptSealTx struct{ state *attemptSealDriver }

func (state *attemptSealDriver) Connect(context.Context) (driver.Conn, error) {
	return &attemptSealConn{state}, nil
}
func (state *attemptSealDriver) Driver() driver.Driver { return state }
func (*attemptSealDriver) Open(string) (driver.Conn, error) {
	return nil, errors.New("use connector")
}
func (*attemptSealConn) Prepare(string) (driver.Stmt, error) {
	return nil, errors.New("unexpected statement")
}
func (*attemptSealConn) Close() error { return nil }
func (connection *attemptSealConn) Begin() (driver.Tx, error) {
	return &attemptSealTx{connection.state}, nil
}
func (*attemptSealConn) CheckNamedValue(*driver.NamedValue) error { return nil }
func (transaction *attemptSealTx) Commit() error {
	transaction.state.committed++
	return nil
}
func (*attemptSealTx) Rollback() error { return nil }
func (connection *attemptSealConn) ExecContext(_ context.Context, query string, arguments []driver.NamedValue) (driver.Result, error) {
	state := connection.state
	if query != "SELECT devlake_meta.seal_github_attempt($1, $2, $3, $4::bigint, $5, $6::bytea, $7::bytea[])" || len(arguments) != 7 ||
		arguments[0].Value != "cell" || arguments[1].Value != int64(7) ||
		arguments[2].Value != `{"CellID":"cell","TenantID":"tenant","ProjectID":"project","Tool":"github","ConnectionID":"opaque","Scope":"42"}` ||
		arguments[3].Value != "91" || arguments[4].Value != state.committed+1 || state.sealed != state.committed {
		return nil, fmt.Errorf("unscoped or uncommitted attempt seal: %s %v", query, arguments)
	}
	var rawRecords []collection.NativeRecord
	if raw, ok := arguments[5].Value.([]byte); !ok || json.Unmarshal(raw, &rawRecords) != nil ||
		len(rawRecords) != 2 || rawRecords[0].Key.Kind != "workflow_run" ||
		rawRecords[1].Key.Kind != "workflow_job" ||
		rawRecords[1].Key.NativeID != fmt.Sprintf("91:%d:501", state.committed+1) ||
		string(rawRecords[1].Payload) != fmt.Sprintf(`{"id":501,"run_id":91,"run_attempt":%d,"status":"skipped"}`, state.committed+1) {
		return nil, errors.New("attempt raw evidence missing")
	}
	payloads, ok := arguments[6].Value.([][]byte)
	if !ok || len(payloads) != 1 {
		return nil, errors.New("attempt payload missing")
	}
	var item collection.BatchItem
	if json.Unmarshal(payloads[0], &item) != nil || item.Key.NativeID != fmt.Sprintf("github:GithubRun:opaque:42:91:%d", state.committed+1) {
		return nil, errors.New("attempt identity changed")
	}
	state.sealed++
	return driver.RowsAffected(1), nil
}

func TestGithubAttemptSealPrecedesNextNativeConversion(t *testing.T) {
	source := collection.Source{Tool: "github", CellID: "cell", TenantID: "tenant", ProjectID: "project", ConnectionID: "opaque", Scope: "42"}
	state := &attemptSealDriver{}
	database := sql.OpenDB(state)
	database.SetMaxOpenConns(1)
	defer database.Close()
	for attempt := 1; attempt <= 2; attempt++ {
		transaction, err := database.BeginTx(t.Context(), nil)
		if err != nil {
			t.Fatal(err)
		}
		group := githubAttemptGroup{runID: "91", attempt: attempt, records: []collection.NativeRecord{
			{Key: collection.NativeKey{Kind: "workflow_run", NativeID: fmt.Sprintf("91:%d", attempt)},
				Payload: []byte(fmt.Sprintf(`{"id":91,"run_attempt":%d}`, attempt))},
			{Key: collection.NativeKey{Kind: "workflow_job", NativeID: fmt.Sprintf("91:%d:501", attempt)},
				Payload: []byte(fmt.Sprintf(`{"id":501,"run_id":91,"run_attempt":%d,"status":"skipped"}`, attempt))},
		}}
		item := collection.BatchItem{Key: collection.NativeKey{Kind: "cicd_pipelines", NativeID: fmt.Sprintf("github:GithubRun:opaque:42:91:%d", attempt)}}
		if err := sealGithubAttempt(t.Context(), transaction, source, 7, group, []collection.BatchItem{item}); err != nil {
			t.Fatal(err)
		}
		if err := transaction.Commit(); err != nil {
			t.Fatal(err)
		}
	}
	if state.committed != 2 || state.sealed != 2 {
		t.Fatalf("attempts not sealed before next conversion: %+v", state)
	}
	transaction, err := database.BeginTx(t.Context(), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer transaction.Rollback()
	if err := sealGithubAttempt(t.Context(), transaction, source, 7, githubAttemptGroup{runID: "91", attempt: 3}, nil); !errors.Is(err, collection.ErrIncomplete) {
		t.Fatalf("empty attempt accepted: %v", err)
	}
}
