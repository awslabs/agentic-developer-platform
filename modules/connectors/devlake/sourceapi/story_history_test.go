package sourceapi

import (
	"bytes"
	"fmt"
	"strings"
	"testing"
)

const storyTime = "2026-10-01T01:02:03Z"

func storyEnvelope(parent string, records ...string) []byte {
	return []byte(fmt.Sprintf(`{"parent_id":"%s","records":[%s]}`, parent, strings.Join(records, ",")))
}

func TestStoryIssuesPreserveNativeBytesAndExcludePullRequests(test *testing.T) {
	issue := fmt.Sprintf(`{ "id":7,"number":3,"title":"Older story","state":"closed","created_at":"%s","updated_at":"%s" }`, storyTime, storyTime)
	pull := fmt.Sprintf(`{"id":8,"number":4,"pull_request":{"url":"https://example.test/pull/4"},"state":"closed","created_at":"%s","updated_at":"%s"}`, storyTime, storyTime)
	page := []byte("[" + issue + "," + pull + "]")
	items, err := DecodePage("github", "story_issue", "42", page, 2, false)
	if err != nil || len(items) != 1 || items[0].ID != "7" || items[0].Story.NativeNumber != "3" || !bytes.Equal(items[0].Raw, []byte(issue)) ||
		items[0].Story.HistoricalMembership != "unknown" || items[0].Story.RevisionKind != "provider_updated_at" ||
		len(items[0].Story.Gaps) != 1 || items[0].Story.Gaps[0] != "earlier_body_unavailable" {
		test.Fatalf("source bytes, earlier-body gap or issue counts changed: %+v %v", items, err)
	}
	for _, invalid := range [][]byte{
		[]byte("[" + issue + "," + issue + "]"),
		[]byte("[" + strings.Replace(issue, `"number":3`, `"number":0`, 1) + "]"),
		[]byte("[" + issue + "," + strings.Replace(issue, `"id":7`, `"id":9`, 1) + "]"),
		[]byte("[" + issue + "," + issue + "," + issue + "]"),
	} {
		if _, err := DecodePage("github", "story_issue", "42", invalid, 2, false); err == nil {
			test.Fatal("duplicate, malformed or over-limit issue accepted", string(invalid))
		}
	}
}

func TestStoryReviewsRetainReviewCommitSeparateFromMergeCommit(test *testing.T) {
	reviewed := strings.Repeat("a", 40)
	merged := strings.Repeat("b", 40)
	first := fmt.Sprintf(`{"id":201,"state":"APPROVED","commit_id":"%s","submitted_at":"%s"}`, reviewed, storyTime)
	second := fmt.Sprintf(`{"id":202,"state":"CHANGES_REQUESTED","commit_id":"%s","submitted_at":"%s"}`, reviewed, storyTime)
	reviews, err := DecodePage("github", "story_review", "42", storyEnvelope("91", first, second), 2, true)
	if err != nil || len(reviews) != 2 || reviews[0].Story.ReviewedSHA != reviewed || reviews[1].Status != "CHANGES_REQUESTED" ||
		!reviews[0].Private || reviews[0].Story.ParentID != "91" || reviews[0].Revision == "" {
		test.Fatalf("review identity, SHA or state lost: %+v %v", reviews, err)
	}
	event := fmt.Sprintf(`{"id":101,"event":"closed","issue_id":7,"created_at":"%s"}`, storyTime)
	events, err := DecodePage("github", "story_event", "42", storyEnvelope("7", event), 1, false)
	if err != nil || len(events) != 1 || events[0].Status != "closed" || events[0].Story.ParentID != "7" {
		test.Fatalf("native issue state event lost: %+v %v", events, err)
	}
	if _, err := DecodePage("github", "story_event", "42", storyEnvelope("8", event), 1, false); err == nil {
		test.Fatal("event from another issue accepted")
	}
	merge := fmt.Sprintf(`{"id":91,"number":4,"state":"closed","head":{"sha":"%s"},"merge_commit_sha":"%s",`+
		`"created_at":"%s","updated_at":"%s","merged_at":"%s"}`, reviewed, merged, storyTime, storyTime, storyTime)
	result, err := DecodePage("github", "story_merge", "42", storyEnvelope("7", merge), 1, false)
	if err != nil || len(result) != 1 || result[0].Story.HeadSHA != reviewed || result[0].Story.MergeSHA != merged ||
		result[0].Story.ReviewedSHA != "" || result[0].Merged == nil || result[0].Story.ParentID != "7" {
		test.Fatalf("reviewed and merged revisions were confused: %+v %v", result, err)
	}
	for _, invalid := range [][]byte{
		storyEnvelope("91", strings.Replace(first, reviewed, "not-a-sha", 1)),
		storyEnvelope("91", strings.Replace(first, `"id":201`, `"id":201,"pull_request_id":92`, 1)),
		storyEnvelope("91", first, first),
	} {
		if _, err := DecodePage("github", "story_review", "42", invalid, 2, false); err == nil {
			test.Fatal("invalid review or foreign parent accepted", string(invalid))
		}
	}
}

