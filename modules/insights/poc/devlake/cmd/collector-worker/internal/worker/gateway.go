package worker

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"reflect"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/sourceapi"
	"github.com/aws/aws-sdk-go/aws"
	"github.com/aws/aws-sdk-go/aws/credentials"
	"github.com/aws/aws-sdk-go/aws/credentials/endpointcreds"
	"github.com/aws/aws-sdk-go/aws/credentials/stscreds"
	"github.com/aws/aws-sdk-go/aws/session"
	"github.com/aws/aws-sdk-go/aws/signer/v4"
)

var ErrWork = errors.New("collection_work_unavailable")

type Gateway struct {
	pageLeaseMu         sync.Mutex
	URL                 string
	Client              *http.Client
	Sign                func(*http.Request, []byte) error
	JobPath             string
	Claim               Claim
	RecoveredClaim      Claim
	PublicationRequired bool
	Contexts            map[collection.Source]SourceContext
}

type Claim struct {
	JobID              string            `json:"job_id"`
	TenantID           string            `json:"tenant_id"`
	AttemptID          string            `json:"attempt_id"`
	Fence              int               `json:"lease_fence"`
	Cutoff             time.Time         `json:"cutoff"`
	WindowEnd          time.Time         `json:"window_end"`
	PageSize           int               `json:"page_size"`
	PageLimit          int               `json:"page_limit"`
	SourceRefresh      bool              `json:"source_refresh"`
	ContinuationCursor string            `json:"continuation_cursor"`
	StoryHistory       bool              `json:"story_history"`
	FeedMode           string            `json:"feed_mode"`
	FeedGeneration     int64             `json:"feed_generation"`
	Contexts           []json.RawMessage `json:"contexts"`
}

type PickupJob struct {
	JobID          string `json:"job_id"`
	TenantID       string `json:"tenant_id"`
	Recovery       bool   `json:"recovery"`
	AttemptID      string `json:"attempt_id"`
	Fence          int    `json:"lease_fence"`
	Receipt        Result `json:"receipt"`
	StoryHistory   bool   `json:"story_history"`
	FeedMode       string `json:"feed_mode"`
	FeedGeneration int64  `json:"feed_generation"`
}

func (gateway *Gateway) Pickup(ctx context.Context, cellID string) (*PickupJob, error) {
	if cellID == "" {
		return nil, ErrWork
	}
	var result struct {
		Job *PickupJob `json:"job"`
	}
	if err := gateway.call(ctx, http.MethodPost, "/internal/v1/collection-jobs/pickup", map[string]string{"cell_id": cellID}, &result); err != nil {
		return nil, err
	}
	if result.Job != nil && (result.Job.JobID == "" || result.Job.TenantID == "") {
		return nil, ErrWork
	}
	return result.Job, nil
}

type SourceContext struct {
	Handle           string          `json:"-"`
	Version          int             `json:"context_version"`
	TenantID         string          `json:"tenant_id"`
	ProjectID        string          `json:"project_id"`
	CellID           string          `json:"cell_id"`
	GrantID          string          `json:"grant_id"`
	OperationID      string          `json:"operation_id"`
	AttemptID        string          `json:"attempt_id"`
	Purpose          string          `json:"purpose"`
	Audience         string          `json:"audience"`
	BindingID        string          `json:"binding_id"`
	BindingRevision  int64           `json:"binding_revision"`
	SourceGeneration int64           `json:"source_generation"`
	Provider         string          `json:"provider"`
	Consumer         string          `json:"consumer"`
	LeaseFence       int             `json:"lease_fence"`
	ModuleGeneration int64           `json:"module_generation"`
	RoutingRevision  int64           `json:"routing_revision"`
	PolicyRevision   int64           `json:"policy_revision"`
	PolicyEnvelope   json.RawMessage `json:"policy_envelope"`
	Expires          time.Time       `json:"expires_at"`
	Selections       []struct {
		TenantID     string `json:"tenant_id"`
		ProjectID    string `json:"project_id"`
		ConnectionID string `json:"source_connection_id"`
		RecordID     string `json:"record_id"`
		RecordType   string `json:"record_type"`
		Revision     string `json:"record_revision"`
	} `json:"source_selections"`
	Destination struct {
		DatabaseRef  string `json:"database_ref"`
		RoleRef      string `json:"role_ref"`
		ObjectPrefix string `json:"object_prefix"`
	} `json:"destination"`
}

