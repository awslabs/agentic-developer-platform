package collection

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"testing"
	"time"
)

type concurrentPolicyFixture struct {
	policyFixture
	mu                  sync.Mutex
	active, peak, calls int
	started             chan struct{}
	release             chan struct{}
	failID              string
}

func (fixture *concurrentPolicyFixture) DeriveEvidence(ctx context.Context, source Source, root QualifiedRef) (ExportPolicyEnvelope, error) {
	fixture.mu.Lock()
	fixture.active++
	fixture.calls++
	fixture.peak = max(fixture.peak, fixture.active)
	fixture.mu.Unlock()
	defer func() { fixture.mu.Lock(); fixture.active--; fixture.mu.Unlock() }()
	fixture.started <- struct{}{}
	if root.RecordID == fixture.failID {
		return ExportPolicyEnvelope{}, ErrPolicy
	}
	select {
	case <-ctx.Done():
		return ExportPolicyEnvelope{}, ctx.Err()
	case <-fixture.release:
		return fixture.policyFixture.DeriveEvidence(ctx, source, root)
	}
}

func descriptorFixture(t *testing.T) (ExportPage, map[string]Source) {
	t.Helper()
	batch, sources, _, _ := exportFixture(t)
	mapped, err := MapPreparedObservations(batch, sources)
	if err != nil {
		t.Fatal(err)
	}
	var base Observation
	for _, observation := range mapped {
		if len(observation.Relationships) == 0 {
			base = observation
			break
		}
	}
	if base.SubjectRef.RecordID == "" {
		t.Fatal("missing independent fixture")
	}
	selected := map[string]Source{}
	for _, source := range sources {
		key := source
		key.FeedMode = ""
		selected[SourceCheckpointKey(key)] = source
	}
	page := ExportPage{ManifestSHA256: batch.ContentSHA256, Complete: true}
	for index := range 12 {
		observation := base
		observation.SourceNativeKey.NativeID = fmt.Sprint(index)
		observation.SourceRef = qualify(observation.SourceNativeKey, observation.SourceRevision)
		observation.SubjectRef = observation.SourceRef
		digest := fmt.Sprintf("%064x", index+1)
		observation.SourceSnapshot.ItemSHA256 = digest
		page.Items = append(page.Items, ExportItem{ItemSHA256: digest, Observation: &observation})
	}
	return page, selected
}

func TestExportDescriptorsBoundConcurrencyAndRetainOrder(t *testing.T) {
	page, sources := descriptorFixture(t)
	fixture := &concurrentPolicyFixture{started: make(chan struct{}, len(page.Items)), release: make(chan struct{})}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	type result struct {
		descriptors []*ExportPolicyDescriptor
		err         error
	}
	finished := make(chan result, 1)
	go func() {
		descriptors, err := deriveExportDescriptors(ctx, page, sources, fixture)
		finished <- result{descriptors, err}
	}()
	for range exportPolicyConcurrency {
		select {
		case <-fixture.started:
		case <-ctx.Done():
			t.Fatal("independent authorizations were serialized")
		}
	}
	fixture.mu.Lock()
	active := fixture.active
	fixture.mu.Unlock()
	if active != exportPolicyConcurrency {
		t.Fatalf("active = %d", active)
	}
	close(fixture.release)
	r := <-finished
	if r.err != nil {
		t.Fatal(r.err)
	}
	if fixture.peak > exportPolicyConcurrency || fixture.calls != len(page.Items) || fixture.active != 0 {
		t.Fatalf("invalid concurrency/call count: peak=%d calls=%d active=%d", fixture.peak, fixture.calls, fixture.active)
	}
	for index, descriptor := range r.descriptors {
		if descriptor == nil || descriptor.Envelope.Identity != page.Items[index].Observation.SubjectRef ||
			descriptor.ItemSHA256 != page.Items[index].ItemSHA256 || !validDigest(descriptor.DescriptorSHA256) {
			t.Fatalf("descriptor order or identity changed at %d", index)
		}
	}
}

func TestExportDescriptorDenialCancelsPeersAndReturnsNoPartialPage(t *testing.T) {
	page, sources := descriptorFixture(t)
	fixture := &concurrentPolicyFixture{started: make(chan struct{}, len(page.Items)), release: make(chan struct{}), failID: "2"}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	descriptors, err := deriveExportDescriptors(ctx, page, sources, fixture)
	if !errors.Is(err, ErrPolicy) || descriptors != nil || fixture.active != 0 {
		t.Fatalf("denial did not fail closed: descriptors=%v error=%v active=%d", descriptors, err, fixture.active)
	}
}
