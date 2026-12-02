package sourceapi

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strconv"
	"time"
)

type StoryProvenance struct {
	SourceID             string
	ParentID             string
	NativeID             string
	NativeNumber         string
	RevisionKind         string
	ReviewedSHA          string
	HeadSHA              string
	MergeSHA             string
	HistoricalMembership string
	Gaps                 []string
}

func storyID(value json.RawMessage) (string, error) {
	var number json.Number
	if json.Unmarshal(value, &number) != nil {
		return "", ErrSource
	}
	parsed, err := strconv.ParseUint(number.String(), 10, 63)
	if err != nil || parsed == 0 || strconv.FormatUint(parsed, 10) != number.String() {
		return "", ErrSource
	}
	return number.String(), nil
}

func storyString(fields map[string]json.RawMessage, key string) (string, error) {
	value := fields[key]
	if len(value) == 0 || string(value) == "null" {
		return "", nil
	}
	var text string
	if json.Unmarshal(value, &text) != nil {
		return "", ErrSource
	}
	return text, nil
}

func storySHA(fields map[string]json.RawMessage, key string) (string, error) {
	value, err := storyString(fields, key)
	if err != nil || value == "" {
		return value, err
	}
	decoded, err := hex.DecodeString(value)
	if err != nil || (len(decoded) != 20 && len(decoded) != 32) {
		return "", ErrSource
	}
	return value, nil
}

