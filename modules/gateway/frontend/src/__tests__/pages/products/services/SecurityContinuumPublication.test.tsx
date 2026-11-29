import { revealDetails } from '../../../fixtures/revealDetails';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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
const refused: SecurityRemediationReceipt = { ...publishing, publication_ref_recovery_available: true,
  publication_phase: { ...publishing.publication_phase!, state: 'unknown', reason_code: 'remediation_publication_outcome_unknown',
    diagnostic: { stage: 'ref_create', category: 'refused', http_status: 403 } },
  continuation: { ...publishing.continuation!, state: 'blocked', reason_code: 'remediation_publication_outcome_unknown' } };
const recovering: SecurityRemediationReceipt = { ...refused, publication_ref_recovery_available: false,
  publication_ref_recovery: { schema: 'remediation-publication-ref-recovery/v1', operation_id: 'recovery',
    publication_operation_id: 'publication', source_task_id: 'original-task', state: 'queued', reason_code: null,
    updated_at: '2030-01-01T00:00:00Z', expires_at: '2030-01-02T00:00:00Z', prior_git_objects: 'may_exist',
    task_resumed: false, validation_reexecuted: false },
  continuation: { ...publishing.continuation!, operation_id: 'recovery-continuation' } };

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
  expect(revealDetails(await screen.findByText('Publishing the completed repair'))).toBeVisible();
  expect(revealDetails(screen.getByText(/2 passing checks are retained from 2 validation runs/))).toBeVisible();
  expect(revealDetails(screen.getByText(/Saved Task board:/))).toBeVisible();
  expect(screen.getByText('Saved Task board: original-task')).toBeInTheDocument();
  expect(revealDetails(screen.getByText(/You can leave this page/))).toBeVisible();
  expect(api.continueContinuumPublication).toHaveBeenCalledOnce();
  expect(api.continueContinuumPublication).toHaveBeenCalledWith('product', 'project', 'result', 'patch', null);
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});

it('polls publication into the verification stage even though the old Task is failed', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(publishing);
  mount();
  expect(revealDetails(await screen.findByText('Publishing the completed repair'))).toBeVisible();
  vi.useFakeTimers();
  const scanning: SecurityRemediationReceipt = { ...publishing, state: 'rescan_pending', candidate_run_id: 'verification-run', candidate_run_state: 'running',
    publication_phase: { ...publishing.publication_phase!, state: 'confirmed' },
    continuation: { ...publishing.continuation!, state: 'waiting', stage: 'waiting_scan' } };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(scanning);
  // Refresh schedules the next server-owned poll under the fake timer clock.
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' })); });
  expect(revealDetails(screen.getByText('Verification scan in progress'))).toBeVisible();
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
  expect(revealDetails(await screen.findByText('Publication outcome needs confirmation'))).toBeVisible();
  expect(revealDetails(screen.getByText(/ref create; workflows permission required \(HTTP 403\)/))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Continue publication' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Retry repair' })).not.toBeInTheDocument();
  expect(api.continueContinuumPublication).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(revealDetails(screen.getByText('The original publication attempt stopped. Its outcome and response remain recorded.'))).toBeVisible();
  expect(screen.queryByText(/ADP continues the publication step/)).not.toBeInTheDocument();
});

