package worker

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func TestStoryCheckpointRetainsAbsentHistoryAndAdvancesOnlyAfterSeal(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	source := collection.Source{CellID: "cell", TenantID: "tenant", ProjectID: "project", Tool: "github", ConnectionID: "installation", Scope: "42"}
	key := collection.NativeKey{CellID: source.CellID, TenantID: source.TenantID, ProjectID: source.ProjectID,
		Tool: source.Tool, ConnectionID: source.ConnectionID, Scope: source.Scope, Kind: "story_issue", NativeID: "101"}
	digest := sha256.Sum256([]byte(`{"id":101}`))
	previous := map[collection.NativeKey]collection.RecordState{key: {Revision: "2026-10-01T00:00:00Z", SHA256: hex.EncodeToString(digest[:])}}
	job := collection.Job{Sources: []collection.Source{source}, StoryHistory: true}
	plan, err := collection.PlanIncremental(source, 2, "sealed-cursor", "new-attempt", previous,
		collection.Reconciled{}, fullSourceEnumeration(job))
	if err != nil || len(plan.Changes) != 0 || plan.PreviousCursor != "sealed-cursor" || plan.ProposedCursor != "new-attempt" {
		test.Fatalf("bounded story window removed earlier history or advanced a committed cursor: %+v %v", plan, err)
	}
	job.StoryHistory = false
	plan, err = collection.PlanIncremental(source, 2, "sealed-cursor", "new-attempt", previous,
		collection.Reconciled{}, fullSourceEnumeration(job))
	if err != nil || len(plan.Changes) != 1 || plan.Changes[0].Action != "delete" || plan.Changes[0].DeleteReason != "absent_in_complete_source" {
		test.Fatalf("pipeline v1 lost full enumeration behavior: %+v %v", plan, err)
	}
}

func TestStoryPublicationUsesOnlyStoryEndpointAndFencedAcknowledgement(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	published, acknowledged := 0, 0
	server := httptest.NewTLSServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		response.Header().Set("Content-Type", "application/json")
		switch request.URL.Path {
		case "/internal/v1/stories/publish":
			if request.Header.Get("Authorization") != "Bearer "+strings.Repeat("t", 43) || request.URL.Query().Get("tenant_id") != "tenant" || request.URL.Query().Get("job_id") != "job" {
				test.Error("story publication lost bound token or job")
			}
			var body struct {
				Generation int64 `json:"generation"`
				Pages      []any `json:"pages"`
			}
			if json.NewDecoder(request.Body).Decode(&body) != nil || body.Generation != 2 || len(body.Pages) != 1 {
				test.Error("story publication lost sealed pages")
			}
			published++
			_, _ = response.Write([]byte(`{"dataset_version":"` + strings.Repeat("a", 64) + `"}`))
		case "/internal/v1/collection-jobs/tenant/job/published":
			var body struct {
				AttemptID string `json:"attempt_id"`
				Fence     int    `json:"lease_fence"`
				Version   string `json:"dataset_version"`
			}
			if json.NewDecoder(request.Body).Decode(&body) != nil || body.AttemptID != "attempt" || body.Fence != 1 || body.Version != strings.Repeat("a", 64) {
				test.Error("story receipt did not retain the lease")
			}
			acknowledged++
			_, _ = response.Write([]byte(`{"dataset_version":"` + strings.Repeat("a", 64) + `"}`))
		default:
			test.Errorf("unexpected publication path: %s", request.URL.Path)
			response.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
		JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{TenantID: "tenant", JobID: "job", AttemptID: "attempt", Fence: 1, StoryHistory: true}}
	if err := gateway.Publish(context.Background(), server.URL+"/internal/v1/stories/publish", strings.Repeat("t", 43), 2,
		[]collection.AuthorizedExportPage{{Page: collection.ExportPage{Complete: true}}}); err != nil {
		test.Fatal(err)
	}
	if published != 1 || acknowledged != 1 {
		test.Fatal("story publication or acknowledgement missing")
	}
	gateway.Claim.StoryHistory = false
	if err := gateway.Publish(context.Background(), server.URL+"/internal/v1/stories/publish", strings.Repeat("t", 43), 2, nil); err == nil {
		test.Fatal("pipeline claim entered story publisher")
	}
}
