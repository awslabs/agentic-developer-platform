import { revealDetails } from '../../../fixtures/revealDetails';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import SecurityContinuumResults from '@/pages/products/services/SecurityContinuumResults';
import * as api from '@/services/l5Services';
import type { SecurityRemediationReceipt, SecurityResult } from '@/services/l5Services';
import { readTaskEvents } from '@/services/taskActivity';

vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn() }));
vi.mock('@/services/l5Services', () => ({
  getContinuumRemediationContext: vi.fn(), getContinuumRemediationStatus: vi.fn(), getContinuumRemediationAttempts: vi.fn(),
  prepareContinuumRemediation: vi.fn(), uploadContinuumPatchArtifacts: vi.fn(), startContinuumRemediationTask: vi.fn(),
  verifyContinuumRemediation: vi.fn(), planContinuumRemediationRescan: vi.fn(), startContinuumRemediationRescan: vi.fn(),
  mergeContinuumRemediation: vi.fn(), retryContinuumRemediation: vi.fn(), repairContinuumCi: vi.fn(), continueContinuumPublication: vi.fn(),
}));

const head = 'b'.repeat(40);
const result = { result_id: 'result', continuum: { artifacts: [{ artifactId: 'patch', artifactType: 'PATCH', issue_id: 'issue',
  body: { patch: { patch: 'reviewable diff', patchSha256: 'a'.repeat(64), delivery: { status: 'DELIVERED' } } } }] } } as SecurityResult;
function receipt(): SecurityRemediationReceipt {
  return { state: 'pr_ready_unverified', fixed: false, auto_rescan: false, delivery_mode: 'auto_merge',
    task_id: 'developer-task', idempotency_key: 'original-key', task_request: {}, ci: { state: 'pending', head_revision: head, reason_codes: [] },
    publication: { provider: 'github', url: 'https://github.com/example/app/pull/42', number: 42, branch: 'repair',
      head_revision: head, validation_status: 'passed' },
    task_observation: { state: 'completed', validated_commit: head },
    continuation: { schema: 'continuum-continuation/v1', mode: 'server', operation_id: 'operation', state: 'waiting',
      stage: 'waiting_ci', reason_code: null, updated_at: new Date().toISOString(),
      expires_at: new Date(Date.now() + 3600000).toISOString(), retry_at: null } };
}
function amendedReceipt(): SecurityRemediationReceipt {
  const saved = receipt();
  const corrected = 'e'.repeat(40);
  return { ...saved, ci: { state: 'pending', head_revision: corrected, reason_codes: [] },
    publication_amendment: { schema: 'remediation-publication-amendment/v1', operation_id: 'amendment', state: 'confirmed',
      source_head_revision: head, head_revision: corrected, plan_sha256: '1'.repeat(64), upstream_commit: '2'.repeat(40),
      paths: ['ci/check.py'], correction_sha256: '3'.repeat(64), reason_code: null, validation_inherited: true, validation_reexecuted: false },
    amended_publication: { ...saved.publication!, head_revision: corrected, source_head_revision: head,
      amendment_operation_id: 'amendment', equivalence_receipt_sha256: '4'.repeat(64), validation_status: 'inherited' } };
}
const mount = () => render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
function expectNoMutations() {
  for (const operation of [api.prepareContinuumRemediation, api.startContinuumRemediationTask, api.verifyContinuumRemediation,
    api.planContinuumRemediationRescan, api.startContinuumRemediationRescan, api.mergeContinuumRemediation,
    api.retryContinuumRemediation, api.continueContinuumPublication]) expect(operation).not.toHaveBeenCalled();
}
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(readTaskEvents).mockImplementation(async (_task, _cursor, signal) =>
    new Promise(resolve => signal.addEventListener('abort', () => resolve())));
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: null, attempts: [] });
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(receipt());
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue({ repository_alias: 'repo', auto_rescan: false,
    delivery_mode: 'auto_merge', auto_merge_allowed: true, repository: { provider: 'github', repository_id: 'repo', repository: 'example/app' },
    acceptance_criteria: ['validation passes'], patch_artifact_ids: ['patch'], review_constraints: [], validation_checks: [] });
});
afterEach(() => vi.useRealTimers());

