package worker

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func TestDeploymentObservationsRetainStatusRevisionsAndRejectForeignScope(t *testing.T) {
	github := collection.Source{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "github", ConnectionID: "source", Scope: "42"}
	repositoryURL := "https://api.github.com/repos/example-org/example-repo"
	deployment := json.RawMessage(`{"id":91,"repository_url":"` + repositoryURL + `","url":"` + repositoryURL + `/deployments/91","environment":"development","created_at":"2026-11-01T10:00:00Z"}`)
	status := json.RawMessage(`{"id":101,"deployment_url":"` + repositoryURL + `/deployments/91","state":"failure","created_at":"2026-11-01T10:02:00Z"}`)
	failed, first, err := deploymentObservation(github, deployment, status, repositoryURL)
	if err != nil || failed.Key.Kind != "deployment_observation" || !strings.HasPrefix(failed.Key.NativeID, "91:101:") {
		t.Fatalf("native attempt lost: %v %+v", err, failed)
	}
	var wrapped map[string]any
	if json.Unmarshal(failed.Payload, &wrapped) != nil || wrapped["source_native_id"] != "42" || wrapped["provider"] != "github" || wrapped["source_repository_url"] != repositoryURL {
		t.Fatalf("broker scope lost: %s", failed.Payload)
	}
	changed := json.RawMessage(strings.Replace(string(status), `"failure"`, `"success"`, 1))
	success, second, err := deploymentObservation(github, deployment, changed, repositoryURL)
	if err != nil || failed.Key == success.Key || failed.Revision == success.Revision || first.NativeBytes == nil || second.NormalizedBytes == nil {
		t.Fatalf("status correction erased first revision: %v", err)
	}
	for _, foreign := range []json.RawMessage{
		json.RawMessage(strings.Replace(string(deployment), "example-org/example-repo", "other-org/example-repo", 1)),
		json.RawMessage(strings.Replace(string(deployment), `"id":91`, `"id":92`, 1)),
	} {
		if _, _, err := deploymentObservation(github, foreign, status, repositoryURL); !errors.Is(err, collection.ErrIncomplete) {
			t.Fatalf("foreign deployment accepted: %v", err)
		}
	}
	if _, _, err := deploymentObservation(github, deployment, json.RawMessage(strings.Replace(string(status), `/deployments/91`, `/deployments/90`, 1)), repositoryURL); !errors.Is(err, collection.ErrIncomplete) {
		t.Fatalf("foreign status accepted: %v", err)
	}
	gitlab := github
	gitlab.Tool, gitlab.Scope = "gitlab", "5"
	projectDeployment := json.RawMessage(`{"id":220,"created_at":"2026-11-01T10:00:00Z"}`)
	detail := json.RawMessage(`{"id":220,"status":"success","updated_at":"2026-11-01T10:03:00Z"}`)
	if _, item, err := deploymentObservation(gitlab, projectDeployment, detail, ""); err != nil || item.Key.NativeID == "" || item.RawDataOrigin != nil {
		t.Fatalf("GitLab detail not scoped: %v", err)
	}
	for _, foreign := range []json.RawMessage{
		json.RawMessage(`{"id":221,"status":"success"}`),
		json.RawMessage(`{"id":220,"project_id":6,"status":"success"}`),
	} {
		if _, _, err := deploymentObservation(gitlab, projectDeployment, foreign, ""); !errors.Is(err, collection.ErrIncomplete) {
			t.Fatalf("foreign GitLab detail accepted: %v", err)
		}
	}
}

