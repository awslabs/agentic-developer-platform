package worker

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/sourceapi"
	"github.com/apache/devlake/core/models/common"
	_ "github.com/jackc/pgx/v5/stdlib"
)

type storyExportAuthority struct{ postgresNativeAuthority }

func (authority *storyExportAuthority) CurrentSource(ctx context.Context, source collection.Source) (collection.CurrentSource, error) {
	current, err := authority.postgresNativeAuthority.CurrentSource(ctx, source)
	current.GrantPurpose = "export"
	return current, err
}

func (authority *storyExportAuthority) DeriveEvidence(_ context.Context, _ collection.Source, root collection.QualifiedRef) (collection.ExportPolicyEnvelope, error) {
	return collection.ExportPolicyEnvelope{EnvelopeVersion: 1, Identity: root, RealmID: "fixture-realm", RealmRevision: 1,
		DescriptorDigest: strings.Repeat("a", 64), Audience: "shared",
		RequiredPolicies: []collection.ExportPolicyRequirement{{Ref: "source-readers", Revision: 1, Visibility: "shared", AudienceExpression: "team"},
			{Ref: "execution-evidence", Revision: 1, Visibility: "shared", AudienceExpression: "team"}},
		DependencyIdentities: []collection.QualifiedRef{root}, DependencyVersions: []collection.ExportDependencyVersion{{
			Identity: root, Revision: 1, MetadataDigest: strings.Repeat("b", 64)}},
	}, nil
}

