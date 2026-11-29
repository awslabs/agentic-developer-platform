import { revealDetails } from '../../../fixtures/revealDetails';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { readTaskEvents, type TaskUpdate } from '@/services/taskActivity';
vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn() }));
import SecurityContinuumResults from '@/pages/products/services/SecurityContinuumResults';
import * as api from '@/services/l5Services';
import type { SecurityResult, SecurityRemediationContext, SecurityRemediationReceipt } from '@/services/l5Services';
import { taskBoard } from '../../../fixtures/taskBoard';
vi.mock('@/services/l5Services', () => ({ prepareContinuumRemediation: vi.fn(), startContinuumRemediationTask: vi.fn(),
  uploadContinuumPatchArtifacts: vi.fn(), verifyContinuumRemediation: vi.fn(), getContinuumRemediationContext: vi.fn(),
  getContinuumRemediationStatus: vi.fn(), getContinuumRemediationAttempts: vi.fn(), retryContinuumRemediation: vi.fn(), planContinuumRemediationRescan: vi.fn(), startContinuumRemediationRescan: vi.fn(), mergeContinuumRemediation: vi.fn() }));
const result = { result_id: 'result', continuum: { artifacts: [{ artifactId: 'patch', artifactType: 'PATCH', issue_id:'issue',
  body: { patch: { patch: 'reviewable diff', patchSha256: 'a'.repeat(64), delivery: { status: 'DELIVERED' } } } }] } } as SecurityResult;
const receipt: SecurityRemediationReceipt = { state: 'reviewed', fixed: false, idempotency_key: 'retained-key',
  task_request: { inputs: { repository_binding: 'product-repo' }, acceptance_criteria: ['regression passes'] } };
