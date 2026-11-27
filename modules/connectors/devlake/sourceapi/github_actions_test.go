package sourceapi

import (
	"strings"
	"testing"
)

func TestActionsPageProducesAttemptQualifiedRunsAndJobs(t *testing.T) {
	page := `{"workflow_runs":[{"id":91,"run_attempt":2,"repository":{"id":42},"attempts":[` +
		`{"run":{"id":91,"run_attempt":1,"repository":{"id":42},"name":"CI","status":"completed","created_at":"2026-10-01T00:00:00Z"},` +
		`"jobs":[{"id":101,"run_id":91,"run_attempt":1,"name":"build","status":"completed","started_at":null}]},` +
		`{"run":{"id":91,"run_attempt":2,"repository":{"id":42},"name":"CI","status":"in_progress"},"jobs":[]}] }]}`
	records, err := DecodePage("github", "workflow_run", "42", []byte(page), 10, false)
	if err != nil || len(records) != 3 || records[0].ID != "91:1" || records[0].Kind != "workflow_run" ||
		records[1].ID != "91:1:101" || records[1].Kind != "workflow_job" || records[1].Created != nil ||
		records[2].ID != "91:2" || records[2].Status != "in_progress" || records[0].Revision == records[2].Revision {
		t.Fatalf("native attempt identities or nulls lost: %+v %v", records, err)
	}
	for _, bad := range []string{
		strings.Replace(page, `"id":42`, `"id":43`, 1),
		strings.Replace(page, `"run_attempt":2,"repository"`, `"run_attempt":3,"repository"`, 1),
		strings.Replace(page, `"run_id":91`, `"run_id":92`, 1),
	} {
		if _, err := DecodePage("github", "workflow_run", "42", []byte(bad), 10, false); err == nil {
			t.Fatal("foreign or ambiguous attempt accepted", bad)
		}
	}
}
