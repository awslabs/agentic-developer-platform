package collection

import "context"

// PreparedExport reuses one verified immutable batch within an export attempt.
// Authorization is never cached: Page retains all current grant and policy checks.
type PreparedExport struct {
	batch        PreparedBatch
	sources      []Source
	observations map[string]Observation
}

func PrepareAuthorizedExport(batch PreparedBatch, sources []Source) (*PreparedExport, error) {
	mapped, err := MapPreparedObservations(batch, sources)
	if err != nil {
		return nil, err
	}
	observations := make(map[string]Observation, len(mapped))
	for _, observation := range mapped {
		observations[observation.SourceSnapshot.ItemSHA256] = observation
	}
	return &PreparedExport{batch: batch, sources: append([]Source(nil), sources...), observations: observations}, nil
}

func (export *PreparedExport) Page(ctx context.Context, after string, maxItems, maxBytes int, authority ExportAuthority) (AuthorizedExportPage, error) {
	return exportAuthorizedPage(ctx, export.batch.CellID, export.sources, maxBytes, authority, func() (ExportPage, error) {
		return sealedPage(export.batch, export.observations, after, maxItems, maxBytes)
	})
}