const publication = {provider:'github' as const,url:'https://github.com/example/app/pull/42',number:42,branch:'repair',
  head_revision:'b'.repeat(40),validation_status:'passed' as const};
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(readTaskEvents).mockImplementation(async (_task, _cursor, signal) =>
    new Promise(resolve => signal.addEventListener('abort', () => resolve())));
  vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue({status:404});
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({current_attempt_id:null,attempts:[]});
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue({auto_rescan:true,repository_alias:'product-repo',
    repository:{provider:'github',repository_id:'repository',repository:'example/app'},acceptance_criteria:['regression passes'],
    review_constraints:['Preserve callback behavior.'],patch_artifact_ids:['patch'],validation_checks:[{name:'regression'}]});
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue({...receipt,auto_rescan:true});
  vi.mocked(api.uploadContinuumPatchArtifacts).mockImplementation(async (_p,_j,_r,_a,saved) => saved);
  vi.mocked(api.startContinuumRemediationTask).mockResolvedValue({task_id:'task'});
  vi.mocked(api.verifyContinuumRemediation).mockResolvedValue({...receipt,auto_rescan:true,task_id:'task',state:'task_pending'});
});
afterEach(() => vi.useRealTimers());
async function start() {
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await waitFor(() => expect(screen.getByRole('button',{name:'Apply remediation with ADP'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'Apply remediation with ADP'}));
  await screen.findByText('Applying the repair, running checks, and opening a pull request');
}

function serverReceipt(): SecurityRemediationReceipt {
  return { ...receipt, task_id: 'task', state: 'task_pending', auto_rescan: true, delivery_mode: 'auto_merge',
    continuation: { schema: 'continuum-continuation/v1', mode: 'server', operation_id: 'saved-operation',
      state: 'waiting', stage: 'waiting_task', reason_code: null, updated_at: new Date().toISOString(),
      expires_at: new Date(Date.now() + 3600000).toISOString(), retry_at: null } };
}

it('shows the GitLab merge request and confirmed merge without starting another Task or scan', async () => {
  const url = 'https://gitlab.example.test/gitlab/tenant/product/app/-/merge_requests/42';
  const saved: SecurityRemediationReceipt = { ...receipt, task_id: 'task', state: 'pr_ready_unverified',
    auto_rescan: false, delivery_mode: 'auto_merge', publication: { ...publication, provider: 'gitlab', url },
    ci: { state: 'passed', head_revision: publication.head_revision, reason_codes: [] },
    merge: { state: 'merged', head_revision: publication.head_revision, merge_commit: 'c'.repeat(40), reason_codes: [] } };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  expect(await screen.findByRole('link', { name: 'Open merge request !42' })).toHaveAttribute('href', url);
  expect(revealDetails(screen.getByText('Merged after CI; no rescan requested'))).toBeVisible();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it.each([
  'javascript:alert(1)', 'http://gitlab.example.test/group/app/-/merge_requests/42',
  'https://owner:secret@gitlab.example.test/group/app/-/merge_requests/42',
  'https://gitlab.example.test/group/app/-/merge_requests/43',
  'https://gitlab.example.test/group/app/-/merge_requests/42?redirect=elsewhere',
  'https://gitlab.example.test/group/app/-/issues/42',
])('does not display an invalid GitLab publication link: %s', async url => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...receipt, task_id: 'task', state: 'pr_ready_unverified',
    auto_rescan: false, delivery_mode: 'pull_request', publication: { ...publication, provider: 'gitlab', url } });
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await screen.findByText('Pull request created; checking CI');
  expect(screen.queryByRole('link', { name: /Open merge request/ })).not.toBeInTheDocument();
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((accept, refuse) => { resolve = accept; reject = refuse; });
  return { promise, resolve, reject };
}

it.each(['resolved', 'rejected'])('shows the selected saved Task board while defaults are pending and retains it when defaults are %s', async outcome => {
  const defaults = await vi.mocked(api.getContinuumRemediationContext)('product', 'project', 'result', 'patch');
  const pending = deferred<SecurityRemediationContext>();
  vi.mocked(api.getContinuumRemediationContext).mockReturnValue(pending.promise);
  const sourceRef = { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'connection',
    record_type: 'repository_commit', record_id: 'repo', record_revision: 'a'.repeat(40) };
  const target = { target_id: 'original-target', selector: { ...sourceRef, record_type: 'repository_branch', record_revision: 'release/stable' },
    source_ref: sourceRef, configuration_revision: 4, binding_id: 'original-binding' };
  const saved = { ...serverReceipt(), continuum_target_detail: target, attempt_id: 'successor', attempt_number: 2, task_board_enabled: true,
    auto_rescan: false, delivery_mode: 'pull_request' as const };
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: 'successor', attempts: [
    { attempt_id: null, attempt_number: 1, predecessor_task_id: null, task_id: 'old-task', state: 'failed', retry_allowed: false, retry_blocker: null },
    { attempt_id: 'successor', attempt_number: 2, predecessor_task_id: 'old-task', task_id: 'task', state: 'task_pending', retry_allowed: false, retry_blocker: null },
  ] });
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, _a, attempt) => {
    if (attempt !== 'successor') throw new Error('Only the selected attempt should be read');
    return saved;
  });
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} productAutoRescan productDeliveryMode="auto_merge" />);
  await screen.findByRole('region', { name: 'Remediation activity' });
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledExactlyOnceWith('product', 'project', 'result', 'patch', 'successor');
  await waitFor(() => expect(readTaskEvents).toHaveBeenCalledTimes(1));
  const [, , signal, send] = vi.mocked(readTaskEvents).mock.calls[0];
  act(() => send({ kind: 'snapshot', status: 'running', taskBoard }));
  const board = screen.getByRole('region', { name: 'Task board' });
  expect(revealDetails(board)).toBeVisible();
  expect(revealDetails(screen.getByText(/Repair attempt 2/))).toBeVisible();
  expect(revealDetails(screen.getByText('Delivery: Create a PR for review.'))).toBeVisible();
  expect(revealDetails(screen.getByText(/Verification rescan not selected/))).toBeVisible();
  const source = screen.getByRole('region', { name: 'Scan source and repair target' });
  expect(source).toHaveTextContent('Scan source commit' + 'a'.repeat(40));
  expect(source).toHaveTextContent('PR target branchrelease/stable');
  expect(screen.queryByText('Loading saved repair settings…')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /Repair and|Continue repair/ })).not.toBeInTheDocument();
  await act(async () => {
    if (outcome === 'resolved') pending.resolve({ ...defaults, auto_rescan: true, delivery_mode: 'auto_merge', auto_merge_allowed: true,
      continuum_target_detail: { ...target, selector: { ...target.selector, record_revision: 'new-default' } } });
    else pending.reject({ status: 503 });
  });
  expect(screen.getByRole('region', { name: 'Task board' })).toBe(board);
  expect(revealDetails(screen.getByText('Delivery: Create a PR for review.'))).toBeVisible();
  expect(revealDetails(screen.getByText(/Verification rescan not selected/))).toBeVisible();
  expect(screen.getByRole('region', { name: 'Scan source and repair target' })).toBe(source);
  expect(source).toHaveTextContent('PR target branchrelease/stable');
  expect(screen.queryByText('new-default')).not.toBeInTheDocument();
  expect(screen.queryByText(/Repair settings or saved progress could not be loaded/)).not.toBeInTheDocument();
  expect(readTaskEvents).toHaveBeenCalledTimes(1);
  expect(signal.aborted).toBe(false);
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.planContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('does not invent a source branch for a legacy repair using current defaults', async () => {
  const source = { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'connection',
    record_type: 'repository_commit', record_id: 'repo', record_revision: 'a'.repeat(40) };
  const defaults = await vi.mocked(api.getContinuumRemediationContext)('product', 'project', 'result', 'patch');
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue({ ...defaults, continuum_target_detail: {
    target_id: 'new-target', selector: { ...source, record_type: 'repository_branch', record_revision: 'new-default' },
    source_ref: source, configuration_revision: 9, binding_id: 'new-binding',
  } });
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(serverReceipt());
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await screen.findByRole('region', { name: 'Remediation activity' });
  expect(screen.queryByRole('region', { name: 'Scan source and repair target' })).not.toBeInTheDocument();
  expect(screen.queryByText('new-default')).not.toBeInTheDocument();
});

