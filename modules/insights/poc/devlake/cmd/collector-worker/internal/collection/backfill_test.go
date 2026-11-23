package collection

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"testing"
	"time"
)

type fixtureNativeProvider struct {
	pages      map[string][]NativePage
	requests   map[string]int
	generation *fixtureGeneration
	fenceAfter bool
}

type boundedNativeProvider struct {
	pages map[string]NativePage
	calls []string
}

func (provider *boundedNativeProvider) FetchPage(_ context.Context, _ Source, cursor string, size int) (NativePage, error) {
	if size != 100 {
		return NativePage{}, ErrIncomplete
	}
	provider.calls = append(provider.calls, cursor)
	page, ok := provider.pages[cursor]
	if !ok {
		return NativePage{}, ErrIncomplete
	}
	return page, nil
}

func TestBoundedBackfillContinuationKeepsEqualTimestampIDs(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	job := fixtureJob(time.Now())
	source := job.Sources[0]
	job.Sources = []Source{source}
	provider := &boundedNativeProvider{pages: map[string]NativePage{}}
	classifier := &fixtureClassifier{decisions: map[NativeKey]Decision{}}
	expected := make([]NativeKey, 7)
	for index := range expected {
		key := NativeKey{CellID: source.CellID, TenantID: source.TenantID, ProjectID: source.ProjectID,
			Tool: source.Tool, ConnectionID: source.ConnectionID, Scope: source.Scope,
			Kind: "issue", NativeID: fmt.Sprintf("issue-%02d", index)}
		expected[index] = key
		classifier.decisions[key] = Decision{Disposition: "allow", Fields: map[string]bool{"number": true, "updated_at": true}}
		cursor := ""
		if index > 0 {
			cursor = fmt.Sprintf("page-%d", index+1)
		}
		page := NativePage{Records: []NativeRecord{{Key: key, Revision: "r1", Payload: json.RawMessage(
			fmt.Sprintf(`{"number":%d,"updated_at":"2026-10-01T00:00:00Z"}`, index))}}}
		if index == len(expected)-1 {
			page.Complete = true
		} else {
			page.NextCursor = fmt.Sprintf("page-%d", index+2)
		}
		provider.pages[cursor] = page
	}
	generation := &fixtureGeneration{generation: 1, state: "collecting"}
	first, err := CollectBoundedWindow(context.Background(), job, source, 1, &fixtureAuthority{}, generation,
		provider, classifier, "", expected)
	if err != nil || first.Complete || first.NextCursor != "page-6" || len(first.Records.Allowed) != 5 {
		t.Fatalf("capped window incorrectly completed or skipped: %+v %v", first, err)
	}
	checkpoint, err := json.Marshal(CheckpointUpdate{SourceKey: SourceCheckpointKey(source), NextCursor: first.NextCursor})
	if err != nil {
		t.Fatal(err)
	}
	var recovered CheckpointUpdate
	if err := json.Unmarshal(checkpoint, &recovered); err != nil || recovered.NextCursor != "page-6" {
		t.Fatalf("checkpoint readback: %+v %v", recovered, err)
	}
	second, err := CollectBoundedWindow(context.Background(), job, source, 1, &fixtureAuthority{}, generation,
		provider, classifier, recovered.NextCursor, expected[5:])
	if err != nil || !second.Complete || second.NextCursor != "" || len(second.Records.Allowed) != 2 {
		t.Fatalf("resumed window incorrectly completed: %+v %v", second, err)
	}
	seen := map[NativeKey]bool{}
	for _, record := range append(first.Records.Allowed, second.Records.Allowed...) {
		if seen[record.Key] {
			t.Fatal("native ID admitted twice")
		}
		seen[record.Key] = true
	}
	for _, key := range expected {
		if !seen[key] {
			t.Fatalf("missing independent native ID: %s", key.NativeID)
		}
	}
	if len(provider.calls) != 7 {
		t.Fatalf("page cursor gap: %v", provider.calls)
	}
}