func TestPostgresStoryProviderToAdmissionFixture(t *testing.T) {
	if os.Getenv("DEVLAKE_SCN01_EXPORT_DIR") == "" || os.Getenv("DEVLAKE_S03_WRITER_DSN") == "" || os.Getenv("DEVLAKE_S03_READER_DSN") == "" {
		t.Skip("requires disposable PostgreSQL and a private export directory")
	}
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	writer, err := sql.Open("pgx", os.Getenv("DEVLAKE_S03_WRITER_DSN"))
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	reader, err := sql.Open("pgx", os.Getenv("DEVLAKE_S03_READER_DSN"))
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	for index, tool := range []string{"github", "gitlab"} {
		t.Run(tool, func(t *testing.T) {
			generation := int64(index + 1)
			attempt := "attempt-one"
			if index > 0 {
				attempt = "attempt-two"
				if err := writer.QueryRowContext(t.Context(), "SELECT devlake_meta.begin_collection($1, $2, $3, $4, $5, $6)",
					"fixture-cell", index, "tenant-one", "project-one", "operation-one", attempt).Scan(&generation); err != nil || generation != 2 {
					t.Fatalf("successor story window unavailable: %d %v", generation, err)
				}
			}
			issueID, mergeID := "101", "201"
			issue := `{"id":101,"number":3,"title":"Older story","state":"closed","user":{"id":12,"login":"author","type":"User"},"assignee":{"id":13,"login":"assignee","type":"User"},"assignees":[{"id":13,"login":"assignee","type":"User"}],"labels":[{"name":"bug"}],"created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-02T00:00:00Z"}`
			event := `{"id":301,"event":"closed","issue_id":101,"actor":{"id":12,"login":"author","type":"User"},"created_at":"2026-10-03T00:00:00Z"}`
			merge := fmt.Sprintf(`{"id":201,"number":4,"state":"closed","user":{"id":12,"login":"author","type":"User"},"merged_by":{"id":12,"login":"author","type":"User"},"labels":[{"name":"bug"}],"head":{"sha":"%s"},"merge_commit_sha":"%s","created_at":"2026-10-03T00:00:00Z","updated_at":"2026-10-05T00:00:00Z","merged_at":"2026-10-05T00:00:00Z"}`, strings.Repeat("a", 40), strings.Repeat("b", 40))
			linkedKind := "story_review"
			linked := fmt.Sprintf(`{"id":401,"user":{"id":12,"login":"author","type":"User"},"state":"APPROVED","commit_id":"%s","submitted_at":"2026-10-04T00:00:00Z"},{"id":402,"user":{"id":12,"login":"author","type":"User"},"state":"CHANGES_REQUESTED","commit_id":"%s","submitted_at":"2026-10-04T01:00:00Z"}`, strings.Repeat("a", 40), strings.Repeat("a", 40))
			if tool == "gitlab" {
				issueID, mergeID = "111", "211"
				issue = `{"id":111,"iid":3,"project_id":42,"title":"Older story","state":"closed","author":{"id":12,"username":"reviewer"},"created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-02T00:00:00Z"}`
				event = `{"id":311,"state":"closed","issue_id":111,"created_at":"2026-10-03T00:00:00Z"}`
				merge = fmt.Sprintf(`{"id":211,"iid":4,"project_id":42,"state":"merged","sha":"%s","merge_commit_sha":"%s","updated_at":"2026-10-05T00:00:00Z","merged_at":"2026-10-05T00:00:00Z"}`, strings.Repeat("a", 40), strings.Repeat("b", 40))
				linkedKind = "story_note"
				linked = `{"id":411,"noteable_id":211,"body":"approved this merge request","system":true,"created_at":"2026-10-04T00:00:00Z"},{"id":412,"noteable_id":211,"body":"review comment","created_at":"2026-10-04T01:00:00Z"}`
			}
			source := collection.Source{Tool: tool, TenantID: "tenant-one", ProjectID: "project-one", CellID: "fixture-cell",
				ConnectionID: "story-" + tool, BindingID: "binding-" + tool, BindingGeneration: 1, BindingRevision: 1,
				GrantID: "grant-one", Consumer: "registered-worker", Scope: "42"}
			current := SourceContext{Handle: "selected", Purpose: "collection", Expires: time.Now().Add(time.Minute), Provider: tool,
				TenantID: source.TenantID, PolicyRevision: 1, PolicyEnvelope: json.RawMessage(`{}`)}
			calls := map[string]int{}
			server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
				response.Header().Set("Content-Type", "application/json")
				switch request.URL.Path {
				case "/internal/v1/collection-jobs/tenant/job/renew":
					_, _ = response.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
				case "/internal/v1/connector-contexts/selected":
					_ = json.NewEncoder(response).Encode(current)
				case "/internal/v1/connector-contexts/selected/page":
					kind := request.URL.Query().Get("kind")
					calls[kind]++
					if request.URL.Query().Get("page") != "1" || request.URL.Query().Get("limit") != "100" {
						t.Errorf("unexpected provider page: %s", request.URL)
					}
					var payload string
					switch kind {
					case "story_issue":
						payload = "[" + issue + "]"
					case "story_event":
						payload = fmt.Sprintf(`{"parent_id":%q,"records":[%s]}`, issueID, event)
					case "story_merge":
						payload = fmt.Sprintf(`{"parent_id":%q,"records":[%s]}`, issueID, merge)
					case linkedKind:
						payload = fmt.Sprintf(`{"parent_id":%q,"records":[%s]}`, mergeID, linked)
					default:
						t.Errorf("unexpected provider kind: %s", kind)
					}
					if kind != "story_issue" {
						parent := issueID
						if kind == linkedKind {
							parent = mergeID
						}
						if request.URL.Query().Get("parent_id") != parent || request.URL.Query().Get("story_id") != issueID {
							t.Errorf("linked provider escaped verified parent: %s", request.URL)
						}
					}
					_ = json.NewEncoder(response).Encode(map[string]any{"payload": []byte(payload), "complete": true, "private": false})
				default:
					t.Errorf("unexpected provider path: %s", request.URL)
					response.WriteHeader(http.StatusNotFound)
				}
			}))
			defer server.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
				JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: attempt, Fence: 1, PageSize: 100},
				Contexts: map[collection.Source]SourceContext{source: current}}
			job := collection.Job{Sources: []collection.Source{source}, StoryHistory: true, PageSize: 100, PageLimit: 5,
				Cutoff: time.Date(2026, 11, 1, 0, 0, 0, 0, time.UTC)}
			verifyStoryParentTraversal(t, writer, source, current, generation)
			observed, items, err := collectAndProcessStory(t.Context(), gateway, writer, reader, source, job, generation)
			if err != nil || len(observed.Allowed) != 5 || len(items) != 5 || len(calls) != 4 {
				t.Fatalf("selected provider history did not reach pinned SQL: calls=%v items=%d err=%v", calls, len(items), err)
			}
			for _, kind := range []string{"story_issue", "story_event", "story_merge", linkedKind} {
				if calls[kind] != 1 {
					t.Fatalf("missing or duplicated linked page %s: %v", kind, calls)
				}
			}
			if tool == "github" {
				for table, expected := range map[string]int{
					"_tool_github_repo_accounts": 2, "_tool_github_issue_labels": 1,
					"_tool_github_issue_assignees": 1, "_tool_github_pull_request_labels": 1,
					"_tool_github_reviewers": 1, "_tool_github_issue_events": 1,
				} {
					var actual int
					if err := reader.QueryRowContext(t.Context(), "SELECT count(*) FROM public."+table).Scan(&actual); err != nil || actual != expected {
						t.Fatalf("missing realistic GitHub output %s: count=%d err=%v", table, actual, err)
					}
				}
				for _, query := range []string{
					"SELECT count(*) FROM public._tool_github_pull_request_reviews WHERE pull_request_id=201 AND commit_sha=$1 AND github_id IN (401,402)",
					"SELECT count(*) FROM public.pull_request_comments review JOIN public.pull_requests pull ON pull.id=review.pull_request_id WHERE review.commit_sha=$1 AND review.type='REVIEW' AND pull.merge_commit_sha=$2",
				} {
					arguments := []any{strings.Repeat("a", 40)}
					if strings.Contains(query, "$2") {
						arguments = append(arguments, strings.Repeat("b", 40))
					}
					var actual int
					if err := reader.QueryRowContext(t.Context(), query, arguments...).Scan(&actual); err != nil || actual != 2 {
						t.Fatalf("reviews lost selected PR or reviewed SHA in pinned SQL: count=%d err=%v", actual, err)
					}
				}
			}
			plan, checkpoint, err := collection.PlanPersistedIncremental(t.Context(), writer, reader, job.Sources, source, generation,
				&postgresNativeAuthority{}, collection.SQLGenerationReader{DB: writer}, observed, attempt, fullSourceEnumeration(job), job.Cutoff,
				time.Date(2026, 11, 21, 0, 0, 0, 0, time.UTC))
			if err != nil || len(plan.Changes) != 5 {
				t.Fatalf("older evidence dropped by bounded window: %+v %v", plan, err)
			}
			upserts := make([]collection.BatchItem, 0, len(items))
			for _, item := range items {
				upserts = append(upserts, item)
			}
			prepared, err := collection.PrepareIncrementalItems(plan, upserts, "policy-one", "story-history/1", "schema-v2")
			if err != nil {
				t.Fatal(err)
			}
			batchID := fmt.Sprintf("01010101-0101-0101-0101-%012d", index+1)
			batch, err := collection.PrepareSourceBatch(batchID, source.CellID, generation, prepared, job.Sources)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := collection.SealPreparedBatch(t.Context(), writer, job.Sources, &postgresNativeAuthority{}, batch,
				[]collection.CheckpointUpdate{checkpoint}); err != nil || collection.ReadSealedBatch(t.Context(), reader, batch) != nil {
				t.Fatalf("provider history not sealed in SQL: %v", err)
			}
			page, err := collection.ExportAuthorizedPage(t.Context(), reader, source.CellID, batchID, job.Sources, "", 100,
				collection.MaxExportPageBytes, &storyExportAuthority{})
			if err != nil || !page.Page.Complete || len(page.Page.Items) != 5 || len(page.Policies) != 5 {
				t.Fatalf("sealed SQL history did not export: %d %v", len(page.Page.Items), err)
			}
			for _, item := range page.Page.Items {
				observation := item.Observation
				var actual []byte
				if err := reader.QueryRowContext(t.Context(), "SELECT data FROM public."+observation.RawDataOrigin.RawDataTable+
					" WHERE id = $1 AND params = $2", observation.RawDataOrigin.RawDataId, observation.RawDataOrigin.RawDataParams).Scan(&actual); err != nil ||
					string(actual) != string(observation.NativeBytes) {
					t.Fatalf("sealed native bytes differ from pinned SQL origin: %v", err)
				}
			}
			encoded, err := json.Marshal(map[string]any{"generation": generation, "source": source, "receipt": map[string]any{
				"batch_id": batchID, "content_digest": batch.ContentSHA256, "items": 5}, "pages": []collection.AuthorizedExportPage{page}})
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(os.Getenv("DEVLAKE_SCN01_EXPORT_DIR"), tool+".json"), encoded, 0600); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func verifyStoryParentTraversal(test *testing.T, writer *sql.DB, source collection.Source, current SourceContext, generation int64) {
	test.Helper()
	for _, scenario := range []struct {
		name                            string
		issues, merges, limit, expected int
	}{
		{"two issues", 2, 0, 5, 2},
		{"two linked requests", 1, 2, 5, 5},
		{"shared page limit", 1, 2, 4, 0},
	} {
		test.Run(scenario.name, func(test *testing.T) {
			calls := 0
			visited := make(map[string]bool)
			server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
				response.Header().Set("Content-Type", "application/json")
				switch request.URL.Path {
				case "/internal/v1/collection-jobs/tenant/job/renew":
					_, _ = response.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
				case "/internal/v1/connector-contexts/selected":
					_ = json.NewEncoder(response).Encode(current)
				case "/internal/v1/connector-contexts/selected/page":
					calls++
					kind, parent := request.URL.Query().Get("kind"), request.URL.Query().Get("parent_id")
					identity := kind + ":" + parent
					if visited[identity] || request.URL.Query().Get("page") != "1" {
						test.Errorf("duplicated parent page: %s", request.URL)
					}
					visited[identity] = true
					number := "number"
					if source.Tool == "gitlab" {
						number = "iid"
					}
					rows := make([]json.RawMessage, 0)
					switch kind {
					case "story_issue":
						for index := 0; index < scenario.issues; index++ {
							rows = append(rows, json.RawMessage(fmt.Sprintf(`{"id":%d,"%s":%d,"project_id":42,"state":"closed","updated_at":"2026-10-02T00:00:00Z"}`, 101+index, number, 3+index)))
						}
					case "story_event", "story_merge":
						if parent != "101" && !(scenario.issues == 2 && parent == "102") || request.URL.Query().Get("story_id") != parent {
							test.Errorf("foreign story parent: %s", request.URL)
						}
						if kind == "story_merge" {
							for index := 0; index < scenario.merges; index++ {
								rows = append(rows, json.RawMessage(fmt.Sprintf(`{"id":%d,"%s":%d,"project_id":42,"head":{},"state":"closed","updated_at":"2026-10-03T00:00:00Z"}`, 201+index, number, 5+index)))
							}
						}
					case "story_review", "story_note":
						if parent != "201" && parent != "202" || request.URL.Query().Get("story_id") != "101" {
							test.Errorf("foreign review parent: %s", request.URL)
						}
						rows = append(rows, json.RawMessage(fmt.Sprintf(`{"id":%s1,"state":"APPROVED","body":"Reviewed","created_at":"2026-10-04T00:00:00Z","submitted_at":"2026-10-04T00:00:00Z"}`, parent)))
					default:
						test.Errorf("unexpected kind: %s", kind)
					}
					var payload []byte
					if kind == "story_issue" {
						payload, _ = json.Marshal(rows)
					} else {
						payload, _ = json.Marshal(map[string]any{"parent_id": parent, "records": rows})
					}
					_ = json.NewEncoder(response).Encode(map[string]any{"payload": payload, "complete": true, "private": false})
				default:
					test.Errorf("unexpected route: %s", request.URL)
					response.WriteHeader(http.StatusNotFound)
				}
			}))
			defer server.Close()
			gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
				JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt-one", Fence: 1, PageSize: 100},
				Contexts: map[collection.Source]SourceContext{source: current}}
			job := collection.Job{Sources: []collection.Source{source}, StoryHistory: true, PageSize: 100, PageLimit: scenario.limit}
			observed, items, err := collect(test.Context(), gateway, writer, source, job, generation)
			if calls != scenario.limit {
				test.Fatalf("incorrect shared page budget: calls=%d err=%v", calls, err)
			}
			if scenario.expected == 0 {
				if !errors.Is(err, collection.ErrIncomplete) || items != nil {
					test.Fatalf("exhausted budget produced complete items: %v", err)
				}
			} else if err != nil || len(observed.Allowed) != scenario.expected || len(items) != scenario.expected {
				test.Fatalf("selected parents were not traversed: allowed=%d items=%d err=%v", len(observed.Allowed), len(items), err)
			}
		})
	}
}

