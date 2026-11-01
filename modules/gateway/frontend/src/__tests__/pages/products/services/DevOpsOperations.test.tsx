import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { apiClient } from '@/services/api';
import DevOpsOperations from '@/pages/products/services/DevOpsOperations';
import { checkInvestigationReadiness } from '@/services/devOpsReadiness';
import { configureDevOpsPrevention, getDevOpsBinding, getDevOpsPrevention, getDevOpsPublication, launchDevOpsBrowser, listDevOpsBindings, listDevOpsEvents, listDevOpsFindings, listDevOpsResults, listDevOpsRuns, startDevOpsBindingOperation, submitDevOpsRun } from '@/services/l5Services';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), post: vi.fn() } }));
vi.mock('@/services/devOpsReadiness', async importOriginal => ({ ...await importOriginal<typeof import('@/services/devOpsReadiness')>(), checkInvestigationReadiness: vi.fn() }));

vi.mock('@/services/l5Services', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/l5Services')>(),
  configureDevOpsPrevention: vi.fn(), getDevOpsBinding: vi.fn(), getDevOpsPrevention: vi.fn(), getDevOpsPublication: vi.fn(),
  launchDevOpsBrowser: vi.fn(), listDevOpsBindings: vi.fn(), listDevOpsEvents: vi.fn(), listDevOpsFindings: vi.fn(),
  listDevOpsResults: vi.fn(), listDevOpsRuns: vi.fn(), startDevOpsBindingOperation: vi.fn(), submitDevOpsRun: vi.fn(),
}));

const scope = { tenant_id: 'tenant-one', product_id: 'product-one', project_id: 'project-one', relationship_revision: '5' };
const reference = { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'connection', record_id: 'connection-one', record_revision: '4' };
const configuration = { value: { scope, configuration_id: 'config-one', revision: 4, hash: 'configuration-four', state: 'ready', settings: { service_id: 'devops', enabled: true, capabilities: ['investigation'], triggers: [], devops: { space_mode: 'create', integrations: [], trigger_policies: [], permitted_native_actions: [], prevention_enabled: false, browser_launch_policy: 'disabled' } } }, etag: '"configuration-four"' } as never;
const preventionConfiguration = { ...(configuration as object), value: { ...(configuration as { value: object }).value,
  settings: { ...(configuration as { value: { settings: object } }).value.settings, capabilities: ['investigation', 'prevention'] } } } as never;
const investigation = () => ({ ready: true, gaps: [], scope, configuration_id: 'config-one', configuration_revision: 4, configuration_hash: 'configuration-four',
  capability: 'investigation' as const, binding_id: 'binding-one', binding_generation: 2, binding_revision: 2,
  checked_at: new Date(Date.now() - 1_000).toISOString(), valid_until: new Date(Date.now() + 59_000).toISOString() });
const setupConfiguration = { ...configuration as object, value: { ...(configuration as unknown as { value: object }).value, state: 'disabled', settings: { service_id: 'devops', enabled: false, capabilities: ['investigation'], triggers: [], devops: { space_mode: 'create', integrations: [], trigger_policies: [], permitted_native_actions: [], prevention_enabled: false, browser_launch_policy: 'disabled' } } } } as never;
const binding = { scope, binding_id: 'binding-one', configuration_id: 'config-one', revision: 2, generation: 2, state: 'ready', ownership: 'adp_created', connection_ref: reference,
  gaps: [], readiness: ['native_ui', 'investigation', 'prevention'].map(capability => ({ capability, state: 'ready', reason_codes: [], configuration_revision: 4, binding_generation: 2, valid_until: '2100-01-01T00:00:00Z' })) };
const run = { scope, run_id: 'run-one', revision: 1, state: 'admitted', provider_state: 'pending', deadline_at: '2100-01-01T00:00:00Z', origin: 'adp_submitted' };
const result = { scope, result_id: 'result-one', run_id: 'run-one', revision: 1, observed_at: '2026-01-01T00:00:00Z', coverage: 'partial', coverage_mode: 'native_observation',
  native_job_ref: reference, provider_outcome: 'outcome_unknown', origin: 'native', publication_id: 'publication-one' };
