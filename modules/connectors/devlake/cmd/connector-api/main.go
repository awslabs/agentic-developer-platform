package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"

	lakeerrors "github.com/apache/devlake/core/errors"
	"github.com/apache/devlake/core/plugin"
	githubapi "github.com/apache/devlake/plugins/github/api"
	github "github.com/apache/devlake/plugins/github/models"
	jiraapi "github.com/apache/devlake/plugins/jira/api"
	jira "github.com/apache/devlake/plugins/jira/models"
)

type discoveryItem struct {
	Kind           string `json:"kind"`
	Namespace      string `json:"namespace"`
	NativeID       string `json:"native_id"`
	Name           string `json:"name"`
	FullName       string `json:"full_name,omitempty"`
	SourceRevision string `json:"source_revision"`
	ObservedAt     string `json:"observed_at"`
	Provenance     string `json:"provenance"`
}

type discoveryPage struct {
	ContractVersion int             `json:"contract_version"`
	Items           []discoveryItem `json:"items"`
	NextCursor      string          `json:"next_cursor,omitempty"`
	Coverage        string          `json:"coverage"`
	Reason          string          `json:"reason,omitempty"`
}

var errUnsupportedCapability = errors.New("unsupported_capability")
var errInvalidPage = errors.New("invalid_page")
var errSourceUnavailable = errors.New("source_unavailable")
var errFeatureDisabled = errors.New("feature_disabled")

type checkedReadClient struct {
	plugin.ApiClient
}

func (client checkedReadClient) Get(path string, query url.Values, headers http.Header) (*http.Response, lakeerrors.Error) {
	response, err := client.ApiClient.Get(path, query, headers)
	if err != nil {
		return nil, err
	}
	if response == nil {
		return nil, lakeerrors.Convert(errSourceUnavailable)
	}
	if response.StatusCode < http.StatusOK || response.StatusCode >= http.StatusMultipleChoices {
		if response.Body != nil {
			_ = response.Body.Close()
		}
		return nil, lakeerrors.Convert(errSourceUnavailable)
	}
	return response, nil
}

func providerPage(client plugin.ApiClient, provider string, installation bool, namespace string, cursor string, limit int, observedAt time.Time) (discoveryPage, error) {
	if os.Getenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED") != "true" {
		return discoveryPage{}, errFeatureDisabled
	}
	if limit < 1 || limit > 100 {
		return discoveryPage{}, errInvalidPage
	}
	if provider != "github" && provider != "jira" {
		return expandedProviderPage(client, provider, installation, namespace, cursor, limit, observedAt)
	}
	if provider == "jira" && (installation || namespace == "") {
		return discoveryPage{}, errUnsupportedCapability
	}
	position, err := pagePosition(cursor, provider, limit)
	if err != nil {
		return discoveryPage{}, err
	}
	client = checkedReadClient{ApiClient: client}
	result := discoveryPage{ContractVersion: 1, Items: []discoveryItem{}, Coverage: "complete"}
	observed := observedAt.UTC().Format(time.RFC3339Nano)
	nextPosition := -1
	switch provider {
	case "github":
		children, next, err := githubapi.ADPListRemoteScopes(client, installation, namespace, githubapi.GithubRemotePagination{Page: position, PerPage: limit})
		if err != nil || len(children) > limit {
			return discoveryPage{}, errSourceUnavailable
		}
		for _, child := range children {
			itemNamespace := namespace
			kind := "repository"
			if child.ParentId == nil {
				kind = "namespace"
				itemNamespace = child.Id
			} else {
				itemNamespace = *child.ParentId
			}
			if child.Id == "" || itemNamespace == "" || child.Name == "" || (namespace != "" && itemNamespace != namespace) {
				return discoveryPage{}, errSourceUnavailable
			}
			result.Items = append(result.Items, observedItem(kind, itemNamespace, child.Id, child.Name, observed))
		}
		if next != nil {
			nextPosition = next.Page
		}
	case "jira":
		children, next, err := jiraapi.ADPListRemoteScopes(client, jiraapi.JiraRemotePagination{StartAt: position, MaxResults: limit})
		if err != nil || len(children) > limit {
			return discoveryPage{}, errSourceUnavailable
		}
		for _, child := range children {
			if child.Id == "" || child.Name == "" {
				return discoveryPage{}, errSourceUnavailable
			}
			result.Items = append(result.Items, observedItem("tracker", namespace, child.Id, child.Name, observed))
		}
		if next != nil {
			nextPosition = next.StartAt
		}
	}
	if nextPosition != -1 {
		if nextPosition <= position {
			return discoveryPage{}, errSourceUnavailable
		}
		result.NextCursor = fmt.Sprintf("v1:%s:%d:%d", provider, limit, nextPosition)
		result.Coverage = "partial"
	}
	return result, nil
}

func pagePosition(cursor, provider string, limit int) (int, error) {
	first := 1
	if provider == "jira" {
		first = 0
	}
	if cursor == "" {
		return first, nil
	}
	value, valid := strings.CutPrefix(cursor, fmt.Sprintf("v1:%s:%d:", provider, limit))
	if !valid {
		return 0, errInvalidPage
	}
	position, err := strconv.Atoi(value)
	if err != nil || position < first {
		return 0, errInvalidPage
	}
	return position, nil
}

func observedItem(kind, namespace, nativeID, name, observed string) discoveryItem {
	digest := sha256.Sum256([]byte(kind + "\x00" + namespace + "\x00" + nativeID + "\x00" + name))
	return discoveryItem{
		Kind: kind, Namespace: namespace, NativeID: nativeID, Name: name,
		SourceRevision: "observation-sha256:" + hex.EncodeToString(digest[:]),
		ObservedAt:     observed, Provenance: "observation_only",
	}
}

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
		"linked_provider_functions": []string{fmt.Sprintf("%T", githubapi.RemoteScopes), fmt.Sprintf("%T", jiraapi.RemoteScopes), fmt.Sprintf("%T", providerPage)},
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
