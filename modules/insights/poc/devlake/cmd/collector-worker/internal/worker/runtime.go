package worker

import (
	"context"
	cryptorand "crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math/rand"
	"net/url"
	"sort"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/celldb"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/sourceapi"
)

type Cell struct {
	ID, DatabaseRef, RoleRef, ResourceID, Host, Database, Writer, Reader, Region, CAPath string
}

type Config struct {
	GatewayURL, Region, CellID, TenantID, JobID, ClaimKey string
	SchemaPath, BuildManifestPath                         string
	Cells                                                 []Cell
}

type Result struct {
	BatchID            string `json:"batch_id"`
	ContentDigest      string `json:"content_digest"`
	Items              int    `json:"items"`
	BatchAttemptID     string `json:"batch_attempt_id,omitempty"`
	ContinuationCursor string `json:"continuation_cursor,omitempty"`
}

type OpenPool func(celldb.Config) (*sql.DB, error)

func Poll(ctx context.Context, config Config, gateway *Gateway, open OpenPool, interval time.Duration) error {
	if config.CellID == "" || config.TenantID != "" || config.JobID != "" || config.ClaimKey != "" ||
		len(config.Cells) != 1 || config.Cells[0].ID != config.CellID || open == nil || interval < time.Millisecond {
		return ErrWork
	}
	claimant := make([]byte, 32)
	if _, err := cryptorand.Read(claimant); err != nil {
		return ErrWork
	}
	for {
		if err := ctx.Err(); err != nil {
			return nil
		}
		job, err := gateway.Pickup(ctx, config.CellID)
		if err != nil && !errors.Is(err, collection.ErrDisabled) {
			if ctx.Err() != nil {
				return nil
			}
			return err
		}
		if err == nil && job != nil {
			assigned := config
			assigned.TenantID, assigned.JobID = job.TenantID, job.JobID
			if job.Recovery {
				if job.AttemptID == "" || job.Fence < 1 || job.Receipt.BatchID == "" {
					return ErrWork
				}
				gateway.JobPath = "/internal/v1/collection-jobs/" + url.PathEscape(job.TenantID) + "/" + url.PathEscape(job.JobID)
				gateway.Claim = Claim{TenantID: job.TenantID, JobID: job.JobID, AttemptID: job.AttemptID, Fence: job.Fence, StoryHistory: job.StoryHistory, FeedMode: job.FeedMode, FeedGeneration: job.FeedGeneration}
				err = publishCompleted(ctx, assigned, gateway, open, nil, job.Receipt)
			} else {
				digest := sha256.Sum256([]byte("devlake-cell-claim\x00" + config.CellID + "\x00" + job.JobID + "\x00" + hex.EncodeToString(claimant)))
				assigned.ClaimKey = hex.EncodeToString(digest[:])
				jobContext, cancel := context.WithTimeout(ctx, 30*time.Minute)
				_, err = Run(jobContext, assigned, gateway, open)
				cancel()
			}
			if err != nil && !errors.Is(err, collection.ErrDisabled) {
				if ctx.Err() != nil {
					return nil
				}
				// A failed source must not restart the collector or delay other feeds
				// behind Kubernetes crash backoff. Admission/fencing still controls retries.
				log.Printf("collection_failed %s", FailureStage(err))
			}
		}
		jitter := time.Duration(rand.Intn(int(interval / 3)))
		timer := time.NewTimer(interval + jitter)
		select {
		case <-ctx.Done():
			timer.Stop()
			return nil
		case <-timer.C:
		}
	}
}