it('keeps PR-only delivery in progress until current-head CI passes and never requests merge', async () => {
  const saved: SecurityRemediationReceipt = { ...receipt(), delivery_mode: 'pull_request' };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  vi.useFakeTimers();
  await act(async () => { mount(); });
  expect(screen.queryByText('Ready for review')).not.toBeInTheDocument();
  expect(revealDetails(screen.getByText('Waiting for required CI checks'))).toBeVisible();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved,
    ci: { state: 'passed', head_revision: head, reason_codes: [] },
    continuation: { ...saved.continuation!, state: 'complete', stage: 'complete' } });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByText('Ready for review')).toBeVisible();
  expect(revealDetails(screen.getByText('CI passed; pull request ready for review'))).toBeVisible();
  expectNoMutations();
});

it('rechecks failed CI in PR-only mode with ordinary reads, retaining the Task and MR', async () => {
  const saved: SecurityRemediationReceipt = { ...receipt(), delivery_mode: 'pull_request',
    ci: { state: 'blocked', head_revision: head, reason_codes: ['failing_checks'] },
    continuation: { ...receipt().continuation!, state: 'complete', stage: 'complete' } };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  mount();
  expect(revealDetails(await screen.findByText('CI failed or blocked; pull request remains open'))).toBeVisible();
  expect(screen.queryByText('Ready for review')).not.toBeInTheDocument();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved,
    ci: { state: 'passed', head_revision: head, reason_codes: [] } });
  fireEvent.click(screen.getByRole('button', { name: 'Recheck CI' }));
  expect(await screen.findByText('Ready for review')).toBeVisible();
  expectNoMutations();
});

it('keeps one repair Task and its periodic updates while CI gates automatic merge', async () => {
  mount();
  expect(revealDetails(await screen.findByText('Waiting for required CI checks'))).toBeVisible();
  expect(revealDetails(screen.getByText(/No further Continuum scan will run/))).toBeVisible();
  await waitFor(() => expect(readTaskEvents).toHaveBeenCalledWith('developer-task', undefined, expect.any(AbortSignal), expect.any(Function)));
  const stream = vi.mocked(readTaskEvents).mock.calls[0];
  act(() => stream[3]({ kind: 'event', event: { sequence: 1, type: 'progress.updated',
    timestamp: new Date().toISOString(), data: { stage: 'review', message: 'Reviewed the combined fixes against all selected findings.' } } }));
  expect(screen.getByRole('region', { name: 'Remediation activity' })).toHaveTextContent('Reviewed the combined fixes against all selected findings.');
  expect(new Set(vi.mocked(readTaskEvents).mock.calls.map(([id]) => id))).toEqual(new Set(['developer-task']));
  expectNoMutations();
});

it('observes CI and the same Task’s automatic merge without a rescan or browser mutations', async () => {
  const saved = receipt();
  vi.useFakeTimers();
  await act(async () => { mount(); });
  expect(revealDetails(screen.getByText('Waiting for required CI checks'))).toBeVisible();
  const passed: SecurityRemediationReceipt = { ...saved, ci: { state: 'passed', head_revision: head, reason_codes: [] },
    continuation: { ...saved.continuation!, stage: 'waiting_merge' } };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(passed);
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(revealDetails(screen.getByText('CI passed; preparing automatic merge'))).toBeVisible();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...passed,
    merge: { state: 'merged', head_revision: head, reason_codes: [], merge_commit: 'c'.repeat(40) },
    continuation: { ...passed.continuation!, stage: 'complete', state: 'complete' } });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(revealDetails(screen.getByText('Merged after CI; no rescan requested'))).toBeVisible();
  expect(screen.queryByText('Merged; security verification pending')).not.toBeInTheDocument();
  expect(revealDetails(screen.getByText(/The repair and CI results do not replace or change the original scan findings/))).toBeVisible();
  const reads = vi.mocked(api.getContinuumRemediationStatus).mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(15000); });
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(reads);
  expect(new Set(vi.mocked(readTaskEvents).mock.calls.map(([id]) => id))).toEqual(new Set(['developer-task']));
  expectNoMutations();
});