it.each(['resolved', 'rejected'])('requires confirmed defaults for a new repair after confirmed absence when defaults are %s', async outcome => {
  const defaults = await vi.mocked(api.getContinuumRemediationContext)('product', 'project', 'result', 'patch');
  const pending = deferred<SecurityRemediationContext>();
  vi.mocked(api.getContinuumRemediationContext).mockReturnValue(pending.promise);
  vi.mocked(api.getContinuumRemediationAttempts).mockRejectedValue({ status: 404 });
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} productAutoRescan />);
  await waitFor(() => expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(1));
  const start = screen.getByRole('button', { name: 'Apply remediation with ADP' });
  expect(start).toBeDisabled();
  expect(screen.getByText('Review and start this repair').closest('details')).not.toHaveAttribute('open');
  expect(revealDetails(screen.getByText('Loading saved repair settings…'))).toBeVisible();
  fireEvent.click(start);
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  await act(async () => {
    if (outcome === 'resolved') pending.resolve(defaults);
    else pending.reject({ status: 503 });
  });
  if (outcome === 'resolved') {
    expect(start).toBeEnabled();
    expect(screen.getByText('Review and start this repair').closest('details')).toHaveAttribute('open');
  }
  else {
    expect(start).toBeDisabled();
    expect(screen.getByRole('alert')).toHaveTextContent('Repair settings or saved progress could not be loaded');
  }
  expect(screen.queryByText('Loading saved repair settings…')).not.toBeInTheDocument();
  expect(readTaskEvents).not.toHaveBeenCalled();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it.each(['history unavailable', 'status forbidden'])('reports %s before defaults settle and never treats that error as repair absence', async failure => {
  const defaults = await vi.mocked(api.getContinuumRemediationContext)('product', 'project', 'result', 'patch');
  const pending = deferred<SecurityRemediationContext>();
  vi.mocked(api.getContinuumRemediationContext).mockReturnValue(pending.promise);
  if (failure === 'history unavailable') vi.mocked(api.getContinuumRemediationAttempts).mockRejectedValue({ status: 503 });
  else vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue({ status: 403 });
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} productAutoRescan />);
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent('Repair settings or saved progress could not be loaded');
  expect(screen.queryByText('Loading saved repair settings…')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Apply remediation with ADP' })).toBeDisabled();
  await act(async () => pending.resolve(defaults));
  expect(revealDetails(alert)).toBeVisible();
  expect(screen.getByRole('button', { name: 'Apply remediation with ADP' })).toBeDisabled();
  expect(readTaskEvents).not.toHaveBeenCalled();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it.each([false, true])('restores server progress after reload and observes delivery with rescan=%s without browser mutations', async autoRescan => {
  const saved = { ...serverReceipt(), auto_rescan: autoRescan };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  vi.useFakeTimers();
  const view = await act(async () => render(<SecurityContinuumResults productId="product" projectId="project" result={result} />));
  expect(revealDetails(screen.getByText('You can leave this page. ADP continues the saved workflow and records its progress.'))).toBeVisible();
  expect(screen.queryByRole('button', { name: /Continue repair/ })).not.toBeInTheDocument();
  view.unmount();
  await act(async () => { render(<SecurityContinuumResults productId="product" projectId="project" result={result} />); });
  expect(revealDetails(screen.getByText('You can leave this page. ADP continues the saved workflow and records its progress.'))).toBeVisible();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved, publication,
    state: autoRescan ? 'awaiting_rescan' : 'pr_ready_unverified',
    continuation: { ...saved.continuation!, stage: autoRescan ? 'waiting_scan' : 'waiting_merge' } });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved, publication, fixed: autoRescan,
    state: autoRescan ? 'verified_in_revision' : 'pr_ready_unverified', merge_verified: true,
    continuation: { ...saved.continuation!, state: 'complete', stage: 'complete' },
    merge: { state: 'merged', head_revision: publication.head_revision, merge_commit: 'c'.repeat(40), reason_codes: [] } });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(revealDetails(screen.getByText(autoRescan ? 'Merged; fix verified in the scanned revision' : 'Merged; security verification pending'))).toBeVisible();
  const reads = vi.mocked(api.getContinuumRemediationStatus).mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(reads);
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.verifyContinuumRemediation).not.toHaveBeenCalled();
  expect(api.planContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('hands a new repair to the server and observes independent validation without browser continuation', async () => {
  const saved = { ...serverReceipt(), delivery_mode: 'pull_request' as const };
  vi.mocked(api.verifyContinuumRemediation).mockResolvedValue(saved);
  vi.useFakeTimers();
  await act(async () => { render(<SecurityContinuumResults productId="product" projectId="project" result={result} />); });
  expect(screen.getByRole('button', { name: 'Apply remediation with ADP' })).toBeEnabled();
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Apply remediation with ADP' })); });
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved,
    continuation: { ...saved.continuation!, stage: 'waiting_validation' } });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(revealDetails(screen.getByText('Waiting for repository validation'))).toBeVisible();
  expect(screen.queryByRole('button', { name: /Continue repair/ })).not.toBeInTheDocument();
  expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1);
  expect(api.verifyContinuumRemediation).toHaveBeenCalledTimes(1);
  expect(api.planContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it.each(['poll', 'refresh'])('retains the last server receipt without claiming active progress after a failed %s', async source => {
  const saved = { ...serverReceipt(), publication, state: 'awaiting_rescan',
    continuation: { ...serverReceipt().continuation!, stage: 'waiting_scan' as const } };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  vi.useFakeTimers();
  await act(async () => { render(<SecurityContinuumResults productId="product" projectId="project" result={result} />); });
  expect(revealDetails(screen.getByText('You can leave this page. ADP continues the saved workflow and records its progress.'))).toBeVisible();
  vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue({ status: 503 });
  await act(async () => {
    if (source === 'poll') await vi.advanceTimersByTimeAsync(5000);
    else fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' }));
  });
  expect(screen.getByRole('alert')).toHaveTextContent(source === 'poll'
    ? 'Repair progress could not be confirmed' : 'Saved repair progress could not be read');
  expect(screen.getByRole('link', { name: 'Open pull request #42' })).toHaveAttribute('href', publication.url);
  expect(screen.queryByText('You can leave this page. ADP continues the saved workflow and records its progress.')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /Continue repair/ })).not.toBeInTheDocument();
  const reads = vi.mocked(api.getContinuumRemediationStatus).mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(reads);
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.verifyContinuumRemediation).not.toHaveBeenCalled();
  expect(api.planContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it.each(['missing', 'unrecognized', 'malformed'])('never transfers server ownership to the browser after %s continuation metadata', async condition => {
  const saved = serverReceipt();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  vi.useFakeTimers();
  await act(async () => { render(<SecurityContinuumResults productId="product" projectId="project" result={result} />); });
  expect(revealDetails(screen.getByText('You can leave this page. ADP continues the saved workflow and records its progress.'))).toBeVisible();
  const changed = { ...saved, state: 'awaiting_rescan', publication };
  if (condition === 'missing') delete changed.continuation;
  else Object.assign(changed, { continuation: condition === 'malformed' ? null : { ...saved.continuation, schema: 'unrecognized' } });
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(changed);
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByRole('alert')).toHaveTextContent('Automatic workflow status could not be confirmed');
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' })); });
  expect(screen.queryByRole('button', { name: /Continue repair/ })).not.toBeInTheDocument();
  const reads = vi.mocked(api.getContinuumRemediationStatus).mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(reads);
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.planContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it.each(['blocked', 'unknown'] as const)('shows a server %s stop without silently resuming it', async state => {
  const saved = serverReceipt();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved,
    continuation: { ...saved.continuation!, state, reason_code: 'current_authority_required' } });
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await screen.findByText(state === 'blocked' ? 'Automatic workflow needs attention' : 'Automatic workflow outcome needs confirmation');
  expect(revealDetails(screen.getByText('Workflow: current authority required.'))).toBeVisible();
  expect(screen.queryByRole('button', { name: /Continue repair/ })).not.toBeInTheDocument();
  vi.useFakeTimers();
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(1);
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('reads a scheduled unknown server outcome without replaying its merge', async () => {
  const saved = serverReceipt();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved, publication,
    state: 'pr_ready_unverified', auto_rescan: false,
    continuation: { ...saved.continuation!, state: 'unknown', stage: 'waiting_merge', retry_at: new Date().toISOString() },
    merge: { state: 'outcome_unknown', head_revision: publication.head_revision, reason_codes: [] } });
  vi.useFakeTimers();
  await act(async () => { render(<SecurityContinuumResults productId="product" projectId="project" result={result} />); });
  expect(revealDetails(screen.getByText('Merge outcome needs confirmation'))).toBeVisible();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(3);
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'Reconcile merge outcome' })).toBeEnabled();
});