func Run(ctx context.Context, config Config, gateway *Gateway, open OpenPool) (result Result, returned error) {
	stage := "recover"
	defer func() {
		if returned != nil {
			returned = &StageError{Stage: stage, Err: returned}
		}
	}()
	if err := collection.CheckFlags(); err != nil {
		return result, err
	}
	if receipt, err := gateway.Recover(ctx, config.TenantID, config.JobID, config.ClaimKey); err != nil {
		return result, err
	} else if receipt != nil {
		if gateway.PublicationRequired {
			if open == nil {
				return *receipt, ErrWork
			}
			gateway.Claim = gateway.RecoveredClaim
			if err := publishCompleted(ctx, config, gateway, open, nil, *receipt); err != nil {
				return *receipt, err
			}
		}
		return *receipt, nil
	}
	stage = "manifest"
	digest, err := collection.PinnedManifestDigest(config.SchemaPath, config.BuildManifestPath)
	if err != nil {
		return result, err
	}
	stage = "admission"
	job, err := gateway.Admit(ctx, config.TenantID, config.JobID, config.ClaimKey)
	if err != nil {
		return result, err
	}
	sealedDurably := false
	finishContext := ctx
	defer func() {
		if returned != nil && !sealedDurably {
			_ = gateway.Finish(finishContext, "failed", Result{})
		}
	}()
	ctx, stopLease, cleanupLease := gateway.collectionLease(ctx)
	defer cleanupLease()
	if len(job.Sources) < 1 || len(job.Sources) > 20 || open == nil {
		return result, ErrWork
	}
	stage = "cell"
	target, err := selectCell(job, gateway.Contexts, config.Cells)
	if err != nil {
		return result, err
	}
	first := gateway.Contexts[job.Sources[0]]
	if config.CellID != "" && first.CellID != config.CellID {
		return result, ErrWork
	}
	poolConfig := celldb.Config{Host: target.Host, Database: target.Database, Username: target.Writer, Region: target.Region, CAPath: target.CAPath, MaxOpen: 2}
	stage = "database"
	writer, err := open(poolConfig)
	if err != nil {
		return result, err
	}
	defer writer.Close()
	poolConfig.Username = target.Reader
	reader, err := open(poolConfig)
	if err != nil {
		return result, err
	}
	defer reader.Close()
	migration := collection.SQLMigration{DB: writer, ResourceID: target.ResourceID}
	now := gateway.Claim.WindowEnd.UTC()
	if now.IsZero() || now.After(time.Now().UTC()) || time.Since(now) > 30*time.Minute {
		return result, ErrWork
	}
	stage = "schema_authority"
	if err := collection.Admit(ctx, job, gateway, migration, digest, now); err != nil {
		return result, err
	}
	var previous int64
	var state, operation, attempt string
	err = writer.QueryRowContext(ctx, "SELECT generation, state, operation_id, attempt_id FROM devlake_meta.collection_generations WHERE cell_id = $1", first.CellID).Scan(&previous, &state, &operation, &attempt)
	if err != nil && err != sql.ErrNoRows {
		return result, ErrWork
	}
	batchID := batchIdentity(config.JobID, gateway.Claim.AttemptID)
	if origin := sealedBatchAttempt(config.JobID, operation, attempt, state); origin != "" {
		sealedDurably = true
		batchID = batchIdentity(config.JobID, origin)
		batch, err := collection.LoadSealedBatch(ctx, reader, first.CellID, batchID)
		if err != nil {
			return result, err
		}
		result = Result{BatchID: batchID, ContentDigest: batch.ContentSHA256, Items: len(batch.Items)}
		if gateway.Claim.SourceRefresh {
			cursor, readErr := collection.ReadVerifiedCheckpoint(ctx, writer, reader, job.Sources[0])
			if readErr != nil {
				return result, readErr
			}
			if cursor == nil {
				return result, traceError("checkpoint_missing", collection.ErrIncomplete)
			}
			var next pageContinuation
			if json.Unmarshal([]byte(*cursor), &next) == nil && next.Kind != "" && next.Page > 0 {
				result.ContinuationCursor = *cursor
			}
		}
		if origin != gateway.Claim.AttemptID {
			result.BatchAttemptID = origin
		}
		if err := stopLease(); err != nil {
			return result, err
		}
		if err := gateway.Finish(ctx, "succeeded", result); err != nil {
			return result, err
		}
		if (job.StoryHistory || pipelineSelection(job.Sources) || jiraSnapshotSelection(job.Sources)) && result.ContinuationCursor == "" {
			if err := publishCompleted(ctx, config, gateway, open, reader, result); err != nil {
				return result, err
			}
		}
		return result, nil
	}
	if operation == config.JobID && attempt == gateway.Claim.AttemptID {
		previous--
	}
	stage = "generation"
	generation, err := collection.StartGeneration(ctx, writer, job, gateway, migration, digest, now, previous, config.JobID, gateway.Claim.AttemptID)
	if err != nil {
		return result, err
	}
	defer func() {
		if returned != nil && !sealedDurably {
			_, _ = writer.ExecContext(ctx, "SELECT devlake_meta.cancel_collection($1, $2)", first.CellID, generation)
		}
	}()
	var items []collection.BatchItem
	var checkpoints []collection.CheckpointUpdate
	if gateway.Claim.SourceRefresh && len(job.Sources) != 1 {
		return result, collection.ErrIncomplete
	}
	for _, source := range job.Sources {
		stage = "collect_source"
		var current collection.Reconciled
		var normalized map[collection.NativeKey]collection.BatchItem
		var continuation string
		var err error
		if gateway.Claim.SourceRefresh {
			prior, readErr := collection.ReadVerifiedCheckpoint(ctx, writer, reader, source)
			if readErr != nil {
				return result, readErr
			}
			if gateway.Claim.ContinuationCursor != "" &&
				(prior == nil || *prior != gateway.Claim.ContinuationCursor) {
				return result, traceError("checkpoint_cursor", collection.ErrIncomplete)
			}
			if source.FeedMode == "repository.deployments.v1" {
				current, normalized, continuation, err = collectDeployments(ctx, gateway, writer,
					source, job, generation, gateway.Claim.ContinuationCursor)
				for key, item := range normalized {
					item.PolicyVersion = fmt.Sprint(gateway.Contexts[source].PolicyRevision)
					normalized[key] = item
				}
			} else if job.StoryHistory {
				current, normalized, continuation, err = collectAndProcessStoryWindow(ctx, gateway, writer, reader,
					source, job, generation, gateway.Claim.ContinuationCursor, true)
			} else if source.Tool == "github" {
				current, normalized, continuation, err = collectAndProcessGithubWindow(ctx, gateway, writer,
					source, job, generation, gateway.Claim.ContinuationCursor, true)
			} else if source.Tool == "jira" {
				current, normalized, continuation, err = collectWindow(ctx, gateway, writer,
					source, job, generation, gateway.Claim.ContinuationCursor, true)
			} else {
				current, normalized, continuation, err = collectAndProcessNativeWindow(ctx, gateway, writer,
					source, job, generation, gateway.Claim.ContinuationCursor, true)
			}
		} else if job.StoryHistory {
			current, normalized, err = collectAndProcessStory(ctx, gateway, writer, reader, source, job, generation)
		} else if source.Tool == "github" {
			current, normalized, err = collectAndProcessGithub(ctx, gateway, writer, source, job, generation)
		} else if source.Tool != "jira" {
			current, normalized, err = collectAndProcessNative(ctx, gateway, writer, source, job, generation)
		} else {
			current, normalized, err = collect(ctx, gateway, writer, source, job, generation)
		}
		if err != nil {
			return result, err
		}
		checkpointCursor := gateway.Claim.AttemptID
		if continuation != "" {
			checkpointCursor = continuation
			result.ContinuationCursor = continuation
		}
		stage = "incremental_plan"
		plan, checkpoint, err := collection.PlanPersistedIncremental(ctx, writer, reader, job.Sources, source, generation,
			gateway, collection.SQLGenerationReader{DB: writer}, current, checkpointCursor,
			!gateway.Claim.SourceRefresh && fullSourceEnumeration(job), job.Cutoff.UTC(), now)
		if err != nil {
			return result, err
		}
		if !job.StoryHistory && pipelineSelection(job.Sources) && !gateway.Claim.SourceRefresh {
			plan, err = pipelineSnapshotPlan(source, plan, current)
			if err != nil {
				return result, err
			}
		}
		var upserts []collection.BatchItem
		for _, change := range plan.Changes {
			if change.Action == "upsert" {
				upserts = append(upserts, normalized[change.Key])
			}
		}
		fieldMap := "provider-native-v1"
		if job.StoryHistory {
			fieldMap = "story-history/1"
		} else if source.FeedMode == "repository.deployments.v1" {
			fieldMap = "repository-deployments/1"
		} else if source.Tool == "github" && pipelineSelection(job.Sources) {
			fieldMap = "github-actions-v1"
		} else if source.Tool != "github" && source.Tool != "jira" {
			fieldMap = "devlake-pinned"
		}
		stage = "prepare_items"
		prepared, err := collection.PrepareIncrementalItems(plan, upserts, fmt.Sprint(gateway.Contexts[source].PolicyRevision), fieldMap, "schema-v2")
		if err != nil {
			return result, err
		}
		items = append(items, prepared...)
		checkpoints = append(checkpoints, checkpoint)
		// A checkpoint proves collection, not publication. Seal every currently
		// authorized observation in a partial feed batch, including unchanged
		// records retained by a previous collector that deferred publication.
		if gateway.Claim.SourceRefresh && continuation != "" &&
			(source.FeedMode == "pipeline.runs.v1" || source.FeedMode == "repository.deployments.v1") {
			items = completedRefreshItems(items, nil, current, normalized)
		}
		if gateway.Claim.SourceRefresh && continuation == "" && (pipelineSelection(job.Sources) || jiraSnapshotSelection(job.Sources)) {
			history, readErr := collection.ReadCollectedDomainHistory(ctx, reader, job.Sources, gateway, job.Cutoff.UTC(), now)
			if readErr != nil {
				return result, readErr
			}
			items = completedRefreshItems(items, history.Items, current, normalized)
		}
		if source.Tool == "github" && source.FeedMode == "pipeline.runs.v1" {
			// Older pipeline scans also retained legacy issue/PR records. They
			// belong to the story feed and cannot be published as pipeline evidence.
			items = githubPipelineItems(items)
		}
	}
	if jiraSnapshotSelection(job.Sources) && result.ContinuationCursor == "" {
		issues := items[:0]
		for _, item := range items {
			if item.Key.Kind == "issue" {
				issues = append(issues, item)
			}
		}
		items = issues
	}
	stage = "prepare_batch"
	batch, err := collection.PrepareSourceBatch(batchID, first.CellID, generation, items, job.Sources)
	if err != nil {
		return result, err
	}
	var legacyItems []collection.BatchItem
	for _, item := range batch.Items {
		if !job.StoryHistory && item.Key.Kind != "deployment_observation" && (item.Key.Tool == "jira" || item.Key.Tool == "github" && item.Key.Kind != "cicd_pipelines" && item.Key.Kind != "cicd_tasks") {
			legacyItems = append(legacyItems, item)
		}
	}
	stage = "seal_batch"
	sealed, err := collection.PersistAndSealPreparedBatch(ctx, writer, job.Sources, gateway, batch, checkpoints,
		func(transaction *sql.Tx) error { return persist(ctx, transaction, legacyItems) })
	if err != nil {
		return result, err
	}
	sealedDurably = true
	stage = "read_batch"
	if err := collection.ReadSealedBatch(ctx, reader, batch); err != nil {
		return result, err
	}
	stage = "read_domain"
	if !job.StoryHistory {
		if _, err := collection.QueryCollectedDomain(ctx, reader, job.Sources, gateway, job.Cutoff.UTC(), now); err != nil {
			return result, err
		}
	}
	result = Result{BatchID: batchID, ContentDigest: sealed, Items: len(items), ContinuationCursor: result.ContinuationCursor}
	if err := stopLease(); err != nil {
		return result, err
	}
	if err := gateway.Finish(ctx, "succeeded", result); err != nil {
		return result, err
	}
	if (job.StoryHistory || pipelineSelection(job.Sources) || jiraSnapshotSelection(job.Sources)) && result.ContinuationCursor == "" {
		if err := publishCompleted(ctx, config, gateway, open, reader, result); err != nil {
			return result, err
		}
	}
	return result, nil
}

