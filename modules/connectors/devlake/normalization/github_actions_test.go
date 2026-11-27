package normalization

import (
	"context"
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/apache/devlake/core/models/common"
	"github.com/apache/devlake/core/models/domainlayer/devops"
	"github.com/apache/devlake/core/plugin"
	"github.com/apache/devlake/helpers/pluginhelper/api"
	githubimpl "github.com/apache/devlake/plugins/github/impl"
	githubmodels "github.com/apache/devlake/plugins/github/models"
	github "github.com/apache/devlake/plugins/github/tasks"
	"github.com/stretchr/testify/require"
)

func TestGithubActionsNativeRunJobConversion(t *testing.T) {
	if os.Getenv("DEVLAKE_TEST_PG_SOCKET") == "" {
		t.Skip("requires existing isolated PostgreSQL test target")
	}
	require.NoError(t, plugin.RegisterPlugin("github", githubimpl.Github{}))
	admin := connect(t, "postgres", "devlake_test_admin")
	cellAdmin, cellDB := cell(t, admin, "actions_cell")
	require.NoError(t, cellAdmin.AutoMigrate(&githubmodels.GithubRepo{}, &githubmodels.GithubRun{}, &githubmodels.GithubJob{}))
	for _, table := range []string{"_raw_github_api_runs", "_raw_github_api_jobs"} {
		require.NoError(t, cellAdmin.Table(table).AutoMigrate(&api.RawData{}))
	}
	require.NoError(t, cellAdmin.Exec("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO actions_cell_runtime").Error)
	require.NoError(t, cellAdmin.Exec("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO actions_cell_runtime").Error)
	require.NoError(t, cellAdmin.Create(&githubmodels.GithubRepo{Scope: common.Scope{ConnectionId: 1}, GithubId: 42,
		Name: "build", FullName: "example/build", HTMLUrl: "https://github.com/example/build"}).Error)
	params := `{"ConnectionId":1,"Name":"42"}`
	fixtures := []struct {
		id, job            int
		status, conclusion string
		wantStatus         string
		wantResult         string
		started            string
	}{
		{91, 301, "COMPLETED", "SUCCESS", "DONE", "SUCCESS", "2026-10-01T00:00:01Z"},
		{92, 302, "COMPLETED", "FAILURE", "DONE", "FAILURE", "2026-10-01T00:00:01Z"},
		{93, 303, "COMPLETED", "CANCELLED", "DONE", "FAILURE", "2026-10-01T00:00:01Z"},
		{94, 304, "COMPLETED", "SKIPPED", "DONE", "", ""},
		{95, 305, "IN_PROGRESS", "", "IN_PROGRESS", "", "2026-10-01T00:00:01Z"},
	}
	for _, fixture := range fixtures {
		conclusion, started := "null", "null"
		if fixture.conclusion != "" {
			conclusion = fmt.Sprintf("%q", fixture.conclusion)
		}
		if fixture.started != "" {
			started = fmt.Sprintf("%q", fixture.started)
		}
		run := fmt.Sprintf(`{"id":%d,"name":"CI","status":%q,"conclusion":%s,"head_sha":"abc",`+
			`"head_branch":"main","created_at":"2026-10-01T00:00:00Z","run_started_at":%s,`+
			`"updated_at":null,"run_attempt":1,"url":"https://api.github.com/repos/example/build/actions/runs/%d"}`,
			fixture.id, fixture.status, conclusion, started, fixture.id)
		job := fmt.Sprintf(`{"id":%d,"run_id":%d,"name":"unit","status":%q,"conclusion":%s,`+
			`"started_at":%s,"completed_at":null}`, fixture.job, fixture.id, fixture.status, conclusion, started)
		for _, entry := range []struct{ table, value string }{{"_raw_github_api_runs", run}, {"_raw_github_api_jobs", job}} {
			require.NoError(t, cellAdmin.Table(entry.table).Create(&api.RawData{Params: params, Data: []byte(entry.value),
				Input: []byte(`{}`), CreatedAt: time.Date(2026, 10, 2, 0, 0, 0, 0, time.UTC)}).Error)
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	require.NoError(t, GithubActions(ctx, resources(t, cellDB.WithContext(ctx)),
		github.GithubOptions{ConnectionId: 1, GithubId: 42, Name: "42"}, enrichment(t), fullSync()))
	for _, fixture := range fixtures {
		pipeline := pipeline(t, cellDB, fmt.Sprintf("github:GithubRun:1:42:%d", fixture.id))
		require.Equal(t, [4]string{fixture.wantStatus, fixture.wantResult, fixture.status, fixture.conclusion},
			[4]string{pipeline.Status, pipeline.Result, pipeline.OriginalStatus, pipeline.OriginalResult})
		require.Equal(t, "_raw_github_api_runs", pipeline.RawDataTable)
		require.Equal(t, params, pipeline.RawDataParams)
		if fixture.started == "" {
			require.Nil(t, pipeline.StartedDate)
		} else {
			require.NotNil(t, pipeline.StartedDate)
		}
		var tool githubmodels.GithubJob
		require.NoError(t, cellDB.Where("connection_id = ? AND repo_id = ? AND id = ?", 1, 42, fixture.job).First(&tool).Error)
		require.Equal(t, fixture.status, tool.Status)
		var task devops.CICDTask
		err := cellDB.Where("id = ?", fmt.Sprintf("github:GithubJob:1:%d:%d", fixture.id, fixture.job)).First(&task).Error
		if fixture.started == "" {
			require.Error(t, err)
		} else {
			require.NoError(t, err)
			require.Equal(t, pipeline.Id, task.PipelineId)
			require.Equal(t, "_raw_github_api_jobs", task.RawDataTable)
			require.Equal(t, fixture.wantStatus, task.Status)
		}
	}
}
