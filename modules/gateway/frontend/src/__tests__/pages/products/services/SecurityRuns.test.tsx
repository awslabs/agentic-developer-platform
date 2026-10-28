import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import SecurityRuns from '@/pages/products/services/SecurityRuns';
import { getSecurityRun, listSecurityBindings, listSecurityRuns, mutateSecurityRun, submitSecurityRun, type SecurityRun } from '@/services/l5Services';

vi.mock('@/services/l5Services', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/l5Services')>(), getSecurityRun: vi.fn(), listSecurityBindings: vi.fn(), listSecurityRuns: vi.fn(), mutateSecurityRun: vi.fn(), submitSecurityRun: vi.fn() }));

const documentRef = { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'document', record_id: 'security-strategy', record_revision: '17' };
const binding = { scope: { tenant_id: 'tenant-one', product_id: 'product-one', project_id: 'project-one', relationship_revision: '5' }, binding_id: 'binding-one', configuration_id: 'config-one', revision: 2, generation: 3, state: 'ready', ownership: 'adp_created' as const, connection_ref: documentRef, gaps: [], readiness: [{ capability: 'threat_model', state: 'ready', reason_codes: [] }] };
const configuration = { value: { scope: { tenant_id: 'tenant-one', product_id: 'product-one', project_id: 'project-one', relationship_revision: '5' }, configuration_id: 'config-one', revision: 4, state: 'ready', settings: { enabled: true, capabilities: ['threat_model'], source_refs: [documentRef], triggers: [
  { trigger_id: 'trigger-one', kind: 'manual', enabled: true, capability: 'threat_model', binding_id: 'binding-one', source_refs: [documentRef], debounce_seconds: 0 },
] } }, etag: '"config-four"' } as never;
const observed: SecurityRun = { scope: { tenant_id: 'tenant-one', product_id: 'product-one', project_id: 'project-one', relationship_revision: '5' }, run_id: 'run-one', revision: 3, state: 'partial', provider_state: 'completed', deadline_at: '2026-10-27T13:00:00Z',
  admission: { monitoring_policy: { poll_interval_seconds: 120, poll_grace_seconds: 180 } },
  monitoring: { state: 'degraded', progress_state: 'suspected_stalled', poll_attempts: 3, consecutive_poll_errors: 1,
    last_poll_attempt_at: '2026-10-27T12:05:00Z', last_successful_poll_at: '2026-10-27T12:03:00Z', next_poll_at: '2026-10-27T12:07:00Z',
    latest_observation: { native_status: 'COMPLETED', outcome: 'completed', progress_coverage: 'partial',
      phases: [{ name: 'preflight', native_status: 'COMPLETED' }], tasks: { running: 0, completed: 2, failed: 1, stopped: 0, unknown: 1 } } } };

function mount(current = configuration) { return render(<SecurityRuns productId="product-one" projectId="project-one" configuration={current} />); }

describe('Security assessment lifecycle', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [binding] });
    vi.mocked(listSecurityRuns).mockResolvedValue({ items: [] });
    vi.mocked(getSecurityRun).mockResolvedValue({ value: observed, etag: '"run-three"' });
    vi.mocked(submitSecurityRun).mockResolvedValue({ value: { ...observed, state: 'admitted', provider_state: 'not_started' }, etag: '"run-one"' });
  });

  it('requires an enabled manual trigger, ready binding and exact pinned source before admitting a job', async () => {
    mount();
    expect(await screen.findByText(/No assessments are visible/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start Security assessment' })).toBeDisabled();
    await userEvent.selectOptions(screen.getByLabelText('Assessment capability'), 'threat_model');
    await userEvent.selectOptions(screen.getByLabelText('Assessment binding'), 'binding-one');
    expect(screen.getByRole('button', { name: 'Start Security assessment' })).toBeDisabled();
    await userEvent.click(screen.getByLabelText(/security-strategy \(revision 17\)/));
    await userEvent.click(screen.getByRole('button', { name: 'Start Security assessment' }));
    await waitFor(() => expect(submitSecurityRun).toHaveBeenCalledWith('product-one', 'project-one', {
      configuration_revision: 4, binding_id: 'binding-one', capability: 'threat_model', sources: [documentRef],
    }, expect.any(String)));
    expect(await screen.findByText(/Local run state: partial/)).toBeInTheDocument();
    expect(submitSecurityRun).toHaveBeenCalledTimes(1);
    expect(mutateSecurityRun).not.toHaveBeenCalled();
  });

  it('shows incomplete native progress and monitoring advisories separately from the local outcome', async () => {
    vi.mocked(listSecurityRuns).mockResolvedValue({ items: [observed] });
    mount();
    await userEvent.selectOptions(await screen.findByLabelText('Visible assessments'), 'run-one');
    expect(await screen.findByText('Local run state: partial')).toBeInTheDocument();
    expect(screen.getByText('Provider state: completed')).toBeInTheDocument();
    expect(screen.getByText(/Monitoring freshness: degraded; poll attempts: 3/)).toBeInTheDocument();
    expect(screen.getByText(/suspected_stalled \(advisory only; no automatic restart\)/)).toBeInTheDocument();
    expect(screen.getByText(/Native job status: COMPLETED. Progress coverage: partial/)).toBeInTheDocument();
    expect(screen.getByText(/preflight: COMPLETED/)).toBeInTheDocument();
    expect(screen.getByText(/running 0, completed 2, failed 1/)).toBeInTheDocument();
    expect(screen.getByText(/last successful check: 2026-10-27T12:03:00Z; next check: 2026-10-27T12:07:00Z/)).toBeInTheDocument();
    expect(screen.getByText(/stall advisory after disabled seconds/)).toBeInTheDocument();
  });

  it('keeps overdue monitoring and missing native progress separate from an unknown provider outcome', async () => {
    const unknown: SecurityRun = { ...observed, state: 'outcome_unknown', provider_state: 'unknown', monitoring: {
      state: 'overdue', progress_state: 'unknown', poll_attempts: 2, consecutive_poll_errors: 0, next_poll_at: '2026-10-27T12:02:00Z',
    } };
    vi.mocked(listSecurityRuns).mockResolvedValue({ items: [unknown] });
    vi.mocked(getSecurityRun).mockResolvedValue({ value: unknown, etag: '"unknown"' });
    mount();
    await userEvent.selectOptions(await screen.findByLabelText('Visible assessments'), 'run-one');
    expect(await screen.findByText('Provider state: unknown')).toBeInTheDocument();
    expect(screen.getByText(/Monitoring freshness: overdue; poll attempts: 2/)).toBeInTheDocument();
    expect(screen.getByText(/Progress evidence: unknown/)).toBeInTheDocument();
    expect(screen.getByText(/Native tasks: Unavailable/)).toBeInTheDocument();
    expect(screen.getByText(/Native job status: Unavailable. Progress coverage: unavailable/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Reconcile existing assessment' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Start Security assessment' })).toBeDisabled();
    expect(submitSecurityRun).not.toHaveBeenCalled();
  });

  it('never submits another paid assessment with a new key after an uncertain reply', async () => {
    vi.mocked(submitSecurityRun).mockRejectedValueOnce(new Error('response lost'));
    mount();
    await userEvent.selectOptions(await screen.findByLabelText('Assessment capability'), 'threat_model');
    await userEvent.selectOptions(screen.getByLabelText('Assessment binding'), 'binding-one');
    await userEvent.click(screen.getByLabelText(/security-strategy \(revision 17\)/));
    await userEvent.click(screen.getByRole('button', { name: 'Start Security assessment' }));
    expect(await screen.findByRole('button', { name: 'Retry original assessment receipt' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start Security assessment' })).toBeDisabled();
    const original = vi.mocked(submitSecurityRun).mock.calls[0];
    await userEvent.click(screen.getByRole('button', { name: 'Retry original assessment receipt' }));
    await waitFor(() => expect(submitSecurityRun).toHaveBeenCalledTimes(2));
    expect(vi.mocked(submitSecurityRun).mock.calls[1]).toEqual(original);
  });

  it('denies admission without a trigger or when source coverage is unknown', async () => {
    const missing = { value: { ...configuration.value, settings: { ...configuration.value.settings, triggers: [], source_refs: [] } }, etag: '"config-five"' } as never;
    mount(missing);
    await userEvent.selectOptions(await screen.findByLabelText('Assessment capability'), 'threat_model');
    await userEvent.selectOptions(screen.getByLabelText('Assessment binding'), 'binding-one');
    expect(screen.getByText(/No pinned sources match this capability/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start Security assessment' })).toBeDisabled();
    expect(submitSecurityRun).not.toHaveBeenCalled();
  });
  it('does not offer bindings without readiness for the selected capability', async () => {
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [{ ...binding, readiness: [{ capability: 'threat_model', state: 'blocked', reason_codes: ['source_denied'] }] }] });
    mount();
    await userEvent.selectOptions(await screen.findByLabelText('Assessment capability'), 'threat_model');
    expect(screen.queryByRole('option', { name: /binding-one/ })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start Security assessment' })).toBeDisabled();
    expect(submitSecurityRun).not.toHaveBeenCalled();
  });
  it('withholds all run choices when a list contains another Product scope', async () => {
    const onAccessDenied = vi.fn();
    vi.mocked(listSecurityRuns).mockResolvedValue({ items: [observed, { ...observed, run_id: 'foreign-run', scope: { ...observed.scope, product_id: 'product-other' } }] });
    render(<SecurityRuns productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={onAccessDenied} />);
    await waitFor(() => expect(onAccessDenied).toHaveBeenCalled());
    expect(screen.queryByRole('option', { name: /run-one|foreign-run/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/Local run state:/)).not.toBeInTheDocument();
  });

  it('clears run detail and alerts the workspace after source access is revoked', async () => {
    const onAccessDenied = vi.fn();
    vi.mocked(listSecurityRuns).mockResolvedValue({ items: [observed] });
    vi.mocked(getSecurityRun).mockRejectedValueOnce({ status: 403 });
    render(<SecurityRuns productId="product-one" projectId="project-one" configuration={configuration} onAccessDenied={onAccessDenied} />);
    await userEvent.selectOptions(await screen.findByLabelText('Visible assessments'), 'run-one');
    await waitFor(() => expect(onAccessDenied).toHaveBeenCalled());
    expect(screen.queryByRole('option', { name: /run-one/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/Local run state:/)).not.toBeInTheDocument();
  });

});
