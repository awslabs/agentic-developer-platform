package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/apache/devlake/core/errors"
	"github.com/apache/devlake/core/plugin"
	githubapi "github.com/apache/devlake/plugins/github/api"
	jiraapi "github.com/apache/devlake/plugins/jira/api"
)

type injectedClient struct {
	plugin.ApiClient
	calls   []string
	replies map[string]string
	queries []url.Values
	respond func(string, url.Values) string
}

func (client *injectedClient) Get(path string, query url.Values, _ http.Header) (*http.Response, errors.Error) {
	client.calls = append(client.calls, path)
	client.queries = append(client.queries, query)
	body := client.replies[path]
	if client.respond != nil {
		body = client.respond(path, query)
	}
	return &http.Response{
		StatusCode: http.StatusOK,
		Body:       io.NopCloser(strings.NewReader(body)),
		Request:    &http.Request{URL: &url.URL{Scheme: "https", Host: "provider.example", Path: "/" + path}},
	}, nil
}

func TestBoundedGithubNamespaceTraversal(test *testing.T) {
	for _, limit := range []int{1, 100} {
		test.Run(strconv.Itoa(limit), func(test *testing.T) {
			test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
			organizations := make([]map[string]string, limit+1)
			expected := []string{"self"}
			for index := range organizations {
				name := fmt.Sprintf("team-%d", index)
				organizations[index] = map[string]string{"login": name}
				expected = append(expected, name)
			}
			client := &injectedClient{respond: func(path string, query url.Values) string {
				if path == "user" {
					return `{"login":"self"}`
				}
				if path != "user/orgs" {
					test.Fatalf("unexpected route: %s", path)
				}
				page, _ := strconv.Atoi(query.Get("page"))
				perPage, _ := strconv.Atoi(query.Get("per_page"))
				start := min((page-1)*perPage, len(organizations))
				body, err := json.Marshal(organizations[start:min(start+perPage, len(organizations))])
				if err != nil {
					test.Fatal(err)
				}
				return string(body)
			}}
			var identities []string
			cursor := ""
			complete := false
			for attempt := 0; attempt < len(expected)+2; attempt++ {
				result, err := providerPage(client, "github", false, "", cursor, limit, time.Now())
				if err != nil || len(result.Items) > limit {
					test.Fatalf("namespace cursor %q: %+v, %v", cursor, result, err)
				}
				for _, item := range result.Items {
					identities = append(identities, item.NativeID)
				}
				if result.NextCursor == "" {
					complete = result.Coverage == "complete"
					break
				}
				if result.Coverage != "partial" {
					test.Fatalf("cursor without partial coverage: %+v", result)
				}
				cursor = result.NextCursor
			}
			if !complete || !reflect.DeepEqual(identities, expected) {
				test.Fatalf("namespace coverage: complete=%v, got %v, want %v", complete, identities, expected)
			}
		})
	}
}

func TestBoundedJiraServerCappedPages(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	client := &injectedClient{respond: func(path string, query url.Values) string {
		if path != "agile/1.0/board" {
			test.Fatalf("unexpected route: %s", path)
		}
		offset, _ := strconv.Atoi(query.Get("startAt"))
		return fmt.Sprintf(`{"startAt":%d,"maxResults":1,"isLast":%t,"values":[{"id":%d,"name":"Board %d"}]}`, offset, offset == 2, offset+1, offset+1)
	}}
	var identities []string
	cursor := ""
	complete := false
	for attempt := 0; attempt < 4; attempt++ {
		result, err := providerPage(client, "jira", false, "registered-instance", cursor, 2, time.Now())
		if err != nil || len(result.Items) > 2 {
			test.Fatalf("board cursor %q: %+v, %v", cursor, result, err)
		}
		for _, item := range result.Items {
			identities = append(identities, item.NativeID)
		}
		if result.NextCursor == "" {
			complete = result.Coverage == "complete"
			break
		}
		cursor = result.NextCursor
	}
	var offsets []string
	for _, query := range client.queries {
		offsets = append(offsets, query.Get("startAt"))
	}
	if !complete || !reflect.DeepEqual(identities, []string{"1", "2", "3"}) || !reflect.DeepEqual(offsets, []string{"0", "1", "2"}) {
		test.Fatalf("board coverage: complete=%v, IDs=%v, offsets=%v", complete, identities, offsets)
	}
}

