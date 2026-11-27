package worker

import (
	"errors"
	"strings"
	"testing"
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