const prevention = { binding_id: 'binding-one', configuration_revision: 4, status: 'blocked', reason: 'prevention_readback_missing', desired: { enabled: false }, observed: null };

describe('DevOps operations', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(listDevOpsBindings).mockResolvedValue({ items: [binding] } as never);
    vi.mocked(listDevOpsRuns).mockResolvedValue({ items: [run] } as never);
    vi.mocked(listDevOpsResults).mockResolvedValue({ items: [result] } as never);
    vi.mocked(getDevOpsBinding).mockResolvedValue({ value: binding, etag: '"binding-two"' } as never);
    vi.mocked(listDevOpsEvents).mockResolvedValue({ items: [{ event_id: 'event-one', binding_id: 'binding-one', scope, origin: 'native_event', state: 'reconciled', received_at: '2026-01-01T00:00:00Z', result_ref: reference }] });
    vi.mocked(getDevOpsPrevention).mockResolvedValue(prevention as never);
    vi.mocked(checkInvestigationReadiness).mockImplementation(async () => investigation());
    vi.mocked(startDevOpsBindingOperation).mockResolvedValue({ value: { operation_id: 'operation-one', state: 'accepted', action: 'create', revision: 1, gaps: [] }, etag: '"operation-one"' } as never);
    vi.mocked(submitDevOpsRun).mockResolvedValue({ value: run, etag: '"run-one"' } as never);
    vi.mocked(listDevOpsFindings).mockResolvedValue({ items: [{ finding_id: 'finding-one', claim: 'Needs review', validation: 'candidate', source_refs: [] }] } as never);
    vi.mocked(getDevOpsPublication).mockResolvedValue({ publication_id: 'publication-one', result_id: 'result-one', state: 'retry_wait' } as never);
    vi.mocked(configureDevOpsPrevention).mockResolvedValue(prevention as never);
    vi.mocked(launchDevOpsBrowser).mockRejectedValue({ status: 403 });
  });

  async function selectBinding(check = true) {
    const option = await screen.findByRole('option', { name: 'binding-one (ready)' });
    await userEvent.selectOptions(screen.getByLabelText('Existing DevOps bindings'), option);
    await screen.findByText(/Binding binding-one: ready/);
    await screen.findByText(/Native-origin events: 1/);
    if (check) await userEvent.click(screen.getByRole('button', { name: 'Check Investigation readiness' }));
  }

  it('renders native binding observations without treating them as permission to launch work', async () => {
    vi.mocked(getDevOpsBinding).mockResolvedValue({ value: { ...binding, readiness: [
      { kind: 'resource_access', observation: { checked_at: '2026-11-01T00:00:00Z' } },
      { kind: 'native_prevention', observation: { goals: [] } },
      { capability: 'investigation', state: 'blocked' },
    ] }, etag: '"binding-two"' } as never);
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding(false);
    expect(screen.getByText(/resource_access; observation only/)).toBeInTheDocument();
    expect(screen.getByText(/native_prevention; observation only/)).toBeInTheDocument();
    expect(screen.getByText(/investigation: blocked; stale or unverified/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Open native DevOps UI' })).toBeDisabled();
  });

  it('checks real Investigation-only binding observations without requesting Prevention authority', async () => {
    const onAccessDenied = vi.fn();
    let resolveReadiness!: (value: Awaited<ReturnType<typeof checkInvestigationReadiness>>) => void;
    vi.mocked(checkInvestigationReadiness).mockReturnValueOnce(new Promise(resolve => { resolveReadiness = resolve; }));
    vi.mocked(getDevOpsBinding).mockResolvedValue({ value: { ...binding, readiness: [
      { kind: 'resource_access', observation: { checked_at: '2026-11-01T00:00:00Z' } },
      { kind: 'native_prevention', observation: { goals: [] } },
    ] }, etag: '"binding-two"' } as never);
    vi.mocked(getDevOpsPrevention).mockRejectedValue({ status: 403, detail: { code: 'delegation_denied' } });
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={onAccessDenied} />);
    await selectBinding(false);
    expect(checkInvestigationReadiness).not.toHaveBeenCalled();
    expect(getDevOpsPrevention).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: 'Check Investigation readiness' }));
    expect(checkInvestigationReadiness).toHaveBeenCalledWith('product-one', 'project-one');
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeDisabled();
    resolveReadiness(investigation());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeEnabled());
    expect(screen.getByText(/Submission still rechecks consent, resources and budget/)).toBeInTheDocument();
    expect(onAccessDenied).not.toHaveBeenCalled();
  });

  it.each([403, 503])('keeps Investigation readback after optional Prevention fails with %i', async status => {
    const onAccessDenied = vi.fn();
    vi.mocked(getDevOpsPrevention).mockRejectedValue({ status });
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={preventionConfiguration} onAccessDenied={onAccessDenied} />);
    await selectBinding();
    expect(screen.getByText(/Prevention status is unavailable/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: 'pause prevention' })).not.toBeInTheDocument();
    expect(onAccessDenied).not.toHaveBeenCalled();
  });

  it('submits a question using the saved resource scope without editing JSON', async () => {
    const resource = { ...reference, record_type: 'resource', record_id: 'verified-lambda' };
    const telemetry = { ...reference, record_type: 'telemetry', record_id: 'verified-log-group' };
    const current = JSON.parse(JSON.stringify(configuration));
    current.value.settings.devops.trigger_policies = [{ kind: 'manual', enabled: true, capability: 'investigation', binding_id: 'binding-one',
      resource_refs: [resource], telemetry_refs: [telemetry] }];
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={current} onAccessDenied={vi.fn()} />);
    await selectBinding();
    fireEvent.change(screen.getByLabelText('Investigation question'), { target: { value: 'Why did this Lambda fail?' } });
    await userEvent.click(screen.getByRole('button', { name: 'Use saved Investigation resources' }));
    expect(screen.getByLabelText('Selected Investigation resources')).toHaveTextContent('verified-lambda');
    expect(screen.getByLabelText('Selected Investigation resources')).toHaveTextContent('verified-log-group');
    expect(submitDevOpsRun).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Submit DevOps run' }));
    expect(submitDevOpsRun).toHaveBeenCalledWith('product-one', 'project-one', {
      service_id: 'devops', configuration_revision: 4, binding_id: 'binding-one', capability: 'investigation',
      devops_input: { kind: 'investigation', question: 'Why did this Lambda fail?', resource_refs: [resource], telemetry_refs: [telemetry] },
    }, expect.any(String));
  });

  it.each(['wrong-binding', 'wrong-project', 'ambiguous'])('does not offer a saved scope with %s', async mismatch => {
    const current = JSON.parse(JSON.stringify(configuration));
    const trigger = { kind: 'manual', enabled: true, capability: 'investigation', binding_id: mismatch === 'wrong-binding' ? 'binding-other' : 'binding-one',
      resource_refs: [{ ...reference, record_type: 'resource', project_id: mismatch === 'wrong-project' ? 'another-project' : 'project-one' }], telemetry_refs: [] };
    current.value.settings.devops.trigger_policies = mismatch === 'ambiguous' ? [trigger, trigger] : [trigger];
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={current} onAccessDenied={vi.fn()} />);
    await selectBinding();
    expect(screen.getByRole('button', { name: 'Use saved Investigation resources' })).toBeDisabled();
    expect(screen.getByText(/No single enabled Investigation scope is saved/)).toBeInTheDocument();
    expect(submitDevOpsRun).not.toHaveBeenCalled();
  });

  it.each([
    ['delegation_denied', 'The Product owner must review and grant execution consent'],
    ['resource_readback_expired', 'Read the verified workload references in Setup'],
    ['execution_policy_unavailable', 'Review the saved Investigation limits'],
    ['work_queue_unavailable', 'Ask the platform administrator to restore the DevOps worker'],
    ['integration_not_ready', 'Review the selected integration and its current provider access in Setup'],
  ])('shows an action for readiness gap %s', async (code, action) => {
    vi.mocked(checkInvestigationReadiness).mockResolvedValue({ ...investigation(), ready: false, gaps: [code] });
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding();
    expect(screen.getByText(new RegExp(action))).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeDisabled();
    expect(submitDevOpsRun).not.toHaveBeenCalled();
  });

  it.each([
    { binding_generation: 3 }, { binding_revision: 3 }, { binding_id: 'another-binding' },
    { configuration_revision: 5 }, { configuration_hash: 'another-hash' },
    { valid_until: '2000-01-01T00:00:00Z' }, { valid_until: '2100-01-01T00:00:00Z' },
    { scope: { ...scope, project_id: 'another-project' } },
  ])('rejects a readiness snapshot with changed identity or expiry: %j', async change => {
    vi.mocked(checkInvestigationReadiness).mockResolvedValue({ ...investigation(), ...change });
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding();
    expect(screen.getByRole('alert')).toHaveTextContent('readiness could not be confirmed');
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeDisabled();
  });

  it('invalidates a successful readiness check when its next check fails', async () => {
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding();
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeEnabled();
    vi.mocked(checkInvestigationReadiness).mockRejectedValueOnce({ status: 409, detail: { code: 'resource_readback_expired' } });
    await userEvent.click(screen.getByRole('button', { name: 'Check Investigation readiness' }));
    expect(screen.getByRole('alert')).toHaveTextContent('Read the verified workload references in Setup');
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeDisabled();
  });

  it('preserves an investigation draft and explains consent revoked after readiness', async () => {
    const onAccessDenied = vi.fn();
    vi.mocked(submitDevOpsRun).mockRejectedValueOnce({ status: 403, detail: { code: 'delegation_denied' } });
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={onAccessDenied} />);
    await selectBinding();
    const value = JSON.stringify({ kind: 'investigation', question: 'Keep this question', resource_refs: [reference], telemetry_refs: [] });
    fireEvent.change(screen.getByLabelText('Typed run input (JSON)'), { target: { value } });
    await userEvent.click(screen.getByRole('button', { name: 'Submit DevOps run' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The Product owner must review and grant execution consent');
    expect(screen.getByLabelText('Typed run input (JSON)')).toHaveValue(value);
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeDisabled();
    expect(onAccessDenied).not.toHaveBeenCalled();
  });

  it.each([0, 50])('requires current capability readback and scopes manual runs, binding checks and prevention (binding delay: %i ms)', async (bindingDelay) => {
    vi.mocked(listDevOpsBindings).mockImplementationOnce(async () => {
      await new Promise(resolve => setTimeout(resolve, bindingDelay));
      return { items: [binding] } as never;
    });
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={preventionConfiguration} onAccessDenied={vi.fn()} />);
    await selectBinding();
    expect(screen.getByText(/prevention_readback_missing/)).toBeInTheDocument();
    expect(screen.getByText(/event-one: reconciled/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Check binding' }));
    await waitFor(() => expect(startDevOpsBindingOperation).toHaveBeenCalledWith('product-one', 'project-one', {
      action: 'check', binding_id: 'binding-one', configuration_revision: 4,
    }, '"binding-two"', expect.any(String)));
    await selectBinding();
    fireEvent.change(screen.getByLabelText('Typed run input (JSON)'), { target: { value: JSON.stringify({ kind: 'investigation', question: 'Check this workload', resource_refs: [reference], telemetry_refs: [] }) } });
    await userEvent.click(screen.getByRole('button', { name: 'Submit DevOps run' }));
    await waitFor(() => expect(submitDevOpsRun).toHaveBeenCalledWith('product-one', 'project-one', {
      service_id: 'devops', configuration_revision: 4, binding_id: 'binding-one', capability: 'investigation',
      devops_input: { kind: 'investigation', question: 'Check this workload', resource_refs: [reference], telemetry_refs: [] },
    }, expect.any(String)));
    await userEvent.click(screen.getByRole('button', { name: 'pause prevention' }));
    await waitFor(() => expect(configureDevOpsPrevention).toHaveBeenCalledWith('product-one', 'project-one', 'binding-one', 4, 'pause', '"binding-two"'));
  });

  it('does not launch without current native readiness and never renders a returned session URL', async () => {
    const staleBinding = { ...binding, readiness: binding.readiness.map(item => ({ ...item, valid_until: '2000-01-01T00:00:00Z' })) };
    vi.mocked(getDevOpsBinding).mockResolvedValue({ value: staleBinding, etag: '"two"' } as never);
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding(false);
    expect(screen.getByRole('button', { name: 'Open native DevOps UI' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeDisabled();
    expect(launchDevOpsBrowser).not.toHaveBeenCalled();
    expect(screen.queryByText(/SigninToken/)).not.toBeInTheDocument();
  });

  it('shows results, native origin, finding and publication readback without claiming completion', async () => {
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await screen.findByText(/Result result-one: partial coverage; origin native/);
    await userEvent.click(screen.getByRole('button', { name: 'View findings and publication' }));
    expect(await screen.findByText(/Needs review: candidate/)).toBeInTheDocument();
    expect(screen.getByText(/Context publication publication-one: retry_wait/)).toBeInTheDocument();
  });

  it('separates setup, capability readiness, execution and evidence without losing run edits', async () => {
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding();
    const setup = within(screen.getByRole('region', { name: 'DevOps setup' }));
    const capabilities = within(screen.getByRole('region', { name: 'DevOps capabilities' }));
    const runs = within(screen.getByRole('region', { name: 'DevOps runs and schedules' }));
    const results = within(screen.getByRole('region', { name: 'DevOps results' }));
    expect(setup.getByRole('button', { name: 'Check binding' })).toBeInTheDocument();
    expect(capabilities.getByText(/investigation: ready/)).toBeInTheDocument();
    expect(runs.getByText(/Run run-one: admitted/)).toBeInTheDocument();
    expect(results.getByText(/Result result-one: partial coverage/)).toBeInTheDocument();
    expect(results.getByText(/event-one: reconciled/)).toBeInTheDocument();
    expect(setup.queryByRole('button', { name: 'Submit DevOps run' })).not.toBeInTheDocument();
    await userEvent.click(runs.getByText('Advanced run settings'));
    const input = runs.getByLabelText('Typed run input (JSON)');
    fireEvent.change(input, { target: { value: '{"kind":"investigation","question":"Preserve this draft"}' } });
    await userEvent.click(runs.getByText('Advanced run settings'));
    await userEvent.click(runs.getByText('Advanced run settings'));
    expect(runs.getByLabelText('Typed run input (JSON)')).toBe(input);
    expect(input).toHaveValue('{"kind":"investigation","question":"Preserve this draft"}');
    expect(submitDevOpsRun).not.toHaveBeenCalled();
  });

  it('does not enable release verification submission even if old binding readback claims it is ready', async () => {
    vi.mocked(getDevOpsBinding).mockResolvedValue({ value: { ...binding, readiness: [...binding.readiness,
      { ...binding.readiness[0], capability: 'release_verification' }] }, etag: '"binding-two"' } as never);
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={preventionConfiguration} onAccessDenied={vi.fn()} />);
    await selectBinding();
    expect(screen.getByRole('option', { name: 'release_verification — Not available yet' })).toBeDisabled();
    expect(screen.getByRole('option', { name: 'release_readiness — Not available yet' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'enable prevention' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'resume prevention' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('Run capability'), { target: { value: 'release_verification' } });
    const submit = screen.getByRole('button', { name: 'Submit DevOps run' });
    expect(submit).toBeDisabled();
    await userEvent.click(submit);
    expect(submitDevOpsRun).not.toHaveBeenCalled();
    expect(screen.getByText(/Result result-one: partial coverage/)).toBeInTheDocument();
  });


  it('allows requesting setup for a disabled Investigation draft and explains missing owner consent', async () => {
    vi.mocked(startDevOpsBindingOperation).mockRejectedValueOnce({ status: 403, detail: { code: 'delegation_denied' } });
    const onAccessDenied = vi.fn();
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={setupConfiguration} onAccessDenied={onAccessDenied} />);
    await screen.findByText(/1 bindings/);
    expect(screen.getByRole('button', { name: 'Create provider binding' })).toBeEnabled();
    await userEvent.click(screen.getByRole('button', { name: 'Create provider binding' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('current owner authorization for this exact saved configuration');
    expect(onAccessDenied).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Retry original receipt' })).not.toBeInTheDocument();
    expect(screen.getByText(/Result result-one: partial coverage/)).toBeInTheDocument();
  });

  it('does not request new-space setup for an active configuration or a draft with enabled integrations', async () => {
    const current = setupConfiguration as unknown as { value: { settings: { devops: object } }; etag: string };
    const view = render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={{ ...current, value: { ...current.value, settings: { ...current.value.settings, enabled: true } } } as never} onAccessDenied={vi.fn()} />);
    await screen.findByText(/1 bindings/);
    expect(screen.getByRole('button', { name: 'Create provider binding' })).toBeDisabled();
    view.rerender(<DevOpsOperations productId="product-one" projectId="project-one" configuration={{ ...current, value: { ...current.value, settings: { ...current.value.settings, devops: { ...current.value.settings.devops, integrations: [{ kind: 'cloudwatch' }] } } } } as never} onAccessDenied={vi.fn()} />);
    expect(screen.getByRole('button', { name: 'Create provider binding' })).toBeDisabled();
    expect(startDevOpsBindingOperation).not.toHaveBeenCalled();
  });

  it('replays the same receipt after an uncertain binding create, not a second paid request', async () => {
    vi.mocked(startDevOpsBindingOperation).mockRejectedValueOnce(new Error('Connection lost'));
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={setupConfiguration} onAccessDenied={vi.fn()} />);
    await screen.findByText(/1 bindings/);
    await userEvent.click(screen.getByRole('button', { name: 'Create provider binding' }));
    const original = vi.mocked(startDevOpsBindingOperation).mock.calls[0];
    await userEvent.click(await screen.findByRole('button', { name: 'Retry original receipt' }));
    await waitFor(() => expect(startDevOpsBindingOperation).toHaveBeenCalledTimes(2));
    expect(vi.mocked(startDevOpsBindingOperation).mock.calls[1]).toEqual(original);
  });

  it('clears stale bindings and results when refresh fails without leaving provider controls enabled', async () => {
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding();
    vi.mocked(listDevOpsRuns).mockRejectedValueOnce({ status: 503 });
    await userEvent.click(screen.getByRole('button', { name: 'Refresh DevOps readback' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('readback is unavailable');
    expect(screen.getByRole('button', { name: 'Create provider binding' })).toBeDisabled();
    expect(screen.queryByText(/Result result-one: partial/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Binding binding-one: ready/)).not.toBeInTheDocument();
    expect(submitDevOpsRun).not.toHaveBeenCalled();
  });

  it('redacts a denied launch and does not print a secret or the returned session URL', async () => {
    const onAccessDenied = vi.fn();
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={onAccessDenied} />);
    await selectBinding();
    await userEvent.click(screen.getByRole('button', { name: 'Open native DevOps UI' }));
    await waitFor(() => expect(onAccessDenied).toHaveBeenCalled());
    expect(screen.queryByText(/Binding binding-one: ready/)).not.toBeInTheDocument();
    expect(screen.queryByText(/SigninToken/)).not.toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('access is unavailable');
  });

  it('rejects an invalid returned destination without displaying the ticket', async () => {
    vi.mocked(launchDevOpsBrowser).mockResolvedValue({ binding_id: 'binding-one', launch_url: 'https://example.invalid/?SigninToken=private-ticket', expires_at: '2100-01-01T00:00:00Z' });
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding();
    await userEvent.click(screen.getByRole('button', { name: 'Open native DevOps UI' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Native launch is unavailable');
    expect(screen.queryByText(/private-ticket/)).not.toBeInTheDocument();
  });
  async function attachEvidence(subject: 'native_ui' | 'run_submission') {
    vi.mocked(apiClient.get).mockResolvedValue({ service_id: 'devops', challenge_id: 'challenge-original', snapshot_sha256: 'a'.repeat(64), subject,
      expires_at: '2100-01-01T00:00:00Z', observation_receipt: null,
      snapshot: { selection: { product_id: 'product-one', project_id: 'project-one', binding_id: 'binding-one', configuration_id: 'config-one', configuration_revision: 4 } } });
    fireEvent.click(screen.getByText('Release qualification observation'));
    fireEvent.change(screen.getByLabelText('Delivery flow ID'), { target: { value: 'flow' } });
    fireEvent.change(screen.getByLabelText('Prepared observation ID'), { target: { value: 'challenge-original' } });
    fireEvent.change(screen.getByLabelText('Original UI run receipt'), { target: { value: 'original-ui-receipt-0001' } });
    fireEvent.click(screen.getByRole('button', { name: 'Attach prepared observation' }));
    await screen.findByRole('button', { name: subject === 'native_ui' ? 'Record my native DevOps arrival' : 'Record that I submitted this run in ADP' });
  }

  it('preserves the original observed submission and provides no uncertain replay button', async () => {
    vi.mocked(submitDevOpsRun).mockRejectedValueOnce(new Error('Lost response'));
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding(); await attachEvidence('run_submission');
    fireEvent.change(screen.getByLabelText('Typed run input (JSON)'), { target: { value: JSON.stringify({ kind: 'investigation', question: 'Check this workload', resource_refs: [reference], telemetry_refs: [] }) } });
    await userEvent.click(screen.getByRole('button', { name: 'Submit DevOps run' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Do not repeat an uncertain UI submission');
    expect(submitDevOpsRun).toHaveBeenCalledWith('product-one', 'project-one', expect.any(Object), 'original-ui-receipt-0001', 'challenge-original');
    expect(screen.queryByRole('button', { name: 'Retry original receipt' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Submit DevOps run' })).toBeDisabled();
    expect(submitDevOpsRun).toHaveBeenCalledTimes(1);
  });

  it('does not repeat an uncertain observed native launch', async () => {
    vi.mocked(launchDevOpsBrowser).mockRejectedValue(new Error('Lost response'));
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding(); await attachEvidence('native_ui');
    await userEvent.click(screen.getByRole('button', { name: 'Open native DevOps UI' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Do not repeat an uncertain SSO launch');
    await userEvent.click(screen.getByRole('button', { name: 'Open native DevOps UI' }));
    expect(launchDevOpsBrowser).toHaveBeenCalledTimes(1);
    expect(launchDevOpsBrowser).toHaveBeenCalledWith('product-one', 'project-one', 'binding-one', 4, 'challenge-original');
    expect(screen.getByRole('button', { name: 'Record my native DevOps arrival' })).toBeDisabled();
  });

  it('opens the retained issued launch on a human click without requesting another federation', async () => {
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    const launchUrl = 'https://signin.aws.amazon.com/federation?SigninToken=private-ticket';
    vi.mocked(launchDevOpsBrowser).mockResolvedValue({ binding_id: 'binding-one', launch_url: launchUrl, expires_at: '2100-01-01T00:00:00Z', observation_receipt_id: 'issued' });
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding(); await attachEvidence('native_ui');
    await userEvent.click(screen.getByRole('button', { name: 'Open native DevOps UI' }));
    const continueLaunch = await screen.findByRole('button', { name: 'Continue with issued SSO launch' });
    expect(open).not.toHaveBeenCalled();
    await userEvent.click(continueLaunch);
    expect(open).toHaveBeenCalledWith(launchUrl, '_blank', 'noopener,noreferrer');
    expect(launchDevOpsBrowser).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/private-ticket/)).not.toBeInTheDocument();
    open.mockRestore();
  });

});
