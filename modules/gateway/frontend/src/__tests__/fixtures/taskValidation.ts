import type { TaskValidationSnapshot } from '@/services/taskValidation';

export const validation: TaskValidationSnapshot = {
  task_id: 'tsk_12345678-1234-4123-8123-123456789abc',
  invocation_id: '5e7a9c31-4d6f-4813-ba25-9c1e3f5a7d40', generation: 1,
  runtime_attempt_id: 'a1b2c3d4-e5f6-4718-9a2b-3c4d5e6f7081', observed_sequence: 1, task_version: 4,
  status: 'available', omitted_count: 0,
  items: [{ call_id: 'call-validation-1', check: 'protocol', commit: 'a'.repeat(40), status: 'failed',
    reason: 'process_failed', exit_code: 1, completed_at: '2026-01-01T00:00:00Z',
    evidence: { artifact_id: 'art_7c1e4d92-5a6b-4c8d-9e01-2f3a4b5c6d70', content_sha256: 'b'.repeat(64) } }],
};