func TestBoundedBackfillRejectsRepeatedCursorAndMissingIDs(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	job := fixtureJob(time.Now())
	source := job.Sources[0]
	job.Sources = []Source{source}
	provider := &boundedNativeProvider{pages: map[string]NativePage{"": {NextCursor: "page-2",
		Records: []NativeRecord{{Key: NativeKey{CellID: source.CellID, TenantID: source.TenantID,
			ProjectID: source.ProjectID, Tool: source.Tool, ConnectionID: source.ConnectionID,
			Scope: source.Scope, Kind: "issue", NativeID: "1"}, Revision: "r1", Payload: json.RawMessage(`{"number":1}`)}}},
		"page-2": {NextCursor: "page-2"}}}
	key := provider.pages[""].Records[0].Key
	classifier := &fixtureClassifier{decisions: map[NativeKey]Decision{key: {Disposition: "allow", Fields: map[string]bool{"number": true}}}}
	result, err := CollectBoundedWindow(context.Background(), job, source, 1, &fixtureAuthority{},
		&fixtureGeneration{generation: 1, state: "collecting"}, provider, classifier, "", []NativeKey{key})
	if !errors.Is(err, ErrIncomplete) || result.Complete || len(result.Records.Allowed) != 0 {
		t.Fatalf("repeated cursor admitted partial history: %+v %v", result, err)
	}
	page := provider.pages[""]
	page.Complete, page.NextCursor = true, ""
	provider.pages[""] = page
	result, err = CollectBoundedWindow(context.Background(), job, source, 1, &fixtureAuthority{},
		&fixtureGeneration{generation: 1, state: "collecting"}, provider, classifier, "", []NativeKey{key, {CellID: source.CellID,
			TenantID: source.TenantID, ProjectID: source.ProjectID, Tool: source.Tool,
			ConnectionID: source.ConnectionID, Scope: source.Scope, Kind: "issue", NativeID: "missing"}})
	if !errors.Is(err, ErrIncomplete) || result.Complete {
		t.Fatalf("missing final ID admitted: %+v %v", result, err)
	}
}

func (provider *fixtureNativeProvider) FetchPage(_ context.Context, source Source, cursor string, limit int) (NativePage, error) {
	if limit != 100 {
		return NativePage{}, errors.New("unexpected page size")
	}
	position := provider.requests[source.Tool]
	if position > 0 && cursor != "page-2" {
		return NativePage{}, errors.New("unexpected cursor")
	}
	provider.requests[source.Tool]++
	if provider.fenceAfter {
		provider.generation.generation = 2
	}
	if position >= len(provider.pages[source.Tool]) {
		return NativePage{}, errors.New("page unavailable")
	}
	return provider.pages[source.Tool][position], nil
}

func TestCollectVerifiedPagesKeepsBothNativePopulationsAtomic(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	for _, scenario := range []struct {
		name       string
		dropGithub bool
		private    bool
		fence      bool
		want       error
		jiraReads  int
	}{
		{"both reconciled", false, false, false, nil, 1},
		{"github page omitted", true, false, false, ErrIncomplete, 0},
		{"private field", false, true, false, ErrPolicy, 0},
		{"provider fenced", false, false, true, ErrGenerationFenced, 0},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			job := fixtureJob(time.Now())
			_, githubPages, githubExpected, classifier := nativeFixture()
			jiraKey := NativeKey{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "jira",
				ConnectionID: "connection", Scope: "project-b", Kind: "issue", NativeID: "jira-1"}
			classifier.decisions[jiraKey] = Decision{Disposition: "allow", Fields: map[string]bool{"title": true}}
			jiraPages := []NativePage{{Records: []NativeRecord{{Key: jiraKey, Revision: "2", Payload: json.RawMessage(`{"title":"issue"}`)}}, Complete: true}}
			if scenario.dropGithub {
				githubPages[1].Records = nil
			}
			if scenario.private {
				githubPages[0].Records[0].Payload = json.RawMessage(`{"body":"private"}`)
			}
			generation := &fixtureGeneration{generation: 1, state: "collecting"}
			provider := &fixtureNativeProvider{pages: map[string][]NativePage{"github": githubPages, "jira": jiraPages},
				requests: map[string]int{}, generation: generation, fenceAfter: scenario.fence}
			expected := map[Source][]NativeKey{job.Sources[0]: githubExpected, job.Sources[1]: {jiraKey}}
			results, err := CollectVerifiedPages(context.Background(), job, 1, &fixtureAuthority{}, generation, provider, classifier, expected)
			if !errors.Is(err, scenario.want) && (scenario.want != nil || err != nil) {
				t.Fatalf("reconcile: %v, expected %v", err, scenario.want)
			}
			if provider.requests["jira"] != scenario.jiraReads {
				t.Fatalf("jira requests: %d", provider.requests["jira"])
			}
			if scenario.want == nil {
				if len(results) != 2 || len(results[0].Allowed) != 1 || len(results[0].Exclusions) != 1 || len(results[1].Allowed) != 1 {
					t.Fatalf("incomplete two-source result: %+v", results)
				}
			} else if results != nil {
				t.Fatalf("partial result escaped: %+v", results)
			}
		})
	}
}