func TestProviderPageMalformedResponsesAreUnavailable(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	for _, fixture := range []struct {
		name         string
		provider     string
		installation bool
		namespace    string
		replies      map[string]string
	}{
		{"installation", "github", true, "team", map[string]string{"installation/repositories": `{"repositories":`}},
		{"personal-namespace", "github", false, "", map[string]string{"user": `{"login":`}},
		{"organizations", "github", false, "", map[string]string{"user": `{"login":"self"}`, "user/orgs": `[{`}},
		{"empty-body", "github", true, "team", map[string]string{"installation/repositories": ""}},
		{"owner", "github", false, "team", map[string]string{"users/team": `{"type":`}},
		{"authenticated-user", "github", false, "self", map[string]string{"users/self": `{"id":1,"type":"User"}`, "user": `{"id":`}},
		{"organization-repositories", "github", false, "team", map[string]string{"users/team": `{"id":1,"type":"Organization"}`, "orgs/team/repos": `[{`}},
		{"personal-repositories", "github", false, "self", map[string]string{"users/self": `{"id":1,"type":"User"}`, "user": `{"id":1}`, "user/repos": `[{`}},
		{"public-repositories", "github", false, "other", map[string]string{"users/other": `{"id":2,"type":"User"}`, "user": `{"id":1}`, "users/other/repos": `[{`}},
		{"boards", "jira", false, "registered-instance", map[string]string{"agile/1.0/board": `{"values":`}},
	} {
		test.Run(fixture.name, func(test *testing.T) {
			client := &injectedClient{replies: fixture.replies}
			cursor := ""
			if fixture.name == "organizations" {
				first, err := providerPage(client, fixture.provider, fixture.installation, fixture.namespace, cursor, 100, time.Now())
				if err != nil || first.NextCursor == "" {
					test.Fatalf("personal namespace: %+v, %v", first, err)
				}
				cursor = first.NextCursor
			}
			result, err := providerPage(client, fixture.provider, fixture.installation, fixture.namespace, cursor, 100, time.Now())
			if err != errSourceUnavailable || len(result.Items) != 0 || result.NextCursor != "" {
				test.Fatalf("malformed response returned data or exposed provider details: %+v, %v", result, err)
			}
		})
	}
}

func TestProviderPageInvalidJiraBoundaryIsUnavailable(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	for _, response := range []string{
		`{"startAt":0,"maxResults":0,"isLast":false,"values":[]}`,
		`{"startAt":2,"maxResults":1,"isLast":false,"values":[{"id":3,"name":"Board 3"}]}`,
	} {
		client := &injectedClient{replies: map[string]string{"agile/1.0/board": response}}
		result, err := providerPage(client, "jira", false, "registered-instance", "", 2, time.Now())
		if err != errSourceUnavailable || len(result.Items) != 0 || result.NextCursor != "" {
			test.Fatalf("invalid Jira boundary returned data: %+v, %v", result, err)
		}
	}
}