func TestGitLabStoryKeepsNumericProjectAndUnavailableApprovalHistory(test *testing.T) {
	issue := fmt.Sprintf(`{"id":7,"project_id":42,"iid":3,"title":"Older story","confidential":true,`+
		`"state":"closed","created_at":"%s","updated_at":"%s"}`, storyTime, storyTime)
	items, err := DecodePage("gitlab", "story_issue", "42", []byte("["+issue+"]"), 1, false)
	if err != nil || len(items) != 1 || !items[0].Private || items[0].Story.SourceID != "42" {
		test.Fatalf("GitLab project or confidentiality lost: %+v %v", items, err)
	}
	for _, scope := range []string{"43", "042", "-1"} {
		if _, err := DecodePage("gitlab", "story_issue", scope, []byte("["+issue+"]"), 1, false); err == nil {
			test.Fatal("foreign or malformed numeric project admitted", scope)
		}
	}
	stateEvent := fmt.Sprintf(`{"id":301,"state":"closed","created_at":"%s"}`, storyTime)
	events, err := DecodePage("gitlab", "story_event", "42", storyEnvelope("7", stateEvent), 1, false)
	if err != nil || events[0].Status != "closed" || events[0].Story.RevisionKind != "observation" {
		test.Fatalf("native state event lost or observation claimed as revision: %+v %v", events, err)
	}
	note := fmt.Sprintf(`{"id":302,"noteable_id":91,"body":"approved this merge request","system":true,"created_at":"%s"}`, storyTime)
	notes, err := DecodePage("gitlab", "story_note", "42", storyEnvelope("91", note), 1, false)
	if err != nil || notes[0].Status != "approved this merge request" || len(notes[0].Story.Gaps) != 1 ||
		notes[0].Story.Gaps[0] != "reviewed_commit_unavailable" {
		test.Fatalf("note identity or unavailable reviewed SHA lost: %+v %v", notes, err)
	}
	untrusted := strings.Replace(note, `"system":true`, `"system":false`, 1)
	comments, err := DecodePage("gitlab", "story_note", "42", storyEnvelope("91", untrusted), 1, false)
	if err != nil || comments[0].Status != "comment" {
		test.Fatalf("user note text masqueraded as provider approval: %+v %v", comments, err)
	}
	merge := fmt.Sprintf(`{"id":91,"iid":4,"project_id":42,"sha":"%s","merge_commit_sha":"%s",`+
		`"state":"merged","merged_at":"%s","updated_at":"%s"}`, strings.Repeat("a", 40), strings.Repeat("b", 40), storyTime, storyTime)
	merges, err := DecodePage("gitlab", "story_merge", "42", storyEnvelope("7", merge), 1, false)
	if err != nil || merges[0].Story.MergeSHA == merges[0].Story.HeadSHA ||
		len(merges[0].Story.Gaps) != 1 || merges[0].Story.Gaps[0] != "approval_history_unavailable" {
		test.Fatalf("GitLab approval history gap or merge SHA lost: %+v %v", merges, err)
	}
}
