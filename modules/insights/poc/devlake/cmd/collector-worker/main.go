package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"

	"github.com/apache/devlake/helpers/pluginhelper/api"
	github "github.com/apache/devlake/plugins/github/models"
	githubtasks "github.com/apache/devlake/plugins/github/tasks"
	jira "github.com/apache/devlake/plugins/jira/models"
	jiratasks "github.com/apache/devlake/plugins/jira/tasks"
)

func main() {
	verifyPackage := flag.Bool("verify-package", false, "print linked source package inventory")
	flag.Parse()
	if !*verifyPackage {
		fmt.Fprintln(os.Stderr, "worker requires an authorized collection job; collection runtime is owned by S03")
		os.Exit(2)
	}
	inventory := map[string]interface{}{
		"github_model":      github.GithubRepo{}.TableName(),
		"jira_model":        jira.JiraBoard{}.TableName(),
		"raw_collector":     fmt.Sprintf("%T", api.ApiCollector{}),
		"linked_extractors": []string{fmt.Sprintf("%T", githubtasks.ExtractApiIssues), fmt.Sprintf("%T", jiratasks.ExtractIssues)},
	}
	if err := json.NewEncoder(os.Stdout).Encode(inventory); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