func completedRefreshItems(items, history []collection.BatchItem, current collection.Reconciled,
	normalized map[collection.NativeKey]collection.BatchItem) []collection.BatchItem {
	selected := make(map[collection.NativeKey]bool, len(items)+len(history))
	for _, item := range items {
		selected[item.Key] = true
	}
	for _, record := range current.Exclusions {
		selected[record.Key] = true
	}
	for _, record := range current.Allowed {
		if !selected[record.Key] {
			items = append(items, normalized[record.Key])
			selected[record.Key] = true
		}
	}
	for _, item := range history {
		if !selected[item.Key] {
			items = append(items, item)
			selected[item.Key] = true
		}
	}
	return items
}

func pipelineSelection(sources []collection.Source) bool {
	if len(sources) < 1 || len(sources) > 20 {
		return false
	}
	for _, source := range sources {
		if source.Tool != "gitlab" && source.Tool != "jenkins" && source.Tool != "github" {
			return false
		}
	}
	return true
}

func fullSourceEnumeration(job collection.Job) bool {
	return !job.StoryHistory
}

func jiraSnapshotSelection(sources []collection.Source) bool {
	return len(sources) == 1 && sources[0].Tool == "jira" && sources[0].FeedMode == "backlog.issue_snapshot.v1"
}