it('does not treat an unrecognized phase receipt as completion', async () => {
  vi.mocked(api.continueContinuumPublication).mockResolvedValue({ ...publishing,
    publication_phase: { ...publishing.publication_phase!, source_task_id: 'different-task' } });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Continue publication' }));
  expect(revealDetails(await screen.findByText(/Publication admission could not be confirmed/))).toBeVisible();
  await waitFor(() => expect(api.continueContinuumPublication).toHaveBeenCalledOnce());
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it('admits one explicit recovery and displays the original refusal separately', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(refused);
  vi.mocked(api.continueContinuumPublication).mockResolvedValue(recovering);
  mount();
  const button = await screen.findByRole('button', { name: 'Recover publication' });
  expect(api.continueContinuumPublication).not.toHaveBeenCalled();
  fireEvent.click(button); fireEvent.click(button);
  expect(revealDetails(await screen.findByText('Recovering publication of the completed repair'))).toBeVisible();
  const original = within(screen.getByLabelText('Publication recovery'));
  expect(revealDetails(original.getByText(/original publication attempt stopped/))).toBeVisible();
  expect(revealDetails(original.getByText('Publication response: ref create; refused (HTTP 403).'))).toBeVisible();
  expect(revealDetails(within(screen.getByRole('region', { name: 'Publication recovery attempt' })).getByText('Recovery is queued.'))).toBeVisible();
  expect(revealDetails(screen.getByText('You can leave this page. ADP continues the saved workflow and records its progress.'))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Recover publication' })).not.toBeInTheDocument();
  expect(api.continueContinuumPublication).toHaveBeenCalledExactlyOnceWith('product', 'project', 'result', 'patch', null);
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it.each([undefined, false, 'true'])('requires explicit boolean eligibility, received %s', async available => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...refused,
    publication_ref_recovery_available: available } as SecurityRemediationReceipt);
  mount();
  expect(revealDetails(await screen.findByText('Publication outcome needs confirmation'))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Recover publication' })).not.toBeInTheDocument();
  expect(api.continueContinuumPublication).not.toHaveBeenCalled();
});

it.each([false, true])('restores and observes a recovery without browser mutations, rescan=%s', async autoRescan => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...recovering, auto_rescan: autoRescan, delivery_mode: 'pull_request' });
  mount();
  await screen.findByText('Recovering publication of the completed repair');
  vi.useFakeTimers();
  const completed: SecurityRemediationReceipt = { ...recovering, auto_rescan: autoRescan, delivery_mode: 'pull_request',
    state: autoRescan ? 'rescan_pending' : 'pr_ready_unverified',
    publication: { provider: 'github', url: 'https://github.com/example/app/pull/42', number: 42, branch: 'repair',
      head_revision: 'b'.repeat(40), validation_status: 'passed' },
    ...(!autoRescan ? {ci: {state: 'passed' as const, head_revision: 'b'.repeat(40), reason_codes: []}} : {}),
    publication_ref_recovery: { ...recovering.publication_ref_recovery!, state: 'confirmed' },
    continuation: { ...recovering.continuation!, state: autoRescan ? 'waiting' : 'complete', stage: autoRescan ? 'waiting_scan' : 'complete' },
    ...(autoRescan ? { candidate_run_id: 'retained-verification', candidate_run_state: 'running' } : {}) };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(completed);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' })); });
  expect(revealDetails(screen.getByText(autoRescan ? 'Verification scan in progress' : 'CI passed; pull request ready for review'))).toBeVisible();
  expect(revealDetails(screen.getByText('Recovery confirmed publication.'))).toBeVisible();
  expect(revealDetails(screen.getByText('Publication response: ref create; refused (HTTP 403).'))).toBeVisible();
  expect(screen.getByRole('link', { name: 'Open pull request #42' })).toHaveAttribute('href', 'https://github.com/example/app/pull/42');
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(api.continueContinuumPublication).not.toHaveBeenCalled();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('retains an unknown recovery as a stop even if an eligibility flag is also present', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...recovering, publication_ref_recovery_available: true,
    publication_ref_recovery: { ...recovering.publication_ref_recovery!, state: 'unknown',
      diagnostic: { stage: 'ref_create', category: 'refused', http_status: 403 } },
    continuation: { ...recovering.continuation!, state: 'blocked' } });
  mount();
  expect(revealDetails(await screen.findByText('Publication recovery outcome needs confirmation'))).toBeVisible();
  expect(revealDetails(screen.getByText(/Recovery stopped with an unconfirmed outcome/))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Recover publication' })).not.toBeInTheDocument();
  expect(screen.queryByText(/You can leave this page/)).not.toBeInTheDocument();
  expect(api.continueContinuumPublication).not.toHaveBeenCalled();
});

it.each([
  { source_task_id: 'different-task' }, { publication_operation_id: 'different-publication' },
  { operation_id: 'publication' }, { schema: 'unrecognized/v2' }, { prior_git_objects: 'absent' },
  { task_resumed: true }, { validation_reexecuted: true }, { expires_at: 'unconfirmed' },
])('fails closed on an unconfirmed recovery receipt %j', async change => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...recovering,
    publication_ref_recovery: { ...recovering.publication_ref_recovery!, ...change } } as unknown as SecurityRemediationReceipt);
  mount();
  expect(revealDetails(await screen.findByText('Publication recovery status needs confirmation'))).toBeVisible();
  expect(screen.queryByRole('region', { name: 'Publication recovery attempt' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Recover publication' })).not.toBeInTheDocument();
  expect(api.continueContinuumPublication).not.toHaveBeenCalled();
});

it('requires a fresh saved-status read after a recovery response is lost', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(refused);
  vi.mocked(api.continueContinuumPublication).mockRejectedValue(new Error('response lost'));
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Recover publication' }));
  expect(revealDetails(await screen.findByText(/Publication admission could not be confirmed/))).toBeVisible();
  expect(screen.getByRole('button', { name: 'Recover publication' })).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: 'Recover publication' }));
  expect(api.continueContinuumPublication).toHaveBeenCalledOnce();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(recovering);
  fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' }));
  expect(revealDetails(await screen.findByText('Recovering publication of the completed repair'))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Recover publication' })).not.toBeInTheDocument();
  expect(api.continueContinuumPublication).toHaveBeenCalledOnce();
});

it('rejects a recovery response for another attempt even when Task and publication IDs match', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(refused);
  vi.mocked(api.continueContinuumPublication).mockResolvedValue({ ...recovering, attempt_id: 'different-attempt' });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Recover publication' }));
  expect(revealDetails(await screen.findByText(/Publication admission could not be confirmed/))).toBeVisible();
  expect(screen.getByRole('button', { name: 'Recover publication' })).toBeDisabled();
  expect(screen.queryByRole('region', { name: 'Publication recovery attempt' })).not.toBeInTheDocument();
  expect(revealDetails(screen.getByText('Publication response: ref create; refused (HTTP 403).'))).toBeVisible();
  expect(api.continueContinuumPublication).toHaveBeenCalledExactlyOnceWith('product', 'project', 'result', 'patch', null);
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it('does not transfer a recovery to browser automation when its continuation is missing', async () => {
  const incomplete = { ...recovering };
  delete incomplete.continuation;
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(incomplete);
  mount();
  expect(revealDetails(await screen.findByText('Automatic workflow status needs confirmation'))).toBeVisible();
  expect(screen.queryByRole('button', { name: /Continue repair/ })).not.toBeInTheDocument();
  expect(screen.queryByText(/You can leave this page/)).not.toBeInTheDocument();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.continueContinuumPublication).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});
