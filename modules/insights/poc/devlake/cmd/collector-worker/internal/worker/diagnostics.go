package worker

import (
	"encoding/json"
	"errors"
	"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"
)

// StageError exposes a fixed operation name, never source payloads or driver errors.
type StageError struct {
	Stage string
	Err   error
}

func (e *StageError) Error() string { return "collection_failed:" + e.Stage }
func (e *StageError) Unwrap() error { return e.Err }
func FailureStage(err error) string {
	var failure *StageError
	if errors.As(err, &failure) {
		stage := failure.Stage
		if nested := FailureStage(failure.Err); nested != "pickup" {
			stage += "/" + nested
		}
		return stage
	}
	var batch *collection.BatchDatabaseError
	if errors.As(err, &batch) {
		return batch.DiagnosticStage()
	}
	var checkpoint *collection.CheckpointReadError
	if errors.As(err, &checkpoint) {
		return checkpoint.DiagnosticStage()
	}
	return "pickup"
}

func traceError(stage string, err error) error {
	if err == nil {
		return nil
	}
	return &StageError{Stage: stage, Err: err}
}

// Repository visibility is not an exclusion when the validated collection realm
// is private. Record-level confidential/security flags remain enforced by decoding.
func privateCollection(source SourceContext) bool {
	var envelope struct {
		Audience string `json:"audience"`
	}
	return json.Unmarshal(source.PolicyEnvelope, &envelope) == nil && envelope.Audience == "private"
}
