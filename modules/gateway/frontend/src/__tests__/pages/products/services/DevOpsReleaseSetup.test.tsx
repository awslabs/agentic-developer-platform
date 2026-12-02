import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, expect, it, vi } from 'vitest';
import DevOpsReleaseSetup, { ReleaseForm } from '@/pages/products/services/DevOpsReleaseSetup';
import * as api from '@/services/l5SetupAgent';
import { readTaskEvents, type TaskUpdate } from '@/services/taskActivity';
vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn() }));
vi.mock('@/services/l5SetupAgent', async importOriginal => ({ ...await importOriginal<typeof api>(),
  readSetupDraft: vi.fn(), prepareSetupTask: vi.fn(), submitSetupTask: vi.fn(), saveSetupDraft: vi.fn(),
  readSetupTask: vi.fn(), downloadSetupDocument: vi.fn(), sendSetupInstruction: vi.fn(), cancelSetupTask: vi.fn(),
  readSetupContinuation: vi.fn(), continueSetupTask: vi.fn(),
}));
const selection = { repository_binding_id: 'repo', environment_binding_id: 'env' };
const task: api.SetupTask = { task_id: 'tsk_10000000-0000-4000-8000-000000000000', status: 'running', idempotency_key: 'same-key',
  request: { inputs: { l5_setup: { context_id: 'one', capability: 'release_readiness', selection, current_values: {}, evidence: [{ id: 'repository' }] } } } };
const draft: api.SetupDraft = { schema_version: 'l5.setup-autofill.v1', capability: 'release_readiness', revision: 0, values: {},
  selection: null, options: [
    { binding_id: 'repo', kind: 'repository', provider: 'github', label: 'example/app', native_id: '35', namespace: '27', revision: 1, status: 'healthy' },
    { binding_id: 'env', kind: 'environment', provider: 'aws', label: 'Staging', native_id: 'us-east-1', namespace: '123456789012', revision: 1,
      status: 'healthy', account_id: '123456789012', region: 'us-east-1' },
  ], profile_revision: 1, task: null, fields: ['branch', 'head_revision', 'pipeline'], runtime_ready: false, runtime_gaps: ['unqualified'] };
const document: api.SetupDocument = { schema_version: draft.schema_version, context_id: 'one', capability: 'release_readiness',
  values: { branch: 'main', pipeline: '.github/workflows/release.yml' }, sources: { branch: 'repository', pipeline: 'repository' }, notes: [] };