func TestInjectedGithubInstallationScopes(t *testing.T) {
	client := &injectedClient{replies: map[string]string{
		"installation/repositories": `{"repositories":[{"id":18,"name":"alpha","full_name":"team/alpha","owner":{"login":"team","id":3}},{"id":19,"name":"beta","full_name":"other/beta","owner":{"login":"other","id":4}}]}`,
	}}
	groups, _, err := githubapi.ADPListRemoteScopes(client, true, "", githubapi.GithubRemotePagination{Page: 1, PerPage: 100})
	if err != nil || len(groups) != 2 || groups[0].Id != "team" || groups[1].Id != "other" {
		t.Fatalf("installation groups: %v, %v", groups, err)
	}
	repos, _, err := githubapi.ADPListRemoteScopes(client, true, "team", githubapi.GithubRemotePagination{Page: 1, PerPage: 100})
	if err != nil || len(repos) != 1 || repos[0].Id != "18" || repos[0].ParentId == nil || *repos[0].ParentId != "team" {
		t.Fatalf("installation repositories: %v, %v", repos, err)
	}
	if strings.Join(client.calls, ",") != "installation/repositories,installation/repositories" || client.queries[0].Get("per_page") != "100" {
		t.Fatalf("incorrect injected installation route: %v", client.calls)
	}
}

func TestInjectedGithubUserScopes(t *testing.T) {
	client := &injectedClient{replies: map[string]string{
		"user":      `{"login":"self"}`,
		"user/orgs": `[{"login":"team"}]`,
	}}
	groups, next, err := githubapi.ADPListRemoteScopes(client, false, "", githubapi.GithubRemotePagination{Page: 1, PerPage: 100})
	if err != nil || len(groups) != 1 || groups[0].Id != "self" || next == nil || next.Page != 2 || len(client.calls) != 1 || client.calls[0] != "user" {
		t.Fatalf("user groups: %v, %v, %v", groups, next, err)
	}
	groups, next, err = githubapi.ADPListRemoteScopes(client, false, "", *next)
	if err != nil || len(groups) != 1 || groups[0].Id != "team" || next != nil || client.queries[1].Get("page") != "1" {
		t.Fatalf("organization groups: %v, %v, %v", groups, next, err)
	}
	if strings.Join(client.calls, ",") != "user,user/orgs" {
		t.Fatalf("incorrect injected user route: %v", client.calls)
	}
}

func TestInjectedJiraBoardScopes(t *testing.T) {
	client := &injectedClient{replies: map[string]string{
		"agile/1.0/board": `{"startAt":0,"maxResults":1,"isLast":false,"values":[{"id":12,"name":"Planning","type":"scrum"}]}`,
	}}
	boards, next, err := jiraapi.ADPListRemoteScopes(client, jiraapi.JiraRemotePagination{MaxResults: 1})
	if err != nil || len(boards) != 1 || boards[0].Id != "12" || boards[0].Data == nil || boards[0].Data.BoardId != 12 {
		t.Fatalf("jira boards: %v, %v", boards, err)
	}
	if next == nil || next.StartAt != 1 || client.calls[0] != "agile/1.0/board" || client.queries[0].Get("maxResults") != "1" {
		t.Fatalf("jira page: %v, %v", next, client.calls)
	}
}

func TestBoundedProviderPages(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	observedAt := time.Date(2026, time.October, 28, 12, 0, 0, 0, time.UTC)
	client := &injectedClient{replies: map[string]string{
		"installation/repositories": `{"repositories":[{"id":18,"name":"alpha","full_name":"team/alpha","owner":{"login":"team","id":3}},{"id":19,"name":"beta","full_name":"other/beta","owner":{"login":"other","id":4}}]}`,
		"agile/1.0/board":           `{"startAt":1,"maxResults":1,"isLast":false,"values":[{"id":12,"name":"Planning"}]}`,
	}}
	github, err := providerPage(client, "github", true, "team", "", 2, observedAt)
	if err != nil || len(github.Items) != 1 || github.Items[0].Namespace != "team" || github.Items[0].NativeID != "18" || github.Coverage != "partial" || github.NextCursor != "v1:github:2:2" {
		t.Fatalf("bounded installation page: %+v, %v", github, err)
	}
	if github.Items[0].Provenance != "observation_only" || github.Items[0].ObservedAt != observedAt.Format(time.RFC3339Nano) || github.Items[0].SourceRevision == "" {
		t.Fatalf("missing observation provenance: %+v", github.Items[0])
	}
	jira, err := providerPage(client, "jira", false, "registered-instance", "v1:jira:1:1", 1, observedAt)
	if err != nil || len(jira.Items) != 1 || jira.Items[0].Kind != "tracker" || jira.Items[0].Namespace != "registered-instance" || jira.Coverage != "partial" || client.queries[1].Get("startAt") != "1" {
		t.Fatalf("bounded jira page: %+v, %v", jira, err)
	}
}

