package worker

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"strconv"
	"strings"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

type deploymentCursor struct {
	Kind           string `json:"kind"`
	Page           int    `json:"page"`
	ListingPage    int    `json:"listing_page,omitempty"`
	AfterID        string `json:"after_id,omitempty"`
	StatusPage     int    `json:"status_page,omitempty"`
	ListDigest     string `json:"list_digest,omitempty"`
	DigestVersion  string `json:"digest_version,omitempty"`
	FeedMode       string `json:"feed_mode"`
	FeedGeneration int64  `json:"feed_generation"`
}

func (cursor deploymentCursor) encode() string {
	encoded, _ := json.Marshal(cursor)
	return string(encoded)
}

func deploymentID(raw json.RawMessage, source collection.Source, repositoryURL string) (string, error) {
	var fields struct {
		ID            json.Number `json:"id"`
		ProjectID     json.Number `json:"project_id"`
		RepositoryURL string      `json:"repository_url"`
		URL           string      `json:"url"`
	}
	if json.Unmarshal(raw, &fields) != nil {
		return "", collection.ErrIncomplete
	}
	id := fields.ID.String()
	parsed, err := strconv.ParseUint(id, 10, 63)
	if err != nil || parsed == 0 || strconv.FormatUint(parsed, 10) != id {
		return "", collection.ErrIncomplete
	}
	if source.Tool == "github" {
		if repositoryURL == "" || fields.RepositoryURL != repositoryURL || fields.URL != repositoryURL+"/deployments/"+id {
			return "", collection.ErrIncomplete
		}
	} else if source.Tool != "gitlab" || fields.ProjectID.String() != "" && fields.ProjectID.String() != source.Scope {
		return "", collection.ErrIncomplete
	}
	return id, nil
}

func deploymentObservation(source collection.Source, deployment json.RawMessage, status json.RawMessage, repositoryURL string, commits ...json.RawMessage) (collection.NativeRecord, collection.BatchItem, error) {
	id, err := deploymentID(deployment, source, repositoryURL)
	if err != nil {
		return collection.NativeRecord{}, collection.BatchItem{}, err
	}
	statusID := id
	if len(status) != 0 {
		var fields struct {
			ID            json.Number `json:"id"`
			ProjectID     json.Number `json:"project_id"`
			DeploymentURL string      `json:"deployment_url"`
			State         string      `json:"state"`
			Status        string      `json:"status"`
		}
		if json.Unmarshal(status, &fields) != nil {
			return collection.NativeRecord{}, collection.BatchItem{}, collection.ErrIncomplete
		}
		statusID = fields.ID.String()
		parsed, parseErr := strconv.ParseUint(statusID, 10, 63)
		if parseErr != nil || parsed == 0 || strconv.FormatUint(parsed, 10) != statusID ||
			source.Tool == "github" && (fields.DeploymentURL != repositoryURL+"/deployments/"+id || fields.State == "") ||
			source.Tool == "gitlab" && (statusID != id || fields.ProjectID.String() != "" && fields.ProjectID.String() != source.Scope || fields.Status == "") {
			return collection.NativeRecord{}, collection.BatchItem{}, collection.ErrIncomplete
		}
	}
	var statusValue any
	if len(status) != 0 {
		statusValue = status
	}
	var commit json.RawMessage
	if len(commits) > 1 {
		return collection.NativeRecord{}, collection.BatchItem{}, collection.ErrIncomplete
	}
	if len(commits) == 1 {
		commit = commits[0]
	}
	encoded, err := json.Marshal(struct {
		Provider            string          `json:"provider"`
		SourceNativeID      string          `json:"source_native_id"`
		SourceRepositoryURL *string         `json:"source_repository_url"`
		Deployment          json.RawMessage `json:"deployment"`
		Status              any             `json:"status"`
		Commit              json.RawMessage `json:"commit,omitempty"`
	}{source.Tool, source.Scope, func() *string {
		if source.Tool == "github" {
			return &repositoryURL
		}
		return nil
	}(), deployment, statusValue, commit})
	if err != nil {
		return collection.NativeRecord{}, collection.BatchItem{}, collection.ErrIncomplete
	}
	digest := sha256.Sum256(encoded)
	revision := hex.EncodeToString(digest[:])
	key := collection.NativeKey{CellID: source.CellID, TenantID: source.TenantID, ProjectID: source.ProjectID,
		Tool: source.Tool, ConnectionID: source.ConnectionID, Scope: source.Scope,
		Kind: "deployment_observation", NativeID: strings.Join([]string{id, statusID, revision[:16]}, ":")}
	return collection.NativeRecord{Key: key, Revision: revision, Payload: encoded},
		collection.BatchItem{Key: key, Revision: revision, NativeBytes: encoded, NormalizedBytes: encoded,
			FieldMapVersion: "repository-deployments/1", SchemaVersion: "schema-v2"}, nil
}