const snapshot = { task_id: task.task_id!, status: 'running', input_request: null, result: null, error: null };
let update: (value: TaskUpdate) => void;
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.readSetupDraft).mockResolvedValue(draft);
  vi.mocked(api.prepareSetupTask).mockResolvedValue({ ...draft, revision: 1, selection, task: { ...task, status: 'prepared', task_id: null } });
  vi.mocked(api.submitSetupTask).mockResolvedValue({ task_id: task.task_id!, status: 'running' });
  vi.mocked(api.readSetupTask).mockResolvedValue(snapshot);
  vi.mocked(api.downloadSetupDocument).mockResolvedValue(document);
  vi.mocked(api.saveSetupDraft).mockResolvedValue({ ...draft, revision: 2, selection, task });
  vi.mocked(readTaskEvents).mockImplementation(async (_id, _cursor, signal, callback) => {
    update = callback;
    await new Promise<void>(resolve => signal.addEventListener('abort', () => resolve(), { once: true }));
  });
});
const view = () => render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="release_readiness" />);
it.each(['ready', 'discovering'])('renders the final %s status after asynchronous setup refresh finishes', async phase => {
  const completed = { ...task, status: 'completed', execution: { phase } };
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability: 'investigation', selection, task: completed });
  vi.mocked(api.readSetupTask).mockResolvedValue({ ...snapshot, status: 'completed' });
  let finish!: () => void;
  const refreshed = new Promise<void>(resolve => { finish = resolve; });
  const onSetupComplete = vi.fn(() => refreshed);
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation"
    incident={{ values: {}, onAutofill: vi.fn(), onSetupComplete }} />);
  await waitFor(() => expect(onSetupComplete).toHaveBeenCalledTimes(1));
  const card = screen.getByText('Set up with ADP Agent').closest('details')!;
  expect(card.querySelector('summary')).toHaveTextContent('Reading result…');
  await act(async () => { finish(); await refreshed; });
  await waitFor(() => expect(card.querySelector('summary')).toHaveTextContent(phase === 'ready' ? 'Setup completed' : 'Needs attention'));
  expect(api.downloadSetupDocument).toHaveBeenCalledTimes(1);
});
it('shows a result error without applying invalid setup values or leaving a reading indicator', async () => {
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, selection, task: { ...task, status: 'completed' } });
  vi.mocked(api.readSetupTask).mockResolvedValue({ ...snapshot, status: 'completed' });
  vi.mocked(api.downloadSetupDocument).mockRejectedValue(new Error('The Task output does not match this setup form.'));
  view();
  expect(await screen.findByRole('alert')).toHaveTextContent('The Task output does not match this setup form.');
  const card = screen.getByText('Set up with ADP Agent').closest('details')!;
  expect(card.querySelector('summary')).toHaveTextContent('Result needs attention');
  expect(card.querySelector('summary')).not.toHaveTextContent('Reading result…');
});
it('continues a failed configuration with its reviewed snapshot and retains the request after a lost response', async () => {
  const failed: api.SetupTask = { ...task, status: 'failed', execution: { phase: 'configuring' },
    request: { inputs: { l5_setup: { ...task.request.inputs.l5_setup, capability: 'investigation' } } } };
  const current = { ...draft, capability: 'investigation' as const, revision: 3, selection, task: failed };
  const nextId = 'tsk_10000000-0000-4000-8000-000000000002';
  const preparedTask = { ...failed, status: 'prepared', task_id: null, idempotency_key: 'continue-the-saved-plan' };
  vi.mocked(api.readSetupDraft).mockResolvedValue(current);
  vi.mocked(api.readSetupTask).mockImplementation(async id => ({ ...snapshot, task_id: id, status: id === nextId ? 'running' : 'failed' }));
  vi.mocked(api.readSetupContinuation).mockResolvedValue({ prior_task_id: task.task_id!, expected_revision: 3, snapshot: 'a'.repeat(64) });
  vi.mocked(api.continueSetupTask).mockRejectedValueOnce(new Error('Response lost')).mockResolvedValue({ ...current, revision: 4, task: preparedTask });
  vi.mocked(api.submitSetupTask).mockResolvedValue({ task_id: nextId, status: 'running' });
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation" incident={{ values: {}, canExecute: true, onAutofill: vi.fn() }} />);
  await userEvent.click(await screen.findByRole('button', { name: 'Continue setup' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Response lost');
  await userEvent.click(screen.getByRole('button', { name: 'Continue setup' }));
  await waitFor(() => expect(api.submitSetupTask).toHaveBeenCalledWith(preparedTask));
  expect(api.readSetupContinuation).toHaveBeenCalledTimes(1);
  expect(api.continueSetupTask).toHaveBeenCalledTimes(2);
  expect(vi.mocked(api.continueSetupTask).mock.calls[0]).toEqual(vi.mocked(api.continueSetupTask).mock.calls[1]);
  expect(api.continueSetupTask).toHaveBeenCalledWith('product', 'project', expect.objectContaining({
    prior_task_id: task.task_id, snapshot: 'a'.repeat(64), expected_revision: 3,
  }), expect.any(String));
  expect(api.prepareSetupTask).not.toHaveBeenCalled();
  expect(screen.getByText('ADP Agent is continuing the saved setup. Completed discovery is retained.')).toBeVisible();
});
it('keeps continuation stopped when native recovery is not eligible', async () => {
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability: 'investigation', selection, task: { ...task, status: 'failed', execution: { phase: 'configuring' } } });
  vi.mocked(api.readSetupTask).mockResolvedValue({ ...snapshot, status: 'failed' });
  vi.mocked(api.readSetupContinuation).mockRejectedValue(new Error('The prior operation is not reconciled.'));
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation" incident={{ values: {}, canExecute: true, onAutofill: vi.fn() }} />);
  await userEvent.click(await screen.findByRole('button', { name: 'Continue setup' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('The prior operation is not reconciled.');
  expect(api.continueSetupTask).not.toHaveBeenCalled();
  expect(api.prepareSetupTask).not.toHaveBeenCalled();
  expect(api.submitSetupTask).not.toHaveBeenCalled();
});
it('finishes only the report when the native setup and investigation already completed', async () => {
  const failed = { ...task, status: 'failed', execution: { phase: 'ready', run_id: 'existing-investigation' } };
  const current = { ...draft, capability: 'investigation' as const, revision: 3, selection, task: failed };
  vi.mocked(api.readSetupDraft).mockResolvedValue(current);
  vi.mocked(api.readSetupTask).mockResolvedValue({ ...snapshot, status: 'failed' });
  vi.mocked(api.readSetupContinuation).mockResolvedValue({ prior_task_id: task.task_id!, expected_revision: 3, snapshot: 'b'.repeat(64) });
  vi.mocked(api.continueSetupTask).mockResolvedValue({ ...current, revision: 4, task: { ...failed, status: 'prepared', task_id: null } });
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation" incident={{ values: {}, canExecute: true, onAutofill: vi.fn() }} />);
  expect(await screen.findByText('Setup complete · summary needs attention')).toBeVisible();
  expect(screen.queryByLabelText('Configure and test automatically')).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'Finish report' }));
  await waitFor(() => expect(api.submitSetupTask).toHaveBeenCalledTimes(1));
  expect(api.continueSetupTask).toHaveBeenCalledWith('product', 'project', expect.objectContaining({
    prior_task_id: task.task_id, reason: 'Finish the report for the completed DevOps setup.',
  }), expect.any(String));
  expect(api.prepareSetupTask).not.toHaveBeenCalled();
});
it('retains discovery when reader verification expired before configuration', async () => {
  const stopped = { ...task, status: 'completed', execution: { phase: 'discovering', error: { code: 'setup_reader_verification_required', retryable: false } } };
  const current = { ...draft, capability: 'investigation' as const, revision: 3, selection, task: stopped };
  vi.mocked(api.readSetupDraft).mockResolvedValue(current);
  vi.mocked(api.readSetupTask).mockResolvedValue({ ...snapshot, status: 'completed' });
  vi.mocked(api.readSetupContinuation).mockResolvedValue({ prior_task_id: task.task_id!, expected_revision: 3, snapshot: 'b'.repeat(64) });
  vi.mocked(api.continueSetupTask).mockResolvedValue({ ...current, revision: 4, task: { ...stopped, status: 'prepared', task_id: null } });
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation" incident={{ values: {}, canExecute: true, onAutofill: vi.fn() }} />);
  expect(await screen.findByText(/Reader verification expired before configuration/)).toBeVisible();
  await userEvent.click(screen.getByRole('button', { name: 'Continue setup' }));
  await waitFor(() => expect(api.submitSetupTask).toHaveBeenCalledTimes(1));
  expect(api.prepareSetupTask).not.toHaveBeenCalled();
  expect(api.continueSetupTask).toHaveBeenCalledTimes(1);
});
it('does not continue the saved plan under a different visible branch selection', async () => {
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability: 'investigation', selection, task: { ...task, status: 'failed', execution: { phase: 'configuring' } } });
  vi.mocked(api.readSetupTask).mockResolvedValue({ ...snapshot, status: 'failed' });
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation" incident={{ values: {}, canExecute: true, onAutofill: vi.fn() }} />);
  await screen.findByRole('button', { name: 'Continue setup' });
  await userEvent.type(screen.getByLabelText(/^Branch/), 'different-branch');
  await userEvent.click(screen.getByRole('button', { name: 'Continue setup' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Select the saved repository, branch and AWS environment');
  expect(api.readSetupContinuation).not.toHaveBeenCalled();
  expect(api.submitSetupTask).not.toHaveBeenCalled();
});
it.each([['failed', 'Needs attention'], ['cancelled', 'Stopped']])('shows stopped setup stages when the Task is %s', async (status, label) => {
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, task: { ...task, execution: { phase: 'configuring' } }, selection });
  vi.mocked(api.readSetupTask).mockResolvedValue({ ...snapshot, status });
  view();
  const stages = await screen.findByRole('status', { name: 'Setup stages' });
  expect(await within(stages).findByText(`Configuring · ${label}`)).toBeVisible();
  expect(within(stages).getByText('Discovering · Completed')).toBeVisible();
  expect(within(stages).getByText('Testing · Not run')).toBeVisible();
  expect(within(stages).queryByText(/In progress/)).not.toBeInTheDocument();
  expect(api.submitSetupTask).not.toHaveBeenCalled();
});
it('prefills unique profile choices and retains typed user edits when the Task completes', async () => {
  let finish!: (value: api.SetupTaskSnapshot) => void;
  vi.mocked(api.readSetupTask).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  view();
  expect(await screen.findByLabelText(/Repository/)).toHaveValue('repo');
  expect(screen.getByLabelText(/AWS environment/)).toHaveValue('env');
  await userEvent.type(screen.getByLabelText(/Instructions for ADP/), 'Use staging');
  await userEvent.click(screen.getByRole('button', { name: 'Populate setup' }));
  await waitFor(() => expect(api.readSetupTask).toHaveBeenCalled());
  await userEvent.type(screen.getByLabelText('Release pipeline', { exact: false }), 'custom.yml');
  await act(async () => finish({ ...snapshot, status: 'completed', result: { artifact_ids: ['artifact'] } }));
  await waitFor(() => expect(screen.getByLabelText('Branch', { exact: false })).toHaveValue('main'));
  expect(screen.getByLabelText('Release pipeline', { exact: false })).toHaveValue('custom.yml');
  expect(api.submitSetupTask).toHaveBeenCalledTimes(1);
  await userEvent.click(screen.getByRole('button', { name: 'Save release setup' }));
  expect(api.saveSetupDraft).toHaveBeenCalledWith('product', 'project', 'release_readiness', expect.objectContaining({ values: expect.objectContaining({ pipeline: 'custom.yml', branch: 'main' }) }));
});
it.each([false, true])('keeps live progress and Task controls when compact is %s', async compact => {
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, task, selection });
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="release_readiness" compact={compact} />);
  await waitFor(() => expect(readTaskEvents).toHaveBeenCalled());
  if (!compact) await userEvent.click(screen.getByText('Set up with ADP Agent'));
  expect(screen.getByText('Set up with ADP Agent').closest('details')).not.toHaveAttribute('open');
  act(() => update({ kind: 'event', cursor: 'cursor-one', event: { task_id: task.task_id!, sequence: 1, type: 'agent.progress',
    timestamp: '2026-11-22T12:00:00Z', data: { message: 'Checking release pipeline' } } }));
  expect(screen.getAllByText('Checking release pipeline')[0]).toBeVisible();
  expect(api.submitSetupTask).not.toHaveBeenCalled();
  await userEvent.click(screen.getByText('Set up with ADP Agent'));
  await userEvent.type(screen.getByLabelText('Send an update'), 'Prefer the canary pipeline');
  await userEvent.click(screen.getByRole('button', { name: 'Send update' }));
  expect(api.sendSetupInstruction).toHaveBeenCalledWith(task.task_id, 'Prefer the canary pipeline', expect.any(String), undefined);
  await userEvent.click(screen.getByRole('button', { name: 'Cancel', exact: true }));
  expect(api.cancelSetupTask).toHaveBeenCalledWith(task.task_id, expect.any(String));
});
it('uses the original prepared key after a lost submit response', async () => {
  vi.mocked(api.submitSetupTask).mockRejectedValueOnce(new Error('Response lost')).mockResolvedValueOnce({ task_id: task.task_id!, status: 'running' });
  view(); await screen.findByLabelText(/Repository/);
  await userEvent.click(screen.getByRole('button', { name: 'Populate setup' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Response lost');
  await userEvent.click(screen.getByRole('button', { name: 'Retry Task submission' }));
  expect(api.prepareSetupTask).toHaveBeenCalledTimes(1);
  expect(api.submitSetupTask).toHaveBeenCalledTimes(2);
  expect(vi.mocked(api.submitSetupTask).mock.calls[0]).toEqual(vi.mocked(api.submitSetupTask).mock.calls[1]);
});
it('does not guess among multiple Product repositories and uses one capability per Task', async () => {
  vi.mocked(api.readSetupDraft).mockImplementation(async (_p, _j, capability) => ({ ...draft, capability,
    fields: capability === 'release_verification' ? ['target_url', 'test_profile_id'] : draft.fields,
    options: [...draft.options, { ...draft.options[0], binding_id: 'other', label: 'example/other' }] }));
  const form = view(); expect(await screen.findByLabelText(/Repository/)).toHaveValue('');
  expect(screen.getByRole('button', { name: 'Populate setup' })).toBeDisabled();
  form.rerender(<ReleaseForm key="verification" productId="product" projectId="project" tenantId="tenant" capability="release_verification" />);
  expect(await screen.findByLabelText(/Test endpoint/)).toBeVisible();
  expect(api.readSetupDraft).toHaveBeenLastCalledWith('product', 'project', 'release_verification', expect.any(AbortSignal));
});
it('rejects malformed Task documents and never overwrites intentionally cleared fields', () => {
  expect(api.mergeSetupAutofill({}, new Set(['branch']), document)).toEqual({ pipeline: '.github/workflows/release.yml' });
  for (const bad of [{ ...document, context_id: 'other' }, { ...document, ready: true },
    { ...document, values: { target_url: 'http://example.test' }, sources: { target_url: 'repository' } },
    { ...document, sources: { branch: 'invented', pipeline: 'repository' } }])
    expect(() => api.parseSetupDocument(bad, task, draft.fields)).toThrow();
});
it('incident setup uses only the selected environment, live Task progress and the existing editable form', async () => {
  const incidentSelection = { environment_binding_id: 'env', repository_binding_id: null };
  const incidentDraft: api.SetupDraft = { ...draft, capability: 'investigation', fields: ['binding_id', 'resource_arn', 'telemetry_arn'], options: draft.options.filter(o => o.kind === 'environment') };
  const incidentTask: api.SetupTask = { ...task, request: { inputs: { l5_setup: { ...task.request.inputs.l5_setup, capability: 'investigation', selection: incidentSelection } } } };
  const incidentDoc: api.SetupDocument = { ...document, capability: 'investigation', values: { binding_id: 'space', resource_arn: 'service', telemetry_arn: 'logs' }, sources: { binding_id: 'target', resource_arn: 'target', telemetry_arn: 'target' } };
  vi.mocked(api.readSetupDraft).mockResolvedValue(incidentDraft);
  vi.mocked(api.prepareSetupTask).mockResolvedValue({ ...incidentDraft, revision: 1, selection: incidentSelection, task: { ...incidentTask, status: 'prepared', task_id: null } });
  vi.mocked(api.readSetupTask).mockResolvedValue({ ...snapshot, status: 'completed', result: { artifact_ids: ['artifact'] } });
  vi.mocked(api.downloadSetupDocument).mockResolvedValue(incidentDoc);
  const apply = vi.fn();
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation" incident={{ values: {}, onAutofill: apply }} />);
  expect(await screen.findByLabelText(/AWS environment/)).toHaveValue('env');
  expect(screen.queryByLabelText(/Repository/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'Populate setup' }));
  await waitFor(() => expect(apply).toHaveBeenCalledWith(incidentDoc, expect.objectContaining({ task_id: task.task_id })));
  expect(api.prepareSetupTask).toHaveBeenCalledWith('product', 'project', 'investigation', expect.objectContaining({ selection: incidentSelection, values: {} }), expect.any(String));
  expect(api.saveSetupDraft).not.toHaveBeenCalled();
  expect(screen.queryByRole('button', { name: 'Save release setup' })).not.toBeInTheDocument();
});
it('incident research prefills the Product repository and sends the selected branch and instructions', async () => {
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability: 'investigation', fields: [] });
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation" incident={{ values: {}, onAutofill: vi.fn() }} />);
  expect(await screen.findByLabelText(/Repository/)).toHaveValue('repo');
  await userEvent.type(screen.getByLabelText(/Branch/), 'staging');
  await userEvent.type(screen.getByLabelText(/Instructions for ADP/), 'Inspect the API deployment');
  await userEvent.click(screen.getByRole('button', { name: 'Populate setup' }));
  expect(api.prepareSetupTask).toHaveBeenCalledWith('product', 'project', 'investigation', expect.objectContaining({
    selection: { repository_binding_id: 'repo', repository_branch: 'staging', environment_binding_id: 'env' },
    instructions: 'Inspect the API deployment',
  }), expect.any(String));
});

