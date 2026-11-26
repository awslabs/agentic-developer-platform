import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import SecurityResultsBrowser from '@/pages/products/services/SecurityResultsBrowser';
import * as api from '@/services/l5Services';
import { readTaskEvents } from '@/services/taskActivity';
import { configuration, context, findings, repair, result, run, secondRun, taskId } from '../../../fixtures/securityResultsWorkflow';

vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn() }));
vi.mock('@/services/taskValidation', async original => ({ ...await original<typeof import('@/services/taskValidation')>(), readTaskValidation: vi.fn().mockResolvedValue(null) }));
vi.mock('@/services/l5Services', async original => ({ ...await original<typeof import('@/services/l5Services')>(),
  listSecurityRuns: vi.fn(), getSecurityRun: vi.fn(), listSecurityResults: vi.fn(), getSecurityResult: vi.fn(), listSecurityFindings: vi.fn(), listSecurityTriage: vi.fn(),
  getSecurityRemediationAutomation: vi.fn().mockResolvedValue({ state: 'not_requested' }),
  getContinuumRemediationContext: vi.fn(), getContinuumRemediationAttempts: vi.fn(), getContinuumRemediationStatus: vi.fn(),
  prepareContinuumRemediation: vi.fn(), startContinuumRemediationTask: vi.fn(), mergeContinuumRemediation: vi.fn(), startContinuumRemediationRescan: vi.fn(),
}));
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.listSecurityRuns).mockResolvedValue({ items: [run, secondRun] });
  vi.mocked(api.getSecurityRun).mockImplementation(async (_p, _j, id) => ({ value: id === run.run_id ? run : secondRun, etag: '"run"' }));
  vi.mocked(api.listSecurityResults).mockImplementation(async (_p, _j, _cursor, id) => ({ items: id === run.run_id ? [result] : [] }));
  vi.mocked(api.getSecurityResult).mockResolvedValue(result);
  vi.mocked(api.listSecurityFindings).mockResolvedValue({ items: findings });
  vi.mocked(api.listSecurityTriage).mockResolvedValue({ value: { items: [] }, etag: '"triage"' });
  vi.mocked(api.getContinuumRemediationContext).mockResolvedValue(context);
  vi.mocked(api.getContinuumRemediationAttempts).mockResolvedValue({ attempts: [], current_attempt_id: null });
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, artifact) => {
    if (artifact === 'patch-first') return repair();
    throw { status: 404 };
  });
  vi.mocked(readTaskEvents).mockImplementation(async (_task, _cursor, signal) => new Promise(resolve => signal.addEventListener('abort', () => resolve())));
});
afterEach(() => vi.useRealTimers());
const mount = (onAccessDenied?: () => void) => render(<SecurityResultsBrowser productId="product" projectId="project" configuration={{ value: configuration, etag: '"config"' }} onAccessDenied={onAccessDenied} />);
async function selectFinding(index = 0) {
  await screen.findByRole('option', { name: /run-one/ });
  fireEvent.change(screen.getByRole('combobox', { name: 'Run', exact: true }), { target: { value: run.run_id } });
  fireEvent.click(await screen.findByRole('button', { name: new RegExp(findings[index].claim) }));
  await screen.findByRole('link', { name: 'Open merge request !6' });
}
function noWorkStarted() {
  for (const operation of [api.prepareContinuumRemediation, api.startContinuumRemediationTask, api.mergeContinuumRemediation, api.startContinuumRemediationRescan]) expect(operation).not.toHaveBeenCalled();
}

it('explains pending and unavailable repair history before allowing a new repair', async () => {
  let rejectHistory!: (reason: unknown) => void;
  const pending = new Promise<never>((_resolve, reject) => { rejectHistory = reject; });
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, artifact) => {
    if (artifact === 'patch-second') return pending;
    throw { status: 404 };
  });
  mount();
  await screen.findByRole('option', { name: /run-one/ });
  fireEvent.change(screen.getByRole('combobox', { name: 'Run', exact: true }), { target: { value: run.run_id } });
  fireEvent.click(await screen.findByRole('button', { name: new RegExp(findings[0].claim) }));
  const detail = within(screen.getByLabelText('Finding detail')).getByRole('article');
  expect(await within(detail).findByText('Checking whether these fixes already belong to a saved repair…')).toBeVisible();
  expect(within(detail).getByText('Review and start this repair').closest('details')).not.toHaveAttribute('open');
  expect(within(detail).getByRole('button', { name: 'Apply remediation with ADP', hidden: true })).toBeDisabled();
  await act(async () => rejectHistory({ status: 503 }));
  expect(await within(detail).findByText('Other repair history could not be confirmed. Refresh findings before starting a new repair.')).toBeVisible();
  expect(within(detail).getByRole('button', { name: 'Apply remediation with ADP', hidden: true })).toBeDisabled();
  noWorkStarted();
});

it('labels additional fixes with the corresponding finding and retains their artifact selection', async () => {
  vi.mocked(api.getContinuumRemediationStatus).mockRejectedValue({ status: 404 });
  mount();
  await screen.findByRole('option', { name: /run-one/ });
  fireEvent.change(screen.getByRole('combobox', { name: 'Run', exact: true }), { target: { value: run.run_id } });
  fireEvent.click(await screen.findByRole('button', { name: new RegExp(findings[0].claim) }));
  const detail = within(screen.getByLabelText('Finding detail')).getByRole('article');
  await waitFor(() => expect(within(detail).getByRole('button', { name: 'Apply remediation with ADP' })).toBeEnabled());
  const options = within(detail).getByText('Other fixes from this scan (0 selected)');
  expect(options.closest('details')).not.toHaveAttribute('open');
  fireEvent.click(options);
  const second = within(detail).getByRole('checkbox', { name: /Fix 2: Imported preferences need validation.*app\/progress.js:43/ });
  fireEvent.click(second);
  expect(second).toBeChecked();
  expect(within(detail).getByText('Other fixes from this scan (1 selected)')).toBeVisible();
  fireEvent.click(within(detail).getByText('Patch references'));
  expect(within(detail).getByText('Fix 2: patch patch-second; issue issue-second')).toBeVisible();
  noWorkStarted();
});

