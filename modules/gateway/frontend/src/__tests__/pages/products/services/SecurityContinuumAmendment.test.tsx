import { revealDetails } from '../../../fixtures/revealDetails';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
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

const originalHead = 'a'.repeat(40);
const correctedHead = 'b'.repeat(40);
const mergeCommit = 'c'.repeat(40);
const result = { result_id: 'result', continuum: { artifacts: [{ artifactId: 'patch', artifactType: 'PATCH', issue_id: 'issue',
  body: { patch: { patch: 'original proposal' } } }] } } as SecurityResult;

function receipt(state: 'prepared' | 'running' | 'unknown' | 'blocked' | 'confirmed' = 'confirmed'): SecurityRemediationReceipt {
  return { task_id: 'original-task', attempt_id: null, state: 'verified', fixed: true, verified_revision: originalHead,
    idempotency_key: 'original-key', task_request: {}, auto_rescan: true, delivery_mode: 'auto_merge',
    task_observation: { state: 'completed', validated_commit: originalHead },
    publication: { provider: 'github', url: 'https://github.com/example/app/pull/42', number: 42, branch: 'repair',
      head_revision: originalHead, validation_status: 'passed' },
    publication_amendment: { schema: 'remediation-publication-amendment/v1', operation_id: 'amendment', state,
      source_head_revision: originalHead, correction_sha256: 'd'.repeat(64), reason_code: null,
      plan_sha256: 'f'.repeat(64), upstream_commit: 'd'.repeat(40), paths: ['tools/check.py', 'tests/test_check.py'],
      validation_inherited: true, validation_reexecuted: false, scan_revision: originalHead,
      ...(state === 'confirmed' ? { head_revision: correctedHead } : {}) },
    ...(state === 'confirmed' ? { amended_publication: { provider: 'github' as const, url: 'https://github.com/example/app/pull/42',
      number: 42, branch: 'repair', head_revision: correctedHead, source_head_revision: originalHead,
      amendment_operation_id: 'amendment', equivalence_receipt_sha256: 'e'.repeat(64), validation_status: 'inherited' as const } } : {}),
    continuation: { schema: 'continuum-continuation/v1', mode: 'server', operation_id: 'continuation',
      state: 'waiting', stage: 'waiting_merge', reason_code: null, updated_at: '2030-01-01T00:00:00Z',
      expires_at: '2030-01-02T00:00:00Z', retry_at: null } };
}

function recoveredScanReceipt(): SecurityRemediationReceipt {
  const saved = receipt();
  saved.state = 'awaiting_rescan'; saved.fixed = false;
  delete saved.verified_revision; delete saved.publication_amendment!.scan_revision;
  saved.task_observation!.state = 'failed';
  saved.publication_phase = { schema: 'remediation-publication-phase/v1', operation_id: 'original-publication',
    source_task_id: 'original-task', state: 'unknown', reason_code: null, task_resumed: false, validation_reexecuted: false,
    retained_check_count: 2, retained_validation_count: 2,
    diagnostic: { stage: 'ref_create', category: 'refused', http_status: 403 },
    updated_at: '2030-01-01T00:00:00Z', expires_at: '2030-01-02T00:00:00Z' };
  saved.publication_ref_recovery = { schema: 'remediation-publication-ref-recovery/v1', operation_id: 'recovery',
    publication_operation_id: 'original-publication', source_task_id: 'original-task', state: 'confirmed', reason_code: null,
    prior_git_objects: 'may_exist', task_resumed: false, validation_reexecuted: false,
    updated_at: '2030-01-01T00:00:00Z', expires_at: '2030-01-02T00:00:00Z' };
  saved.continuation!.stage = 'waiting_scan';
  return saved;
}

function noMutations() {
  for (const call of [api.continueContinuumPublication, api.retryContinuumRemediation, api.startContinuumRemediationTask,
    api.prepareContinuumRemediation, api.verifyContinuumRemediation, api.uploadContinuumPatchArtifacts,
    api.planContinuumRemediationRescan, api.startContinuumRemediationRescan, api.mergeContinuumRemediation]) expect(call).not.toHaveBeenCalled();
}
function mount() { return render(<SecurityContinuumResults productId="product" projectId="project" result={result} />); }

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue({ repository_alias: 'repo',
    repository: { provider: 'github', repository_id: '1', repository: 'example/app' }, acceptance_criteria: [], review_constraints: [],
    patch_artifact_ids: ['patch'], validation_checks: [], auto_rescan: true, delivery_mode: 'auto_merge', auto_merge_allowed: true });
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(receipt());
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: null, attempts: [
    { attempt_id: null, attempt_number: 1, predecessor_task_id: null, task_id: 'original-task', state: 'completed', retry_allowed: false, retry_blocker: null },
  ] });
});
afterEach(() => vi.useRealTimers());

