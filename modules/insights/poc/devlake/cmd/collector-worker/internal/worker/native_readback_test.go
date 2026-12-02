package worker

import (
	"bytes"
	"errors"
	"fmt"
	"strings"
	"testing"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/core/models/common"
	"github.com/apache/devlake/core/models/domainlayer"
	"github.com/apache/devlake/core/models/domainlayer/devops"
)

func TestNativeReadbackMatchesIndependentRecordsToExactRawOrigin(t *testing.T) {
	for _, provider := range []string{"jenkins", "gitlab", "github"} {
		scope, kind := "team/api", "build"
		if provider == "gitlab" {
			scope, kind = "901", "pipeline"
		} else if provider == "github" {
			scope, kind = "42", "workflow_run"
		}
		t.Run(provider, func(t *testing.T) {
			source := collection.Source{Tool: provider, TenantID: "tenant", ProjectID: "project", CellID: "cell", ConnectionID: "opaque", Scope: scope}
			origins := make(map[collection.NativeKey]common.RawDataOrigin)
			var records []collection.NativeRecord
			var rows []nativeDomainRow
			for index, id := range []string{"7", "8"} {
				key := collection.NativeKey{Tool: provider, TenantID: source.TenantID, ProjectID: source.ProjectID, CellID: source.CellID, ConnectionID: source.ConnectionID, Scope: scope, Kind: kind, NativeID: id}
				payload := []byte(`{"id":` + id + `,"result":"UNSTABLE"}`)
				if provider == "github" {
					key.NativeID += ":1"
					payload = []byte(`{"id":` + id + `,"run_attempt":1,"status":"completed","conclusion":"success"}`)
				}
				record := collection.NativeRecord{Key: key, Revision: "revision-" + id, Payload: payload}
				staged, err := stageSpec(source, 17, record)
				if err != nil {
					t.Fatal(err)
				}
				origin := common.RawDataOrigin{RawDataTable: staged.table, RawDataParams: staged.params, RawDataId: uint64(index + 11)}
				origins[key] = origin
				records = append(records, record)
				row := &devops.CICDPipeline{DomainEntity: domainlayer.DomainEntity{Id: provider + ":NativePipeline:17:" + id}, OriginalResult: "UNSTABLE"}
				if provider == "github" {
					row = &devops.CICDPipeline{DomainEntity: domainlayer.DomainEntity{Id: "github:GithubRun:17:42:" + id},
						Status: "DONE", Result: "SUCCESS", OriginalStatus: "COMPLETED", OriginalResult: "SUCCESS"}
				}
				row.RawDataOrigin = origin
				rows = append(rows, row)
			}
			items, err := nativeItemsForOrigins(source, 17, records, origins, rows, "policy-3")
			if err != nil || len(items) != 2 {
				t.Fatalf("independent rows unavailable: %+v, %v", items, err)
			}
			for index, item := range items {
				if item.Revision != records[index].Revision || !bytes.Equal(item.NativeBytes, records[index].Payload) || item.RawDataOrigin.RawDataId != uint64(index+11) || len(item.Links) != 0 {
					t.Fatalf("row inherited another record or invented a link: %+v", item)
				}
				if provider == "github" && (!bytes.Contains(item.NormalizedBytes, []byte(`"OriginalStatus":"COMPLETED"`)) ||
					!bytes.Contains(item.NormalizedBytes, []byte(`"Result":"SUCCESS"`)) ||
					item.Key.NativeID != "github:GithubRun:opaque:42:"+records[index].Key.NativeID || item.FieldMapVersion != "github-actions-v1") {
					t.Fatalf("normalized GitHub run lost pinned status: %s", item.NormalizedBytes)
				}
			}
			foreign := *rows[0].(*devops.CICDPipeline)
			foreign.RawDataOrigin.RawDataId = 99
			if _, err := nativeItemsForOrigins(source, 17, records, origins, []nativeDomainRow{&foreign}, "policy-3"); !errors.Is(err, collection.ErrIncomplete) {
				t.Fatalf("foreign raw origin accepted: %v", err)
			}
			foreign = *rows[0].(*devops.CICDPipeline)
			foreign.RawDataOrigin.RawDataParams = `{"connectionId":19}`
			if _, err := nativeItemsForOrigins(source, 17, records, origins, []nativeDomainRow{&foreign}, "policy-3"); !errors.Is(err, collection.ErrIncomplete) {
				t.Fatalf("foreign connection accepted: %v", err)
			}
			other := source
			other.CellID = "foreign"
			if _, err := nativeItemsForOrigins(other, 17, records, origins, rows, "policy-3"); !errors.Is(err, collection.ErrIncomplete) {
				t.Fatalf("foreign cell accepted: %v", err)
			}
			if _, err := nativeItemsForOrigins(source, 17, records, origins, append(rows, rows[0]), "policy-3"); !errors.Is(err, collection.ErrIncomplete) {
				t.Fatalf("duplicate domain row accepted: %v", err)
			}
		})
	}
}

