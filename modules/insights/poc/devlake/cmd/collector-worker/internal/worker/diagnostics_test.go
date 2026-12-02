package worker

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

func TestFailureStageDoesNotExposeCause(t *testing.T) {
	if traceError("source", nil) != nil {
		t.Fatal("successful calls must stay successful")
	}
	secret := errors.New("signed-token-and-source-payload")
	err := &StageError{Stage: "seal_batch", Err: secret}
	if FailureStage(err) != "seal_batch" || !errors.Is(err, secret) || strings.Contains(err.Error(), secret.Error()) {
		t.Fatal("diagnostic must retain cause for matching without disclosing it")
	}
	if FailureStage(secret) != "pickup" {
		t.Fatal("unknown errors must remain redacted")
	}
}

func TestFailureStageRetainsCheckpointValidationStage(t *testing.T) {
	_, cause := collection.ReadVerifiedCheckpoint(context.Background(), nil, nil, collection.Source{})
	err := traceError("collect_source", cause)
	if FailureStage(err) != "collect_source/checkpoint_context" || !errors.Is(err, collection.ErrIncomplete) {
		t.Fatalf("checkpoint diagnostic was lost: %s", FailureStage(err))
	}
}