it.each(['blocked', 'unknown', 'expired', 'unrecognized'] as const)('shows a %s controller ahead of retained pending merge progress', async condition => {
  const saved = serverReceipt();
  const continuation = { ...saved.continuation!, stage: 'waiting_merge' as const };
  if (condition === 'blocked' || condition === 'unknown') continuation.state = condition;
  if (condition === 'expired') continuation.expires_at = new Date(Date.now() - 1000).toISOString();
  const status = { ...saved, publication, state: 'pr_ready_unverified', auto_rescan: false, continuation,
    merge: { state: condition === 'unknown' ? 'queued' as const : 'waiting' as const,
      head_revision: publication.head_revision, reason_codes: [] } };
  if (condition === 'unrecognized') Object.assign(status, { continuation: { ...continuation, schema: 'unknown' } });
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(status);
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await screen.findByText({ blocked: 'Automatic workflow needs attention', unknown: 'Automatic workflow outcome needs confirmation',
    expired: 'Workflow permission has expired; confirm the saved outcome',
    unrecognized: 'Automatic workflow status needs confirmation' }[condition]);
  expect(screen.queryByText('Waiting for GitHub checks before merging')).not.toBeInTheDocument();
  expect(screen.queryByText('Waiting in the GitHub merge queue')).not.toBeInTheDocument();
  expect(screen.queryByText('You can leave this page. ADP continues the saved workflow and records its progress.')).not.toBeInTheDocument();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('keeps a failed Task visible even before the server records its stop', async () => {
  const saved = { ...serverReceipt(), task_observation: { state: 'failed',
    error: { code: 'protocol_violation', message: 'The repair Task stopped before validation.' } } };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await screen.findByText('Repair Task failed');
  expect(screen.getByRole('alert')).toHaveTextContent('The repair Task stopped before validation.');
  expect(screen.queryByText('You can leave this page. ADP continues the saved workflow and records its progress.')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /Continue repair/ })).not.toBeInTheDocument();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});

