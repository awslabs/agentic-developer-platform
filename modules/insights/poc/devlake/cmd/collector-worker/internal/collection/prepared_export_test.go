package collection

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"testing"
)

func TestPreparedExportPreservesPagesWithoutFurtherDatabaseReads(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	batch, sources, state, reader := exportFixture(t)
	for index := range sources {
		sources[index].GrantID, sources[index].Consumer = "grant", "insights"
	}
	storeExportFixture(batch, state, len(batch.Items))
	var expected []AuthorizedExportPage
	cursor := ""
	for {
		page, err := ExportAuthorizedPage(context.Background(), reader, batch.CellID, batch.BatchID, sources, cursor, 1, 8192, &policyFixture{})
		if err != nil {
			t.Fatal(err)
		}
		expected = append(expected, page)
		if page.Page.Complete {
			break
		}
		cursor = page.Page.NextCursor
	}
	sealed, err := LoadSealedBatch(context.Background(), reader, batch.CellID, batch.BatchID)
	if err != nil {
		t.Fatal(err)
	}
	export, err := PrepareAuthorizedExport(sealed, sources)
	if err != nil {
		t.Fatal(err)
	}
	if err := reader.Close(); err != nil {
		t.Fatal(err)
	}
	cursor = ""
	for _, want := range expected {
		got, err := export.Page(context.Background(), cursor, 1, 8192, &policyFixture{})
		if err != nil {
			t.Fatal(err)
		}
		gotBytes, _ := json.Marshal(got)
		wantBytes, _ := json.Marshal(want)
		if !bytes.Equal(gotBytes, wantBytes) {
			t.Fatal("prepared export changed sealed evidence, ordering, cursor or policies")
		}
		cursor = got.Page.NextCursor
	}
	// A prepared immutable batch must not preserve a grant across page calls.
	authority := &policyFixture{revokedAt: 2*len(sources) + 1}
	first, err := export.Page(context.Background(), "", 1, 8192, authority)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := export.Page(context.Background(), first.Page.NextCursor, 1, 8192, authority); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("revocation between prepared pages was ignored: %v", err)
	}
	if _, err := export.Page(context.Background(), "", 1, 512, &policyFixture{}); !errors.Is(err, ErrBatch) {
		t.Fatalf("prepared export bypassed byte bound: %v", err)
	}
}

func TestPreparedExportRejectsUnverifiedBatch(t *testing.T) {
	batch, sources, _, _ := exportFixture(t)
	batch.ContentSHA256 = "tampered"
	if _, err := PrepareAuthorizedExport(batch, sources); !errors.Is(err, ErrBatch) {
		t.Fatalf("unverified batch prepared: %v", err)
	}
}