func TestGithubAttemptReadbackRetainsHistoryAndRejectsCrossRunJobs(t *testing.T) {
	source := collection.Source{Tool: "github", TenantID: "tenant", ProjectID: "project", CellID: "cell", ConnectionID: "installation", Scope: "42"}
	runID := "github:GithubRun:17:42:91"
	jobID := "github:GithubJob:17:91:301"
	var records []collection.NativeRecord
	var rows []nativeDomainRow
	origins := map[collection.NativeKey]common.RawDataOrigin{}
	for _, attempt := range []int{1, 2} {
		for _, kind := range []string{"workflow_run", "workflow_job"} {
			key := collection.NativeKey{CellID: source.CellID, TenantID: source.TenantID, ProjectID: source.ProjectID,
				Tool: source.Tool, ConnectionID: source.ConnectionID, Scope: source.Scope,
				Kind: kind, NativeID: fmt.Sprintf("91:%d", attempt)}
			payload := []byte(fmt.Sprintf(`{"id":91,"run_attempt":%d,"status":"completed","conclusion":"failure"}`, attempt))
			if kind == "workflow_job" {
				key.NativeID += ":301"
				payload = []byte(fmt.Sprintf(`{"id":301,"run_id":91,"run_attempt":%d,"status":"completed","conclusion":"failure"}`, attempt))
			}
			record := collection.NativeRecord{Key: key, Revision: fmt.Sprintf("attempt-%d", attempt), Payload: payload}
			staged, err := stageSpec(source, 17, record)
			if err != nil {
				t.Fatal(err)
			}
			origin := common.RawDataOrigin{RawDataTable: staged.table, RawDataParams: staged.params, RawDataId: uint64(len(records) + 11)}
			origins[key] = origin
			records = append(records, record)
			if kind == "workflow_run" {
				pipeline := &devops.CICDPipeline{DomainEntity: domainlayer.DomainEntity{Id: runID}, Status: "DONE", OriginalResult: "FAILURE"}
				pipeline.RawDataOrigin = origin
				rows = append(rows, pipeline)
			} else {
				job := &devops.CICDTask{DomainEntity: domainlayer.DomainEntity{Id: jobID}, PipelineId: runID, Status: "DONE", OriginalResult: "FAILURE"}
				job.RawDataOrigin = origin
				rows = append(rows, job)
			}
		}
	}
	items, err := nativeItemsForOrigins(source, 17, records, origins, rows, "policy-3")
	if err != nil || len(items) != 4 {
		t.Fatalf("two attempts not retained: %+v %v", items, err)
	}
	for index, item := range items {
		base := "github:GithubRun:installation:42:91"
		if index%2 == 1 {
			base = "github:GithubJob:installation:42:91"
		}
		want := fmt.Sprintf("%s:%d", base, index/2+1)
		if index%2 == 1 {
			want += ":301"
		}
		if item.Key.NativeID != want ||
			item.RawDataOrigin.RawDataId != uint64(index+11) || !bytes.Equal(item.NativeBytes, records[index].Payload) {
			t.Fatalf("attempt overwritten or misbound: %+v", item)
		}
	}
	replayOrigins := map[collection.NativeKey]common.RawDataOrigin{}
	var replayRows []nativeDomainRow
	for index, record := range records {
		staged, err := stageSpec(source, 19, record)
		if err != nil {
			t.Fatal(err)
		}
		origin := common.RawDataOrigin{RawDataTable: staged.table, RawDataParams: staged.params, RawDataId: uint64(index + 40)}
		replayOrigins[record.Key] = origin
		if index%2 == 0 {
			pipeline := *rows[index].(*devops.CICDPipeline)
			pipeline.Id = strings.Replace(pipeline.Id, ":17:", ":19:", 1)
			pipeline.RawDataOrigin = origin
			replayRows = append(replayRows, &pipeline)
		} else {
			job := *rows[index].(*devops.CICDTask)
			job.Id = strings.Replace(job.Id, ":17:", ":19:", 1)
			job.PipelineId = strings.Replace(job.PipelineId, ":17:", ":19:", 1)
			job.RawDataOrigin = origin
			replayRows = append(replayRows, &job)
		}
	}
	replayed, err := nativeItemsForOrigins(source, 19, records, replayOrigins, replayRows, "policy-3")
	if err != nil || len(replayed) != len(items) {
		t.Fatalf("native reconnection rejected: %+v %v", replayed, err)
	}
	for index := range replayed {
		if replayed[index].Key != items[index].Key || replayed[index].NativeConnectionID == items[index].NativeConnectionID {
			t.Fatalf("replay duplicated attempt identity: %+v %+v", items[index], replayed[index])
		}
	}
	foreign := *rows[1].(*devops.CICDTask)
	foreign.PipelineId = "github:GithubRun:17:42:99"
	if _, err := nativeItemsForOrigins(source, 17, records, origins,
		[]nativeDomainRow{rows[0], &foreign, rows[2], rows[3]}, "policy-3"); !errors.Is(err, collection.ErrIncomplete) {
		t.Fatalf("job from another run accepted: %v", err)
	}
	records[0].Payload = []byte(`{"id":91,"run_attempt":2,"status":"completed","conclusion":"failure"}`)
	if _, err := nativeItemsForOrigins(source, 17, records, origins, rows, "policy-3"); !errors.Is(err, collection.ErrIncomplete) {
		t.Fatalf("relabelled attempt accepted: %v", err)
	}
}