it.each(['prepared', 'running'] as const)('shows %s correction ahead of the original unattempted merge stop', async state => {
  const saved = receipt(state);
  saved.merge = { state: 'blocked', head_revision: originalHead, reason_codes: ['ci_failure'] };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  mount();
  expect(revealDetails(await screen.findByText(state === 'prepared' ? 'CI correction prepared' : 'Correcting the pull request’s CI workflow'))).toBeVisible();
  expect(revealDetails(screen.getByRole('region', { name: 'CI workflow correction' }))).toBeVisible();
  expect(revealDetails(screen.getByText('Saved Task board: original-task'))).toBeVisible();
  expect(screen.queryByText('Automatic merge needs attention')).not.toBeInTheDocument();
  expect(screen.queryByText('Merge: ci failure.')).not.toBeInTheDocument();
  expect(screen.queryByText('Corrected PR head')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Continue automatic merge' })).not.toBeInTheDocument();
  noMutations();
});

it.each(['missing', 'blocked', 'unknown', 'expired'] as const)('keeps the %s controller stop visible during correction', async gate => {
  const saved = receipt('running');
  if (gate === 'missing') delete saved.continuation;
  else if (gate === 'expired') saved.continuation!.expires_at = '2000-01-01T00:00:00Z';
  else saved.continuation!.state = gate;
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  mount();
  const statuses = { missing: 'Automatic workflow status needs confirmation', blocked: 'Automatic workflow needs attention',
    unknown: 'Automatic workflow outcome needs confirmation', expired: 'Workflow permission has expired; confirm the saved outcome' };
  expect(revealDetails(await screen.findByText(statuses[gate]))).toBeVisible();
  expect(screen.queryByText('Correcting the pull request’s CI workflow')).not.toBeInTheDocument();
  expect(screen.queryByText(/You can leave this page/)).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /Continue repair|Apply remediation with ADP/ })).not.toBeInTheDocument();
  noMutations();
});

it.each(['unknown', 'blocked'] as const)('retains the %s outcome without showing a corrected head or a new action', async state => {
  const saved = receipt(state);
  saved.publication_amendment!.reason_code = 'ci_correction_unconfirmed';
  saved.merge = { state: 'blocked', head_revision: originalHead, reason_codes: ['original_stop'] };
  saved.continuation!.state = 'blocked';
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  mount();
  expect(revealDetails(await screen.findByText(state === 'unknown' ? 'CI correction outcome needs confirmation' : 'CI correction needs attention'))).toBeVisible();
  expect(revealDetails(screen.getByText('CI correction: ci correction unconfirmed.'))).toBeVisible();
  expect(screen.queryByText('Corrected PR head')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /Continue automatic merge|Reconcile merge|Retry repair/ })).not.toBeInTheDocument();
  noMutations();
});

it.each([true, false])('shows a confirmed correction with independent revision evidence, scan=%s', async scanned => {
  const saved = receipt();
  if (!scanned) {
    saved.fixed = false; saved.auto_rescan = false; saved.state = 'pr_ready_unverified';
    delete saved.verified_revision; delete saved.publication_amendment!.scan_revision;
  }
  saved.merge = { state: 'waiting', head_revision: correctedHead, reason_codes: [] };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  mount();
  expect(revealDetails(await screen.findByText('Waiting for GitHub checks before merging'))).toBeVisible();
  const panel = within(screen.getByRole('region', { name: 'CI workflow correction' }));
  expect(panel.getByText('Original repair validation revision').nextElementSibling).toHaveTextContent(originalHead);
  expect(panel.getByText('Corrected PR head').nextElementSibling).toHaveTextContent(correctedHead);
  if (scanned) expect(panel.getByText('Verification scan revision').nextElementSibling).toHaveTextContent(originalHead);
  else expect(panel.queryByText('Verification scan revision')).not.toBeInTheDocument();
  expect(revealDetails(panel.getByText(/the CI correction does not rerun it/))).toBeVisible();
  expect(revealDetails(screen.getByText(/Repository checks passed for the original repair revision/))).toBeVisible();
  expect(screen.getByRole('link', { name: 'Open pull request #42' })).toHaveAttribute('href', saved.publication!.url);
  expect(revealDetails(screen.getByText('Saved Task board: original-task'))).toBeVisible();
  noMutations();
});