type throttledClient struct {
	*injectedClient
}

func (client *throttledClient) Get(path string, query url.Values, header http.Header) (*http.Response, errors.Error) {
	client.calls = append(client.calls, path)
	return &http.Response{
		StatusCode: http.StatusTooManyRequests,
		Header:     http.Header{"Retry-After": []string{"1"}},
		Body:       io.NopCloser(strings.NewReader(`{"message":"rate limited"}`)),
	}, nil
}

func TestProviderPageThrottlingIsUnavailable(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	for _, provider := range []string{"github", "jira"} {
		t.Run(provider, func(t *testing.T) {
			client := &throttledClient{injectedClient: &injectedClient{}}
			page, err := providerPage(client, provider, provider == "github", "team", "", 100, time.Now())
			if err != errSourceUnavailable || len(page.Items) != 0 || len(client.calls) != 1 {
				t.Fatalf("throttled provider returned a healthy page: %+v, %v, %v", page, err, client.calls)
			}
		})
	}
}

func TestProviderPageRejectsUnsupportedOrUnboundedBeforeProvider(t *testing.T) {
	t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	client := &injectedClient{replies: map[string]string{}}
	for _, attempt := range []struct {
		provider     string
		installation bool
		namespace    string
		cursor       string
		limit        int
		want         error
	}{
		{"github", false, "team", "v1:github:100:0", 100, errInvalidPage},
		{"github", false, "team", "", 101, errInvalidPage},
		{"github", false, "team", "2", 100, errInvalidPage},
		{"github", false, "team", "v2:github:100:2", 100, errInvalidPage},
		{"github", false, "team", "v1:github:1:2", 100, errInvalidPage},
		{"github", false, "team", "v1:jira:100:2", 100, errInvalidPage},
		{"jira", false, "team", "v1:jira:100:-1", 100, errInvalidPage},
		{"jira", false, "team", "v1:jira:100:invalid", 100, errInvalidPage},
		{"unknown", false, "team", "", 100, errUnsupportedCapability},
		{"jira", true, "team", "", 100, errUnsupportedCapability},
		{"jira", false, "", "", 100, errUnsupportedCapability},
	} {
		_, err := providerPage(client, attempt.provider, attempt.installation, attempt.namespace, attempt.cursor, attempt.limit, time.Now())
		if err != attempt.want {
			t.Fatalf("%s: got %v, want %v", attempt.provider, err, attempt.want)
		}
	}
	if len(client.calls) != 0 {
		t.Fatalf("invalid page performed provider calls: %v", client.calls)
	}
}

func TestProviderPageDisabledWithoutProviderCalls(t *testing.T) {
	for _, value := range []string{"absent", "", "false", "TRUE", "1", "invalid"} {
		t.Run(value, func(t *testing.T) {
			t.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", value)
			if value == "absent" {
				if err := os.Unsetenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED"); err != nil {
					t.Fatal(err)
				}
			}
			client := &injectedClient{replies: map[string]string{
				"installation/repositories": `{"repositories":[{"id":18,"name":"alpha","owner":{"login":"team"}}]}`,
			}}
			page, err := providerPage(client, "github", true, "team", "", 100, time.Now())
			if err != errFeatureDisabled || len(client.calls) != 0 || len(page.Items) != 0 {
				t.Fatalf("flag %q admitted provider work: %+v, %v, %v", value, page, err, client.calls)
			}
		})
	}
}