func NewGateway(address, region string) (*Gateway, error) {
	parsed, err := url.Parse(address)
	if err != nil || parsed.Scheme != "https" || parsed.Host == "" || parsed.User != nil || parsed.RawQuery != "" || parsed.Fragment != "" || region == "" {
		return nil, ErrWork
	}
	sdk, err := session.NewSessionWithOptions(session.Options{SharedConfigState: session.SharedConfigDisable,
		Config: aws.Config{Region: aws.String(region)}})
	if err != nil {
		return nil, ErrWork
	}
	gateway := &Gateway{URL: strings.TrimRight(address, "/"), Client: &http.Client{Timeout: 40 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return ErrWork }}}
	gateway.Sign = workloadSigner(sdk.Config.Credentials, region)
	return gateway, nil
}

func workloadSigner(credential *credentials.Credentials, region string) func(*http.Request, []byte) error {
	return func(request *http.Request, body []byte) error {
		identity, err := credential.GetWithContext(request.Context())
		if err != nil || identity.ProviderName != stscreds.WebIdentityProviderName && identity.ProviderName != endpointcreds.ProviderName {
			return ErrWork
		}
		_, err = v4.NewSigner(credential).Sign(request, bytes.NewReader(body), "execute-api", region, time.Now())
		return err
	}
}

func (gateway *Gateway) call(ctx context.Context, method, path string, input, output any) error {
	if err := collection.CheckFlags(); err != nil {
		return err
	}
	var payload []byte
	var err error
	if input != nil {
		payload, err = json.Marshal(input)
		if err != nil {
			return ErrWork
		}
	}
	request, err := http.NewRequestWithContext(ctx, method, gateway.URL+path, bytes.NewReader(payload))
	if err != nil {
		return ErrWork
	}
	request.Header.Set("Content-Type", "application/json")
	if gateway.Sign == nil || gateway.Sign(request, payload) != nil {
		return ErrWork
	}
	response, err := gateway.Client.Do(request)
	if err != nil {
		return ErrWork
	}
	defer response.Body.Close()
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		if response.StatusCode == http.StatusServiceUnavailable {
			var failure struct {
				Detail struct {
					Code string `json:"code"`
				} `json:"detail"`
			}
			if json.NewDecoder(io.LimitReader(response.Body, 2048)).Decode(&failure) == nil && failure.Detail.Code == "feature_disabled" {
				return collection.ErrDisabled
			}
		}
		return traceError("http_"+strconv.Itoa(response.StatusCode), ErrWork)
	}
	content, err := io.ReadAll(io.LimitReader(response.Body, 12*1024*1024+1))
	if err != nil || len(content) > 12*1024*1024 || json.Unmarshal(content, output) != nil {
		return ErrWork
	}
	return nil
}

func (gateway *Gateway) lease() map[string]any {
	return map[string]any{"attempt_id": gateway.Claim.AttemptID, "lease_fence": gateway.Claim.Fence}
}

