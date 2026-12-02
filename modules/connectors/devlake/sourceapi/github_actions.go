package sourceapi

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strconv"
)

func decodeActionsRuns(scope string, payload []byte, limit int, private bool) ([]Record, error) {
	var page struct {
		WorkflowRuns []struct {
			ID         json.Number `json:"id"`
			RunAttempt int         `json:"run_attempt"`
			Repository struct {
				ID json.Number `json:"id"`
			} `json:"repository"`
			Attempts []struct {
				Run  json.RawMessage   `json:"run"`
				Jobs []json.RawMessage `json:"jobs"`
			} `json:"attempts"`
		} `json:"workflow_runs"`
	}
	if decode(payload, &page) != nil || page.WorkflowRuns == nil || limit > 10 || len(page.WorkflowRuns) > limit {
		return nil, ErrSource
	}
	repositoryID, err := strconv.ParseUint(scope, 10, 63)
	if err != nil || repositoryID == 0 || strconv.FormatUint(repositoryID, 10) != scope {
		return nil, ErrSource
	}
	result := []Record{}
	seen := map[string]bool{}
	for _, listed := range page.WorkflowRuns {
		if listed.Repository.ID.String() != scope || listed.RunAttempt < 1 || listed.RunAttempt > 5 || len(listed.Attempts) != listed.RunAttempt {
			return nil, ErrSource
		}
		runID, err := strconv.ParseUint(listed.ID.String(), 10, 63)
		if err != nil || runID == 0 || strconv.FormatUint(runID, 10) != listed.ID.String() {
			return nil, ErrSource
		}
		for index, attempt := range listed.Attempts {
			var detail struct {
				ID         json.Number `json:"id"`
				RunAttempt int         `json:"run_attempt"`
				Repository struct {
					ID json.Number `json:"id"`
				} `json:"repository"`
				Name      string          `json:"name"`
				Status    string          `json:"status"`
				CreatedAt json.RawMessage `json:"created_at"`
				UpdatedAt json.RawMessage `json:"updated_at"`
			}
			if decode(attempt.Run, &detail) != nil || detail.ID != listed.ID || detail.Repository.ID.String() != scope ||
				detail.RunAttempt != index+1 || detail.Status == "" || len(attempt.Jobs) > 100 {
				return nil, ErrSource
			}
			raw := bytes.Clone(attempt.Run)
			identity := listed.ID.String() + ":" + strconv.Itoa(index+1)
			created, err := instant(detail.CreatedAt)
			if err != nil {
				return nil, err
			}
			updated, err := instant(detail.UpdatedAt)
			if err != nil || seen[identity] {
				return nil, ErrSource
			}
			seen[identity] = true
			digest := sha256.Sum256(raw)
			result = append(result, Record{Kind: "workflow_run", ID: identity, Raw: raw, Private: private,
				Title: detail.Name, Status: detail.Status, Created: created, Updated: updated, Revision: hex.EncodeToString(digest[:])})
			for _, job := range attempt.Jobs {
				var fields struct {
					ID         json.Number     `json:"id"`
					RunID      json.Number     `json:"run_id"`
					RunAttempt int             `json:"run_attempt"`
					Name       string          `json:"name"`
					Status     string          `json:"status"`
					StartedAt  json.RawMessage `json:"started_at"`
					Completed  json.RawMessage `json:"completed_at"`
				}
				if decode(job, &fields) != nil || fields.RunID != listed.ID || fields.RunAttempt != index+1 || fields.Status == "" {
					return nil, ErrSource
				}
				jobID, err := strconv.ParseUint(fields.ID.String(), 10, 63)
				if err != nil || jobID == 0 || strconv.FormatUint(jobID, 10) != fields.ID.String() {
					return nil, ErrSource
				}
				jobIdentity := identity + ":" + fields.ID.String()
				if seen[jobIdentity] {
					return nil, ErrSource
				}
				seen[jobIdentity] = true
				started, err := instant(fields.StartedAt)
				if err != nil {
					return nil, err
				}
				completed, err := instant(fields.Completed)
				if err != nil {
					return nil, err
				}
				digest = sha256.Sum256(job)
				result = append(result, Record{Kind: "workflow_job", ID: jobIdentity, Raw: bytes.Clone(job), Private: private,
					Title: fields.Name, Status: fields.Status, Created: started, Updated: completed, Revision: hex.EncodeToString(digest[:])})
			}
		}
	}
	return result, nil
}
