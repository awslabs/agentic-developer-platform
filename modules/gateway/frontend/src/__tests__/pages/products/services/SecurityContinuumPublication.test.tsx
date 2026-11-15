import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import SecurityContinuumResults from '@/pages/products/services/SecurityContinuumResults';
import * as api from '@/services/l5Services';
import type { SecurityRemediationReceipt, SecurityResult } from '@/services/l5Services';

vi.mock('@/components/TaskEventStream', () => ({ TaskEventStream: ({ taskId }: { taskId: string }) => <p>Saved Task board: {taskId}</p> }));
vi.mock('@/services/l5Services', () => ({ getContinuumRemediationContext: vi.fn(), getContinuumRemediationStatus: vi.fn(),
  getContinuumRemediationAttempts: vi.fn(), continueContinuumPublication: vi.fn(), retryContinuumRemediation: vi.fn(),
  startContinuumRemediationTask: vi.fn(), prepareContinuumRemediation: vi.fn(), verifyContinuumRemediation: vi.fn(),
  uploadContinuumPatchArtifacts: vi.fn(), planContinuumRemediationRescan: vi.fn(), startContinuumRemediationRescan: vi.fn(),
  mergeContinuumRemediation: vi.fn() }));

const result = { result_id: 'result', continuum: { artifacts: [{ artifactId: 'patch', artifactType: 'PATCH', issue_id: 'issue',
  body: { patch: { patch: 'original proposal' } } }] } } as SecurityResult;
const saved: SecurityRemediationReceipt = { task_id: 'original-task', attempt_id: null, state: 'task_pending', fixed: false,
  idempotency_key: 'original-key', task_request: {}, auto_rescan: true, delivery_mode: 'auto_merge',
  publication_recovery_available: true, task_observation: { state: 'failed', error: { code: 'task_failed', message: 'Original failure' } },
  continuation: { schema: 'continuum-continuation/v1', mode: 'server', operation_id: 'old', state: 'blocked', stage: 'waiting_task',
    reason_code: 'task_failed', updated_at: '2030-01-01T00:00:00Z', expires_at: '2030-01-02T00:00:00Z', retry_at: null } };
const publishing: SecurityRemediationReceipt = { ...saved, publication_recovery_available: false,
  publication_phase: { schema: 'remediation-publication-phase/v1', operation_id: 'publication', source_task_id: 'original-task',
    state: 'queued', reason_code: null, updated_at: '2030-01-01T00:00:00Z', expires_at: '2030-01-02T00:00:00Z',
    retained_validation_count: 2, retained_check_count: 2, task_resumed: false, validation_reexecuted: false },
  continuation: { ...saved.continuation!, operation_id: 'new', state: 'queued', stage: 'waiting_publication', reason_code: null } };

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue({ repository_alias: 'repo',
    repository: { provider: 'github', repository_id: '1', repository: 'example/app' }, acceptance_criteria: [], review_constraints: [],
    patch_artifact_ids: ['patch'], validation_checks: [], auto_rescan: true, delivery_mode: 'auto_merge', auto_merge_allowed: true });
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: null, attempts: [
    { attempt_id: null, attempt_number: 1, predecessor_task_id: null, task_id: 'original-task', state: 'failed', retry_allowed: true, retry_blocker: null },
  ] });
  vi.mocked(api.continueContinuumPublication).mockResolvedValue(publishing);
});
afterEach(() => vi.useRealTimers());
function mount() { return render(<SecurityContinuumResults productId="product" projectId="project" result={result} />); }

it('continues just publication and keeps the original completed board', async () => {
  mount();
  const button = await screen.findByRole('button', { name: 'Continue publication' });
  expect(screen.queryByRole('button', { name: 'Retry repair' })).not.toBeInTheDocument();
  fireEvent.click(button); fireEvent.click(button);
  expect(await screen.findByText('Publishing the completed repair')).toBeVisible();
  expect(screen.getByText(/2 passing checks are retained from 2 validation runs/)).toBeVisible();
  expect(screen.getByText(/Original repair Task and completed board/)).toBeVisible();
  expect(screen.getByText('Saved Task board: original-task')).toBeInTheDocument();
  expect(screen.getByText(/You can leave this page/)).toBeVisible();
  expect(api.continueContinuumPublication).toHaveBeenCalledOnce();
  expect(api.continueContinuumPublication).toHaveBeenCalledWith('product', 'project', 'result', 'patch', null);
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});

it('polls publication into the verification stage even though the old Task is failed', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(publishing);
  mount();
  expect(await screen.findByText('Publishing the completed repair')).toBeVisible();
  vi.useFakeTimers();
  const scanning: SecurityRemediationReceipt = { ...publishing, state: 'rescan_pending', candidate_run_id: 'verification-run', candidate_run_state: 'running',
    publication_phase: { ...publishing.publication_phase!, state: 'confirmed' },
    continuation: { ...publishing.continuation!, state: 'waiting', stage: 'waiting_scan' } };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(scanning);
  // Refresh schedules the next server-owned poll under the fake timer clock.
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' })); });
  expect(screen.getByText('Verification scan in progress')).toBeVisible();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(vi.mocked(api.getContinuumRemediationStatus).mock.calls.length).toBeGreaterThan(2);
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('unknown publication remains a stop with no retry or fresh Task button', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...publishing,
    publication_phase: { ...publishing.publication_phase!, state: 'unknown', diagnostic: { stage: 'ref_create', category: 'workflows_permission_required', http_status: 403 } },
    continuation: { ...publishing.continuation!, state: 'blocked' } });
  mount();
  expect(await screen.findByText('Publication outcome needs confirmation')).toBeVisible();
  expect(screen.getByText(/ref create; workflows permission required \(HTTP 403\)/)).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Continue publication' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Retry repair' })).not.toBeInTheDocument();
  expect(api.continueContinuumPublication).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it('does not treat an unrecognized phase receipt as completion', async () => {
  vi.mocked(api.continueContinuumPublication).mockResolvedValue({ ...publishing,
    publication_phase: { ...publishing.publication_phase!, source_task_id: 'different-task' } });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Continue publication' }));
  expect(await screen.findByText(/Publication admission could not be confirmed/)).toBeVisible();
  await waitFor(() => expect(api.continueContinuumPublication).toHaveBeenCalledOnce());
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});
