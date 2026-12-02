import { revealDetails } from '../../../fixtures/revealDetails';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import SecurityContinuumResults from '@/pages/products/services/SecurityContinuumResults';
import * as api from '@/services/l5Services';
import { readTaskEvents } from '@/services/taskActivity';
import type { SecurityRemediationAttempts, SecurityRemediationReceipt, SecurityResult } from '@/services/l5Services';

vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn() }));
vi.mock('@/services/l5Services', () => ({ prepareContinuumRemediation: vi.fn(), startContinuumRemediationTask: vi.fn(),
  uploadContinuumPatchArtifacts: vi.fn(), verifyContinuumRemediation: vi.fn(), getContinuumRemediationContext: vi.fn(),
  getContinuumRemediationStatus: vi.fn(), getContinuumRemediationAttempts: vi.fn(), retryContinuumRemediation: vi.fn(),
  planContinuumRemediationRescan: vi.fn(), startContinuumRemediationRescan: vi.fn(), mergeContinuumRemediation: vi.fn() }));

const result = { result_id: 'result', continuum: { artifacts: [{ artifactId: 'patch', artifactType: 'PATCH', issue_id: 'issue',
  body: { patch: { patch: 'original proposal' } } }] } } as SecurityResult;
const original: SecurityRemediationReceipt = { attempt_id: null, attempt_number: 1, predecessor_task_id: null,
  state: 'task_pending', fixed: false, idempotency_key: 'original-key', task_id: 'original-task',
  task_request: { inputs: { repository_binding: 'repo' }, acceptance_criteria: ['Keep the original regression checks.'] },
  review_constraints: ['Preserve the original callback.'], auto_rescan: false, delivery_mode: 'pull_request',
  task_observation: { state: 'failed', error: { code: 'request_bound_exceeded', message: 'Original Task failed before model work.' } } };
const originalSummary = { attempt_id: null, attempt_number: 1, predecessor_task_id: null, task_id: 'original-task', state: 'failed',
  error: original.task_observation!.error, retry_allowed: true, retry_blocker: null };
const prepared: SecurityRemediationReceipt = { ...original, attempt_id: 'successor', attempt_number: 2,
  predecessor_task_id: 'original-task', state: 'awaiting_artifacts', task_id: undefined, task_observation: undefined,
  idempotency_key: 'successor-key', task_board_enabled: true, retry_allowed: false,
  task_request: { ...original.task_request, inputs: { repository_binding: 'repo', task_board: { artifact_id: 'new-board' } } } };
const running: SecurityRemediationReceipt = { ...prepared, state: 'task_pending', task_id: 'successor-task', task_observation: { state: 'running' } };
const currentHistory: SecurityRemediationAttempts = { current_attempt_id: 'successor', attempts: [originalSummary,
  { attempt_id: 'successor', attempt_number: 2, predecessor_task_id: 'original-task', task_id: 'successor-task',
    state: 'task_pending', retry_allowed: false, retry_blocker: null }] };

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(readTaskEvents).mockImplementation(async (_task, _cursor, signal) =>
    new Promise(resolve => signal.addEventListener('abort', () => resolve())));
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue({ repository_alias: 'repo',
    repository: { provider: 'github', repository_id: 'repo-id', repository: 'example/app' },
    acceptance_criteria: ['Changed defaults'], review_constraints: [], patch_artifact_ids: ['patch'], validation_checks: [],
    auto_rescan: true, delivery_mode: 'auto_merge', auto_merge_allowed: true });
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, _a, attempt) => attempt ? running : original);
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: null, attempts: [originalSummary] });
  vi.mocked(api.retryContinuumRemediation).mockResolvedValue(prepared);
  vi.mocked(api.uploadContinuumPatchArtifacts).mockImplementation(async (_p, _j, _r, _a, saved) => ({ ...saved, state: 'reviewed' }));
  vi.mocked(api.startContinuumRemediationTask).mockResolvedValue({ task_id: 'successor-task' });
  vi.mocked(api.verifyContinuumRemediation).mockResolvedValue(running);
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue(prepared);
});
afterEach(() => vi.useRealTimers());