func TestPostgresStoryPageSixRestartCheckpoint(t *testing.T) {
	if os.Getenv("DEVLAKE_S03_WRITER_DSN") == "" || os.Getenv("DEVLAKE_S03_READER_DSN") == "" {
		t.Skip("requires disposable migrated PostgreSQL")
	}
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	writer, err := sql.Open("pgx", os.Getenv("DEVLAKE_S03_WRITER_DSN"))
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	reader, err := sql.Open("pgx", os.Getenv("DEVLAKE_S03_READER_DSN"))
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	source := collection.Source{Tool: "gitlab", TenantID: "tenant-one", ProjectID: "project-one", CellID: "fixture-cell",
		ConnectionID: "installation-a", BindingID: "binding-a", BindingGeneration: 1, BindingRevision: 1,
		GrantID: "grant-a", Consumer: "registered-worker", Scope: "42"}
	current := SourceContext{Handle: "selected", Purpose: "collection", Expires: time.Now().Add(5 * time.Minute),
		Provider: "gitlab", TenantID: source.TenantID, PolicyEnvelope: json.RawMessage(`{}`)}
	complete, changed, calls := false, false, 0
	server := httptest.NewServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		response.Header().Set("Content-Type", "application/json")
		switch request.URL.Path {
		case "/internal/v1/collection-jobs/tenant/job/renew":
			_, _ = response.Write([]byte(`{"expires_at":"2099-01-01T00:00:00Z"}`))
		case "/internal/v1/connector-contexts/selected":
			_ = json.NewEncoder(response).Encode(current)
		case "/internal/v1/connector-contexts/selected/page":
			calls++
			kind, page := request.URL.Query().Get("kind"), request.URL.Query().Get("page")
			if request.URL.Query().Get("limit") != "100" || kind == "story_event" && page == "5" {
				t.Errorf("page-six data escaped the five-page admission cap: %s", request.URL)
			}
			body, finished := []byte(`{"parent_id":"101","records":[]}`), true
			if kind == "story_issue" {
				var number int
				if _, err := fmt.Sscan(page, &number); err != nil || number != 1 {
					t.Errorf("unexpected issue page: %s", request.URL)
				}
				title := "Selected story"
				if changed && number == 1 {
					title = "Conflicting story"
				}
				body = []byte(fmt.Sprintf(`[{"id":101,"iid":1,"project_id":42,"title":%q,"state":"closed","author":{"id":12,"username":"reviewer"},"created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-02T00:00:00Z"}]`, title))
			} else if kind == "story_event" {
				var number int
				if _, err := fmt.Sscan(page, &number); err != nil || number < 1 || number > 5 || request.URL.Query().Get("parent_id") != "101" {
					t.Errorf("unexpected linked story event: %s", request.URL)
				}
				body = []byte(fmt.Sprintf(`{"parent_id":"101","records":[{"id":%d,"state":"closed","created_at":"2026-10-01T00:00:00Z"}]}`, number+200))
				finished = complete && number == 1
			} else if kind != "story_event" && kind != "story_merge" && kind != "story_note" {
				t.Errorf("unselected story kind: %s", kind)
			}
			_ = json.NewEncoder(response).Encode(map[string]any{"payload": body, "complete": finished, "private": false})
		default:
			t.Errorf("unexpected route: %s", request.URL.Path)
			response.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: func(*http.Request, []byte) error { return nil },
		JobPath: "/internal/v1/collection-jobs/tenant/job", Claim: Claim{AttemptID: "attempt-one", Fence: 1, PageSize: 100},
		Contexts: map[collection.Source]SourceContext{source: current}}
	job := collection.Job{Sources: []collection.Source{source}, StoryHistory: true, PageSize: 100, PageLimit: 5,
		Cutoff: time.Date(2026, 9, 1, 0, 0, 0, 0, time.UTC)}
	for attempt := 0; attempt < 2; attempt++ {
		cursor, err := collection.ReadSourceCheckpoint(t.Context(), writer, source)
		if err != nil || cursor != nil {
			t.Fatalf("checkpoint advanced before complete replay: %v %v", cursor, err)
		}
		observed, items, err := collect(t.Context(), gateway, writer, source, job, 1)
		if !errors.Is(err, collection.ErrIncomplete) || len(items) != 0 || len(observed.Allowed) != 4 || calls != (attempt+1)*5 {
			t.Fatalf("page-six cap admitted partial history: calls=%d allowed=%d items=%d err=%v", calls, len(observed.Allowed), len(items), err)
		}
	}
	complete = true
	observed, items, err := collect(t.Context(), gateway, writer, source, job, 1)
	if err != nil || len(observed.Allowed) != 2 || len(items) != 2 || calls != 13 {
		t.Fatalf("bounded complete window failed after restart: calls=%d allowed=%d items=%d err=%v", calls, len(observed.Allowed), len(items), err)
	}
	now := time.Date(2026, 11, 21, 0, 0, 0, 0, time.UTC)
	plan, checkpoint, err := collection.PlanPersistedIncremental(t.Context(), writer, reader, job.Sources, source, 1,
		&postgresNativeAuthority{}, collection.SQLGenerationReader{DB: writer}, observed, "attempt-one", fullSourceEnumeration(job), job.Cutoff, now)
	if err != nil || len(plan.Changes) != 2 || checkpoint.ExpectedCursor != nil {
		t.Fatalf("incomplete window altered planned checkpoint: %+v %+v %v", plan, checkpoint, err)
	}
	origins, nativeID, err := stageAndProcessNativeRows(t.Context(), writer, source, 1, &postgresNativeAuthority{}, observed.Allowed,
		func(ctx context.Context, transaction *sql.Tx, connectionID uint64, origins map[collection.NativeKey]common.RawDataOrigin) error {
			return invokeNativeTasksMode(ctx, transaction, source, connectionID, true)
		})
	if err != nil || nativeID == 0 || len(origins) != len(items) {
		t.Fatalf("complete window could not stage pinned SQL origins: %v", err)
	}
	upserts := make([]collection.BatchItem, 0, len(items))
	for key, item := range items {
		origin := origins[key]
		item.NativeConnectionID = nativeID
		item.RawDataOrigin = &origin
		item.FieldMapVersion = "story-history/1"
		upserts = append(upserts, item)
	}
	prepared, err := collection.PrepareIncrementalItems(plan, upserts, "policy-one", "story-history/1", "schema-v2")
	if err != nil {
		t.Fatal(err)
	}
	batch, err := collection.PrepareSourceBatch("bbbbbbbb-cccc-dddd-eeee-000000000001", source.CellID, 1, prepared, job.Sources)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := collection.SealPreparedBatch(t.Context(), writer, job.Sources, &postgresNativeAuthority{}, batch, []collection.CheckpointUpdate{checkpoint}); err != nil {
		t.Fatalf("completed window did not seal with checkpoint: %v", err)
	}
	restarted, err := sql.Open("pgx", os.Getenv("DEVLAKE_S03_WRITER_DSN"))
	if err != nil {
		t.Fatal(err)
	}
	defer restarted.Close()
	cursor, err := collection.ReadSourceCheckpoint(t.Context(), restarted, source)
	if err != nil || cursor == nil || *cursor != "attempt-one" || collection.ReadSealedBatch(t.Context(), reader, batch) != nil {
		t.Fatalf("restart lost exact sealed cursor or manifest: %v %v", cursor, err)
	}
	var generation int64
	if err := writer.QueryRowContext(t.Context(), "SELECT devlake_meta.begin_collection($1, $2, $3, $4, $5, $6)",
		source.CellID, 1, source.TenantID, source.ProjectID, "operation-one", "attempt-two").Scan(&generation); err != nil || generation != 2 {
		t.Fatalf("successor could not open a new bounded window: %d %v", generation, err)
	}
	gateway.Claim.AttemptID = "attempt-two"
	identical, _, err := collectAndProcessStory(t.Context(), gateway, writer, reader, source, job, generation)
	if err != nil || len(identical.Allowed) != 2 {
		t.Fatalf("identical native revision did not replay: %+v %v", identical, err)
	}
	var before int
	if err := reader.QueryRowContext(t.Context(), "SELECT count(*) FROM public._raw_gitlab_api_issues").Scan(&before); err != nil {
		t.Fatal(err)
	}
	changed = true
	if _, _, err := collectAndProcessStory(t.Context(), gateway, writer, reader, source, job, generation); !errors.Is(err, collection.ErrIncomplete) {
		t.Fatalf("conflicting bytes at the same revision entered staging: %v", err)
	}
	var after, manifests int
	if err := reader.QueryRowContext(t.Context(), "SELECT count(*) FROM public._raw_gitlab_api_issues").Scan(&after); err != nil || before != after {
		t.Fatalf("conflict changed pinned SQL rows: before=%d after=%d err=%v", before, after, err)
	}
	if err := reader.QueryRowContext(t.Context(), "SELECT count(*) FROM devlake_meta.collection_batch_manifests").Scan(&manifests); err != nil || manifests != 1 {
		t.Fatalf("conflict changed sealed SQL history: manifests=%d err=%v", manifests, err)
	}
	cursor, err = collection.ReadSourceCheckpoint(t.Context(), restarted, source)
	if err != nil || cursor == nil || *cursor != "attempt-one" || collection.ReadSealedBatch(t.Context(), reader, batch) != nil {
		t.Fatalf("conflict changed prior receipt: %v %v", cursor, err)
	}
}