func TestDeploymentUsesBrokerVerifiedDetailAndMatchesPolicyIdentity(t *testing.T) {
	source := collection.Source{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "gitlab", ConnectionID: "source", Scope: "42", FeedMode: "repository.deployments.v1", BindingGeneration: 1}
	detail := []byte(`{ "id":91,"project_id":42,"status":"success","name":"é <&" }`)
	read := func(kind string, page int, id string) (Page, error) {
		if kind == "deployment" {
			return Page{Payload: []byte(`[{"id":91,"status":"running"}]`), SourceNativeID: "42", Complete: true}, nil
		}
		return Page{Payload: detail, Deployment: detail, SourceNativeID: "42", Complete: true}, nil
	}
	result, _, cursor, err := collectDeploymentPages(source, collection.Job{PageLimit: 2, PageSize: 10}, "", read)
	if err != nil || len(result.Allowed) != 1 || cursor != "" {
		t.Fatalf("verified detail not collected: %v", err)
	}
	if result.Allowed[0].Revision != "8185576f6a510f5315d72c1923c933d184ef33b94181647e4c6b96ffb1a4fe0e" {
		t.Fatalf("native bytes differ from broker policy: %s", result.Allowed[0].Payload)
	}
	detail = []byte(`{"id":92,"project_id":42,"status":"success"}`)
	if _, _, _, err := collectDeploymentPages(source, collection.Job{PageLimit: 2, PageSize: 10}, "", read); err == nil {
		t.Fatal("detail from a different listing ID was accepted")
	}
}

func TestDeploymentCursorRejectsForeignFeedAndMalformedNestedPageBeforeRead(t *testing.T) {
	source := collection.Source{Tool: "github", FeedMode: "repository.deployments.v1", BindingGeneration: 2}
	gateway := &Gateway{Claim: Claim{SourceRefresh: true}}
	job := collection.Job{PageLimit: 5, PageSize: 10}
	for _, cursor := range []string{
		`{"kind":"deployment","page":2,"feed_mode":"pipeline.runs.v1","feed_generation":2}`,
		`{"kind":"deployment_status","page":4,"listing_page":2,"status_page":4,"after_id":"91","feed_mode":"repository.deployments.v1","feed_generation":1}`,
		`{"kind":"deployment_status","page":4,"listing_page":0,"status_page":4,"after_id":"91","feed_mode":"repository.deployments.v1","feed_generation":2}`,
	} {
		_, _, _, err := collectDeployments(context.Background(), gateway, nil, source, job, 1, cursor)
		if !errors.Is(err, collection.ErrIncomplete) {
			t.Fatalf("untrusted continuation reached broker: %s %v", cursor, err)
		}
	}
}

func TestDeploymentPageContinuationSurvivesRestartWithoutReleasingRevokedScope(t *testing.T) {
	source := collection.Source{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "github",
		ConnectionID: "source", Scope: "42", FeedMode: "repository.deployments.v1", BindingGeneration: 2}
	url := "https://api.github.com/repos/example-org/example-repo"
	first := `{"id":91,"repository_url":"` + url + `","url":"` + url + `/deployments/91","created_at":"2026-11-01T10:00:00Z"}`
	second := `{"id":92,"repository_url":"` + url + `","url":"` + url + `/deployments/92","created_at":"2026-11-01T11:00:00Z"}`
	status := func(id string) []byte {
		return []byte(`[{"id":101,"deployment_url":"` + url + `/deployments/` + id + `","state":"failure","created_at":"2026-11-01T10:02:00Z"}]`)
	}
	reads := 0
	read := func(kind string, page int, id string) (Page, error) {
		reads++
		if kind == "deployment" && page == 1 {
			return Page{Payload: []byte("[" + first + "," + second + "]"), SourceNativeID: "42", SourceRepositoryURL: url, Complete: true}, nil
		}
		if kind == "deployment_status" && page == 1 && (id == "91" || id == "92") {
			return Page{Payload: status(id), SourceNativeID: "42", SourceRepositoryURL: url, Complete: true}, nil
		}
		return Page{}, collection.ErrIncomplete
	}
	job := collection.Job{PageLimit: 2, PageSize: 2}
	firstBatch, _, cursor, err := collectDeploymentPages(source, job, "", read)
	if err != nil || len(firstBatch.Allowed) != 1 || cursor == "" || reads != 2 {
		t.Fatalf("first page not bounded: %v items=%d cursor=%s reads=%d", err, len(firstBatch.Allowed), cursor, reads)
	}
	secondBatch, _, next, err := collectDeploymentPages(source, job, cursor, read)
	if err != nil || len(secondBatch.Allowed) != 1 || next != "" || reads != 4 || firstBatch.Allowed[0].Key == secondBatch.Allowed[0].Key {
		t.Fatalf("restart lost native identity: %v items=%d next=%s reads=%d", err, len(secondBatch.Allowed), next, reads)
	}
	secondBatch, _, next, err = collectDeploymentPages(source, job, cursor, read)
	if err != nil || len(secondBatch.Allowed) != 1 || next != "" || reads != 6 {
		t.Fatalf("replay diverged: %v items=%d next=%s reads=%d", err, len(secondBatch.Allowed), next, reads)
	}
	// Newer entries ahead of the saved identity must not invalidate a scan.
	prepended := strings.ReplaceAll(first, "91", "93")
	changedRead := func(kind string, page int, id string) (Page, error) {
		if kind == "deployment" {
			return Page{Payload: []byte("[" + prepended + "," + first + "," + second + "]"), SourceNativeID: "42", SourceRepositoryURL: url, Complete: true}, nil
		}
		return read(kind, page, id)
	}
	resumed, _, next, err := collectDeploymentPages(source, collection.Job{PageLimit: 2, PageSize: 3}, cursor, changedRead)
	if err != nil || len(resumed.Allowed) != 1 || next != "" || resumed.Allowed[0].Key != secondBatch.Allowed[0].Key {
		t.Fatalf("new deployment invalidated retained anchor: %v %+v", err, resumed)
	}
	denied, _, _, err := collectDeploymentPages(source, job, cursor, func(string, int, string) (Page, error) {
		return Page{}, collection.ErrUnauthorized
	})
	if !errors.Is(err, collection.ErrIncomplete) || len(denied.Allowed) != 0 {
		t.Fatalf("revoked collection released records: %v %+v", err, denied.Allowed)
	}
}