function mount() { return render(<SecurityContinuumResults productId="product" projectId="project" result={result} productAutoRescan productDeliveryMode="auto_merge" />); }

it('uses one retry action to submit the linked board Task and retain the original failure', async () => {
  mount();
  const button = await screen.findByRole('button', { name: 'Retry repair' });
  fireEvent.click(button); fireEvent.click(button);
  expect(revealDetails(await screen.findByText(/Repair attempt 2/))).toBeVisible();
  await waitFor(() => expect(api.verifyContinuumRemediation).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'successor-task', undefined, 'successor'));
  expect(api.retryContinuumRemediation).toHaveBeenCalledTimes(1);
  expect(api.retryContinuumRemediation).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'original-task',
    'Continue the repair with a task board using the retained scan evidence.');
  expect(api.startContinuumRemediationTask).toHaveBeenCalledWith({ ...prepared, state: 'reviewed' });
  const history = within(screen.getByLabelText('Repair attempt history'));
  expect(revealDetails(history.getByText('Attempt 1: failed.'))).toBeVisible();
  expect(revealDetails(history.getByText(/Original Task failed before model work/))).toBeVisible();
  expect(revealDetails(screen.getByText('Delivery: Create a PR for review.'))).toBeVisible();
  expect(revealDetails(screen.getByText(/Verification rescan not selected/))).toBeVisible();
  expect(readTaskEvents).toHaveBeenLastCalledWith('successor-task', undefined, expect.any(AbortSignal), expect.any(Function));
  fireEvent.click(history.getByRole('button', { name: 'View attempt 1 Task updates' }));
  expect(readTaskEvents).toHaveBeenLastCalledWith('original-task', undefined, expect.any(AbortSignal), expect.any(Function));
  expect(api.planContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('restores the latest attempt and its original settings on reload without restarting either Task', async () => {
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue(currentHistory);
  mount();
  expect(revealDetails(await screen.findByText(/Repair attempt 2/))).toBeVisible();
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'successor');
  expect(revealDetails(screen.getByText(/Original Task failed before model work/))).toBeVisible();
  expect(screen.getByRole('button', { name: 'Continue repair' })).toBeEnabled();
  expect(screen.queryByRole('button', { name: 'Retry repair' })).not.toBeInTheDocument();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});

it('loads the selected attempt without waiting for an unavailable original status', async () => {
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue(currentHistory);
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, _a, attempt) =>
    attempt ? running : new Promise(() => {}));
  mount();
  expect(revealDetails(await screen.findByText(/Repair attempt 2/))).toBeVisible();
  expect(revealDetails(screen.getByText(/Original Task failed before model work/))).toBeVisible();
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledExactlyOnceWith('product', 'project', 'result', 'patch', 'successor');
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('retains the original as read-only fallback when the selected status cannot be read', async () => {
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue(currentHistory);
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, _a, attempt) => {
    if (attempt) throw { status: 404 };
    return original;
  });
  mount();
  expect(revealDetails(await screen.findByText(/Repair history could not be confirmed/))).toBeVisible();
  expect(revealDetails(screen.getByText('Repair Task failed'))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Retry repair' })).not.toBeInTheDocument();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it.each(['unavailable history', 'selected attempt missing', 'original attempt missing'])('does not offer a fresh repair when %s leaves saved progress unconfirmed', async failure => {
  if (failure === 'unavailable history') vi.mocked(api.getContinuumRemediationAttempts).mockRejectedValue(new Error('history unavailable'));
  else vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({
    current_attempt_id: failure === 'selected attempt missing' ? 'successor' : null, attempts: [originalSummary] });
  vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue({ status: 404 });
  mount();
  expect(revealDetails(await screen.findByText(/Repair settings or saved progress could not be loaded/))).toBeVisible();
  expect(screen.getByRole('button', { name: 'Apply remediation with ADP' })).toBeDisabled();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it('allows a new repair only after both native history and original status confirm absence', async () => {
  vi.mocked(api.getContinuumRemediationAttempts).mockRejectedValue({ status: 404 });
  vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue({ status: 404 });
  mount();
  await waitFor(() => expect(screen.getByRole('button', { name: 'Apply remediation with ADP' })).toBeEnabled());
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it.each([
  { current_attempt_id: '' }, { current_attempt_id: ' ' }, { current_attempt_id: 2 }, { current_attempt_id: 'unlisted' },
  { current_attempt_id: null, attempts: currentHistory.attempts },
  { current_attempt_id: null, attempts: [...currentHistory.attempts].reverse() },
  { attempts: [originalSummary, originalSummary] }, { attempts: [null] },
])('keeps malformed or inconsistent repair history read-only: %j', async change => {
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: null, attempts: [originalSummary],
    ...change } as unknown as SecurityRemediationAttempts);
  mount();
  expect(revealDetails(await screen.findByText(/Repair history could not be confirmed/))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Retry repair' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Apply remediation with ADP' })).not.toBeInTheDocument();
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledExactlyOnceWith('product', 'project', 'result', 'patch');
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it('does not infer a fresh repair from malformed history and an absent original receipt', async () => {
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: '', attempts: [] });
  vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue({ status: 404 });
  mount();
  expect(revealDetails(await screen.findByText(/Repair settings or saved progress could not be loaded/))).toBeVisible();
  expect(screen.getByRole('button', { name: 'Apply remediation with ADP' })).toBeDisabled();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
});