func TestPostgresStoryNativeConversion(t *testing.T) {
	if os.Getenv("DEVLAKE_S03_WRITER_DSN") == "" {
		t.Skip("requires disposable migrated PostgreSQL")
	}
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	writer, err := sql.Open("pgx", os.Getenv("DEVLAKE_S03_WRITER_DSN"))
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	for _, fixture := range []struct{ tool, payload string }{
		{"github", `{"id":101,"number":3,"title":"Selected story","state":"closed","created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-02T00:00:00Z"}`},
		{"gitlab", `{"id":201,"iid":4,"project_id":42,"title":"Selected story","state":"closed","author":{"id":12,"username":"reviewer"},"created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-02T00:00:00Z"}`},
	} {
		t.Run(fixture.tool, func(t *testing.T) {
			source := collection.Source{Tool: fixture.tool, TenantID: "tenant-one", ProjectID: "project-one", CellID: "fixture-cell",
				ConnectionID: "story-" + fixture.tool, BindingID: "binding-" + fixture.tool, BindingGeneration: 1, BindingRevision: 1,
				GrantID: "grant-one", Consumer: "registered-worker", Scope: "42"}
			key := collection.NativeKey{Tool: source.Tool, TenantID: source.TenantID, ProjectID: source.ProjectID,
				CellID: source.CellID, ConnectionID: source.ConnectionID, Scope: source.Scope, Kind: "story_issue", NativeID: "101"}
			if fixture.tool == "gitlab" {
				key.NativeID = "201"
			}
			records := []collection.NativeRecord{{Key: key, Revision: "2026-10-02T00:00:00Z", Payload: []byte(fixture.payload)}}
			_, _, err := stageAndProcessNativeRows(t.Context(), writer, source, 1, &postgresNativeAuthority{}, records,
				func(ctx context.Context, tx *sql.Tx, nativeID uint64, origins map[collection.NativeKey]common.RawDataOrigin) error {
					if err := invokeNativeTasksMode(ctx, tx, source, nativeID, true); err != nil {
						t.Logf("pinned %s conversion refused: %v", source.Tool, err)
						return err
					}
					origin := origins[key]
					var count int
					if err := tx.QueryRowContext(ctx, `SELECT count(*) FROM public.issues WHERE _raw_data_table = $1 AND _raw_data_params = $2 AND _raw_data_id = $3`,
						origin.RawDataTable, origin.RawDataParams, origin.RawDataId).Scan(&count); err != nil || count != 1 {
						t.Errorf("pinned issue conversion lost staged origin: count=%d err=%v", count, err)
						return collection.ErrIncomplete
					}
					return nil
				})
			if err != nil {
				t.Fatalf("pinned story conversion: %v", err)
			}
		})
	}
}

