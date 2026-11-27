package collection

import (
	"errors"
	"github.com/jackc/pgx/v5/pgconn"
	"strings"
	"testing"
)

func TestBatchDatabaseDiagnosticOnlyRevealsKnownInvariant(t *testing.T) {
	for _, tc := range []struct {
		cause error
		want  string
	}{
		{errors.New("secret payload"), "seal_database"},
		{&pgconn.PgError{Code: "40001", Message: "checkpoint changed", Detail: "secret payload"}, "seal_database_40001_checkpoint"},
		{&pgconn.PgError{Code: "P0001", Message: "secret payload"}, "seal_database_P0001"},
	} {
		err := batchDatabaseError("seal", tc.cause)
		if !errors.Is(err, ErrBatch) || strings.Contains(err.Error(), "secret") || err.(*BatchDatabaseError).DiagnosticStage() != tc.want {
			t.Fatal("unsafe or missing diagnostic", err)
		}
	}
}