it('shows separate capability cards without a capability dropdown', async () => {
  render(<DevOpsReleaseSetup productId="product" projectId="project" tenantId="tenant" />);
  expect(screen.getByText('Release readiness')).toBeVisible();
  expect(screen.getByText('Release verification')).toBeVisible();
  expect(screen.queryByLabelText('Capability')).not.toBeInTheDocument();
  expect(screen.getAllByText('Setup only')).toHaveLength(2);
  expect(screen.getByText(/AWS will remove this release testing capability on December 2, 2026/)).toBeVisible();
  const card = screen.getByRole('region', { name: 'Release readiness', exact: true });
  await waitFor(() => expect(within(card).getByText('Set up with ADP Agent')).toBeVisible());
  expect(within(card).getByText('Set up with ADP Agent').closest('details')).not.toHaveAttribute('open');
  expect(within(card).getByLabelText(/Repository/)).toBeVisible();
  expect(within(card).getByLabelText(/Branch/)).toBeVisible();
  expect(api.submitSetupTask).not.toHaveBeenCalled();
});

it('prepares explicit scoped configuration and testing from the existing incident card', async () => {
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability: 'investigation', fields: [] });
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation"
    incident={{ values: { binding_id: 'space' }, canExecute: true, onAutofill: vi.fn() }} />);
  await userEvent.click(await screen.findByLabelText('Configure and test automatically'));
  await userEvent.click(screen.getByRole('button', { name: 'Set up and test' }));
  await waitFor(() => expect(api.prepareSetupTask).toHaveBeenCalled());
  const body = vi.mocked(api.prepareSetupTask).mock.calls[0][3] as { values: object; execution: { mode: string; expires_at: string } };
  expect(body.values).toEqual({ binding_id: 'space' });
  expect(body.execution.mode).toBe('configure_and_test');
  expect(Date.parse(body.execution.expires_at)).toBeGreaterThan(Date.now() + 7 * 3600000);
  expect(api.saveSetupDraft).not.toHaveBeenCalled();
});

