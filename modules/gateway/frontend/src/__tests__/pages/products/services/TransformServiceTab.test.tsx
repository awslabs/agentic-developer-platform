import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import TransformServiceTab from '@/pages/products/services/TransformServiceTab';
import { checkTransformConfiguration, getTransformConfiguration, getTransformConfigurationVersion, getTransformOptions, listTransformBindings, listTransformResults, listTransformRuns, saveTransformConfiguration } from '@/services/l5Services';

vi.mock('@/services/l5Services', async importOriginal => ({
  ...await importOriginal<typeof import('@/services/l5Services')>(),
  getTransformConfiguration: vi.fn(), getTransformConfigurationVersion: vi.fn(), getTransformOptions: vi.fn(), saveTransformConfiguration: vi.fn(),
  checkTransformConfiguration: vi.fn(), listTransformBindings: vi.fn(), listTransformResults: vi.fn(), listTransformRuns: vi.fn(),
}));
const connection = { tenant_id: 'tenant-one', project_id: 'project-one', source_connection_id: 'connection-one', record_type: 'connection', record_id: 'connection-one', record_revision: '7' };
const source = { ...connection, record_type: 'repository_commit', record_id: 'example/widget', record_revision: 'abcdef123456' };
const profile = { ...connection, record_type: 'product', record_id: 'product-one', record_revision: '5' };
const options = { service_id: 'transform' as const, connections: [connection], sources: [source], regions: [], capabilities: ['refactor' as const], unavailable_reasons: ['executor_unqualified'], readiness: [{ capability: 'refactor', status: 'unqualified', gaps: [{ code: 'executor_unqualified', field: 'transform.executor_binding_ref' }] }] };
const configuration = { value: { scope: { tenant_id: 'tenant-one', product_id: 'product-one', project_id: 'project-one', relationship_revision: '5' }, configuration_id: 'config-one', revision: 2, state: 'needs_input', gaps: ['executor_unqualified'], handoff_state: 'pending', hash: 'original', settings: { service_id: 'transform', profile_ref: profile, source_refs: [source], capabilities: ['refactor'], enabled: false, overrides: [], transform: { connection_ref: connection, region: 'example-region', read_paths: ['src'], write_paths: ['src'], excluded_paths: ['.git'], goal_defaults: { kind: 'refactor', summary: 'Improve structure' } } } }, etag: '"original"' };
const props = { productId: 'product-one', projectId: 'project-one', tenantId: 'tenant-one' };

