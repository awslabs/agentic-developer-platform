package worker

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func TestVersionedCursorRejectsForeignFeedBeforeSourceRead(t *testing.T) {
	cutoff := time.Now().UTC().Add(-time.Hour)
	job := collection.Job{Cutoff: cutoff, PageSize: 10, PageLimit: 1}
	source := collection.Source{Tool: "github", FeedMode: "pipeline.runs.v1", BindingGeneration: 2}
	gateway := &Gateway{Claim: Claim{WindowEnd: time.Now().UTC()}}
	for _, cursor := range []string{
		`{"kind":"workflow_run","page":2,"feed_mode":"repository.story_history.v1","feed_generation":2}`,
		`{"kind":"workflow_run","page":2,"feed_mode":"pipeline.runs.v1","feed_generation":1}`,
		`{"kind":"workflow_run","page":2}`,
	} {
		_, _, _, err := collectWindow(context.Background(), gateway, nil, source, job, 1, cursor, true)
		if !errors.Is(err, collection.ErrIncomplete) {
			t.Fatalf("foreign cursor %s reached source: %v", cursor, err)
		}
	}
}