func (gateway *Gateway) Recover(ctx context.Context, tenant, jobID, claimKey string) (*Result, error) {
	if tenant == "" || jobID == "" || claimKey == "" {
		return nil, ErrWork
	}
	var stored struct {
		JobID     string `json:"job_id"`
		TenantID  string `json:"tenant_id"`
		State     string `json:"state"`
		AttemptID string `json:"attempt_id"`
		Fence     int    `json:"lease_fence"`
		Receipt   *struct {
			BatchID            string `json:"batch_id"`
			ContentDigest      string `json:"content_digest"`
			Items              *int   `json:"items"`
			BatchAttemptID     string `json:"batch_attempt_id"`
			ContinuationCursor string `json:"continuation_cursor"`
		} `json:"receipt"`
		PublicationRequired bool   `json:"publication_required"`
		StoryHistory        bool   `json:"story_history"`
		FeedMode            string `json:"feed_mode"`
		FeedGeneration      int64  `json:"feed_generation"`
	}
	path := "/internal/v1/collection-jobs/" + url.PathEscape(tenant) + "/" + url.PathEscape(jobID) + "/receipt"
	if err := gateway.call(ctx, "POST", path, map[string]string{"claim_key": claimKey}, &stored); err != nil {
		return nil, err
	}
	if stored.JobID != jobID || stored.TenantID != tenant {
		return nil, ErrWork
	}
	if stored.State == "pending" || stored.State == "running" {
		return nil, nil
	}
	if stored.State != "succeeded" || stored.AttemptID == "" || stored.Fence < 1 || stored.Receipt == nil {
		return nil, ErrWork
	}
	receipt := stored.Receipt
	batchAttempt := stored.AttemptID
	if receipt.BatchAttemptID != "" {
		batchAttempt = receipt.BatchAttemptID
	}
	digest, err := hex.DecodeString(receipt.ContentDigest)
	if err != nil || len(digest) != 32 || receipt.ContentDigest != hex.EncodeToString(digest) ||
		receipt.BatchID != batchIdentity(jobID, batchAttempt) || receipt.Items == nil || *receipt.Items < 0 || *receipt.Items > 100000 {
		return nil, ErrWork
	}
	gateway.JobPath = path[:len(path)-len("/receipt")]
	gateway.RecoveredClaim = Claim{TenantID: tenant, JobID: jobID, AttemptID: stored.AttemptID, Fence: stored.Fence, StoryHistory: stored.StoryHistory, FeedMode: stored.FeedMode, FeedGeneration: stored.FeedGeneration}
	gateway.PublicationRequired = stored.PublicationRequired
	return &Result{BatchID: receipt.BatchID, ContentDigest: receipt.ContentDigest, Items: *receipt.Items,
		BatchAttemptID: receipt.BatchAttemptID, ContinuationCursor: receipt.ContinuationCursor}, nil
}

type ExportContinuation struct {
	Receipt          Result            `json:"receipt"`
	CellID           string            `json:"cell_id"`
	Contexts         []json.RawMessage `json:"contexts"`
	PublicationToken string            `json:"publication_token"`
	PublicationURL   string            `json:"publication_url"`
	FeedMode         string            `json:"feed_mode"`
	FeedGeneration   int64             `json:"feed_generation"`
}

func (gateway *Gateway) Export(ctx context.Context, receipt Result) (ExportContinuation, []collection.Source, error) {
	var continuation ExportContinuation
	if gateway.JobPath == "" || gateway.Claim.Fence < 1 || gateway.call(ctx, "POST", gateway.JobPath+"/export", gateway.lease(), &continuation) != nil ||
		continuation.Receipt != receipt || continuation.CellID == "" || len(continuation.Contexts) < 1 || len(continuation.Contexts) > 20 || len(continuation.PublicationToken) != 43 {
		return ExportContinuation{}, nil, ErrWork
	}
	if continuation.FeedMode != gateway.Claim.FeedMode || continuation.FeedGeneration != gateway.Claim.FeedGeneration {
		return ExportContinuation{}, nil, ErrWork
	}
	destination, err := url.Parse(continuation.PublicationURL)
	if err != nil || !publicationTransportMatches(destination) || destination.Host == "" || destination.User != nil || destination.RawQuery != "" || destination.Fragment != "" ||
		!publicationPathMatches(destination, gateway.publicationPath()) {
		return ExportContinuation{}, nil, ErrWork
	}
	contexts := make(map[collection.Source]SourceContext)
	var sources []collection.Source
	for _, requested := range continuation.Contexts {
		var selectedWork struct {
			AttemptID   string `json:"attempt_id"`
			OperationID string `json:"operation_id"`
		}
		if json.Unmarshal(requested, &selectedWork) != nil || selectedWork.AttemptID == "" || selectedWork.OperationID == "" {
			return ExportContinuation{}, nil, ErrWork
		}
		var handle struct {
			Handle string `json:"handle"`
		}
		if gateway.call(ctx, "POST", "/internal/v1/connector-contexts/resolve", requested, &handle) != nil || handle.Handle == "" {
			return ExportContinuation{}, nil, ErrWork
		}
		var current SourceContext
		if gateway.call(ctx, "GET", "/internal/v1/connector-contexts/"+url.PathEscape(handle.Handle), nil, &current) != nil ||
			current.Purpose != "export" || current.TenantID != gateway.Claim.TenantID || current.CellID != continuation.CellID ||
			current.AttemptID != selectedWork.AttemptID || current.OperationID != selectedWork.OperationID ||
			current.LeaseFence != gateway.Claim.Fence || len(current.Selections) != 1 || !current.Expires.After(time.Now()) {
			return ExportContinuation{}, nil, ErrWork
		}
		selected := current.Selections[0]
		tool, err := sourceTool(current.Provider, selected.RecordID)
		if err != nil || selected.TenantID != current.TenantID || selected.ProjectID != current.ProjectID || selected.ConnectionID == "" ||
			current.GrantID == "" || current.BindingID == "" || current.Consumer == "" || current.SourceGeneration < 1 || current.BindingRevision < 1 {
			return ExportContinuation{}, nil, ErrWork
		}
		source := collection.Source{Tool: tool, TenantID: current.TenantID, ProjectID: current.ProjectID, CellID: current.CellID,
			ConnectionID: selected.ConnectionID, BindingID: current.BindingID, BindingGeneration: current.SourceGeneration,
			BindingRevision: current.BindingRevision, GrantID: current.GrantID, Consumer: current.Consumer, Scope: selected.RecordID}
		if continuation.FeedMode != "" {
			if len(continuation.Contexts) != 1 || current.SourceGeneration != continuation.FeedGeneration ||
				!feedModeAllowed(tool, gateway.Claim.StoryHistory, continuation.FeedMode) {
				return ExportContinuation{}, nil, ErrWork
			}
			source.FeedMode = continuation.FeedMode
		}
		if _, exists := contexts[source]; exists {
			return ExportContinuation{}, nil, ErrWork
		}
		current.Handle = handle.Handle
		contexts[source] = current
		sources = append(sources, source)
	}
	bindings := make(map[string]bool, len(sources))
	for _, source := range sources {
		if gateway.Claim.StoryHistory && source.Tool != "github" && source.Tool != "gitlab" {
			return ExportContinuation{}, nil, ErrWork
		}
		if source.CellID != sources[0].CellID || source.ProjectID != sources[0].ProjectID ||
			source.TenantID != sources[0].TenantID || source.Consumer != sources[0].Consumer || bindings[source.BindingID] {
			return ExportContinuation{}, nil, ErrWork
		}
		bindings[source.BindingID] = true
	}
	gateway.Contexts = contexts
	return continuation, sources, nil
}