func decodeStoryPage(tool, kind, scope string, payload []byte, limit int, private bool) ([]Record, error) {
	if tool != "github" && tool != "gitlab" {
		return nil, ErrSource
	}
	if _, err := storyID(json.RawMessage(scope)); err != nil {
		return nil, ErrSource
	}
	var items []json.RawMessage
	parentID := ""
	if kind == "story_issue" {
		if decode(payload, &items) != nil {
			return nil, ErrSource
		}
	} else {
		var page struct {
			ParentID string            `json:"parent_id"`
			Records  []json.RawMessage `json:"records"`
		}
		if decode(payload, &page) != nil || page.Records == nil {
			return nil, ErrSource
		}
		if _, err := storyID(json.RawMessage(page.ParentID)); err != nil {
			return nil, ErrSource
		}
		parentID, items = page.ParentID, page.Records
	}
	if items == nil || len(items) > limit ||
		kind != "story_issue" && kind != "story_event" && kind != "story_review" && kind != "story_merge" && kind != "story_note" {
		return nil, ErrSource
	}
	if tool == "gitlab" && kind == "story_review" || tool == "github" && kind == "story_note" {
		return nil, ErrSource
	}
	result := make([]Record, 0, len(items))
	seen := map[string]bool{}
	seenNumbers := map[string]bool{}
	for _, raw := range items {
		var fields map[string]json.RawMessage
		if decode(raw, &fields) != nil || fields == nil {
			return nil, ErrSource
		}
		identifier, err := storyID(fields["id"])
		if err != nil || seen[identifier] {
			return nil, ErrSource
		}
		seen[identifier] = true
		record := Record{
			Kind: kind, ID: identifier, Raw: bytes.Clone(raw), Private: private,
			Story: &StoryProvenance{SourceID: scope, ParentID: parentID, NativeID: identifier, HistoricalMembership: "unknown"},
		}
		if tool == "gitlab" {
			if value, present := fields["project_id"]; present || kind == "story_issue" || kind == "story_merge" {
				projectID, projectErr := storyID(value)
				if projectErr != nil || projectID != scope {
					return nil, ErrSource
				}
			}
			if kind == "story_issue" || kind == "story_merge" {
				record.Story.NativeNumber, err = storyID(fields["iid"])
				if err != nil {
					return nil, ErrSource
				}
			}
			if string(fields["confidential"]) == "true" {
				record.Private = true
			}
		} else if kind == "story_issue" {
			record.Story.NativeNumber, err = storyID(fields["number"])
			if err != nil {
				return nil, ErrSource
			}
			if _, exists := fields["pull_request"]; exists {
				continue
			}
		} else if kind == "story_merge" {
			record.Story.NativeNumber, err = storyID(fields["number"])
			if err != nil {
				return nil, ErrSource
			}
		}
		if record.Story.NativeNumber != "" {
			if seenNumbers[record.Story.NativeNumber] {
				return nil, ErrSource
			}
			seenNumbers[record.Story.NativeNumber] = true
		}
		if kind != "story_issue" {
			foreign := "issue_id"
			if kind == "story_review" || kind == "story_note" {
				foreign = "pull_request_id"
			}
			if tool == "gitlab" && kind == "story_note" {
				foreign = "noteable_id"
			}
			if value, present := fields[foreign]; present && string(value) != "null" {
				link, linkErr := storyID(value)
				if linkErr != nil || link != parentID {
					return nil, ErrSource
				}
			}
		}
		record.Title, err = storyString(fields, "title")
		if err != nil {
			return nil, err
		}
		stateField := "state"
		if kind == "story_event" {
			stateField = "event"
			if tool == "gitlab" {
				stateField = "state"
			}
		}
		record.Status, err = storyString(fields, stateField)
		if err != nil || record.Status == "" && kind != "story_merge" && kind != "story_note" {
			return nil, ErrSource
		}
		record.Created, err = instant(fields["created_at"])
		if err != nil {
			return nil, err
		}
		record.Updated, err = instant(fields["updated_at"])
		if err != nil {
			return nil, err
		}
		if kind == "story_review" {
			record.Created, err = instant(fields["submitted_at"])
			if err != nil {
				return nil, err
			}
			record.Story.ReviewedSHA, err = storySHA(fields, "commit_id")
			if err != nil {
				return nil, err
			}
			if record.Story.ReviewedSHA == "" {
				record.Story.Gaps = append(record.Story.Gaps, "reviewed_commit_unavailable")
			}
		}
		if kind == "story_merge" {
			record.Merged, err = instant(fields["merged_at"])
			if err != nil {
				return nil, err
			}
			record.Story.HeadSHA, err = storySHA(fields, "sha")
			if tool == "github" {
				var head map[string]json.RawMessage
				if json.Unmarshal(fields["head"], &head) != nil || head == nil {
					return nil, ErrSource
				}
				record.Story.HeadSHA, err = storySHA(head, "sha")
			}
			if err != nil {
				return nil, err
			}
			record.Story.MergeSHA, err = storySHA(fields, "merge_commit_sha")
			if err != nil {
				return nil, err
			}
			if record.Merged != nil && record.Story.MergeSHA == "" {
				record.Story.Gaps = append(record.Story.Gaps, "merge_commit_unavailable")
			}
		}
		if kind == "story_note" {
			record.Status = "comment"
			body, bodyErr := storyString(fields, "body")
			if bodyErr != nil {
				return nil, bodyErr
			}
			if (body == "approved this merge request" || body == "unapproved this merge request") && string(fields["system"]) == "true" {
				record.Status = body
			}
			record.Story.Gaps = append(record.Story.Gaps, "reviewed_commit_unavailable")
		}
		if record.Created == nil && record.Updated == nil && record.Merged == nil {
			if kind != "story_review" && kind != "story_note" {
				return nil, ErrSource
			}
			record.Story.Gaps = append(record.Story.Gaps, "event_time_unavailable")
		}
		if record.Updated != nil {
			record.Revision = record.Updated.Format(time.RFC3339Nano)
		} else {
			digest := sha256.Sum256(raw)
			record.Revision = hex.EncodeToString(digest[:])
			record.Story.RevisionKind = "observation"
		}
		if record.Story.RevisionKind == "" {
			record.Story.RevisionKind = "provider_updated_at"
		}
		if kind == "story_issue" {
			record.Story.Gaps = append(record.Story.Gaps, "earlier_body_unavailable")
		}
		if tool == "gitlab" && kind == "story_merge" {
			record.Story.Gaps = append(record.Story.Gaps, "approval_history_unavailable")
		}
		result = append(result, record)
	}
	return result, nil
}