describe('Transform configuration workspace', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(getTransformOptions).mockResolvedValue(options);
    vi.mocked(getTransformConfiguration).mockResolvedValue(configuration as never);
    vi.mocked(checkTransformConfiguration).mockResolvedValue({ ready: false, gaps: ['executor_unqualified'] });
    vi.mocked(listTransformBindings).mockResolvedValue({ items: [] });
    vi.mocked(listTransformRuns).mockResolvedValue({ items: [] });
    vi.mocked(listTransformResults).mockResolvedValue({ items: [] });
  });
  it.each([403, 404])('keeps configuration editing available on binding HTTP %s but removes it on actual configuration revocation', async status => {
    vi.mocked(listTransformBindings).mockRejectedValue({ status, detail: { code: 'delegation_denied' } });
    vi.mocked(saveTransformConfiguration).mockResolvedValue(configuration as never);
    render(<TransformServiceTab {...props} />);
    expect(await screen.findByText(/Execution binding or delegation is unavailable/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save Transform configuration' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Start Transform run' })).toBeDisabled();
    expect(screen.queryByText(/Transform access is unavailable for this workspace/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Save Transform configuration' }));
    await waitFor(() => expect(saveTransformConfiguration).toHaveBeenCalledTimes(1));
    vi.mocked(checkTransformConfiguration).mockRejectedValueOnce({ status: 404 });
    await userEvent.click(screen.getByRole('button', { name: 'Refresh Transform status' }));
    expect(await screen.findByText(/Previously shown details were removed/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save Transform configuration' })).not.toBeInTheDocument();
  });
  it('shows readiness and read-only history, then saves against the current ETag without a run', async () => {
    vi.mocked(getTransformConfigurationVersion).mockResolvedValue({ value: { ...configuration.value, revision: 1, state: 'draft' }, etag: '"older"' } as never);
    vi.mocked(saveTransformConfiguration).mockResolvedValue({ value: { ...configuration.value, revision: 3 }, etag: '"new"' } as never);
    render(<TransformServiceTab {...props} />);
    expect(await screen.findByText(/Revision 2: needs_input/)).toBeInTheDocument();
    expect(screen.getByText(/refactor: unqualified/)).toBeInTheDocument();
    await userEvent.selectOptions(screen.getByLabelText('Configuration history'), '1');
    expect(await screen.findByText(/Historical revision 1: draft/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Save Transform configuration' }));
    await waitFor(() => expect(saveTransformConfiguration).toHaveBeenCalledWith('product-one', 'project-one', expect.objectContaining({ service_id: 'transform', capabilities: ['refactor'], transform: expect.objectContaining({ connection_ref: connection }) }), '"original"'));
    expect(vi.mocked(saveTransformConfiguration).mock.calls[0][2]).not.toHaveProperty('source_refs');
    expect(await screen.findByText(/no run or publication was started/)).toBeInTheDocument();
  });
  it('requires a reason for explicit source choice on conditional creation', async () => {
    vi.mocked(getTransformConfiguration).mockRejectedValue({ status: 404 });
    vi.mocked(saveTransformConfiguration).mockResolvedValue(configuration as never);
    render(<TransformServiceTab {...props} />);
    await screen.findByRole('option', { name: /example\/widget/ });
    await userEvent.selectOptions(screen.getByLabelText('Repository commit'), '0');
    await userEvent.selectOptions(screen.getByLabelText('Connection'), '0');
    await userEvent.click(screen.getByRole('button', { name: 'Save Transform configuration' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Explain why');
    expect(saveTransformConfiguration).not.toHaveBeenCalled();
    await userEvent.type(screen.getByLabelText('Reason for explicit repository choice'), 'Select pinned revision');
    await userEvent.click(screen.getByRole('button', { name: 'Save Transform configuration' }));
    await waitFor(() => expect(saveTransformConfiguration).toHaveBeenCalledWith('product-one', 'project-one', expect.objectContaining({ source_refs: [source], overrides: [expect.objectContaining({ field: 'source_refs', reason: 'Select pinned revision' })] }), undefined));
  });
  it('clears stale details and does not replay a conflicting edit or a denied history read', async () => {
    vi.mocked(saveTransformConfiguration).mockRejectedValue({ status: 412 });
    render(<TransformServiceTab {...props} />);
    await screen.findByText(/Revision 2: needs_input/);
    await userEvent.click(screen.getByRole('button', { name: 'Save Transform configuration' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('changed elsewhere');
    expect(screen.queryByText(/Revision 2:/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save Transform configuration' })).toBeDisabled();
    vi.mocked(getTransformConfiguration).mockResolvedValue({ value: { ...configuration.value, revision: 3 }, etag: '"fresh"' } as never);
    await userEvent.click(screen.getByRole('button', { name: 'Refresh Transform access and configuration' }));
    expect(await screen.findByText(/Revision 3: needs_input/)).toBeInTheDocument();
    expect(saveTransformConfiguration).toHaveBeenCalledTimes(1);
    vi.mocked(getTransformConfigurationVersion).mockRejectedValue({ status: 403 });
    await userEvent.selectOptions(screen.getByLabelText('Configuration history'), '1');
    expect(await screen.findByRole('alert')).toHaveTextContent('Previously shown details were removed');
    expect(screen.queryByText(/Revision 3:/)).not.toBeInTheDocument();
  });
});