func (gateway *Gateway) Admit(ctx context.Context, tenant, jobID, claimKey string) (collection.Job, error) {
	gateway.Contexts = nil
	// Poll reuses the Gateway; JSON decoding leaves omitted fields untouched.
	// A fresh claim must not inherit another job's cursor or feed mode.
	gateway.Claim = Claim{}
	if tenant == "" || jobID == "" || claimKey == "" {
		return collection.Job{}, ErrWork
	}
	gateway.JobPath = "/internal/v1/collection-jobs/" + url.PathEscape(tenant) + "/" + url.PathEscape(jobID)
	if err := gateway.call(ctx, "POST", gateway.JobPath+"/claim", map[string]string{"claim_key": claimKey}, &gateway.Claim); err != nil {
		return collection.Job{}, err
	}
	if gateway.Claim.JobID != jobID || gateway.Claim.TenantID != tenant || gateway.Claim.AttemptID == "" || gateway.Claim.Fence < 1 || len(gateway.Claim.Contexts) < 1 || len(gateway.Claim.Contexts) > 20 {
		return collection.Job{}, ErrWork
	}
	job := collection.Job{Cutoff: gateway.Claim.Cutoff, PageSize: gateway.Claim.PageSize, PageLimit: gateway.Claim.PageLimit, StoryHistory: gateway.Claim.StoryHistory}
	if gateway.Claim.ContinuationCursor != "" && !gateway.Claim.SourceRefresh {
		return collection.Job{}, ErrWork
	}
	contexts := make(map[collection.Source]SourceContext)
	handles := make(map[string]bool)
	scopeKinds := map[string]string{
		"github": "repository", "jira": "tracker", "atlassian-mcp": "tracker", "sonarqube": "quality_project", "jenkins": "ci_job",
		"argocd": "deployment_application", "gitlab": "repository", "pagerduty": "incident_service",
		"linear": "tracker_team", "slack": "communication_channel",
	}
	for _, requested := range gateway.Claim.Contexts {
		var handle struct {
			Handle string `json:"handle"`
		}
		if err := gateway.call(ctx, "POST", "/internal/v1/connector-contexts/resolve", requested, &handle); err != nil || handle.Handle == "" || handles[handle.Handle] {
			return collection.Job{}, ErrWork
		}
		handles[handle.Handle] = true
		var current SourceContext
		if err := gateway.call(ctx, "GET", "/internal/v1/connector-contexts/"+url.PathEscape(handle.Handle), nil, &current); err != nil {
			return collection.Job{}, err
		}
		if current.Version != 1 || current.TenantID != tenant || current.AttemptID != gateway.Claim.AttemptID || current.LeaseFence != gateway.Claim.Fence ||
			current.ModuleGeneration < 1 || current.Purpose != "collection" || len(current.Selections) != 1 || !current.Expires.After(time.Now()) {
			return collection.Job{}, ErrWork
		}
		selected := current.Selections[0]
		if selected.TenantID != tenant || selected.ProjectID != current.ProjectID || selected.Revision == "" ||
			scopeKinds[current.Provider] == "" || selected.RecordType != scopeKinds[current.Provider] ||
			selected.ConnectionID == "" || selected.RecordID == "" || current.CellID == "" ||
			current.BindingID == "" || current.GrantID == "" || current.Consumer == "" ||
			current.BindingRevision < 1 || current.SourceGeneration < 1 {
			return collection.Job{}, ErrWork
		}
		tool, err := sourceTool(current.Provider, selected.RecordID)
		if err != nil {
			return collection.Job{}, err
		}
		source := collection.Source{Tool: tool, TenantID: tenant, ProjectID: current.ProjectID, CellID: current.CellID,
			ConnectionID: selected.ConnectionID, BindingID: current.BindingID, BindingGeneration: current.SourceGeneration,
			BindingRevision: current.BindingRevision, GrantID: current.GrantID, Consumer: current.Consumer, Scope: selected.RecordID}
		if gateway.Claim.FeedMode != "" {
			if !gateway.Claim.SourceRefresh || len(gateway.Claim.Contexts) != 1 ||
				current.SourceGeneration != gateway.Claim.FeedGeneration ||
				!feedModeAllowed(tool, gateway.Claim.StoryHistory, gateway.Claim.FeedMode) {
				return collection.Job{}, ErrWork
			}
			source.FeedMode = gateway.Claim.FeedMode
		} else if gateway.Claim.FeedGeneration != 0 {
			return collection.Job{}, ErrWork
		}
		if _, exists := contexts[source]; exists {
			return collection.Job{}, ErrWork
		}
		current.Handle = handle.Handle
		contexts[source] = current
		job.Sources = append(job.Sources, source)
	}
	gateway.Contexts = contexts
	return job, nil
}

