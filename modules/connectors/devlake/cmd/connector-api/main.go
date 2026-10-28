package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"

	githubapi "github.com/apache/devlake/plugins/github/api"
	github "github.com/apache/devlake/plugins/github/models"
	jiraapi "github.com/apache/devlake/plugins/jira/api"
	jira "github.com/apache/devlake/plugins/jira/models"
)

func handler(response http.ResponseWriter, request *http.Request) {
	if request.URL.Path != "/healthz" || request.Method != http.MethodGet {
		http.NotFound(response, request)
		return
	}
	response.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(response).Encode(map[string]interface{}{
		"status":                    "packaged",
		"github_model":              github.GithubRepo{}.TableName(),
		"jira_model":                jira.JiraBoard{}.TableName(),
		"linked_provider_functions": []string{fmt.Sprintf("%T", githubapi.RemoteScopes), fmt.Sprintf("%T", jiraapi.RemoteScopes)},
	})
}

func main() {
	address := os.Getenv("CONNECTOR_API_LISTEN")
	if address == "" {
		address = "127.0.0.1:8080"
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", handler)
	log.Fatal(http.ListenAndServe(address, mux))
}
