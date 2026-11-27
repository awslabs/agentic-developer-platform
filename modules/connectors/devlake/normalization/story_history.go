package normalization

import (
	"context"
	"fmt"

	corecontext "github.com/apache/devlake/core/context"
	"github.com/apache/devlake/core/errors"
	"github.com/apache/devlake/core/models"
	"github.com/apache/devlake/core/plugin"
	"github.com/apache/devlake/helpers/pluginhelper/api"
	implcontext "github.com/apache/devlake/impls/context"
	githubmodels "github.com/apache/devlake/plugins/github/models"
	github "github.com/apache/devlake/plugins/github/tasks"
	gitlabmodels "github.com/apache/devlake/plugins/gitlab/models"
	gitlab "github.com/apache/devlake/plugins/gitlab/tasks"
)

type storyTask struct {
	meta *plugin.SubTaskMeta
	run  func(plugin.SubTaskContext) errors.Error
}

func runStoryTasks(ctx context.Context, res corecontext.BasicRes, provider string, data any, policy models.SyncPolicy, steps []storyTask) error {
	for _, step := range steps {
		if err := ctx.Err(); err != nil {
			return err
		}
		task := implcontext.NewStandaloneSubTaskContext(ctx, res, step.meta.Name, data, provider, &policy)
		if err := step.run(task); err != nil {
			return err
		}
	}
	return nil
}

func GithubStoryHistory(ctx context.Context, res corecontext.BasicRes, options github.GithubOptions, enrich *api.RegexEnricher, policy models.SyncPolicy) error {
	if err := ready(ctx, res, "github", enrich); err != nil {
		return err
	}
	if options.ConnectionId == 0 || options.GithubId < 1 || options.Name == "" {
		return fmt.Errorf("a GitHub connection and selected repository are required")
	}
	if options.ScopeConfig == nil {
		options.ScopeConfig = &githubmodels.GithubScopeConfig{}
	}
	for _, table := range []string{
		"_raw_" + github.RAW_ISSUE_TABLE, "_raw_" + github.RAW_EVENTS_TABLE,
		"_raw_" + github.RAW_PULL_REQUEST_TABLE, "_raw_" + github.RAW_PR_REVIEW_TABLE,
		"_tool_github_issues", "_tool_github_issue_events", "_tool_github_pull_requests", "_tool_github_pull_request_reviews", "issues", "pull_requests",
		"_tool_github_repo_accounts", "_tool_github_accounts", "_tool_github_issue_labels", "_tool_github_issue_assignees",
		"_tool_github_issue_field_values", "_tool_github_pull_request_labels", "_tool_github_reviewers", "board_issues", "pull_request_comments",
	} {
		if !res.GetDal().HasTable(table) {
			return fmt.Errorf("GitHub story history table is not provisioned: %s", table)
		}
	}
	data := &github.GithubTaskData{Options: &options, RegexEnricher: enrich}
	return runStoryTasks(ctx, res, "github", data, policy, []storyTask{
		{&github.ExtractApiIssuesMeta, github.ExtractApiIssues},
		{&github.ConvertIssuesMeta, github.ConvertIssues},
		{&github.ExtractApiEventsMeta, github.ExtractApiEvents},
		{&github.ExtractApiPullRequestsMeta, github.ExtractApiPullRequests},
		{&github.ConvertPullRequestsMeta, github.ConvertPullRequests},
		{&github.ExtractApiPullRequestReviewsMeta, github.ExtractApiPullRequestReviews},
		{&github.ConvertPullRequestReviewsMeta, github.ConvertPullRequestReviews},
	})
}

func GitLabStoryHistory(ctx context.Context, res corecontext.BasicRes, options gitlab.GitlabOptions, enrich *api.RegexEnricher, policy models.SyncPolicy) error {
	if err := ready(ctx, res, "gitlab", enrich); err != nil {
		return err
	}
	if options.ConnectionId == 0 || options.ProjectId < 1 {
		return fmt.Errorf("a GitLab connection and selected project are required")
	}
	if options.ScopeConfig == nil {
		options.ScopeConfig = &gitlabmodels.GitlabScopeConfig{}
	}
	for _, table := range []string{
		"_raw_" + gitlab.RAW_ISSUE_TABLE, "_raw_" + gitlab.RAW_MERGE_REQUEST_TABLE,
		"_raw_" + gitlab.RAW_MERGE_REQUEST_NOTES_TABLE, "_tool_gitlab_issues",
		"_tool_gitlab_merge_requests", "_tool_gitlab_mr_notes", "issues", "pull_requests",
	} {
		if !res.GetDal().HasTable(table) {
			return fmt.Errorf("GitLab story history table is not provisioned: %s", table)
		}
	}
	data := &gitlab.GitlabTaskData{Options: &options, RegexEnricher: enrich}
	return runStoryTasks(ctx, res, "gitlab", data, policy, []storyTask{
		{&gitlab.ExtractApiIssuesMeta, gitlab.ExtractApiIssues},
		{&gitlab.ConvertIssuesMeta, gitlab.ConvertIssues},
		{&gitlab.ExtractApiMergeRequestsMeta, gitlab.ExtractApiMergeRequests},
		{&gitlab.ConvertApiMergeRequestsMeta, gitlab.ConvertApiMergeRequests},
		{&gitlab.ExtractApiMrNotesMeta, gitlab.ExtractApiMergeRequestsNotes},
		{&gitlab.ConvertMrCommentMeta, gitlab.ConvertMergeRequestNote},
	})
}