it('retains expired server intent without claiming that the workflow continues', async () => {
  const saved = serverReceipt();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved,
    continuation: { ...saved.continuation!, expires_at: new Date(Date.now() - 1000).toISOString() } });
  vi.useFakeTimers();
  await act(async () => { render(<SecurityContinuumResults productId="product" projectId="project" result={result} />); });
  expect(revealDetails(screen.getByText('Workflow permission has expired; confirm the saved outcome'))).toBeVisible();
  expect(screen.queryByRole('button', { name: /Continue repair/ })).not.toBeInTheDocument();
  expect(screen.queryByText('You can leave this page. ADP continues the saved workflow and records its progress.')).not.toBeInTheDocument();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved,
    continuation: { ...saved.continuation!, state: 'blocked', reason_code: 'workflow_expired' } });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(revealDetails(screen.getByText('Workflow: workflow expired.'))).toBeVisible();
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(2);
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('puts the saved repair and persistent Task board first, with unused proposal setup collapsed', async () => {
  const proposals = ['unused-one', 'unused-two', 'saved'].map(id => ({
    ...result.continuum!.artifacts[0], artifactId: id, issue_id: id,
  }));
  const scan = { ...result, continuum: { ...result.continuum!, artifacts: proposals } };
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, artifactId) => {
    if (artifactId !== 'saved') throw { status: 404 };
    return { ...receipt, task_id: 'task', state: 'task_pending', task_board_enabled: true,
      task_observation: { state: 'failed', error: { code: 'task_failed', message: 'The repair Task stopped before completion.' } } };
  });
  const view = render(<SecurityContinuumResults productId="product" projectId="project" result={scan} />);
  await screen.findByText('Repair Task failed');
  await waitFor(() => expect(screen.getAllByRole('article')[0]).toHaveTextContent('Saved repair for issue saved'));
  const [saved, ...unused] = screen.getAllByRole('article');
  expect(revealDetails(within(saved).getByRole('alert'))).toBeVisible();
  expect(revealDetails(within(saved).getByRole('button', { name: 'Refresh repair status' }))).toBeVisible();
  for (const proposal of unused) {
    expect(within(proposal).getByText('Review and start this repair').closest('details')).not.toHaveAttribute('open');
    expect(within(proposal).getByRole('button', { name: 'Apply remediation with ADP', hidden: true })).not.toBeVisible();
  }
  await waitFor(() => expect(readTaskEvents).toHaveBeenCalledTimes(1));
  const [, , signal, send] = vi.mocked(readTaskEvents).mock.calls[0];
  act(() => send({ kind: 'snapshot', status: 'failed', taskBoard }));
  const board = within(saved).getByRole('region', { name: 'Task board' });
  expect(revealDetails(board)).toBeVisible();
  expect(board.compareDocumentPosition(within(saved).getByText('Repair settings and selected patches')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  view.rerender(<SecurityContinuumResults productId="product" projectId="project" result={scan} productAutoRescan={false} />);
  expect(screen.getAllByRole('article')[0]).toBe(saved);
  expect(within(saved).getByRole('region', { name: 'Task board' })).toBe(board);
  expect(readTaskEvents).toHaveBeenCalledTimes(1);
  expect(signal.aborted).toBe(false);
  fireEvent.click(within(unused[0]).getByText('Review and start this repair'));
  expect(revealDetails(within(unused[0]).getByRole('button', { name: 'Apply remediation with ADP' }))).toBeVisible();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('keeps an unconfirmed proposal read visible beside a saved repair', async () => {
  const proposals = ['unconfirmed', 'saved'].map(id => ({
    ...result.continuum!.artifacts[0], artifactId: id, issue_id: id,
  }));
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, artifactId) => {
    if (artifactId === 'unconfirmed') throw { status: 403 };
    return { ...receipt, state: 'reviewed' };
  });
  render(<SecurityContinuumResults productId="product" projectId="project"
    result={{ ...result, continuum: { ...result.continuum!, artifacts: proposals } }} />);
  const alert = await screen.findByText('Repair settings or saved progress could not be loaded. Refresh this result to try again.');
  expect(revealDetails(alert)).toBeVisible();
  const unconfirmed = alert.closest('article')!;
  expect(within(unconfirmed).getByText('Review and start this repair').closest('details')).toHaveAttribute('open');
  expect(within(unconfirmed).getByRole('button', { name: 'Apply remediation with ADP' })).toBeDisabled();
  expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
});