it('uses visible incident values and the shared AWS target without duplicate agent fields', async () => {
  const environment = { connectionId: 'saved-connection', accountId: '123456789012', region: 'us-east-1' };
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability: 'investigation',
    selection: { ...selection, environment_binding_id: 'old-environment' }, options: [draft.options[0],
      { ...draft.options[1], connection_id: 'saved-connection' },
      { ...draft.options[1], binding_id: 'old-environment', connection_id: 'other-connection' }] });
  const values = { alarm_arns: ['selected-alarm'], investigation_guidance: 'Check the API logs' };
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation" compact
    incident={{ values, environment, onAutofill: vi.fn() }}>
    <label>Investigation guidance<textarea value={values.investigation_guidance} readOnly /></label>
  </ReleaseForm>);
  expect(await screen.findByLabelText(/Repository/)).toBeVisible();
  expect(screen.getByLabelText(/^Branch/)).toBeVisible();
  expect(screen.getByLabelText('Investigation guidance')).toBeVisible();
  expect(screen.queryByLabelText(/AWS environment/)).not.toBeInTheDocument();
  await userEvent.type(screen.getByLabelText(/^Branch/), 'release');
  await userEvent.click(screen.getByText('Set up with ADP Agent'));
  const panel = screen.getByText('Set up with ADP Agent').closest('details')!;
  expect(within(panel).queryByLabelText(/Repository|^Branch|AWS environment|Investigation guidance/)).not.toBeInTheDocument();
  expect(screen.getAllByLabelText(/Repository/)).toHaveLength(1);
  await userEvent.click(screen.getByRole('button', { name: 'Populate setup' }));
  expect(api.prepareSetupTask).toHaveBeenCalledWith('product', 'project', 'investigation', expect.objectContaining({
    selection: { ...selection, repository_branch: 'release' }, values,
  }), expect.any(String));
});