func feedModeAllowed(tool string, story bool, mode string) bool {
	if story && (tool == "github" || tool == "gitlab") {
		return mode == "repository.story_history.v1"
	}
	if !story && (tool == "github" || tool == "gitlab") {
		return mode == "pipeline.runs.v1" || mode == "repository.deployments.v1"
	}
	return !story && tool == "jira" && mode == "backlog.issue_snapshot.v1"
}

func sourceTool(provider, scope string) (string, error) {
	if provider == "atlassian-mcp" {
		if sourceapi.SelectedBoardID(scope) == "" {
			return "", ErrWork
		}
		return "jira", nil
	}
	if scope == "" {
		return "", ErrWork
	}
	switch provider {
	case "github", "jira", "sonarqube", "jenkins", "argocd", "gitlab", "pagerduty", "linear", "slack":
		return provider, nil
	default:
		return "", ErrWork
	}
}

func (gateway *Gateway) CurrentSource(ctx context.Context, source collection.Source) (collection.CurrentSource, error) {
	expected, exists := gateway.Contexts[source]
	if !exists {
		return collection.CurrentSource{}, ErrWork
	}
	if expected.Purpose != "export" {
		if err := gateway.renewLease(ctx, gateway.JobPath+"/renew", gateway.lease()); err != nil {
			return collection.CurrentSource{}, err
		}
	}
	var current SourceContext
	if err := gateway.call(ctx, "GET", "/internal/v1/connector-contexts/"+url.PathEscape(expected.Handle), nil, &current); err != nil {
		return collection.CurrentSource{}, err
	}
	expires := current.Expires
	current.Handle, current.Expires = expected.Handle, expected.Expires
	if !reflect.DeepEqual(current, expected) || !expires.After(time.Now()) {
		return collection.CurrentSource{}, ErrWork
	}
	return collection.CurrentSource{Source: source, BindingActive: true, CellActive: true, GrantActive: true,
		GrantPurpose: current.Purpose, GrantExpires: expires}, nil
}