it.each([
  'missing_amendment', 'missing_publication', 'schema', 'operation', 'source', 'head', 'same_head', 'digest', 'equivalence',
  'provider', 'url', 'number', 'branch', 'validation', 'inherited', 'reexecuted', 'original_validation', 'scan', 'unverified_scan',
  'unknown_with_head', 'unknown_with_publication', 'old_head_merge', 'plan', 'upstream', 'paths', 'duplicate_paths',
])('rejects unconfirmed %s evidence and hides merge success', async fault => {
  const saved = receipt();
  saved.merge = { state: 'merged', head_revision: correctedHead, reason_codes: [], merge_commit: mergeCommit };
  const amendment = saved.publication_amendment!;
  const amended = saved.amended_publication!;
  switch (fault) {
    case 'missing_amendment': delete saved.publication_amendment; break;
    case 'missing_publication': delete saved.amended_publication; break;
    case 'schema': Object.assign(amendment, { schema: 'unknown/v1' }); break;
    case 'operation': amended.amendment_operation_id = 'another-operation'; break;
    case 'source': amended.source_head_revision = correctedHead; break;
    case 'head': amended.head_revision = originalHead; break;
    case 'same_head': amendment.head_revision = amended.head_revision = originalHead; break;
    case 'digest': amendment.correction_sha256 = 'invalid'; break;
    case 'plan': amendment.plan_sha256 = 'invalid'; break;
    case 'upstream': amendment.upstream_commit = 'invalid'; break;
    case 'paths': amendment.paths = []; break;
    case 'duplicate_paths': amendment.paths = ['tools/check.py', 'tools/check.py']; break;
    case 'equivalence': amended.equivalence_receipt_sha256 = 'invalid'; break;
    case 'provider': Object.assign(amended, { provider: 'gitlab' }); break;
    case 'url': amended.url = 'https://github.com/example/other/pull/42'; break;
    case 'number': amended.number = 99; break;
    case 'branch': amended.branch = 'another-branch'; break;
    case 'validation': Object.assign(amended, { validation_status: 'passed' }); break;
    case 'inherited': Object.assign(amendment, { validation_inherited: false }); break;
    case 'reexecuted': Object.assign(amendment, { validation_reexecuted: true }); break;
    case 'original_validation': saved.task_observation!.validated_commit = correctedHead; break;
    case 'scan': amendment.scan_revision = correctedHead; break;
    case 'unverified_scan': saved.fixed = false; break;
    case 'unknown_with_head': amendment.state = 'unknown'; delete saved.amended_publication; break;
    case 'unknown_with_publication': amendment.state = 'unknown'; delete amendment.head_revision; break;
    case 'old_head_merge': saved.merge.head_revision = originalHead; break;
  }
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  mount();
  expect(revealDetails(await screen.findByText('CI correction status needs confirmation'))).toBeVisible();
  expect(revealDetails(screen.getByText(/The saved CI correction could not be confirmed/))).toBeVisible();
  expect(screen.queryByRole('region', { name: 'CI workflow correction' })).not.toBeInTheDocument();
  expect(screen.queryByText(/Merged commit:/)).not.toBeInTheDocument();
  expect(screen.queryByText(/^Merged;/)).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /Continue automatic merge|Reconcile merge|Retry repair/ })).not.toBeInTheDocument();
  noMutations();
});

it('observes and reloads the corrected merge without rerunning a Task, validation, scan or publication', async () => {
  const initial = receipt('running');
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(initial);
  const view = mount();
  await screen.findByText('Correcting the pull request’s CI workflow');
  vi.useFakeTimers();
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' })); });
  const completed = receipt();
  completed.merge = { state: 'merged', head_revision: correctedHead, reason_codes: [], merge_commit: mergeCommit };
  completed.continuation!.state = 'complete'; completed.continuation!.stage = 'complete';
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(completed);
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(revealDetails(screen.getByText('Merged; fix verified in the scanned revision'))).toBeVisible();
  expect(revealDetails(screen.getByText(`Merged commit: ${mergeCommit}. Deployment status is tracked separately.`))).toBeVisible();
  expect(revealDetails(screen.getByText(`Verified in revision ${originalHead}. Merge and deployment status are tracked separately.`))).toBeVisible();
  expect(api.getContinuumRemediationStatus).toHaveBeenCalledTimes(3);
  noMutations();
  view.unmount(); vi.useRealTimers(); mount();
  expect(revealDetails(await screen.findByText('Merged; fix verified in the scanned revision'))).toBeVisible();
  expect(revealDetails(screen.getByText('Saved Task board: original-task'))).toBeVisible();
  expect(within(screen.getByRole('region', { name: 'CI workflow correction' })).getByText('Corrected PR head').nextElementSibling).toHaveTextContent(correctedHead);
  noMutations();
});

it('does not describe inherited original checks as checks passed on the corrected PR head', async () => {
  mount();
  expect(revealDetails(await screen.findByText('CI correction published; preparing GitHub merge checks'))).toBeVisible();
  expect(screen.queryByText('Checks passed; preparing automatic merge')).not.toBeInTheDocument();
  expect(revealDetails(screen.getByText(/Repository checks passed for the original repair revision/))).toBeVisible();
  noMutations();
});