it('shows durable work-item progress in the Product repair without treating done cards as security acceptance', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...receipt, task_id: 'task', state: 'task_pending', task_board_enabled: true });
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await screen.findByRole('region', { name: 'Remediation activity' });
  await waitFor(() => expect(readTaskEvents).toHaveBeenCalled());
  const send = vi.mocked(readTaskEvents).mock.calls.at(-1)![3];
  act(() => send({ kind: 'snapshot', status: 'running', taskBoard }));
  expect(revealDetails(screen.getByRole('region', { name: 'Task board' }))).toBeVisible();
  for (const [index, status] of ['in_progress', 'validating', 'done'].entries()) {
    act(() => send({ kind: 'event', cursor: `task:${index + 1}`, event: { task_id: 'task', sequence: index + 1,
      type: 'board.item.updated', timestamp: 'now', data: { board_revision: index + 2,
        board_items: [{ ...taskBoard.items[0], status, activity: 'Reviewed the proposed change',
          evidence_refs: [{ artifact_id: 'art_evidence', content_sha256: 'c'.repeat(64) }] }] } } }));
  }
  expect(revealDetails(screen.getByText('1 of 2 work items done'))).toBeVisible();
  expect(revealDetails(screen.getByRole('button', { name: 'Download evidence 1' }))).toBeVisible();
  expect(screen.queryByText('Fix verified by a complete scan')).not.toBeInTheDocument();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it.each([false, undefined])('shows Task progress and finishes without a paid rescan when saved choice is %s', async autoRescan => {
  const context = await vi.mocked(api.getContinuumRemediationContext)('product', 'project', 'result', 'patch');
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue({...context, auto_rescan: autoRescan});
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue({...receipt, auto_rescan: false});
  vi.mocked(api.verifyContinuumRemediation).mockResolvedValue({...receipt, auto_rescan: false, task_id: 'task', state: 'task_pending'});
  const view = render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await waitFor(() => expect(screen.getByRole('button', {name: 'Apply remediation with ADP'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button', {name: 'Apply remediation with ADP'}));
  await screen.findByRole('region', {name: 'Remediation activity'});
  await waitFor(() => expect(readTaskEvents).toHaveBeenCalled());
  expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product','project','result','patch','product-repo',
    ['regression passes'],undefined,['patch'],['Preserve callback behavior.'],false,'pull_request',true,undefined,undefined);
  const [, , signal, send] = vi.mocked(readTaskEvents).mock.calls.at(-1)!;
  const update: TaskUpdate = {kind: 'event', cursor: 'task:1', event: {
    task_id: 'task', sequence: 1, type: 'progress.updated', timestamp: 'now',
    data: {stage: 'repository_validation', message: 'Running regression tests for the proposed repair.'},
  }};
  act(() => send(update));
  expect(revealDetails(screen.getByText('Running regression tests for the proposed repair.'))).toBeVisible();
  expect(screen.queryByText('Fix verified by a complete scan')).not.toBeInTheDocument();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt, task_id: 'task', publication,
    auto_rescan: false, state: 'pr_ready_unverified', ci: {state: 'passed', head_revision: publication.head_revision, reason_codes: []}});
  act(() => send({kind: 'event', cursor: 'task:2', event: {...update.event!, sequence: 2, type: 'task.completed', data: {}}}));
  expect(revealDetails(await screen.findByText('CI passed; pull request ready for review'))).toBeVisible();
  expect(screen.getByRole('link', {name: 'Open pull request #42'})).toHaveAttribute('href', publication.url);
  expect(screen.queryByRole('button', {name: 'Continue repair'})).not.toBeInTheDocument();
  vi.useFakeTimers();
  const reads = vi.mocked(api.getContinuumRemediationStatus).mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(reads);
  expect(api.planContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1);
  view.unmount();
  expect(signal.aborted).toBe(true);
});

it('does not enroll a saved repair in a rescan when the product default later becomes enabled', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt, task_id: 'task', state: 'task_pending', auto_rescan: false});
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue({...receipt, task_id: 'task', state: 'task_pending', auto_rescan: false});
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  fireEvent.click(await screen.findByRole('button', {name: 'Continue repair'}));
  await waitFor(() => expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product','project','result','patch','product-repo',
    ['regression passes'],undefined,['patch'],[],false,'pull_request',undefined,undefined,undefined));
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});

it('uses a newly saved product choice while the same result remains open', async () => {
  const view = render(<SecurityContinuumResults productId="product" projectId="project" result={result} productAutoRescan={false} />);
  await waitFor(() => expect(screen.getByRole('button', {name: 'Apply remediation with ADP'})).toBeEnabled());
  view.rerender(<SecurityContinuumResults productId="product" projectId="project" result={result} productAutoRescan />);
  fireEvent.click(screen.getByRole('button', {name: 'Apply remediation with ADP'}));
  await waitFor(() => expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product','project','result','patch','product-repo',
    ['regression passes'],undefined,['patch'],['Preserve callback behavior.'],true,'pull_request',true,undefined,undefined));
  expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1);
});

it('does not trust a Task completion event as proof of repository or security validation', async () => {
  await start();
  await waitFor(() => expect(readTaskEvents).toHaveBeenCalled());
  vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue({status: 503});
  const send = vi.mocked(readTaskEvents).mock.calls.at(-1)![3];
  act(() => send({kind: 'event', cursor: 'task:1', event: {
    task_id: 'task', sequence: 1, type: 'task.completed', timestamp: 'now', data: {message: 'All fixed'},
  }}));
  expect(await screen.findByRole('alert')).toHaveTextContent('Saved repair progress could not be read');
  expect(screen.queryByText('Fix verified by a complete scan')).not.toBeInTheDocument();
  expect(screen.queryByRole('link')).not.toBeInTheDocument();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});

it('shows an owned pre-model failure without claiming repository validation ran or offering to resume it', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt, task_id: 'task', state: 'task_pending',
    task_observation: {state: 'failed', error: {code: 'request_bound_exceeded',
      message: 'The Task model request exceeded its supported size limit.'}}});
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  expect(revealDetails(await screen.findByText('Repair Task failed'))).toBeVisible();
  expect(screen.getByRole('alert')).toHaveTextContent('The Task model request exceeded its supported size limit. (request_bound_exceeded)');
  expect(screen.getByRole('alert')).toHaveTextContent('continuing this saved repair cannot restart it');
  expect(screen.queryByText('Repository validation or PR publication needs attention')).not.toBeInTheDocument();
  expect(screen.queryByText('Repository checks passed.')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', {name: /Continue repair/})).not.toBeInTheDocument();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it.each([['failed', 'Repair Task failed'], ['cancelled', 'Repair Task cancelled']])(
  'renders a legacy %s receipt without inventing an error or completed stage', async (state, label) => {
    vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt, task_id: 'task', state: 'task_pending',
      task_observation: {state}});
    render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
    expect(revealDetails(await screen.findByText(label))).toBeVisible();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByText('Repository validation or PR publication needs attention')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', {name: /Continue repair/})).not.toBeInTheDocument();
  },
);