func TestDeploymentNestedStatusPagesResumeAtPinnedParent(t *testing.T) {
	source := collection.Source{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "github",
		ConnectionID: "source", Scope: "42", FeedMode: "repository.deployments.v1", BindingGeneration: 2}
	url := "https://api.github.com/repos/example-org/example-repo"
	listed := []byte(`[{"id":91,"repository_url":"` + url + `","url":"` + url + `/deployments/91","created_at":"2026-11-01T10:00:00Z"}]`)
	status := func(id int) []byte {
		return []byte(`[{"id":` + string(rune('0'+id)) + `,"deployment_url":"` + url + `/deployments/91","state":"success","created_at":"2026-11-01T10:05:00Z"}]`)
	}
	read := func(kind string, page int, id string) (Page, error) {
		if kind == "deployment" && page == 1 {
			return Page{Payload: listed, SourceNativeID: "42", SourceRepositoryURL: url, Complete: true}, nil
		}
		if kind == "deployment_status" && id == "91" && (page == 1 || page == 2) {
			return Page{Payload: status(page), SourceNativeID: "42", SourceRepositoryURL: url, Complete: page == 2}, nil
		}
		return Page{}, collection.ErrIncomplete
	}
	job := collection.Job{PageLimit: 2, PageSize: 1}
	first, _, cursor, err := collectDeploymentPages(source, job, "", read)
	if err != nil || len(first.Allowed) != 1 || !strings.Contains(cursor, `"status_page":2`) {
		t.Fatalf("nested status cursor missing: %v %s", err, cursor)
	}
	second, _, next, err := collectDeploymentPages(source, job, cursor, read)
	if err != nil || len(second.Allowed) != 1 || next != "" || first.Allowed[0].Key == second.Allowed[0].Key {
		t.Fatalf("nested status lost: %v %s", err, next)
	}
	listed[1] = 'X'
	denied, _, _, err := collectDeploymentPages(source, job, cursor, read)
	if !errors.Is(err, collection.ErrIncomplete) || len(denied.Allowed) != 0 {
		t.Fatalf("changed parent list released records: %v", err)
	}
}