it.each([
  ['awaiting_rescan', undefined, 'Pull request validated; preparing verification scan'],
  ['rescan_preparing', undefined, 'Checking provider readiness for the verification scan'],
  ['rescan_pending', 'queued', 'Verification scan in progress'],
  ['rescan_pending', 'running', 'Verification scan in progress'],
  ['rescan_pending', 'failed', 'Verification scan needs attention'],
  ['findings_remain', 'succeeded', 'Verification scan completed; findings remain'],
] as const)('shows the %s / %s scan stage after a confirmed CI correction', async (state, runState, headline) => {
  const saved = recoveredScanReceipt();
  saved.state = state;
  if (runState) { saved.candidate_run_id = 'verification-run'; saved.candidate_run_state = runState; }
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  mount();
  expect(revealDetails(await screen.findByText(headline))).toBeVisible();
  expect(screen.queryByText('CI correction published; preparing GitHub merge checks')).not.toBeInTheDocument();
  const correction = within(screen.getByRole('region', { name: 'CI workflow correction' }));
  expect(correction.getByText('Original repair validation revision').nextElementSibling).toHaveTextContent(originalHead);
  expect(correction.getByText('Corrected PR head').nextElementSibling).toHaveTextContent(correctedHead);
  expect(revealDetails(screen.getByText('Saved Task board: original-task'))).toBeVisible();
  expect(screen.getByText('Saved Task board: original-task')).toBeInTheDocument();
  expect(screen.getByText(/Original Task: failed/)).toBeInTheDocument();
  noMutations();
});

it.each(['blocked', 'unknown', 'expired'] as const)('keeps the %s workflow stop ahead of a retained running scan', async gate => {
  const saved = recoveredScanReceipt();
  saved.state = 'rescan_pending'; saved.candidate_run_id = 'verification-run'; saved.candidate_run_state = 'running';
  if (gate === 'expired') saved.continuation!.expires_at = '2000-01-01T00:00:00Z';
  else saved.continuation!.state = gate;
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  mount();
  const headline = gate === 'blocked' ? 'Automatic workflow needs attention'
    : gate === 'unknown' ? 'Automatic workflow outcome needs confirmation'
      : 'Workflow permission has expired; confirm the saved outcome';
  expect(revealDetails(await screen.findByText(headline))).toBeVisible();
  expect(screen.queryByText('Verification scan in progress')).not.toBeInTheDocument();
  noMutations();
});

it('updates from scan progress to merge checks and restores that stage without restarting work', async () => {
  const scanning = recoveredScanReceipt();
  scanning.state = 'rescan_pending'; scanning.candidate_run_id = 'verification-run'; scanning.candidate_run_state = 'running';
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(scanning);
  const view = mount();
  expect(revealDetails(await screen.findByText('Verification scan in progress'))).toBeVisible();
  const verified = recoveredScanReceipt();
  verified.state = 'verified_in_revision'; verified.fixed = true; verified.verified_revision = originalHead;
  verified.publication_amendment!.scan_revision = originalHead;
  verified.candidate_run_id = 'verification-run'; verified.candidate_run_state = 'succeeded';
  verified.continuation!.stage = 'waiting_merge';
  vi.useFakeTimers();
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' })); });
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(verified);
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(revealDetails(screen.getByText('CI correction published; preparing GitHub merge checks'))).toBeVisible();
  expect(screen.queryByText('Verification scan in progress')).not.toBeInTheDocument();
  const checking = { ...verified, merge: { state: 'waiting' as const, head_revision: correctedHead, reason_codes: [] } };
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(checking);
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(revealDetails(screen.getByText('Waiting for GitHub checks before merging'))).toBeVisible();
  noMutations();
  view.unmount(); vi.useRealTimers(); mount();
  expect(revealDetails(await screen.findByText('Waiting for GitHub checks before merging'))).toBeVisible();
  expect(screen.getByText('Saved Task board: original-task')).toBeInTheDocument();
  expect(screen.getByText(/Original Task: failed/)).toBeInTheDocument();
  noMutations();
});

it('keeps a receipt with amendment metadata under server ownership when other recovery flags appear', async () => {
  const saved = receipt('unknown');
  delete saved.continuation;
  saved.publication_recovery_available = true;
  vi.mocked(api.getContinuumRemediationStatus).mockResolvedValue(saved);
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ current_attempt_id: null, attempts: [
    { attempt_id: null, attempt_number: 1, predecessor_task_id: null, task_id: 'original-task', state: 'failed', retry_allowed: true, retry_blocker: null },
  ] });
  mount();
  expect(revealDetails(await screen.findByText('CI correction outcome needs confirmation'))).toBeVisible();
  expect(screen.queryByRole('button', { name: /Continue publication|Recover publication|Continue repair|Retry repair/ })).not.toBeInTheDocument();
  noMutations();
});
