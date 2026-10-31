import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import SecurityConfiguration from '@/pages/products/services/SecurityConfiguration';
import ProductServices from '@/pages/products/services/ProductServices';
import { getSecurityBindingOperation, getSecurityConfiguration, getSecurityOptions, getSecurityResult, listSecurityFindings, listSecurityBindings, listSecurityRuns, listSecurityResults, reconcileSecurityBindingOperation, saveSecurityConfiguration, startSecurityBindingOperation } from '@/services/l5Services';

vi.mock('@/services/l5Services', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/l5Services')>(), getSecurityConfiguration: vi.fn(), getSecurityOptions: vi.fn(), listSecurityBindings: vi.fn(), listSecurityRuns: vi.fn(), listSecurityResults: vi.fn(), saveSecurityConfiguration: vi.fn(),
  getSecurityBindingOperation: vi.fn(), getSecurityResult: vi.fn(), listSecurityFindings: vi.fn(), reconcileSecurityBindingOperation: vi.fn(), startSecurityBindingOperation: vi.fn() }));

const reference = { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'connection', record_id: 'connection-one', record_revision: '7' };
const options = { connections: [reference, { ...reference, record_id: 'connection-two', source_connection_id: 'connection-two' }], sources: [], regions: [], capabilities: ['threat_model' as const], unavailable_reasons: ['region_options_unavailable'] };
const configuration = { value: { scope: { tenant_id: 'tenant-one', product_id: 'product-one', project_id: 'project-one', relationship_revision: '5' }, configuration_id: 'config-one', revision: 2, state: 'needs_input', handoff_state: 'linked', inherited_fields: ['purpose', 'source_refs'], gaps: ['region'], hash: 'old', settings: { capabilities: ['threat_model' as const], source_refs: [{ ...reference, record_type: 'document', record_revision: '12' }], enabled: false, visibility: 'only_me' as const, exclusions: [], overrides: [], triggers: [] } }, etag: '"old"' };