func collectDeployments(ctx context.Context, gateway *Gateway, writer *sql.DB, source collection.Source,
	job collection.Job, generation int64, saved string) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, string, error) {
	if !gateway.Claim.SourceRefresh {
		return collection.Reconciled{}, nil, "", traceError("deployment_page_121", collection.ErrIncomplete)
	}
	return collectDeploymentPages(source, job, saved, func(kind string, page int, id string) (Page, error) {
		var response Page
		_, err := collection.FetchFencedPage(ctx, source, generation, gateway, collection.SQLGenerationReader{DB: writer},
			func(ctx context.Context) (collection.NativePage, error) {
				var readErr error
				if id == "" {
					response, readErr = gateway.Page(ctx, source, kind, page, job.PageSize)
				} else {
					limit := job.PageSize
					if kind == "deployment_status" && limit > 10 {
						limit = 10
					}
					response, readErr = gateway.DeploymentPage(ctx, source, kind, page, limit, id)
				}
				return collection.NativePage{}, readErr
			})
		return response, traceError("deployment_page_139", err)
	})
}

func collectDeploymentPages(source collection.Source, job collection.Job, saved string,
	readPage func(kind string, page int, id string) (Page, error)) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, string, error) {
	result := collection.Reconciled{}
	items := map[collection.NativeKey]collection.BatchItem{}
	if source.FeedMode != "repository.deployments.v1" || readPage == nil ||
		(source.Tool != "github" && source.Tool != "gitlab") || job.PageLimit < 2 || job.PageLimit > 5 || job.PageSize < 1 || job.PageSize > 100 {
		return result, nil, "", traceError("deployment_page_149", collection.ErrIncomplete)
	}
	position := deploymentCursor{Kind: "deployment", Page: 1, FeedMode: source.FeedMode, FeedGeneration: source.BindingGeneration}
	if saved != "" {
		if json.Unmarshal([]byte(saved), &position) != nil ||
			(position.Kind != "deployment" && position.Kind != "deployment_status") ||
			position.FeedMode != source.FeedMode || position.FeedGeneration != source.BindingGeneration ||
			position.Page < 1 || position.Page > 10000 || position.StatusPage < 0 || position.StatusPage > 10000 ||
			(position.Kind == "deployment_status" && (position.ListingPage < 1 || position.ListingPage > 10000 || position.StatusPage != position.Page)) ||
			(position.Kind == "deployment" && (position.ListingPage != 0 || position.StatusPage != 0)) ||
			(position.StatusPage > 0 && position.AfterID == "") ||
			(position.DigestVersion != "" && position.DigestVersion != "ordered-ids-v1") ||
			(position.AfterID != "" && len(position.ListDigest) != 64) {
			return result, nil, "", traceError("deployment_page_161", collection.ErrIncomplete)
		}
		if position.Kind == "deployment_status" {
			position.Page = position.ListingPage
			position.ListingPage = 0
			position.Kind = "deployment"
		}
	}
	// Old cursors pinned mutable provider JSON. Restart their scan once rather
	// than guessing which records remain; already sealed observations survive.
	if saved != "" && position.DigestVersion == "" {
		position = deploymentCursor{Kind: "deployment", Page: 1, FeedMode: source.FeedMode, FeedGeneration: source.BindingGeneration}
	}
	position.DigestVersion = "ordered-ids-v1"
	used, total := 0, 0
	read := func(kind string, page int, id string) (Page, error) {
		used++
		if used > job.PageLimit || page < 1 || page > 10000 {
			return Page{}, traceError("deployment_page_173", collection.ErrIncomplete)
		}
		return readPage(kind, page, id)
	}
	for ; position.Page <= 10000; position.Page++ {
		listed, err := read("deployment", position.Page, "")
		if err != nil || listed.SourceNativeID != source.Scope ||
			source.Tool == "github" && listed.SourceRepositoryURL == "" ||
			source.Tool == "gitlab" && listed.SourceRepositoryURL != "" {
			return result, nil, "", traceError("deployment_page_182", collection.ErrIncomplete)
		}
		var deployments []json.RawMessage
		if json.Unmarshal(listed.Payload, &deployments) != nil || deployments == nil || len(deployments) > job.PageSize ||
			!listed.Complete && len(deployments) != job.PageSize {
			return result, nil, "", traceError("deployment_page_192", collection.ErrIncomplete)
		}
		// Pin validated identities and pagination, not mutable status/user fields.
		ids := make([]string, len(deployments))
		seen := make(map[string]bool, len(deployments))
		for index, deployment := range deployments {
			id, err := deploymentID(deployment, source, listed.SourceRepositoryURL)
			if err != nil || seen[id] {
				return result, nil, "", traceError("deployment_listing_identity", collection.ErrIncomplete)
			}
			ids[index], seen[id] = id, true
		}
		identity, _ := json.Marshal(struct {
			IDs      []string `json:"ids"`
			Complete bool     `json:"complete"`
		}{ids, listed.Complete})
		fingerprint := sha256.Sum256(identity)
		listDigest := hex.EncodeToString(fingerprint[:])
		// New deployments may be prepended between bounded reads. Resume at the
		// same validated native identity when it remains on this page; never
		// guess a replacement if the anchor disappeared.
		if position.ListDigest != "" && position.ListDigest != listDigest && !seen[position.AfterID] {
			return result, nil, "", traceError("deployment_page_187", collection.ErrIncomplete)
		}
		found := position.AfterID == ""
		for _, deployment := range deployments {
			id, err := deploymentID(deployment, source, listed.SourceRepositoryURL)
			if err != nil {
				return result, nil, "", traceError("deployment_page_198", err)
			}
			if !found {
				if id != position.AfterID {
					continue
				}
				found = true
				if position.StatusPage == 0 {
					continue
				}
			}
			if used == job.PageLimit {
				pending := position
				pending.Kind, pending.Page, pending.ListingPage = "deployment_status", 1, position.Page
				pending.AfterID, pending.StatusPage, pending.ListDigest = id, 1, listDigest
				return result, items, pending.encode(), nil
			}
			kind := "deployment_detail"
			if source.Tool == "github" {
				kind = "deployment_status"
			}
			statusPage := position.StatusPage
			if statusPage == 0 {
				statusPage = 1
			}
			for ; statusPage <= 10000; statusPage++ {
				observed, err := read(kind, statusPage, id)
				if err != nil || observed.SourceNativeID != source.Scope ||
					(source.Tool == "github" && observed.SourceRepositoryURL != listed.SourceRepositoryURL) {
					return result, nil, "", traceError("deployment_page_227", collection.ErrIncomplete)
				}
				var statuses []json.RawMessage
				if kind == "deployment_detail" {
					if !observed.Complete || statusPage != 1 {
						return result, nil, "", traceError("deployment_page_232", collection.ErrIncomplete)
					}
					statuses = []json.RawMessage{observed.Payload}
				} else if json.Unmarshal(observed.Payload, &statuses) != nil || statuses == nil || len(statuses) > 10 {
					return result, nil, "", traceError("deployment_page_236", collection.ErrIncomplete)
				}
				limit := job.PageSize
				if limit > 10 {
					limit = 10
				}
				if !observed.Complete && len(statuses) != limit {
					return result, nil, "", traceError("deployment_page_243", collection.ErrIncomplete)
				}
				if len(statuses) == 0 && observed.Complete && statusPage == 1 {
					statuses = []json.RawMessage{nil}
				}
				for _, status := range statuses {
					verifiedDeployment := deployment
					if len(observed.Deployment) != 0 {
						verifiedDeployment = observed.Deployment
					}
					verifiedID, verifyErr := deploymentID(verifiedDeployment, source, listed.SourceRepositoryURL)
					if verifyErr != nil || verifiedID != id {
						return result, nil, "", traceError("deployment_detail_identity", collection.ErrIncomplete)
					}
					record, item, err := deploymentObservation(source, verifiedDeployment, status, listed.SourceRepositoryURL, observed.Commit)
					if err != nil || items[item.Key].Revision != "" {
						return result, nil, "", traceError("deployment_page_251", collection.ErrIncomplete)
					}
					total += len(record.Payload)
					if total > 64*1024*1024 {
						return result, nil, "", traceError("deployment_page_255", collection.ErrIncomplete)
					}
					result.Allowed = append(result.Allowed, record)
					items[item.Key] = item
				}
				if observed.Complete {
					break
				}
				if used == job.PageLimit {
					pending := position
					pending.Kind, pending.Page, pending.ListingPage = "deployment_status", statusPage+1, position.Page
					pending.AfterID, pending.StatusPage, pending.ListDigest = id, statusPage+1, listDigest
					return result, items, pending.encode(), nil
				}
			}
			position.AfterID, position.StatusPage, position.ListDigest = id, 0, listDigest
		}
		if !found {
			return result, nil, "", traceError("deployment_page_273", collection.ErrIncomplete)
		}
		position.AfterID, position.StatusPage, position.ListDigest = "", 0, ""
		if listed.Complete {
			return result, items, "", nil
		}
		if used == job.PageLimit {
			position.Page++
			return result, items, position.encode(), nil
		}
	}
	return result, nil, "", traceError("deployment_page_284", collection.ErrIncomplete)
}