func TestDeploymentCommitRetainedUnderSameSealedRevision(t *testing.T) {
	source := collection.Source{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "github", ConnectionID: "source", Scope: "42"}
	url := "https://api.github.com/repos/example-org/example-repo"
	deployment := json.RawMessage(`{"id":91,"repository_url":"` + url + `","url":"` + url + `/deployments/91"}`)
	status := json.RawMessage(`{"id":101,"deployment_url":"` + url + `/deployments/91","state":"success"}`)
	commit := json.RawMessage(`{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","commit":{"committer":{"date":"2026-10-01T00:00:00Z"}}}`)
	record, item, err := deploymentObservation(source, deployment, status, url, commit)
	var wrapper map[string]json.RawMessage
	if err != nil || json.Unmarshal(record.Payload, &wrapper) != nil || string(wrapper["commit"]) != string(commit) || string(item.NativeBytes) != string(item.NormalizedBytes) {
		t.Fatalf("native commit missing from sealed observation: %v", err)
	}
	changed := json.RawMessage(strings.Replace(string(commit), "2026-10-01", "2026-10-02", 1))
	other, _, err := deploymentObservation(source, deployment, status, url, changed)
	if err != nil || other.Revision == record.Revision || other.Key == record.Key {
		t.Fatalf("changed commit retained the original seal: %v", err)
	}
}

func TestDeploymentContinuationPinsIdentitiesRatherThanMutableFields(t *testing.T) {
	source := collection.Source{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "gitlab", ConnectionID: "source", Scope: "5", FeedMode: "repository.deployments.v1", BindingGeneration: 2}
	listing := `[{"id":10,"status":"running"},{"id":13,"status":"running"}]`
	read := func(kind string, page int, id string) (Page, error) {
		if page != 1 {
			return Page{}, collection.ErrIncomplete
		}
		if kind == "deployment" {
			return Page{Payload: []byte(listing), SourceNativeID: "5", Complete: true}, nil
		}
		return Page{Payload: []byte(`{"id":` + id + `,"status":"success"}`), SourceNativeID: "5", Complete: true}, nil
	}
	job := collection.Job{PageLimit: 2, PageSize: 2}
	first, _, cursor, err := collectDeploymentPages(source, job, "", read)
	if err != nil || len(first.Allowed) != 1 || cursor == "" {
		t.Fatalf("initial collection: %v %s", err, cursor)
	}
	listing = `[{"status":"success","id":10},{"id":13,"status":"success","user":{"last_activity_on":"2026-11-27"}}]`
	resumed, _, next, err := collectDeploymentPages(source, job, cursor, read)
	if err != nil || len(resumed.Allowed) != 1 || next != "" || !strings.HasPrefix(resumed.Allowed[0].Key.NativeID, "13:") {
		t.Fatalf("mutable fields blocked continuation: %v %s %+v", err, next, resumed)
	}
	for _, changed := range []string{
		`[{"id":10},{"id":14}]`, `[{"id":10}]`, `[{"id":10},{"id":10}]`, `[{"id":10},{"id":13,"project_id":6}]`,
	} {
		listing = changed
		denied, _, _, err := collectDeploymentPages(source, job, cursor, read)
		if !errors.Is(err, collection.ErrIncomplete) || len(denied.Allowed) != 0 {
			t.Fatalf("changed identities accepted: %s %v", changed, err)
		}
	}
	// Reordering may replay an already collected identity, but must retain the
	// pending native anchor and a continuation for the remaining observation.
	listing = `[{"id":13},{"id":10}]`
	resumed, _, next, err = collectDeploymentPages(source, job, cursor, read)
	if err != nil || len(resumed.Allowed) != 1 || !strings.HasPrefix(resumed.Allowed[0].Key.NativeID, "13:") || next == "" {
		t.Fatalf("reordered anchor lost pending observation: %v %s %+v", err, next, resumed)
	}
	// A legacy cursor cannot prove stable identities. Recollect from the start;
	// do not silently drop earlier identities when upgrading its digest format.
	var legacy deploymentCursor
	if json.Unmarshal([]byte(cursor), &legacy) != nil {
		t.Fatal("invalid cursor")
	}
	legacy.DigestVersion = ""
	legacy.Page, legacy.ListingPage, legacy.StatusPage = 1, 7, 1
	listing = `[{"id":10},{"id":13}]`
	replay, _, migrated, err := collectDeploymentPages(source, job, legacy.encode(), read)
	if err != nil || len(replay.Allowed) != 1 || !strings.HasPrefix(replay.Allowed[0].Key.NativeID, "10:") || !strings.Contains(migrated, `"digest_version":"ordered-ids-v1"`) {
		t.Fatalf("legacy cursor did not restart safely: %v %s %+v", err, migrated, replay)
	}
}