func TestPostgresStorySourceIsolation(t *testing.T) {
	if os.Getenv("DEVLAKE_S03_WRITER_DSN") == "" || os.Getenv("DEVLAKE_S03_READER_DSN") == "" {
		t.Skip("requires disposable migrated PostgreSQL")
	}
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	t.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	writer, err := sql.Open("pgx", os.Getenv("DEVLAKE_S03_WRITER_DSN"))
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	reader, err := sql.Open("pgx", os.Getenv("DEVLAKE_S03_READER_DSN"))
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	base := collection.Source{Tool: "github", TenantID: "tenant-one", ProjectID: "project-one", CellID: "fixture-cell",
		ConnectionID: "installation-a", BindingID: "binding-a", BindingGeneration: 1, BindingRevision: 1,
		GrantID: "grant-a", Consumer: "registered-worker", Scope: "42"}
	other := base
	other.ConnectionID, other.BindingID, other.GrantID, other.Scope = "installation-b", "binding-b", "grant-b", "43"
	authority := &postgresNativeAuthority{}
	for _, selected := range []struct {
		source collection.Source
		title  string
	}{
		{base, "Selected A"}, {other, "Selected B"},
	} {
		payload := []byte(`[{"id":101,"number":3,"title":"` + selected.title + `","state":"closed","created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-02T00:00:00Z"}]`)
		decoded, err := sourceapi.DecodePage("github", "story_issue", selected.source.Scope, payload, 100, false)
		if err != nil || len(decoded) != 1 {
			t.Fatalf("selected provider issue rejected: %v", err)
		}
		key := collection.NativeKey{Tool: "github", TenantID: selected.source.TenantID, ProjectID: selected.source.ProjectID,
			CellID: selected.source.CellID, ConnectionID: selected.source.ConnectionID, Scope: selected.source.Scope,
			Kind: "story_issue", NativeID: "101"}
		records := []collection.NativeRecord{{Key: key, Revision: decoded[0].Revision, Payload: decoded[0].Raw}}
		_, _, err = stageAndProcessNativeRows(t.Context(), writer, selected.source, 1, authority, records,
			func(ctx context.Context, tx *sql.Tx, nativeID uint64, origins map[collection.NativeKey]common.RawDataOrigin) error {
				if err := invokeNativeTasksMode(ctx, tx, selected.source, nativeID, true); err != nil {
					return err
				}
				origin := origins[key]
				var raw []byte
				if err := tx.QueryRowContext(ctx, `SELECT data FROM public._raw_github_api_issues WHERE id = $1 AND params = $2`,
					origin.RawDataId, origin.RawDataParams).Scan(&raw); err != nil || string(raw) != string(decoded[0].Raw) {
					return collection.ErrIncomplete
				}
				var count int
				if err := tx.QueryRowContext(ctx, `SELECT count(*) FROM public.issues WHERE _raw_data_table = $1 AND _raw_data_params = $2 AND _raw_data_id = $3`,
					origin.RawDataTable, origin.RawDataParams, origin.RawDataId).Scan(&count); err != nil || count != 1 {
					return collection.ErrIncomplete
				}
				return nil
			})
		if err != nil {
			t.Fatalf("selected issue conversion failed for %s: %v", selected.title, err)
		}
	}
	var count int
	if err := reader.QueryRowContext(t.Context(), `SELECT count(*) FROM public.issues WHERE _raw_data_table = '_raw_github_api_issues'`).Scan(&count); err != nil || count != 2 {
		t.Fatalf("colliding source origins joined or disappeared: count=%d err=%v", count, err)
	}
	foreign := collection.NativeRecord{Key: collection.NativeKey{Tool: base.Tool, TenantID: base.TenantID, ProjectID: "project-b",
		CellID: base.CellID, ConnectionID: base.ConnectionID, Scope: base.Scope, Kind: "story_issue", NativeID: "101"},
		Revision: "2026-10-02T00:00:00Z", Payload: []byte(`{"id":101}`)}
	if _, _, err := stageAndProcessNativeRows(t.Context(), writer, base, 1, authority, []collection.NativeRecord{foreign}, nil); err == nil {
		t.Fatal("foreign project entered pinned story staging")
	}
	authority.revoked = true
	foreign.Key.ProjectID = base.ProjectID
	if _, _, err := stageAndProcessNativeRows(t.Context(), writer, base, 1, authority, []collection.NativeRecord{foreign}, nil); err == nil {
		t.Fatal("revoked source entered pinned story staging")
	}
	if err := reader.QueryRowContext(t.Context(), `SELECT count(*) FROM public.issues WHERE _raw_data_table = '_raw_github_api_issues'`).Scan(&count); err != nil || count != 2 {
		t.Fatalf("denied source changed SQL history: count=%d err=%v", count, err)
	}
}