describe('Security configuration', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(getSecurityOptions).mockResolvedValue(options);
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [] });
    vi.mocked(listSecurityRuns).mockResolvedValue({ items: [] });
    vi.mocked(listSecurityResults).mockResolvedValue({ items: [] });
    vi.mocked(getSecurityConfiguration).mockResolvedValue(configuration as never);
  });

  it('shows inherited fields and saves explicit choices without starting a scan', async () => {
    vi.mocked(saveSecurityConfiguration).mockResolvedValue({ value: { ...configuration.value, revision: 3 }, etag: '"new"' } as never);
    render(<SecurityConfiguration productId="product-one" projectId="project-one" />);
    expect(await screen.findByText('purpose, source_refs')).toBeInTheDocument();
    expect(screen.getByText('12')).toBeInTheDocument();
    await userEvent.selectOptions(screen.getByLabelText('AWS connection'), '1');
    await userEvent.type(screen.getByLabelText('AWS region'), 'us-west-2');
    await userEvent.type(screen.getByLabelText('Reason for explicit Security choices'), 'Select the verified AWS connection and region');
    await userEvent.click(screen.getByRole('button', { name: 'Save Security configuration' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledWith('product-one', 'project-one', expect.objectContaining({ capabilities: ['threat_model'], region: 'us-west-2', connection_ref: options.connections[1], overrides: expect.arrayContaining([expect.objectContaining({ field: 'region', reason: 'Select the verified AWS connection and region' }), expect.objectContaining({ field: 'connection_ref' })]) }), '"old"', undefined, undefined));
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[0][2]).not.toHaveProperty('source_refs');
    expect(await screen.findByText(/No provider setup or assessment was started/)).toBeInTheDocument();
  });

  it('requires an override reason for explicitly selected source revisions', async () => {
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, sources: [{ ...reference, record_type: 'document', record_id: 'document-one', record_revision: '15' }] });
    vi.mocked(getSecurityConfiguration).mockRejectedValue({ status: 404 });
    vi.mocked(saveSecurityConfiguration).mockResolvedValue(configuration as never);
    render(<SecurityConfiguration productId="product-one" projectId="project-one" />);
    await userEvent.click(await screen.findByLabelText(/threat model/));
    await userEvent.click(screen.getByLabelText(/document document-one/));
    await userEvent.click(screen.getByRole('button', { name: 'Save Security configuration' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Explain why Security uses these connection, region or source choices');
    expect(saveSecurityConfiguration).not.toHaveBeenCalled();
    await userEvent.type(screen.getByLabelText('Reason for explicit Security choices'), 'Scope the assessment to the selected document revision');
    await userEvent.click(screen.getByRole('button', { name: 'Save Security configuration' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledWith('product-one', 'project-one', expect.objectContaining({
      source_refs: [{ ...reference, record_type: 'document', record_id: 'document-one', record_revision: '15' }],
      overrides: [expect.objectContaining({ field: 'source_refs', reason: 'Scope the assessment to the selected document revision' })],
    }), undefined, undefined, undefined));
  });

  it('pins an enabled manual trigger to one ready binding, capability and source with a monitoring policy', async () => {
    const documentRef = { ...reference, record_type: 'document', record_id: 'strategy', record_revision: '12' };
    const ready = { ...configuration.value, settings: { ...configuration.value.settings, connection_ref: reference,
      source_refs: [documentRef], region: 'us-east-1', enabled: true, monitoring: { poll_interval_seconds: 600, poll_grace_seconds: 300 } } };
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options, sources: [documentRef] });
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: ready, etag: '"four"' } as never);
    vi.mocked(listSecurityBindings).mockResolvedValue({ items: [{ scope: configuration.value.scope, binding_id: 'binding-one', configuration_id: 'config-one', revision: 1, generation: 1,
      state: 'ready', ownership: 'adp_created', connection_ref: reference, gaps: [], readiness: [] }] });
    vi.mocked(saveSecurityConfiguration).mockResolvedValue({ value: { ...ready, revision: 3 }, etag: '"five"' } as never);
    render(<SecurityConfiguration productId="product-one" projectId="project-one" />);
    await within(await screen.findByLabelText('Trigger binding')).findByRole('option', { name: 'binding-one' });
    await userEvent.click(screen.getByLabelText('Allow manual assessments'));
    await userEvent.selectOptions(screen.getByLabelText('Trigger capability'), 'threat_model');
    await userEvent.selectOptions(screen.getByLabelText('Trigger binding'), 'binding-one');
    await userEvent.click(within(screen.getByRole('group', { name: 'Trigger source revisions' })).getByRole('checkbox', { name: /strategy/ }));
    await userEvent.clear(screen.getByLabelText('Poll interval (seconds)'));
    await userEvent.type(screen.getByLabelText('Poll interval (seconds)'), '120');
    await userEvent.clear(screen.getByLabelText('Poll grace (seconds)'));
    await userEvent.type(screen.getByLabelText('Poll grace (seconds)'), '180');
    await userEvent.click(screen.getByRole('button', { name: 'Save Security configuration' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledWith('product-one', 'project-one', expect.objectContaining({
      triggers: [expect.objectContaining({ kind: 'manual', enabled: true, capability: 'threat_model', binding_id: 'binding-one', source_refs: [documentRef] })],
      monitoring: { poll_interval_seconds: 120, poll_grace_seconds: 180 },
    }), '"four"', undefined, undefined));
  });

  it('requires a selected capability and reports unavailable choices', async () => {
    vi.mocked(getSecurityConfiguration).mockRejectedValue({ status: 404 });
    render(<SecurityConfiguration productId="product-one" projectId="project-one" />);
    expect(await screen.findByText(/region options unavailable/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save Security configuration' })).toBeDisabled();
    expect(saveSecurityConfiguration).not.toHaveBeenCalled();
  });
  it('does not replay a stale configuration edit after refreshing the CLI revision', async () => {
    const latest = { ...configuration.value, revision: 3, settings: { ...configuration.value.settings, region: 'us-east-1' } };
    vi.mocked(getSecurityConfiguration).mockResolvedValueOnce(configuration as never).mockResolvedValueOnce({ value: latest, etag: '"fresh"' } as never);
    vi.mocked(saveSecurityConfiguration).mockRejectedValueOnce({ status: 412 }).mockResolvedValueOnce({ value: { ...latest, revision: 4 }, etag: '"saved"' } as never);
    const onRead = vi.fn();
    render(<SecurityConfiguration productId="product-one" projectId="project-one" onRead={onRead} />);
    await screen.findByText('purpose, source_refs');
    await userEvent.type(screen.getByLabelText('AWS region'), 'us-west-2');
    await userEvent.type(screen.getByLabelText('Reason for explicit Security choices'), 'Old intent');
    await userEvent.click(screen.getByRole('button', { name: 'Save Security configuration' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledWith('product-one', 'project-one', expect.objectContaining({ region: 'us-west-2' }), '"old"', undefined, undefined));
    expect(await screen.findByRole('alert')).toHaveTextContent('changed elsewhere');
    expect(onRead).toHaveBeenLastCalledWith(null, null);
    expect(screen.getByRole('button', { name: 'Save Security configuration' })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: 'Refresh Security configuration' }));
    expect(await screen.findByLabelText('AWS region')).toHaveValue('us-east-1');
    expect(screen.getByText(/stale changes were not replayed/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save Security configuration' })).toBeDisabled();
    expect(saveSecurityConfiguration).toHaveBeenCalledTimes(1);
    await userEvent.type(screen.getByLabelText('Reason for explicit Security choices'), 'New intent');
    expect(screen.getByRole('button', { name: 'Save Security configuration' })).toBeDisabled();
    await userEvent.clear(screen.getByLabelText('AWS region'));
    await userEvent.type(screen.getByLabelText('AWS region'), 'us-west-1');
    await userEvent.click(screen.getByRole('button', { name: 'Save Security configuration' }));
    await waitFor(() => expect(saveSecurityConfiguration).toHaveBeenCalledTimes(2));
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[1]).toMatchObject(['product-one', 'project-one', { region: 'us-west-1' }, '"fresh"', undefined, undefined]);
    expect(vi.mocked(saveSecurityConfiguration).mock.calls[1][2]).not.toHaveProperty('source_refs');
  });

  it('removes inherited Security data when the configuration has another Product scope', async () => {
    const onAccessDenied = vi.fn();
    const onRead = vi.fn();
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configuration.value, scope: { ...configuration.value.scope, product_id: 'foreign-product' } }, etag: '"foreign"' } as never);
    render(<SecurityConfiguration productId="product-one" projectId="project-one" onRead={onRead} onAccessDenied={onAccessDenied} />);
    await waitFor(() => expect(onAccessDenied).toHaveBeenCalled());
    expect(onRead).toHaveBeenCalledWith(null, null);
    expect(screen.queryByText('purpose, source_refs')).not.toBeInTheDocument();
  });

  it('rejects a configuration for a different tenant even when its Product and Project IDs match', async () => {
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configuration.value,
      scope: { ...configuration.value.scope, tenant_id: 'tenant-other' } }, etag: '"foreign"' } as never);
    render(<ProductServices productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Previously shown details have been removed');
    expect(screen.queryByText('purpose, source_refs')).not.toBeInTheDocument();
    expect(listSecurityResults).not.toHaveBeenCalled();
  });

  it('rejects a Product profile reference that points to another Product', async () => {
    const onAccessDenied = vi.fn();
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ value: { ...configuration.value, settings: {
      ...configuration.value.settings, profile_ref: { ...reference, record_type: 'product', record_id: 'product-other' },
    } }, etag: '"foreign"' } as never);
    render(<SecurityConfiguration productId="product-one" projectId="project-one" tenantId="tenant-one" onAccessDenied={onAccessDenied} />);
    await waitFor(() => expect(onAccessDenied).toHaveBeenCalledOnce());
    expect(screen.queryByText('purpose, source_refs')).not.toBeInTheDocument();
  });

  it('removes previously loaded configuration when a refresh returns non-enumerating 404', async () => {
    const onAccessDenied = vi.fn();
    vi.mocked(getSecurityConfiguration).mockResolvedValueOnce(configuration as never).mockRejectedValueOnce({ status: 404 });
    render(<SecurityConfiguration productId="product-one" projectId="project-one" onAccessDenied={onAccessDenied} />);
    await screen.findByText('purpose, source_refs');
    await userEvent.click(screen.getByRole('button', { name: 'Refresh Security configuration' }));
    await waitFor(() => expect(onAccessDenied).toHaveBeenCalledOnce());
    expect(screen.queryByText('purpose, source_refs')).not.toBeInTheDocument();
  });

  it('does not show an unauthorized source or binding choice from a configuration read', async () => {
    const onAccessDenied = vi.fn();
    vi.mocked(getSecurityOptions).mockResolvedValue({ ...options,
      sources: [{ ...reference, tenant_id: 'tenant-other', record_type: 'document' }] });
    render(<SecurityConfiguration productId="product-one" projectId="project-one" tenantId="tenant-one" onAccessDenied={onAccessDenied} />);
    await waitFor(() => expect(onAccessDenied).toHaveBeenCalledOnce());
    expect(screen.queryByLabelText(/document connection-one/)).not.toBeInTheDocument();
    expect(screen.queryByText('purpose, source_refs')).not.toBeInTheDocument();
  });

  it('clears every Security panel after a denied result read and only restores access on a fresh load', async () => {
    vi.mocked(listSecurityResults).mockResolvedValueOnce({ items: [{ result_id: 'result-one', run_id: 'run-one', scope: configuration.value.scope, finding_count: 93 } as never] })
      .mockRejectedValueOnce({ status: 403 }).mockResolvedValueOnce({ items: [] });
    render(<ProductServices productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await screen.findByRole('option', { name: /result-one/ });
    expect(screen.getByRole('region', { name: 'Security configuration' })).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Refresh Security results' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Previously shown details have been removed');
    expect(screen.queryByRole('region', { name: 'Security configuration' })).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Security results' })).not.toBeInTheDocument();
    expect(screen.queryByRole('option', { name: /result-one/ })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Refresh Security access' }));
    expect(await screen.findByRole('region', { name: 'Security configuration' })).toBeInTheDocument();
    await screen.findByText('purpose, source_refs');
    expect(screen.queryByRole('option', { name: /result-one/ })).not.toBeInTheDocument();
  });

  it.each([403, 404])('clears the entire workspace after reconciliation returns %s until an explicit fresh read', async (status) => {
    const unknown = { operation_id: 'operation-one', action: 'create', state: 'outcome_unknown', revision: 1, gaps: [] };
    const result = { result_id: 'result-one', run_id: 'run-one', scope: configuration.value.scope, finding_count: 93,
      native_job_ref: reference, observed_at: '2026-10-27T12:00:00Z',
      coverage: 'partial', coverage_mode: 'documents', provider_outcome: 'failed', revision: 1,
      admission: { adapter_revision: 'v1', binding_generation: 1, source_snapshots: [] } };
    vi.mocked(getSecurityConfiguration).mockResolvedValue({ ...configuration, value: { ...configuration.value,
      settings: { ...configuration.value.settings, connection_ref: reference, region: 'us-east-1' } } } as never);
    vi.mocked(listSecurityResults).mockResolvedValue({ items: [result] } as never);
    vi.mocked(getSecurityResult).mockResolvedValue(result as never);
    vi.mocked(listSecurityFindings).mockResolvedValue({ items: [] });
    vi.mocked(startSecurityBindingOperation).mockResolvedValue({ value: unknown, etag: '"1"' } as never);
    vi.mocked(getSecurityBindingOperation).mockResolvedValue(unknown as never);
    vi.mocked(reconcileSecurityBindingOperation).mockRejectedValue({ status });
    render(<ProductServices productId="product-one" projectId="project-one" tenantId="tenant-one" />);
    await screen.findByRole('option', { name: /result-one/ });
    await userEvent.selectOptions(screen.getByLabelText('Visible results'), 'result-one');
    await screen.findByText(/Reported finding count: 93/);
    const panels = ['Security configuration', 'Security bindings', 'Security assessments', 'Security results'];
    for (const panel of panels) expect(screen.getByRole('region', { name: panel })).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Create provider binding' }));
    await userEvent.type(await screen.findByLabelText('Reason to reconcile'), 'Check original operation');
    await userEvent.click(screen.getByRole('button', { name: 'Reconcile original operation' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Previously shown details have been removed');
    for (const panel of panels) {
      expect(screen.queryByRole('region', { name: panel })).not.toBeInTheDocument();
    }
    expect(screen.queryByText(/Reported finding count:|operation operation-one/)).not.toBeInTheDocument();
    expect(getSecurityConfiguration).toHaveBeenCalledTimes(1);
    vi.mocked(listSecurityResults).mockResolvedValue({ items: [] });
    await userEvent.click(screen.getByRole('button', { name: 'Refresh Security access' }));
    await screen.findByText('purpose, source_refs');
    expect(getSecurityConfiguration).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/Reported finding count:|operation operation-one/)).not.toBeInTheDocument();
    expect(startSecurityBindingOperation).toHaveBeenCalledTimes(1);
  });

});