it.each(['missing', 'account', 'connection', 'region', 'ambiguous'])('does not guess an incident environment when its saved target is %s', async mismatch => {
  const environment = { connectionId: 'saved-connection', accountId: '123456789012', region: 'us-east-1' };
  const option = { ...draft.options[1], connection_id: mismatch === 'connection' ? 'other' : environment.connectionId,
    namespace: mismatch === 'account' ? '222222222222' : environment.accountId,
    native_id: mismatch === 'region' ? 'us-west-2' : environment.region };
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability: 'investigation',
    options: mismatch === 'missing' ? [] : mismatch === 'ambiguous' ? [option, { ...option, binding_id: 'duplicate' }] : [option] });
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation"
    incident={{ values: {}, environment, onAutofill: vi.fn() }} />);
  expect(await screen.findByText(/saved investigation environment is unavailable or ambiguous/)).toBeVisible();
  expect(screen.getByRole('button', { name: 'Populate setup' })).toBeDisabled();
  expect(api.prepareSetupTask).not.toHaveBeenCalled();
  expect(api.submitSetupTask).not.toHaveBeenCalled();
});

it('keeps manual capability fields visible when agent setup cannot be loaded', async () => {
  vi.mocked(api.readSetupDraft).mockRejectedValue(new Error('Agent setup unavailable'));
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation" compact
    incident={{ values: {}, onAutofill: vi.fn() }}>
    <label>Investigation guidance<textarea defaultValue="Keep these manual settings" /></label>
  </ReleaseForm>);
  expect(await screen.findByRole('alert')).toHaveTextContent('Agent setup unavailable');
  expect(screen.getByLabelText('Investigation guidance')).toBeVisible();
  expect(api.submitSetupTask).not.toHaveBeenCalled();
});