func (gateway *Gateway) Publish(ctx context.Context, destination, token string, generation int64, pages []collection.AuthorizedExportPage) error {
	endpoint, err := url.Parse(destination)
	if err != nil || !publicationTransportMatches(endpoint) || endpoint.Host == "" || endpoint.User != nil || endpoint.RawQuery != "" || endpoint.Fragment != "" || !publicationPathMatches(endpoint, gateway.publicationPath()) {
		return ErrWork
	}
	query := endpoint.Query()
	query.Set("tenant_id", gateway.Claim.TenantID)
	query.Set("job_id", gateway.Claim.JobID)
	endpoint.RawQuery = query.Encode()
	payload, err := json.Marshal(map[string]any{"generation": generation, "pages": pages})
	if err != nil || len(payload) > 100*1024*1024+8192 {
		return ErrWork
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint.String(), bytes.NewReader(payload))
	if err != nil {
		return ErrWork
	}
	request.Header.Set("Authorization", "Bearer "+token)
	request.Header.Set("Content-Type", "application/json")
	client := *gateway.Client
	// Admission may outlive three minutes for retained records. A premature
	// retry replaces its publication token while the server is still admitting.
	// Current authority remains checked throughout; this only bounds HTTP wait.
	client.Timeout = 5 * time.Minute
	response, err := client.Do(request)
	if err != nil {
		return ErrWork
	}
	defer response.Body.Close()
	var result struct {
		DatasetVersion string `json:"dataset_version"`
	}
	if response.StatusCode != http.StatusOK || json.NewDecoder(io.LimitReader(response.Body, 2048)).Decode(&result) != nil || len(result.DatasetVersion) != 64 {
		return ErrWork
	}
	_, err = hex.DecodeString(result.DatasetVersion)
	if err != nil || result.DatasetVersion != strings.ToLower(result.DatasetVersion) {
		return ErrWork
	}
	var acknowledged struct {
		DatasetVersion string `json:"dataset_version"`
	}
	input := gateway.lease()
	input["dataset_version"] = result.DatasetVersion
	if gateway.call(ctx, "POST", gateway.JobPath+"/published", input, &acknowledged) != nil || acknowledged.DatasetVersion != result.DatasetVersion {
		return ErrWork
	}
	return nil
}

var publicationPrefix = regexp.MustCompile(`^(/[A-Za-z0-9_-]+)*$`)

func publicationTransportMatches(endpoint *url.URL) bool {
	// Cluster publication uses the same private Gateway service as the readers.
	// Every request still carries its current, job-scoped publication token.
	return endpoint.Scheme == "https" || endpoint.Scheme == "http" &&
		endpoint.Host == "bedrockgateway.adp-gateway.svc.cluster.local"
}

func publicationPathMatches(endpoint *url.URL, suffix string) bool {
	// The authenticated Gateway supplies the destination. Preserve its API mount
	// prefix while refusing encoded paths, traversal and a different publisher.
	return endpoint.EscapedPath() == endpoint.Path && strings.HasSuffix(endpoint.Path, suffix) &&
		publicationPrefix.MatchString(strings.TrimSuffix(endpoint.Path, suffix))
}

func (gateway *Gateway) publicationPath() string {
	if gateway.Claim.StoryHistory {
		return "/internal/v1/stories/publish"
	}
	if gateway.Claim.FeedMode == "repository.deployments.v1" {
		return "/internal/v1/deployments/publish"
	}
	if gateway.Claim.FeedMode == "backlog.issue_snapshot.v1" {
		return "/internal/v1/jira-snapshots/publish"
	}
	return "/internal/v1/pipelines/publish"
}

type Page struct {
	Payload             []byte `json:"payload"`
	Complete            bool   `json:"complete"`
	Private             bool   `json:"private"`
	SourceNativeID      string `json:"source_native_id,omitempty"`
	SourceRepositoryURL string `json:"source_repository_url,omitempty"`
	Deployment          []byte `json:"deployment,omitempty"`
	Commit              []byte `json:"commit,omitempty"`
}

func (gateway *Gateway) Page(ctx context.Context, source collection.Source, kind string, page, limit int) (Page, error) {
	return gateway.page(ctx, source, kind, page, limit, nil, "")
}

