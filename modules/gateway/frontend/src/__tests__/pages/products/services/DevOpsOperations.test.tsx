import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { apiClient } from '@/services/api';
import DevOpsOperations from '@/pages/products/services/DevOpsOperations';
import { configureDevOpsPrevention, getDevOpsBinding, getDevOpsPrevention, getDevOpsPublication, launchDevOpsBrowser, listDevOpsBindings, listDevOpsEvents, listDevOpsFindings, listDevOpsResults, listDevOpsRuns, startDevOpsBindingOperation, submitDevOpsRun } from '@/services/l5Services';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), post: vi.fn() } }));

vi.mock('@/services/l5Services', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/l5Services')>(),
  configureDevOpsPrevention: vi.fn(), getDevOpsBinding: vi.fn(), getDevOpsPrevention: vi.fn(), getDevOpsPublication: vi.fn(),
  launchDevOpsBrowser: vi.fn(), listDevOpsBindings: vi.fn(), listDevOpsEvents: vi.fn(), listDevOpsFindings: vi.fn(),
  listDevOpsResults: vi.fn(), listDevOpsRuns: vi.fn(), startDevOpsBindingOperation: vi.fn(), submitDevOpsRun: vi.fn(),
}));

const scope = { tenant_id: 'tenant-one', product_id: 'product-one', project_id: 'project-one', relationship_revision: '5' };
const reference = { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'connection', record_id: 'connection-one', record_revision: '4' };
const configuration = { value: { scope, configuration_id: 'config-one', revision: 4, state: 'needs_input', settings: { service_id: 'devops' } }, etag: '"configuration-four"' } as never;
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
    vi.mocked(startDevOpsBindingOperation).mockResolvedValue({ value: { operation_id: 'operation-one', state: 'accepted', action: 'create', revision: 1, gaps: [] }, etag: '"operation-one"' } as never);
    vi.mocked(submitDevOpsRun).mockResolvedValue({ value: run, etag: '"run-one"' } as never);
    vi.mocked(listDevOpsFindings).mockResolvedValue({ items: [{ finding_id: 'finding-one', claim: 'Needs review', validation: 'candidate', source_refs: [] }] } as never);
    vi.mocked(getDevOpsPublication).mockResolvedValue({ publication_id: 'publication-one', result_id: 'result-one', state: 'retry_wait' } as never);
    vi.mocked(configureDevOpsPrevention).mockResolvedValue(prevention as never);
    vi.mocked(launchDevOpsBrowser).mockRejectedValue({ status: 403 });
  });

  async function selectBinding() {
    const option = await screen.findByRole('option', { name: 'binding-one (ready)' });
    await userEvent.selectOptions(screen.getByLabelText('Existing DevOps bindings'), option);
    await screen.findByText(/Binding binding-one: ready/);
    await screen.findByText(/Native-origin events: 1/);
  }

  it.each([0, 50])('requires current capability readback and scopes manual runs, binding checks and prevention (binding delay: %i ms)', async (bindingDelay) => {
    vi.mocked(listDevOpsBindings).mockImplementationOnce(async () => {
      await new Promise(resolve => setTimeout(resolve, bindingDelay));
      return { items: [binding] } as never;
    });
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
    await selectBinding();
    expect(screen.getByText(/prevention_readback_missing/)).toBeInTheDocument();
    expect(screen.getByText(/event-one: reconciled/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Check binding' }));
    await waitFor(() => expect(startDevOpsBindingOperation).toHaveBeenCalledWith('product-one', 'project-one', {
      action: 'check', binding_id: 'binding-one', configuration_revision: 4,
    }, '"binding-two"', expect.any(String)));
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
    await selectBinding();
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

  it('replays the same receipt after an uncertain binding create, not a second paid request', async () => {
    vi.mocked(startDevOpsBindingOperation).mockRejectedValueOnce(new Error('Connection lost'));
    render(<DevOpsOperations productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={vi.fn()} />);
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