it('prepares only selected diagnostic access and does not include an alarm test', async () => {
  const accessSelection = { workload_kind: 'lambda', resource_arn: 'arn:aws:lambda:us-east-1:123456789012:function:api',
    telemetry_arn: 'arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/api:*', manage_role: true as const, diagnostic_access: true };
  const values = { binding_id: 'binding', workload_kind: 'lambda', resource_arn: accessSelection.resource_arn,
    telemetry_arn: accessSelection.telemetry_arn, reader_mode: 'managed', access_profile: 'diagnostics' };
  vi.mocked(api.readSetupDraft).mockResolvedValue({ ...draft, capability: 'investigation', fields: Object.keys(values), selection });
  render(<ReleaseForm productId="product" projectId="project" tenantId="tenant" capability="investigation"
    incident={{ values, accessSelection, onAutofill: vi.fn() }} />);
  await userEvent.click(await screen.findByRole('checkbox', { name: 'Apply and verify workload access' }));
  expect(screen.queryByText('New alarm settings, if needed')).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'Apply and verify access' }));
  await waitFor(() => expect(api.prepareSetupTask).toHaveBeenCalled());
  expect(api.prepareSetupTask).toHaveBeenCalledWith('product', 'project', 'investigation', expect.objectContaining({
    values, execution: { mode: 'configure_access', resource_access: accessSelection, expires_at: expect.any(String) },
  }), expect.any(String));
  expect(api.saveSetupDraft).not.toHaveBeenCalled();
});