func publishCompleted(ctx context.Context, config Config, gateway *Gateway, open OpenPool, existing *sql.DB, receipt Result) (returned error) {
	stage := "publication_export"
	defer func() {
		if returned != nil {
			returned = traceError(stage, returned)
		}
	}()
	continuation, sources, err := gateway.Export(ctx, receipt)
	if err != nil {
		return err
	}
	if gateway.Claim.StoryHistory {
		for _, source := range sources {
			if source.Tool != "github" && source.Tool != "gitlab" {
				return ErrWork
			}
		}
	} else if !pipelineSelection(sources) && !jiraSnapshotSelection(sources) {
		return nil
	}
	stage = "publication_reader"
	reader := existing
	if reader == nil {
		target, err := selectCell(collection.Job{Sources: sources}, gateway.Contexts, config.Cells)
		if err != nil {
			return err
		}
		reader, err = open(celldb.Config{Host: target.Host, Database: target.Database, Username: target.Reader,
			Region: target.Region, CAPath: target.CAPath, MaxOpen: 2})
		if err != nil {
			return err
		}
		defer reader.Close()
	}
	stage = "publication_batch"
	batch, err := collection.LoadSealedBatch(ctx, reader, continuation.CellID, receipt.BatchID)
	if err != nil || batch.ContentSHA256 != receipt.ContentDigest || len(batch.Items) != receipt.Items || len(batch.SourceKeys) != len(sources) {
		return ErrWork
	}
	owned := make(map[string]bool, len(sources))
	for _, source := range sources {
		owned[collection.SourceCheckpointKey(source)] = true
	}
	for _, key := range batch.SourceKeys {
		if !owned[key] {
			return ErrWork
		}
	}
	stage = "publication_pages"
	export, err := collection.PrepareAuthorizedExport(batch, sources)
	if err != nil {
		return err
	}
	var pages []collection.AuthorizedExportPage
	var cursor string
	items, totalBytes := 0, 0
	for {
		page, err := export.Page(ctx, cursor, collection.MaxExportPageItems, collection.MaxExportPageBytes, gateway)
		if err != nil {
			return err
		}
		encoded, err := json.Marshal(page)
		if err != nil {
			return ErrWork
		}
		totalBytes += len(encoded)
		items += len(page.Page.Items)
		if totalBytes > 100*1024*1024 || items > receipt.Items || len(pages) > 1000 ||
			page.Page.BatchID != receipt.BatchID || page.Page.ManifestSHA256 != receipt.ContentDigest {
			return ErrWork
		}
		pages = append(pages, page)
		if page.Page.Complete {
			break
		}
		if page.Page.NextCursor == "" || page.Page.NextCursor == cursor {
			return ErrWork
		}
		cursor = page.Page.NextCursor
	}
	if items != receipt.Items {
		return ErrWork
	}
	stage = "publication_upload"
	return gateway.Publish(ctx, continuation.PublicationURL, continuation.PublicationToken, batch.Generation, pages)
}

