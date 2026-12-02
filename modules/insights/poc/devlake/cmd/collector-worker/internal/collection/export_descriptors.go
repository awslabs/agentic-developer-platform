package collection

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"sync"
)

// Keep every per-record authorization, while allowing large sealed batches to
// finish within the existing export grant lifetime. Results retain source order;
// no page is returned unless all checks and the final grant recheck succeed.
const exportPolicyConcurrency = 8

func deriveExportDescriptors(ctx context.Context, page ExportPage, sources map[string]Source, authority ExportAuthority) ([]*ExportPolicyDescriptor, error) {
	selected := make([]Source, len(page.Items))
	for index, item := range page.Items {
		if item.Observation == nil {
			continue
		}
		observation := item.Observation
		native := observation.SourceNativeKey
		source, exists := sources[SourceCheckpointKey(Source{CellID: native.CellID, TenantID: native.TenantID,
			ProjectID: native.ProjectID, Tool: native.Tool, ConnectionID: native.ConnectionID, Scope: native.Scope})]
		if !exists || observation.SourceRef != qualify(native, observation.SourceRevision) || observation.SubjectRef != observation.SourceRef ||
			observation.SourceSnapshot.ManifestSHA256 != page.ManifestSHA256 {
			return nil, ErrUnauthorized
		}
		selected[index] = source
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	results := make([]*ExportPolicyDescriptor, len(page.Items))
	errors := make([]error, len(page.Items))
	jobs := make(chan int, len(page.Items))
	for index, item := range page.Items {
		if item.Observation != nil {
			jobs <- index
		}
	}
	close(jobs)
	var workers sync.WaitGroup
	for range min(exportPolicyConcurrency, len(page.Items)) {
		workers.Go(func() {
			for index := range jobs {
				if ctx.Err() != nil {
					errors[index] = ErrPolicy
					continue
				}
				item := page.Items[index]
				observation := item.Observation
				envelope, err := authority.DeriveEvidence(ctx, selected[index], observation.SubjectRef)
				if err != nil || checkExportEnvelope(*observation, envelope) != nil {
					errors[index] = ErrPolicy
					cancel()
					continue
				}
				observationBytes, err := json.Marshal(observation)
				if err != nil {
					errors[index] = ErrPolicy
					cancel()
					continue
				}
				observationHash := sha256.Sum256(observationBytes)
				descriptor := ExportPolicyDescriptor{SchemaVersion: EvidencePolicyVersion,
					ObservationSHA256: hex.EncodeToString(observationHash[:]), ItemSHA256: item.ItemSHA256, Envelope: envelope}
				descriptorBytes, err := json.Marshal(descriptor)
				if err != nil {
					errors[index] = ErrPolicy
					cancel()
					continue
				}
				descriptorHash := sha256.Sum256(descriptorBytes)
				descriptor.DescriptorSHA256 = hex.EncodeToString(descriptorHash[:])
				results[index] = &descriptor
			}
		})
	}
	workers.Wait()
	for _, err := range errors {
		if err != nil {
			return nil, err
		}
	}
	return results, nil
}