func (gateway *Gateway) DeploymentPage(ctx context.Context, source collection.Source, kind string, page, limit int, deploymentID string) (Page, error) {
	if kind != "deployment_status" && kind != "deployment_detail" || deploymentID == "" {
		return Page{}, ErrWork
	}
	return gateway.page(ctx, source, kind, page, limit, nil, deploymentID)
}

type StoryParent struct {
	ID, Number, StoryID, StoryNumber string
}

func (gateway *Gateway) StoryPage(ctx context.Context, source collection.Source, kind string, page, limit int, parent StoryParent) (Page, error) {
	if parent.ID == "" || parent.Number == "" || parent.StoryID == "" || parent.StoryNumber == "" {
		return Page{}, ErrWork
	}
	return gateway.page(ctx, source, kind, page, limit, &parent, "")
}

func (gateway *Gateway) page(ctx context.Context, source collection.Source, kind string, page, limit int, parent *StoryParent, deploymentID string) (Page, error) {
	// The broker compares the context before and after reading the provider.
	// A lease renewal changes its expiry; defer renewal until that read ends.
	gateway.pageLeaseMu.Lock()
	defer gateway.pageLeaseMu.Unlock()
	current, exists := gateway.Contexts[source]
	if !exists || current.Handle == "" || kind == "" || page < 1 || limit < 1 || limit > gateway.Claim.PageSize {
		return Page{}, ErrWork
	}
	var result struct {
		Payload             []byte `json:"payload"`
		Complete            *bool  `json:"complete"`
		Private             *bool  `json:"private"`
		SourceNativeID      string `json:"source_native_id"`
		SourceRepositoryURL string `json:"source_repository_url"`
		Deployment          []byte `json:"deployment"`
		Commit              []byte `json:"commit"`
	}
	query := url.Values{"kind": {kind}, "page": {jsonNumber(page)}, "limit": {jsonNumber(limit)}}
	if parent != nil {
		query.Set("parent_id", parent.ID)
		query.Set("parent_number", parent.Number)
		query.Set("story_id", parent.StoryID)
		query.Set("story_number", parent.StoryNumber)
	}
	if deploymentID != "" {
		query.Set("deployment_id", deploymentID)
	}
	err := gateway.call(ctx, "GET", "/internal/v1/connector-contexts/"+url.PathEscape(current.Handle)+"/page?"+query.Encode(), nil, &result)
	if err != nil || result.Complete == nil || result.Private == nil || len(result.Payload) == 0 {
		return Page{}, ErrWork
	}
	return Page{Payload: result.Payload, Complete: *result.Complete, Private: *result.Private,
		SourceNativeID: result.SourceNativeID, SourceRepositoryURL: result.SourceRepositoryURL,
		Deployment: result.Deployment, Commit: result.Commit}, nil
}

func jsonNumber(number int) string { encoded, _ := json.Marshal(number); return string(encoded) }

func (gateway *Gateway) Finish(ctx context.Context, state string, receipt Result) error {
	body := gateway.lease()
	body["state"] = state
	if state == "succeeded" {
		body["content_digest"] = receipt.ContentDigest
		body["batch_id"] = receipt.BatchID
		body["items"] = receipt.Items
		if receipt.BatchAttemptID != "" {
			body["batch_attempt_id"] = receipt.BatchAttemptID
		}
		if receipt.ContinuationCursor != "" {
			body["continuation_cursor"] = receipt.ContinuationCursor
		}
	}
	var result map[string]any
	return gateway.call(ctx, "POST", gateway.JobPath+"/finish", body, &result)
}

func (gateway *Gateway) DeriveEvidence(ctx context.Context, source collection.Source, root collection.QualifiedRef) (collection.ExportPolicyEnvelope, error) {
	current, exists := gateway.Contexts[source]
	if !exists || current.Handle == "" || root.TenantID != source.TenantID ||
		root.ProjectID != source.ProjectID || root.SourceConnectionID != source.ConnectionID {
		return collection.ExportPolicyEnvelope{}, ErrWork
	}
	var result struct {
		PolicyEnvelope collection.ExportPolicyEnvelope `json:"policy_envelope"`
	}
	path := "/internal/v1/connector-contexts/" + url.PathEscape(current.Handle) + "/derive"
	if err := gateway.call(ctx, "POST", path, map[string]any{"root": root}, &result); err != nil {
		return collection.ExportPolicyEnvelope{}, err
	}
	return result.PolicyEnvelope, nil
}
