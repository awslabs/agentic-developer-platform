// Run inside the pinned DevLake backend; see the collection contract handoff.
// This prints DDL only. It never connects to a database or runs AutoMigrate.
package main

import (
	"fmt"
	"strings"

	"github.com/apache/devlake/core/models"
	"github.com/apache/devlake/core/models/domainlayer/code"
	"github.com/apache/devlake/core/models/domainlayer/codequality"
	"github.com/apache/devlake/core/models/domainlayer/devops"
	"github.com/apache/devlake/core/models/domainlayer/ticket"
	"github.com/apache/devlake/helpers/pluginhelper/api"
	argocd "github.com/apache/devlake/plugins/argocd/models"
	github "github.com/apache/devlake/plugins/github/models"
	gitlab "github.com/apache/devlake/plugins/gitlab/models"
	jenkins "github.com/apache/devlake/plugins/jenkins/models"
	jira "github.com/apache/devlake/plugins/jira/models"
	linear "github.com/apache/devlake/plugins/linear/models"
	pagerduty "github.com/apache/devlake/plugins/pagerduty/models"
	slack "github.com/apache/devlake/plugins/slack/models"
	sonarqube "github.com/apache/devlake/plugins/sonarqube/models"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
)

func main() {
	db, err := gorm.Open(postgres.New(postgres.Config{DSN: "host=unused"}), &gorm.Config{DisableAutomaticPing: true, DryRun: true})
	if err != nil {
		panic(err)
	}
	models := []struct {
		name  string
		model interface{}
	}{
		{"_raw_github_scopes", &api.RawData{}},
		{"_raw_jira_scopes", &api.RawData{}},
		{"_raw_github_api_issues", &api.RawData{}},
		{"_raw_github_api_pull_requests", &api.RawData{}},
		{"_raw_github_api_events", &api.RawData{}},
		{"_raw_github_api_pull_request_reviews", &api.RawData{}},
		{"_raw_gitlab_api_issues", &api.RawData{}},
		{"_raw_gitlab_api_issue_state_events", &api.RawData{}},
		{"_raw_gitlab_api_merge_requests", &api.RawData{}},
		{"_raw_gitlab_api_merge_request_notes", &api.RawData{}},
		{"_raw_github_api_runs", &api.RawData{}},
		{"_raw_github_api_jobs", &api.RawData{}},
		{"_raw_jira_api_boards", &api.RawData{}},
		{"_raw_jira_api_issues", &api.RawData{}},
		{"_raw_slack_channel", &api.RawData{}},
		{"_raw_slack_channel_message", &api.RawData{}},
		{"_raw_sonarqube_api_projects", &api.RawData{}},
		{"_raw_sonarqube_api_issues", &api.RawData{}},
		{"_raw_jenkins_api_jobs", &api.RawData{}},
		{"_raw_jenkins_api_builds", &api.RawData{}},
		{"_raw_argocd_api_applications", &api.RawData{}},
		{"_raw_argocd_api_sync_operations", &api.RawData{}},
		{"_raw_gitlab_api_pipeline_details", &api.RawData{}},
		{"_raw_pagerduty_services", &api.RawData{}},
		{"_raw_pagerduty_incidents", &api.RawData{}},
		{"_raw_linear_teams", &api.RawData{}},
		{"_raw_linear_issues", &api.RawData{}},
		{"_tool_github_repos", &github.GithubRepo{}},
		{"_tool_jira_boards", &jira.JiraBoard{}},
		{"_tool_github_issues", &github.GithubIssue{}},
		{"_tool_github_pull_requests", &github.GithubPullRequest{}},
		{"_tool_github_issue_events", &github.GithubIssueEvent{}},
		{"_tool_github_pull_request_reviews", &github.GithubPrReview{}},
		{"_tool_github_repo_accounts", &github.GithubRepoAccount{}},
		{"_tool_github_accounts", &github.GithubAccount{}},
		{"_tool_github_issue_labels", &github.GithubIssueLabel{}},
		{"_tool_github_issue_assignees", &github.GithubIssueAssignee{}},
		{"_tool_github_issue_field_values", &github.GithubIssueFieldValue{}},
		{"_tool_github_pull_request_labels", &github.GithubPrLabel{}},
		{"_tool_github_reviewers", &github.GithubReviewer{}},
		{"_tool_gitlab_issues", &gitlab.GitlabIssue{}},
		{"_tool_gitlab_issue_labels", &gitlab.GitlabIssueLabel{}},
		{"_tool_gitlab_issue_assignees", &gitlab.GitlabIssueAssignee{}},
		{"_tool_gitlab_accounts", &gitlab.GitlabAccount{}},
		{"_tool_gitlab_merge_requests", &gitlab.GitlabMergeRequest{}},
		{"_tool_gitlab_mr_labels", &gitlab.GitlabMrLabel{}},
		{"_tool_gitlab_reviewers", &gitlab.GitlabReviewer{}},
		{"_tool_gitlab_assignees", &gitlab.GitlabAssignee{}},
		{"_tool_gitlab_mr_notes", &gitlab.GitlabMrNote{}},
		{"_tool_gitlab_mr_comments", &gitlab.GitlabMrComment{}},
		{"_tool_github_runs", &github.GithubRun{}},
		{"_tool_github_jobs", &github.GithubJob{}},
		{"_tool_jira_issues", &jira.JiraIssue{}},
		{"_tool_slack_channels", &slack.SlackChannel{}},
		{"_tool_slack_channel_messages", &slack.SlackChannelMessage{}},
		{"_tool_sonarqube_projects", &sonarqube.SonarqubeProject{}},
		{"_tool_sonarqube_issues", &sonarqube.SonarqubeIssue{}},
		{"_tool_sonarqube_issue_code_blocks", &sonarqube.SonarqubeIssueCodeBlock{}},
		{"_tool_sonarqube_issue_impacts", &sonarqube.SonarqubeIssueImpact{}},
		{"_tool_jenkins_builds", &jenkins.JenkinsBuild{}},
		{"_tool_jenkins_build_commits", &jenkins.JenkinsBuildCommit{}},
		{"_tool_argocd_applications", &argocd.ArgocdApplication{}},
		{"_tool_argocd_sync_operations", &argocd.ArgocdSyncOperation{}},
		{"_tool_argocd_revision_images", &argocd.ArgocdRevisionImage{}},
		{"_tool_gitlab_pipelines", &gitlab.GitlabPipeline{}},
		{"_devlake_subtask_states", &models.SubtaskState{}},
		{"_tool_pagerduty_services", &pagerduty.Service{}},
		{"_tool_pagerduty_incidents", &pagerduty.Incident{}},
		{"_tool_pagerduty_assignments", &pagerduty.Assignment{}},
		{"_tool_pagerduty_users", &pagerduty.User{}},
		{"_tool_linear_teams", &linear.LinearTeam{}},
		{"_tool_linear_issues", &linear.LinearIssue{}},
		{"_tool_linear_issue_labels", &linear.LinearIssueLabel{}},
		{"_tool_linear_accounts", &linear.LinearAccount{}},
		{"repos", &code.Repo{}},
		{"boards", &ticket.Board{}},
		{"issues", &ticket.Issue{}},
		{"pull_requests", &code.PullRequest{}},
		{"pull_request_comments", &code.PullRequestComment{}},
		{"pull_request_assignees", &code.PullRequestAssignee{}},
		{"pull_request_reviewers", &code.PullRequestReviewer{}},
		{"pull_request_labels", &code.PullRequestLabel{}},
		{"cq_projects", &codequality.CqProject{}},
		{"cq_issues", &codequality.CqIssue{}},
		{"cicd_pipelines", &devops.CICDPipeline{}},
		{"cicd_pipeline_commits", &devops.CiCDPipelineCommit{}},
		{"cicd_tasks", &devops.CICDTask{}},
		{"cicd_scopes", &devops.CicdScope{}},
		{"cicd_deployments", &devops.CICDDeployment{}},
		{"cicd_deployment_commits", &devops.CicdDeploymentCommit{}},
		{"board_issues", &ticket.BoardIssue{}},
		{"issue_labels", &ticket.IssueLabel{}},
		{"issue_assignees", &ticket.IssueAssignee{}},
	}
	fmt.Println("-- BEGIN PINNED DEVLAKE MODELS (generated by schema-models/main.go)")
	for _, model := range models {
		stmt := &gorm.Statement{DB: db}
		if err := stmt.Parse(model.model); err != nil {
			panic(err)
		}
		columns := []string{}
		for _, name := range stmt.Schema.DBNames {
			field := stmt.Schema.FieldsByDBName[name]
			columns = append(columns, fmt.Sprintf("    %q %s", name, db.Migrator().FullDataTypeOf(field).SQL))
		}
		keys := []string{}
		for _, field := range stmt.Schema.PrimaryFields {
			keys = append(keys, fmt.Sprintf("%q", field.DBName))
		}
		columns = append(columns, "    PRIMARY KEY ("+strings.Join(keys, ", ")+")")
		fmt.Printf("CREATE TABLE IF NOT EXISTS public.%s (\n%s\n);\n\n", model.name, strings.Join(columns, ",\n"))
	}
	fmt.Println("-- END PINNED DEVLAKE MODELS")
}