describe('Continuum repair workflow', () => {
  it('uses saved policy and starts the retained Task without manual setup', async () => {
    await start();
    expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product','project','result','patch','product-repo',
      ['regression passes'],undefined,['patch'],['Preserve callback behavior.'],true,'pull_request',true,undefined,undefined);
    expect(api.startContinuumRemediationTask).toHaveBeenCalledWith({...receipt,auto_rescan:true});
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(screen.queryByText(/Fix verified/)).not.toBeInTheDocument();
  });
  it('shows the actual validated PR and refreshes an existing workflow without requesting a scan', async () => {
    const saved = {...receipt,task_id:'task',state:'awaiting_rescan',auto_rescan:true,publication};
    vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
    render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
    expect(await screen.findByRole('link',{name:'Open pull request #42'})).toHaveAttribute('href',publication.url);
    fireEvent.click(screen.getByRole('button',{name:'Refresh repair status'}));
    await waitFor(() => expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(2));
    expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
    expect(api.planContinuumRemediationRescan).not.toHaveBeenCalled();
    expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  });
  it('progresses the explicitly started repair through one rescan and verifies its saved result', async () => {
    await start();
    vi.useFakeTimers();
    vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt,auto_rescan:true,task_id:'task',state:'awaiting_rescan',publication});
    vi.mocked(api.planContinuumRemediationRescan).mockResolvedValue({...receipt,auto_rescan:true,task_id:'task',state:'awaiting_rescan',publication});
    vi.mocked(api.startContinuumRemediationRescan).mockResolvedValue({...receipt,auto_rescan:true,task_id:'task',state:'rescan_pending',publication,candidate_run_id:'candidate-run',candidate_run_state:'running'});
    // Restart the read timer under the fake clock via a manual read; that read itself never launches a scan.
    fireEvent.click(screen.getByRole('button',{name:'Refresh repair status'}));
    await act(async () => { await Promise.resolve(); });
    expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(api.startContinuumRemediationRescan).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Verification scan in progress')).toBeInTheDocument();
    vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt,auto_rescan:true,task_id:'task',publication,
      state:'verified_in_revision',fixed:true,verified_revision:publication.head_revision,candidate_run_id:'candidate-run',candidate_result_id:'candidate-result'});
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(screen.getByText('Fix verified by a complete scan')).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
    expect(api.startContinuumRemediationRescan).toHaveBeenCalledTimes(1);
  });
  it('retains oversized patches without starting an unsupported Task', async () => {
    vi.mocked(api.prepareContinuumRemediation).mockResolvedValue({...receipt,state:'delivery_limit_exceeded'});
    render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
    await waitFor(() => expect(screen.getByRole('button',{name:'Apply remediation with ADP'})).toBeEnabled());
    fireEvent.click(screen.getByRole('button',{name:'Apply remediation with ADP'}));
    expect(await screen.findByRole('alert')).toHaveTextContent('selected fixes exceed the repair input limit');
    expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  });
  it('does not treat a forbidden status read as a new repair', async () => {
    vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue({status:403});
    render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
    await screen.findByRole('alert');
    expect(screen.getByRole('button',{name:'Apply remediation with ADP'})).toBeDisabled();
    expect(api.prepareContinuumRemediation).not.toHaveBeenCalled();
  });
  it('does not retry an unknown candidate run or claim the finding is fixed', async () => {
    vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt,task_id:'task',auto_rescan:true,
      state:'rescan_pending',candidate_run_id:'candidate-run',candidate_run_state:'outcome_unknown',publication});
    render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
    expect(await screen.findByText('Verification scan needs attention')).toBeInTheDocument();
    expect(screen.queryByRole('button',{name:'Continue repair and verification'})).not.toBeInTheDocument();
    expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
    expect(screen.queryByText('Fix verified by a complete scan')).not.toBeInTheDocument();
  });
  it('does not turn an untrusted publication value into an executable link', async () => {
    vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt,task_id:'task',state:'task_pending',
      task_observation:{state:'running',publication_url:'javascript:alert(1)'}});
    render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
    await screen.findByText('Applying the repair, running checks, and opening a pull request');
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });
});

it('stops an unfinished handoff after navigation without submitting a stale Task', async () => {
  let complete!: (value: SecurityRemediationReceipt) => void;
  vi.mocked(api.prepareContinuumRemediation).mockImplementation(() => new Promise(resolve => { complete = resolve; }));
  const view = render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await waitFor(() => expect(screen.getByRole('button',{name:'Apply remediation with ADP'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'Apply remediation with ADP'}));
  await waitFor(() => expect(api.prepareContinuumRemediation).toHaveBeenCalled());
  view.unmount();
  await act(async () => complete({...receipt,auto_rescan:true}));
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});
it('resumes a saved Task without a second Task submission', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt,state:'task_pending',task_id:'task',auto_rescan:true});
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue({...receipt,state:'task_pending',task_id:'task',auto_rescan:true});
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  const resume = await screen.findByRole('button',{name:'Continue repair and verification'});
  fireEvent.click(resume);
  await waitFor(() => expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product','project','result','patch',
    'product-repo',['regression passes'],undefined,['patch'],[],true,'pull_request',undefined,undefined,undefined));
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it('continues the retained readiness check before starting its single scan', async () => {
  await start();
  vi.useFakeTimers();
  const preparing: SecurityRemediationReceipt = {...receipt, auto_rescan: true, task_id: 'task', publication,
    state: 'rescan_preparing', rescan_readiness: {operation_id: 'check', state: 'running', binding_id: 'binding', binding_generation: 2}};
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(preparing);
  vi.mocked(api.planContinuumRemediationRescan).mockResolvedValue(preparing);
  vi.mocked(api.startContinuumRemediationRescan).mockResolvedValueOnce(preparing).mockResolvedValueOnce({
    ...preparing, state: 'rescan_pending', candidate_run_id: 'candidate-run', candidate_run_state: 'running'});
  fireEvent.click(screen.getByRole('button', {name: 'Refresh repair status'}));
  await act(async () => { await Promise.resolve(); });
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByText('Checking provider readiness for the verification scan')).toBeInTheDocument();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByText('Verification scan in progress')).toBeInTheDocument();
  expect(api.startContinuumRemediationRescan).toHaveBeenCalledTimes(2);
});