func selectCell(job collection.Job, contexts map[collection.Source]SourceContext, cells []Cell) (*Cell, error) {
	if len(job.Sources) == 0 || len(job.Sources) > 20 || len(contexts) != len(job.Sources) || len(cells) == 0 {
		return nil, ErrWork
	}
	first, exists := contexts[job.Sources[0]]
	if !exists || first.CellID == "" || first.Destination.DatabaseRef == "" || first.Destination.RoleRef == "" {
		return nil, ErrWork
	}
	bindings := make(map[string]bool, len(job.Sources))
	for _, source := range job.Sources {
		current, exists := contexts[source]
		if !exists || bindings[source.BindingID] || source.CellID != first.CellID || current.CellID != first.CellID ||
			current.TenantID != source.TenantID || source.TenantID != job.Sources[0].TenantID ||
			source.ProjectID != job.Sources[0].ProjectID ||
			source.Consumer != job.Sources[0].Consumer || current.Destination != first.Destination ||
			current.Provider != source.Tool || current.ProjectID != source.ProjectID ||
			current.Consumer != source.Consumer || current.BindingID != source.BindingID ||
			current.BindingRevision != source.BindingRevision || current.SourceGeneration != source.BindingGeneration ||
			current.GrantID != source.GrantID || current.Handle == "" {
			return nil, ErrWork
		}
		bindings[source.BindingID] = true
	}
	var target *Cell
	for index := range cells {
		candidate := &cells[index]
		if candidate.DatabaseRef == first.Destination.DatabaseRef && candidate.RoleRef == first.Destination.RoleRef {
			if candidate.ID != "" && candidate.ID != first.CellID {
				return nil, ErrWork
			}
			if target != nil {
				return nil, ErrWork
			}
			target = candidate
		}
	}
	if target == nil || target.Writer == "" || target.Reader == "" || target.Writer == target.Reader ||
		target.ResourceID == "" {
		return nil, ErrWork
	}
	return target, nil
}

func batchIdentity(job, attempt string) string {
	digest := sha256.Sum256([]byte(job + "\x00" + attempt))
	encoded := hex.EncodeToString(digest[:16])
	return encoded[:8] + "-" + encoded[8:12] + "-" + encoded[12:16] + "-" + encoded[16:20] + "-" + encoded[20:]
}

func sealedBatchAttempt(job, operation, attempt, state string) string {
	if operation == job && state == "sealed" {
		return attempt
	}
	return ""
}

type collectionPageKind struct {
	kind  string
	limit int
}

func pageKinds(tool string, pageSize int, feedMode ...string) ([]collectionPageKind, error) {
	if pageSize < 1 || pageSize > 100 {
		return nil, ErrWork
	}
	var kinds []string
	switch tool {
	case "github":
		kinds = []string{"repository", "issue", "pull_request", "workflow_run"}
		if len(feedMode) == 1 && feedMode[0] == "pipeline.runs.v1" {
			kinds = []string{"repository", "workflow_run"}
		}
	case "jira":
		kinds = []string{"board", "issue"}
	case "sonarqube":
		kinds = []string{"project", "issue"}
	case "argocd":
		kinds = []string{"application", "sync_operation"}
	case "jenkins":
		kinds = []string{"job", "build"}
	case "slack":
		kinds = []string{"channel", "channel_message"}
	case "linear":
		kinds = []string{"team", "issue"}
	case "pagerduty":
		kinds = []string{"service", "incident"}
	case "gitlab":
		kinds = []string{"pipeline_detail"}
	default:
		return nil, ErrWork
	}
	result := make([]collectionPageKind, 0, len(kinds))
	for _, kind := range kinds {
		limit := pageSize
		if kind == "workflow_run" {
			limit = 1
		}
		if kind == "pipeline_detail" && limit > 10 {
			limit = 10
		}
		result = append(result, collectionPageKind{kind: kind, limit: limit})
	}
	return result, nil
}

func githubPipelineItems(items []collection.BatchItem) []collection.BatchItem {
	result := make([]collection.BatchItem, 0, len(items))
	for _, item := range items {
		switch item.Key.Kind {
		case "repository", "cicd_pipelines", "cicd_tasks":
			result = append(result, item)
		}
	}
	return result
}

func storyPageKinds(tool string, pageSize int) ([]collectionPageKind, error) {
	if pageSize < 1 || pageSize > 100 {
		return nil, ErrWork
	}
	var kinds []string
	switch tool {
	case "github":
		kinds = []string{"story_issue", "story_event", "story_merge", "story_review"}
	case "gitlab":
		kinds = []string{"story_issue", "story_event", "story_merge", "story_note"}
	default:
		return nil, ErrWork
	}
	result := make([]collectionPageKind, 0, len(kinds))
	for _, kind := range kinds {
		result = append(result, collectionPageKind{kind: kind, limit: pageSize})
	}
	return result, nil
}

func collect(ctx context.Context, gateway *Gateway, writer *sql.DB, source collection.Source, job collection.Job, generation int64) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, error) {
	result, items, _, err := collectWindow(ctx, gateway, writer, source, job, generation, "", false)
	if err != nil && !job.StoryHistory {
		return collection.Reconciled{}, nil, err
	}
	return result, items, err
}

type pageContinuation struct {
	Kind           string    `json:"kind"`
	Parent         string    `json:"parent,omitempty"`
	Page           int       `json:"page"`
	Cutoff         time.Time `json:"cutoff"`
	Until          time.Time `json:"until"`
	Digest         string    `json:"digest,omitempty"`
	PreviousDigest string    `json:"previous_digest,omitempty"`
	Updated        time.Time `json:"updated"`
	NativeID       string    `json:"native_id,omitempty"`
	FeedMode       string    `json:"feed_mode,omitempty"`
	FeedGeneration int64     `json:"feed_generation,omitempty"`
}

