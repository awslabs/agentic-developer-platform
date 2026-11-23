package normalization

import (
	"context"
	"fmt"
	"io"
	"os"
	"testing"
	"time"

	"github.com/apache/devlake/core/models/common"
	"github.com/apache/devlake/core/models/domainlayer/code"
	"github.com/apache/devlake/core/plugin"
	"github.com/apache/devlake/helpers/pluginhelper/api"
	implcontext "github.com/apache/devlake/impls/context"
	"github.com/apache/devlake/impls/logruslog"
	githubimpl "github.com/apache/devlake/plugins/github/impl"
	githubmodels "github.com/apache/devlake/plugins/github/models"
	github "github.com/apache/devlake/plugins/github/tasks"
	gitlabimpl "github.com/apache/devlake/plugins/gitlab/impl"
	gitlab "github.com/apache/devlake/plugins/gitlab/tasks"
	"github.com/sirupsen/logrus"
	"github.com/spf13/viper"
	"github.com/stretchr/testify/require"
)

func TestGithubStoryReviewsStayWithinSelectedConnection(test *testing.T) {
	require.NotEmpty(test, os.Getenv("DEVLAKE_TEST_PG_SOCKET"), "requires the disposable PostgreSQL normalization harness")
	require.NoError(test, plugin.RegisterPlugin("github", githubimpl.Github{}))
	admin := connect(test, "postgres", "devlake_test_admin")
	cellAdmin, cellDB := cell(test, admin, "story_review_cell")
	require.NoError(test, cellAdmin.AutoMigrate(&githubmodels.GithubPullRequest{}, &githubmodels.GithubPrReview{}, &code.PullRequestComment{}))
	require.NoError(test, cellAdmin.Table("_raw_github_api_pull_request_reviews").AutoMigrate(&api.RawData{}))
	require.NoError(test, cellAdmin.Exec("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO story_review_cell_runtime").Error)
	require.NoError(test, cellAdmin.Exec("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO story_review_cell_runtime").Error)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	res := resources(test, cellDB.WithContext(ctx))
	expected := make([][]string, 0, 2)
	for _, connection := range []uint64{1, 2} {
		params := fmt.Sprintf(`{"ConnectionId":%d,"Name":"42"}`, connection)
		reviewID := 400 + int(connection)
		body := fmt.Sprintf("review from connection %d", connection)
		require.NoError(test, cellAdmin.Create(&githubmodels.GithubPullRequest{ConnectionId: connection, GithubId: 201, RepoId: 42}).Error)
		review := githubmodels.GithubPrReview{
			ConnectionId: connection, GithubId: reviewID, PullRequestId: 201, Body: body,
			NoPKModel: common.NoPKModel{RawDataOrigin: common.RawDataOrigin{
				RawDataParams: params, RawDataTable: "_raw_github_api_pull_request_reviews", RawDataId: uint64(reviewID),
			}},
		}
		require.NoError(test, cellAdmin.Create(&review).Error)
		data := &github.GithubTaskData{Options: &github.GithubOptions{ConnectionId: connection, GithubId: 42, Name: "42"}}
		require.NoError(test, runStoryTasks(ctx, res, "github", data, fullSync(), []storyTask{
			{&github.ConvertPullRequestReviewsMeta, github.ConvertPullRequestReviews},
		}))
		expected = append(expected, []string{
			fmt.Sprintf("github:GithubPrReview:%d:%d", connection, reviewID),
			fmt.Sprintf("github:GithubPullRequest:%d:201", connection), body, params,
			"_raw_github_api_pull_request_reviews", fmt.Sprint(reviewID),
		})
		var comments []code.PullRequestComment
		require.NoError(test, cellDB.Order("id").Find(&comments).Error)
		actual := make([][]string, 0, len(comments))
		for _, comment := range comments {
			actual = append(actual, []string{comment.Id, comment.PullRequestId, comment.Body,
				comment.RawDataParams, comment.RawDataTable, fmt.Sprint(comment.RawDataId)})
		}
		require.Equal(test, expected, actual)
	}
	var retained []githubmodels.GithubPrReview
	require.NoError(test, cellDB.Order("connection_id").Find(&retained).Error)
	require.Len(test, retained, 2)
	require.Equal(test, "review from connection 1", retained[0].Body)
	require.Equal(test, `{"ConnectionId":1,"Name":"42"}`, retained[0].RawDataParams)
}

func TestStoryNativeTasksRejectMissingHistoryTables(test *testing.T) {
	require.NoError(test, plugin.RegisterPlugin("github", githubimpl.Github{}))
	require.NoError(test, plugin.RegisterPlugin("gitlab", gitlabimpl.Gitlab{}))
	logging := logrus.New()
	logging.SetOutput(io.Discard)
	logger, err := logruslog.NewDefaultLogger(logging)
	require.NoError(test, err)
	fixture := &selectedDAL{tables: map[string]bool{}}
	res := implcontext.NewDefaultBasicRes(viper.New(), logger, fixture)
	require.ErrorContains(test, GithubStoryHistory(context.Background(), res,
		github.GithubOptions{ConnectionId: 1, GithubId: 42, Name: "42"}, enrichment(test), fullSync()),
		"story history table is not provisioned")
	require.ErrorContains(test, GitLabStoryHistory(context.Background(), res,
		gitlab.GitlabOptions{ConnectionId: 1, ProjectId: 42}, enrichment(test), fullSync()),
		"story history table is not provisioned")
	require.Zero(test, fixture.reads)
	require.Error(test, GithubStoryHistory(context.Background(), res, github.GithubOptions{}, enrichment(test), fullSync()))
	require.Error(test, GitLabStoryHistory(context.Background(), res, gitlab.GitlabOptions{}, enrichment(test), fullSync()))
	require.Zero(test, fixture.reads)
}