it('keeps a status for a different selected attempt read-only', async () => {
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue(currentHistory);
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(original);
  mount();
  expect(revealDetails(await screen.findByText(/Repair history could not be confirmed/))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Retry repair' })).not.toBeInTheDocument();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
});

it('continues the same successor after an upload interruption without retrying its predecessor again', async () => {
  vi.mocked(api.uploadContinuumPatchArtifacts).mockRejectedValueOnce(new Error('connection lost'))
    .mockResolvedValueOnce({ ...prepared, state: 'reviewed' });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Retry repair' }));
  expect(await screen.findByText(/Retry was not fully confirmed/)).toHaveAttribute('role', 'alert');
  fireEvent.click(screen.getByRole('button', { name: 'Continue repair' }));
  await waitFor(() => expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1));
  expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'repo',
    ['Keep the original regression checks.'], undefined, ['patch'], ['Preserve the original callback.'], false, 'pull_request', true, undefined, 'successor');
  expect(api.retryContinuumRemediation).toHaveBeenCalledTimes(1);
  expect(api.verifyContinuumRemediation).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'successor-task', undefined, 'successor');
});

it('uses the frozen successor patch selection after an interrupted two-patch retry', async () => {
  const prior = { ...original, patch_artifact_ids: ['patch', 'a-patch'] };
  const child = { ...prepared, patch_artifact_ids: ['a-patch', 'patch'] };
  const combined = { ...result, continuum: { ...result.continuum!, artifacts: [...result.continuum!.artifacts,
    { artifactId: 'a-patch', artifactType: 'PATCH', issue_id: 'another-issue', body: { patch: { patch: 'second proposal' } } }] } };
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, artifact, attempt) => {
    if (artifact !== 'patch') throw { status: 404 };
    return attempt ? { ...running, patch_artifact_ids: child.patch_artifact_ids } : prior;
  });
  vi.mocked(api.retryContinuumRemediation).mockResolvedValue(child);
  vi.mocked(api.uploadContinuumPatchArtifacts).mockRejectedValueOnce(new Error('connection lost'))
    .mockResolvedValueOnce({ ...child, state: 'reviewed' });
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue(child);
  render(<SecurityContinuumResults productId="product" projectId="project" result={combined} />);
  const panel = within(screen.getAllByRole('article')[0]);
  fireEvent.click(await panel.findByRole('button', { name: 'Retry repair' }));
  await panel.findByText(/Retry was not fully confirmed/);
  fireEvent.click(panel.getByRole('button', { name: 'Continue repair' }));
  await waitFor(() => expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1));
  expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'repo',
    prior.task_request.acceptance_criteria, undefined, child.patch_artifact_ids, prior.review_constraints,
    false, 'pull_request', true, undefined, 'successor');
  expect(api.retryContinuumRemediation).toHaveBeenCalledTimes(1);
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});