it('selects a run and finding, then shows the matching shared MR and blocked merge separately from the completed Task', async () => {
  mount();
  await screen.findByRole('option', { name: /run-one/ });
  expect(api.listSecurityResults).not.toHaveBeenCalled();
  await selectFinding();
  const detail = screen.getByLabelText('Finding detail');
  expect(within(detail).getByText('Needs attention', { selector: '.security-badge' })).toBeVisible();
  expect(within(detail).getByRole('link', { name: 'Open merge request !6' })).toHaveAttribute('href', 'https://gitlab.example.test/group/app/-/merge_requests/6');
  expect(within(detail).getByLabelText('Remediation stages')).toHaveTextContent('Code fixCompleted');
  expect(within(detail).getByLabelText('Remediation stages')).toHaveTextContent('Automatic mergeBlocked');
  expect(within(detail).getByText('Workflow details and actions').closest('details')).not.toHaveAttribute('open');
  expect(within(detail).getByText('Repair settings and selected patches').closest('details')).not.toHaveAttribute('open');
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: new RegExp(findings[1].claim) })); });
  expect(screen.getByRole('link', { name: 'Open merge request !6' })).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Apply remediation with ADP' })).not.toBeInTheDocument();
  expect(readTaskEvents).toHaveBeenCalledTimes(1);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: new RegExp(findings[2].claim) })); });
  expect(screen.queryByRole('link', { name: 'Open merge request !6' })).not.toBeInTheDocument();
  expect(screen.getByText(/No automated fix is available for this finding/)).toBeVisible();
  expect(vi.mocked(readTaskEvents).mock.calls[0][2].aborted).toBe(true);
  noWorkStarted();
});

it('clears the selected finding and Task stream immediately when switching to a run without results', async () => {
  mount(); await selectFinding();
  const signal = vi.mocked(readTaskEvents).mock.calls[0][2];
  fireEvent.change(screen.getByRole('combobox', { name: 'Run', exact: true }), { target: { value: secondRun.run_id } });
  expect(screen.queryByLabelText('Finding detail')).not.toBeInTheDocument();
  expect(signal.aborted).toBe(true);
  await screen.findByText(/No result has been registered/);
  expect(api.listSecurityResults).toHaveBeenLastCalledWith('product', 'project', undefined, secondRun.run_id);
  noWorkStarted();
});

it('keeps a long provider description expandable so remediation stays directly beneath its excerpt', async () => {
  const description = findings[0].claim + '. Detailed source analysis. '.repeat(80);
  vi.mocked(api.listSecurityFindings).mockResolvedValue({ items: [{ ...findings[0], claim: description }] });
  mount(); await selectFinding();
  const full = within(screen.getByLabelText('Finding detail')).getByText(description.trim());
  expect(full).not.toBeVisible();
  expect(screen.getByRole('link', { name: 'Open merge request !6' })).toBeVisible();
  fireEvent.click(screen.getByText('Full finding description'));
  expect(full).toBeVisible();
  noWorkStarted();
});

it('shows live Task messages chronologically and updates delivery completion without another Task or rescan', async () => {
  let saved = repair('running');
  vi.mocked(api.getContinuumRemediationStatus).mockImplementation(async (_p, _j, _r, artifact) => {
    if (artifact === 'patch-first') return saved;
    throw { status: 404 };
  });
  vi.useFakeTimers();
  await act(async () => { mount(); });
  await act(async () => { fireEvent.change(screen.getByRole('combobox', { name: 'Run', exact: true }), { target: { value: run.run_id } }); });
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: new RegExp(findings[0].claim) })); });
  expect(screen.getByText('In progress', { selector: '.security-badge' })).toBeVisible();
  const send = vi.mocked(readTaskEvents).mock.calls[0][3];
  act(() => {
    send({ kind: 'snapshot', status: 'running' });
    for (const [index, message] of ['Reviewing the import vulnerability.', 'Repair applied; running tests.'].entries()) send({ kind: 'event', event: {
      task_id: taskId, sequence: index + 1, type: 'progress.updated', timestamp: `2026-11-19T12:0${index}:00Z`, data: { stage: 'repair', message },
    } });
  });
  const messages = within(screen.getByRole('list', { name: 'Remediation timeline' })).getAllByRole('listitem');
  expect(messages[0]).toHaveTextContent('Reviewing the import vulnerability.');
  expect(messages[1]).toHaveTextContent('Repair applied; running tests.');
  saved = repair('merged');
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByText('Completed', { selector: '.security-badge' })).toBeVisible();
  expect(screen.getByText('Merged after CI; no rescan requested')).toBeVisible();
  expect(readTaskEvents).toHaveBeenCalledTimes(1);
  noWorkStarted();
});

it('removes results when run access is revoked and rejects a run from another product', async () => {
  const onAccessDenied = vi.fn();
  vi.mocked(api.listSecurityRuns).mockResolvedValue({ items: [{ ...run, scope: { ...run.scope, product_id: 'other' } }] });
  mount(onAccessDenied);
  await waitFor(() => expect(onAccessDenied).toHaveBeenCalledOnce());
  expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
  expect(api.listSecurityResults).not.toHaveBeenCalled();
});