func (cursor pageContinuation) encode(kind string, page int) string {
	cursor.Kind, cursor.Page = kind, page
	encoded, _ := json.Marshal(cursor)
	return string(encoded)
}

func collectWindow(ctx context.Context, gateway *Gateway, writer *sql.DB, source collection.Source, job collection.Job,
	generation int64, startCursor string, refresh bool, history ...collection.BatchItem) (collection.Reconciled, map[collection.NativeKey]collection.BatchItem, string, error) {
	result := collection.Reconciled{}
	items := map[collection.NativeKey]collection.BatchItem{}
	seen := map[collection.NativeKey]bool{}
	nativePulls := map[string]collection.NativeKey{}
	nativeReferences := map[collection.NativeKey]string{}
	kinds, err := pageKinds(source.Tool, job.PageSize, source.FeedMode)
	if job.StoryHistory {
		kinds, err = storyPageKinds(source.Tool, job.PageSize)
	}
	if err != nil {
		return result, nil, "", traceError("source_page_643", err)
	}
	until := gateway.Claim.WindowEnd
	if until.IsZero() {
		until = time.Now().UTC()
	}
	start := pageContinuation{Kind: kinds[0].kind, Page: 1, Cutoff: job.Cutoff, Until: until,
		FeedMode: source.FeedMode, FeedGeneration: func() int64 {
			if source.FeedMode != "" {
				return source.BindingGeneration
			}
			return 0
		}()}
	expectedGeneration := start.FeedGeneration
	if startCursor != "" {
		if !refresh || json.Unmarshal([]byte(startCursor), &start) != nil || start.Page < 1 || start.Page > 10000 {
			return result, nil, "", traceError("source_page_659", collection.ErrIncomplete)
		}
		var saved pageContinuation
		_ = json.Unmarshal([]byte(startCursor), &saved)
		if saved.FeedMode != source.FeedMode || saved.FeedGeneration != expectedGeneration {
			return result, nil, "", traceError("source_page_664", collection.ErrIncomplete)
		}
		if saved.Cutoff.IsZero() || saved.Until.IsZero() {
			start = pageContinuation{Kind: kinds[0].kind, Page: 1, Cutoff: job.Cutoff, Until: until,
				FeedMode: source.FeedMode, FeedGeneration: saved.FeedGeneration}
		} else if !start.Cutoff.Equal(job.Cutoff) || start.Until.Before(start.Cutoff) || start.Until.After(until) {
			return result, nil, "", traceError("source_page_670", collection.ErrIncomplete)
		}
	}
	progress := start
	if progress.Digest == "" {
		digest := sha256.Sum256(nil)
		progress.Digest = hex.EncodeToString(digest[:])
	}
	found := false
	nextCursor := ""
	used, total := 0, 0
	byteLimit := 100 * 1024 * 1024
	if refresh || job.StoryHistory {
		byteLimit = 64 * 1024 * 1024
	}
	var storyParents, reviewParents []StoryParent
	// A continuation resumes nested pages from already sealed, source-verified
	// parent records. Do not embed an unbounded parent list in the cursor.
	for _, item := range history {
		var record sourceapi.Record
		if json.Unmarshal(item.NormalizedBytes, &record) != nil || record.Story == nil {
			continue
		}
		if record.Kind == "story_issue" {
			storyParents = append(storyParents, StoryParent{ID: record.ID, Number: record.Story.NativeNumber, StoryID: record.ID, StoryNumber: record.Story.NativeNumber})
		} else if record.Kind == "story_merge" {
			reviewParents = append(reviewParents, StoryParent{ID: record.ID, Number: record.Story.NativeNumber, StoryID: record.Story.ParentID})
		}
	}
	for i := range reviewParents {
		for _, story := range storyParents {
			if story.ID == reviewParents[i].StoryID {
				reviewParents[i].StoryNumber = story.Number
				break
			}
		}
	}
	for index, spec := range kinds {
		kind := spec.kind
		if kind == start.Kind {
			found = true
		}
		if !found {
			continue
		}
		firstPage := 1
		if kind == start.Kind {
			firstPage = start.Page
		}
		parents := []StoryParent{{}}
		if job.StoryHistory && kind != "story_issue" {
			parents = storyParents
			if kind == "story_review" || kind == "story_note" {
				parents = reviewParents
			}
		}
		if job.StoryHistory && kind != "story_issue" {
			unique := make(map[string]StoryParent)
			for _, parent := range parents {
				unique[parent.ID] = parent
			}
			parents = nil
			for _, parent := range unique {
				parents = append(parents, parent)
			}
			sort.Slice(parents, func(i, j int) bool { return parents[i].ID < parents[j].ID })
		}
		parentFound := start.Parent == "" || kind != start.Kind
		for parentIndex, parent := range parents {
			if !parentFound {
				if parent.ID != start.Parent {
					continue
				}
				parentFound = true
			} else if kind == start.Kind && start.Parent != "" && parent.ID != start.Parent {
				firstPage = 1
			}
			for page := firstPage; ; page++ {
				used++
				if used > job.PageLimit || page > 10000 {
					return result, nil, "", traceError("source_page_709", collection.ErrIncomplete)
				}
				var records []sourceapi.Record
				var response Page
				_, err := collection.FetchFencedPage(ctx, source, generation, gateway, collection.SQLGenerationReader{DB: writer},
					func(ctx context.Context) (collection.NativePage, error) {
						var err error
						if job.StoryHistory && kind != "story_issue" {
							response, err = gateway.StoryPage(ctx, source, kind, page, spec.limit, parent)
						} else {
							response, err = gateway.Page(ctx, source, kind, page, spec.limit)
						}
						if err != nil {
							return collection.NativePage{}, traceError("source_page_722", err)
						}
						records, err = sourceapi.DecodePage(source.Tool, kind, source.Scope, response.Payload, spec.limit, response.Private && !privateCollection(gateway.Contexts[source]))
						return collection.NativePage{}, traceError("source_page_725", err)
					})
				if err != nil {
					return result, nil, "", traceError("source_page_728", err)
				}
				if !response.Complete && (len(records) == 0 || !refresh && used == job.PageLimit) {
					return result, nil, "", traceError("source_page_731", collection.ErrIncomplete)
				}
				windowExcluded := map[string]bool{}
				if refresh && kind == "workflow_run" {
					windowExcluded = githubWindowExclusions(records, start.Until)
				}
				for _, record := range records {
					key := collection.NativeKey{CellID: source.CellID, TenantID: source.TenantID, ProjectID: source.ProjectID,
						Tool: source.Tool, ConnectionID: source.ConnectionID, Scope: source.Scope, Kind: record.Kind, NativeID: record.ID}
					total += len(record.Raw)
					if total > byteLimit || seen[key] && !refresh {
						return result, nil, "", traceError("source_page_738", collection.ErrIncomplete)
					}
					if refresh && (record.Updated != nil && record.Updated.After(start.Until) || windowExcluded[record.ID]) {
						if !seen[key] {
							result.Exclusions = append(result.Exclusions, collection.Exclusion{Key: key, Reason: "out_of_scope"})
							seen[key] = true
						}
						continue
					}
					if refresh {
						updated := time.Time{}
						if record.Updated != nil {
							updated = record.Updated.UTC()
						}
						identity, _ := json.Marshal([]string{progress.Digest, record.Kind, record.ID, updated.Format(time.RFC3339Nano), record.Revision})
						digest := sha256.Sum256(identity)
						progress.Digest = hex.EncodeToString(digest[:])
						if updated.After(progress.Updated) || updated.Equal(progress.Updated) && record.ID > progress.NativeID {
							progress.Updated, progress.NativeID = updated, record.ID
						}
						if seen[key] {
							continue
						}
					}
					seen[key] = true
					if record.Private {
						result.Exclusions = append(result.Exclusions, collection.Exclusion{Key: key, Reason: "private"})
						continue
					}
					if (kind == "issue" || kind == "pull_request") && record.Updated.Before(job.Cutoff) {
						result.Exclusions = append(result.Exclusions, collection.Exclusion{Key: key, Reason: "out_of_scope"})
						continue
					}
					if job.StoryHistory {
						switch kind {
						case "story_issue":
							if record.Story == nil || record.Story.NativeNumber == "" {
								return result, nil, "", traceError("source_page_775", collection.ErrIncomplete)
							}
							storyParents = append(storyParents, StoryParent{ID: record.ID, Number: record.Story.NativeNumber,
								StoryID: record.ID, StoryNumber: record.Story.NativeNumber})
						case "story_merge":
							if record.Story == nil || record.Story.ParentID != parent.ID || record.Story.NativeNumber == "" {
								return result, nil, "", traceError("source_page_781", collection.ErrIncomplete)
							}
							reviewParents = append(reviewParents, StoryParent{ID: record.ID, Number: record.Story.NativeNumber,
								StoryID: parent.ID, StoryNumber: parent.Number})
						default:
							if record.Story == nil || record.Story.ParentID != parent.ID {
								return result, nil, "", traceError("source_page_787", collection.ErrIncomplete)
							}
						}
					}
					result.Allowed = append(result.Allowed, collection.NativeRecord{Key: key, Revision: record.Revision, Payload: record.Raw})
					var normalized any
					switch kind {
					case "story_issue", "story_event", "story_review", "story_merge", "story_note":
						normalized = record
					case "issue":
						status := map[string]string{"open": "todo", "closed": "done", "To Do": "todo", "In Progress": "in_progress", "Done": "done"}[record.Status]
						if status == "" {
							status = "unavailable"
						}
						normalized = collection.CommonIssue{Key: key, Revision: record.Revision, FieldMap: "provider-native-v1", Native: record.Raw,
							Title: record.Title, OriginalStatus: record.Status, CommonStatus: status, CreatedAt: record.Created, UpdatedAt: record.Updated}
					case "pull_request":
						normalized = collection.PullRequest{Key: key, CreatedAt: record.Created, MergedAt: record.Merged, Merged: record.Merged != nil}
					default:
						normalized = struct {
							Key  collection.NativeKey
							Name string
						}{key, record.Title}
					}
					encoded, err := json.Marshal(normalized)
					if err != nil {
						return result, nil, "", traceError("source_page_813", err)
					}
					items[key] = collection.BatchItem{Key: key, Revision: record.Revision, NativeBytes: record.Raw, NormalizedBytes: encoded,
						PolicyVersion: fmt.Sprint(gateway.Contexts[source].PolicyRevision), FieldMapVersion: "provider-native-v1", SchemaVersion: "schema-v2"}
					if source.Tool == "github" && kind == "pull_request" && record.URL != "" {
						if _, duplicate := nativePulls[record.URL]; duplicate {
							return result, nil, "", traceError("source_page_819", collection.ErrIncomplete)
						}
						nativePulls[record.URL] = key
					}
					if source.Tool == "github" && kind == "issue" && record.PullURL != "" {
						nativeReferences[key] = record.PullURL
					}
				}
				if refresh && job.StoryHistory && used == job.PageLimit {
					progress.Parent = ""
					if !response.Complete {
						progress.Parent = parent.ID
						nextCursor = progress.encode(kind, page+1)
					} else if parentIndex+1 < len(parents) {
						progress.Parent = parents[parentIndex+1].ID
						nextCursor = progress.encode(kind, 1)
					} else if index < len(kinds)-1 {
						nextCursor = progress.encode(kinds[index+1].kind, 1)
					}
					goto collected
				}
				if response.Complete {
					if refresh && used == job.PageLimit && index < len(kinds)-1 {
						nextCursor = progress.encode(kinds[index+1].kind, 1)
						goto collected
					}
					break
				}
				if used == job.PageLimit {
					if !refresh {
						return result, nil, "", traceError("source_page_836", collection.ErrIncomplete)
					}
					nextCursor = progress.encode(kind, page+1)
					goto collected
				}
			}
		}
		if !parentFound {
			return result, nil, "", traceError("story_parent_missing", collection.ErrIncomplete)
		}
		if job.StoryHistory && kind == "story_issue" && len(storyParents) == 0 {
			if refresh {
				return result, items, "", nil
			}
			return result, nil, "", traceError("source_page_844", collection.ErrIncomplete)
		}
	}
	if !found {
		return result, nil, "", traceError("source_page_848", collection.ErrIncomplete)
	}
collected:
	if refresh && nextCursor == "" && (progress.PreviousDigest == "" || progress.Digest != progress.PreviousDigest) {
		progress.Parent = ""
		progress.PreviousDigest, progress.Digest = progress.Digest, ""
		progress.Updated, progress.NativeID = time.Time{}, ""
		nextCursor = progress.encode(kinds[0].kind, 1)
	}
	for key, reference := range nativeReferences {
		if target, exists := nativePulls[reference]; exists {
			item := items[key]
			item.Links = []collection.EvidenceLink{{From: key, To: target, Relation: "source-reference", NativeEvidenceID: reference}}
			items[key] = item
		}
	}
	return result, items, nextCursor, nil
}