it('stops on an uncertain provider check without requesting a scan', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({...receipt, auto_rescan: true, task_id: 'task', publication,
    state: 'rescan_preparing', rescan_readiness: {operation_id: 'check', state: 'outcome_unknown', binding_id: 'binding', binding_generation: 2}});
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  expect(await screen.findByText('Provider readiness check needs attention')).toBeInTheDocument();
  expect(screen.queryByRole('button', {name: 'Continue repair and verification'})).not.toBeInTheDocument();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});

it.each([false, true])('delivers one repair Task with automatic merge and rescan=%s', async autoRescan => {
  const context = await vi.mocked(api.getContinuumRemediationContext)('product','project','result','patch');
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue({...context, auto_rescan: autoRescan, delivery_mode: 'auto_merge', auto_merge_allowed: true});
  const retained: SecurityRemediationReceipt = {...receipt, auto_rescan: autoRescan, delivery_mode: 'auto_merge'};
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue(retained);
  vi.mocked(api.verifyContinuumRemediation).mockResolvedValue({...retained, task_id: 'task', state: 'task_pending'});
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await waitFor(() => expect(screen.getByRole('button', {name: 'Apply remediation with ADP'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button', {name: 'Apply remediation with ADP'}));
  await screen.findByRole('region', {name: 'Remediation activity'});
  expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1);
  expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product','project','result','patch','product-repo',
    ['regression passes'],undefined,['patch'],['Preserve callback behavior.'],autoRescan,'auto_merge',true,undefined,undefined);
  vi.useFakeTimers();
  const ready: SecurityRemediationReceipt = {...retained, task_id:'task', publication, state: autoRescan ? 'awaiting_rescan' : 'pr_ready_unverified'};
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(ready);
  vi.mocked(api.planContinuumRemediationRescan).mockResolvedValue(ready);
  vi.mocked(api.startContinuumRemediationRescan).mockResolvedValue({...ready, state:'rescan_pending', candidate_run_id:'scan', candidate_run_state:'running'});
  fireEvent.click(screen.getByRole('button', {name:'Refresh repair status'}));
  await act(async () => { await Promise.resolve(); });
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
  let eligible = ready;
  if (autoRescan) {
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(api.startContinuumRemediationRescan).toHaveBeenCalledTimes(1);
    expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
    eligible = {...ready, state:'verified_in_revision', fixed:true, verified_revision:publication.head_revision, candidate_run_id:'scan', candidate_result_id:'scan-result'};
    vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(eligible);
  }
  vi.mocked(api.mergeContinuumRemediation).mockResolvedValue({...eligible, merge_verified:true, merge:{state:'merged', head_revision:publication.head_revision, merge_commit:'c'.repeat(40), reason_codes:[]}});
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(api.mergeContinuumRemediation).toHaveBeenCalledTimes(1);
  expect(revealDetails(screen.getByText(autoRescan ? 'Merged; fix verified in the scanned revision' : 'Merged; security verification pending'))).toBeVisible();
  await act(async () => { await vi.advanceTimersByTimeAsync(15000); });
  expect(api.mergeContinuumRemediation).toHaveBeenCalledTimes(1);
  expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1);
  expect(api.startContinuumRemediationRescan).toHaveBeenCalledTimes(autoRescan ? 1 : 0);
});

it('cannot upgrade an existing PR repair by changing the product delivery default', async () => {
  const saved = {...receipt, task_id:'task', state:'task_pending', auto_rescan:false, delivery_mode:'pull_request' as const};
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  vi.mocked(api.prepareContinuumRemediation).mockResolvedValue(saved);
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} productDeliveryMode="auto_merge" />);
  fireEvent.click(await screen.findByRole('button', {name:'Continue repair'}));
  await waitFor(() => expect(api.prepareContinuumRemediation).toHaveBeenCalledWith('product','project','result','patch','product-repo',
    ['regression passes'],undefined,['patch'],[],false,'pull_request',undefined,undefined,undefined));
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
});

it('explains missing repository merge permission before starting a Task', async () => {
  const context = await vi.mocked(api.getContinuumRemediationContext)('product','project','result','patch');
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue({...context, delivery_mode:'auto_merge', auto_merge_allowed:false});
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  expect(await screen.findByRole('alert')).toHaveTextContent('Automatic merge is not enabled');
  expect(screen.getByRole('button', {name:'Apply remediation with ADP'})).toBeDisabled();
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
});

it.each(['blocked','outcome_unknown'] as const)('requires explicit reconciliation after merge is %s and keeps refresh read-only', async state => {
  const saved: SecurityRemediationReceipt = {...receipt, task_id:'task', state:'pr_ready_unverified', publication,
    delivery_mode:'auto_merge', auto_rescan:false, merge:{state, head_revision:publication.head_revision, reason_codes:['provider_unavailable']}};
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  vi.mocked(api.mergeContinuumRemediation).mockResolvedValue(saved);
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  fireEvent.click(await screen.findByRole('button', {name:'Refresh repair status'}));
  await waitFor(() => expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(2));
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', {name:state === 'blocked' ? 'Continue automatic merge' : 'Reconcile merge outcome'}));
  await waitFor(() => expect(api.mergeContinuumRemediation).toHaveBeenCalledTimes(1));
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});