it.each([false, true])('keeps the PR open on blocked CI and rechecks the same Task after correction, amended=%s', async amended => {
  const saved = amended ? amendedReceipt() : receipt();
  const currentHead = saved.ci!.head_revision;
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved,
    ci: { state: 'blocked', head_revision: currentHead, reason_codes: ['failing_checks'] },
    merge: { state: 'blocked', head_revision: currentHead, reason_codes: ['failing_checks'] },
    continuation: { ...saved.continuation!, stage: 'waiting_ci', state: 'blocked', reason_code: 'failing_checks' } });
  mount();
  expect(revealDetails(await screen.findByText('CI failed or blocked; pull request remains open'))).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Continue automatic merge' })).not.toBeInTheDocument();
  expectNoMutations();
  vi.mocked(api.mergeContinuumRemediation).mockResolvedValue({ ...saved,
    ci: { state: 'passed', head_revision: currentHead, reason_codes: [] },
    merge: { state: 'merged', head_revision: currentHead, reason_codes: [], merge_commit: 'c'.repeat(40) },
    continuation: { ...saved.continuation!, stage: 'complete', state: 'complete' } });
  fireEvent.click(screen.getByRole('button', { name: 'Recheck CI' }));
  expect(revealDetails(await screen.findByText('Merged after CI; no rescan requested'))).toBeVisible();
  expect(api.mergeContinuumRemediation).toHaveBeenCalledExactlyOnceWith('product', 'project', 'result', 'patch', undefined);
  expect(api.startContinuumRemediationTask).not.toHaveBeenCalled();
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.planContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
});

it.each([false, true])('rejects CI for an earlier PR revision, amended=%s', async amended => {
  const saved = amended ? amendedReceipt() : receipt();
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue({ ...saved,
    ci: { state: 'passed', head_revision: 'c'.repeat(40), reason_codes: [] } });
  mount();
  expect(revealDetails(await screen.findByText('CI status needs confirmation'))).toBeVisible();
  expect(screen.queryByText('Required CI checks passed for the current PR revision.')).not.toBeInTheDocument();
  expectNoMutations();
});


it('offers one CI repair through ordinary Task handoff and retains the existing MR', async () => {
  const saved: SecurityRemediationReceipt = { ...receipt(), delivery_mode: 'pull_request',
    ci: { state: 'blocked', head_revision: head, reason_codes: ['required_check_failed'] } };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: null, attempts: [{
    attempt_id: null, attempt_number: 1, predecessor_task_id: null, task_id: saved.task_id, state: saved.state,
    retry_allowed: false, retry_blocker: null, ci_repair_available: true }] });
  const child: SecurityRemediationReceipt = { state: 'reviewed', fixed: false, attempt_kind: 'ci_repair',
    attempt_id: 'ci-repair-attempt', predecessor_task_id: saved.task_id, auto_rescan: false, delivery_mode: 'pull_request',
    idempotency_key: 'ci-repair-task-key', task_request: { acceptance_criteria: ['frozen checks pass'] },
    repair_publication: saved.publication };
  vi.mocked(api.repairContinuumCi).mockResolvedValue(child);
  vi.mocked(api.uploadContinuumPatchArtifacts).mockResolvedValue(child);
  vi.mocked(api.startContinuumRemediationTask).mockResolvedValue({ task_id: 'ci-repair-task' });
  vi.mocked(api.verifyContinuumRemediation).mockResolvedValue({ ...child, state: 'task_pending', task_id: 'ci-repair-task',
    task_observation: { state: 'running' }, continuation: { ...saved.continuation!, state: 'waiting', stage: 'waiting_task' } });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Repair CI with ADP' }));
  await waitFor(() => expect(api.startContinuumRemediationTask).toHaveBeenCalledTimes(1));
  expect(api.repairContinuumCi).toHaveBeenCalledWith('product', 'project', 'result', 'patch', 'developer-task', head, expect.any(String));
  expect(await screen.findByText(/CI repair: ADP is continuing/)).toBeVisible();
  expect(screen.getByRole('link', { name: /Open pull request/ })).toHaveAttribute('href', saved.publication!.url);
  expect(api.retryContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationRescan).not.toHaveBeenCalled();
  expect(api.mergeContinuumRemediation).not.toHaveBeenCalled();
  expect(api.startContinuumRemediationTask).toHaveBeenCalledWith(child);
});