it('retains the predecessor request after a lost retry response and does not submit a Task without a receipt', async () => {
  vi.mocked(api.retryContinuumRemediation).mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce(prepared);
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Retry repair' }));
  await screen.findByText(/Retry was not fully confirmed/);
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Retry repair' }));
  await waitFor(() => expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1));
  expect(vi.mocked(api.retryContinuumRemediation).mock.calls[0]).toEqual(vi.mocked(api.retryContinuumRemediation).mock.calls[1]);
});

it('shows the native recovery stop without offering a new attempt', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...original, retry_allowed: true });
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: null, attempts: [{ ...originalSummary,
    retry_allowed: false, retry_blocker: { code: 'task_recovery_unconfirmed', message: 'Validation cleanup has not been confirmed.' } }] });
  mount();
  expect(revealDetails(await screen.findByText('Retry unavailable: Validation cleanup has not been confirmed.'))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Retry repair' })).not.toBeInTheDocument();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it('shows the original failure but disables recovery when the current attempt cannot be established', async () => {
  vi.mocked(api.getContinuumRemediationAttempts).mockRejectedValue(new Error('history unavailable'));
  mount();
  expect(revealDetails(await screen.findByText(/Repair history could not be confirmed/))).toBeVisible();
  expect(revealDetails(screen.getByText('Repair Task failed'))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Retry repair' })).not.toBeInTheDocument();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
});

it.each(['status', 'history'])('disables previously eligible retry when refresh cannot confirm %s', async failure => {
  mount();
  expect(await screen.findByRole('button', { name: 'Retry repair' })).toBeEnabled();
  if (failure === 'status') vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue(new Error('status unavailable'));
  else vi.mocked(api.getContinuumRemediationAttempts).mockRejectedValue(new Error('history unavailable'));
  fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' }));
  expect(revealDetails(await screen.findByText(/Saved repair progress could not be read/))).toBeVisible();
  expect(screen.getByRole('button', { name: 'Retry repair' })).toBeDisabled();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
});

it('retains the selected attempt through the optional rescan continuation', async () => {
  const saved = { ...running, auto_rescan: true };
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue(currentHistory);
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, _a, attempt) => attempt ? saved : original);
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue(saved);
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Continue repair and verification' }));
  await waitFor(() => expect(api.prepareContinuumRemediation).toHaveBeenCalled());
  const validated = { ...saved, state: 'awaiting_rescan' };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(validated);
  vi.mocked(api.planContinuumRemediationRescan).mockResolvedValue(validated);
  vi.mocked(api.startContinuumRemediationRescan).mockResolvedValue({ ...validated, candidate_run_id: 'existing-allowance-scan' });
  vi.useFakeTimers();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(api.planContinuumRemediationRescan).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'successor');
  expect(api.startContinuumRemediationRescan).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'successor');
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it('uses the selected attempt for automated merge without enabling an unselected rescan', async () => {
  const saved = { ...running, delivery_mode: 'auto_merge' as const };
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue(currentHistory);
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, _a, attempt) => attempt ? saved : original);
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue(saved);
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Continue repair' }));
  await waitFor(() => expect(api.prepareContinuumRemediation).toHaveBeenCalled());
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved, state: 'pr_ready_unverified' });
  vi.mocked(api.mergeContinuumRemediation).mockResolvedValue({ ...saved, state: 'pr_ready_unverified',
    merge: { state: 'merged', head_revision: 'published-head', reason_codes: [] } });
  vi.useFakeTimers();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(api.mergeContinuumRemediation).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'successor');
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});