func persist(ctx context.Context, transaction *sql.Tx, items []collection.BatchItem) error {
	for _, item := range items {
		var rawTable, domainTable string
		switch item.Key.Tool + ":" + item.Key.Kind {
		case "github:repository":
			rawTable, domainTable = "_raw_github_scopes", "repos"
		case "github:issue":
			rawTable, domainTable = "_raw_github_api_issues", "issues"
		case "github:pull_request":
			rawTable, domainTable = "_raw_github_api_pull_requests", "pull_requests"
		case "jira:board":
			rawTable, domainTable = "_raw_jira_api_boards", "boards"
		case "jira:issue":
			rawTable, domainTable = "_raw_jira_api_issues", "issues"
		default:
			return collection.ErrMapping
		}
		key, _ := json.Marshal(item.Key)
		digest := sha256.Sum256(key)
		identity := hex.EncodeToString(digest[:])
		if _, err := transaction.ExecContext(ctx, "DELETE FROM public."+rawTable+" WHERE params = $1", identity); err != nil {
			return err
		}
		if _, err := transaction.ExecContext(ctx, "DELETE FROM public."+domainTable+" WHERE id = $1", identity); err != nil {
			return err
		}
		if item.RemovalReason != "" {
			continue
		}
		var rawID int64
		if err := transaction.QueryRowContext(ctx, "INSERT INTO public."+rawTable+" (params, data, input, created_at) VALUES ($1, $2, $3::json, now()) RETURNING id", identity, item.NativeBytes, key).Scan(&rawID); err != nil {
			return err
		}
		if domainTable == "issues" {
			var issue collection.CommonIssue
			if json.Unmarshal(item.NormalizedBytes, &issue) != nil {
				return collection.ErrMapping
			}
			if _, err := transaction.ExecContext(ctx, "INSERT INTO public.issues (id, title, original_status, status, _raw_data_table, _raw_data_id) VALUES ($1, $2, $3, $4, $5, $6)", identity, issue.Title, issue.OriginalStatus, issue.CommonStatus, rawTable, rawID); err != nil {
				return err
			}
		} else {
			if _, err := transaction.ExecContext(ctx, "INSERT INTO public."+domainTable+" (id, _raw_data_table, _raw_data_id) VALUES ($1, $2, $3)", identity, rawTable, rawID); err != nil {
				return err
			}
		}
	}
	return nil
}
