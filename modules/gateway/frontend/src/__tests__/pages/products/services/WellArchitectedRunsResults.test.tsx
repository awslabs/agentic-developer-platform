import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import WellArchitectedRunsResults from '@/pages/products/services/WellArchitectedRunsResults';
import {
  checkWellArchitectedConfiguration, listWellArchitectedBindings, listWellArchitectedResults, listWellArchitectedRuns,
  submitWellArchitectedRun, type SecurityBinding, type Versioned, type WellArchitectedConfiguration,
} from '@/services/l5Services';

vi.mock('@/services/l5Services', async original => ({ ...await original<typeof import('@/services/l5Services')>(),
  checkWellArchitectedConfiguration: vi.fn(), listWellArchitectedBindings: vi.fn(), listWellArchitectedResults: vi.fn(),
  listWellArchitectedRuns: vi.fn(), submitWellArchitectedRun: vi.fn(),
}));

const scope = { tenant_id: 'tenant-one', product_id: 'product-one', project_id: 'project-one', relationship_revision: '1' };
const connection = { tenant_id: scope.tenant_id, project_id: scope.project_id, source_connection_id: 'connection-one', record_type: 'connection', record_id: 'connection-one', record_revision: '1' };
const source = { ...connection, record_type: 'document', record_id: 'design-one' };
const configuration = { value: { scope, configuration_id: 'config-one', revision: 1, state: 'needs_input',
  settings: { service_id: 'well_architected', enabled: true, source_refs: [source], capabilities: ['architecture_review'] },
} } as Versioned<WellArchitectedConfiguration>;
const binding: SecurityBinding = { scope, binding_id: 'binding-one', configuration_id: 'config-one', revision: 1, generation: 1,
  state: 'ready', ownership: 'adp_created', connection_ref: connection, readiness: [], gaps: [] };
const props = { productId: scope.product_id, projectId: scope.project_id, tenantId: scope.tenant_id,
  configuration, eligible: true, onAccessDenied: vi.fn(), setupContent: null, capabilitiesContent: null };

async function selectBinding(id = 'binding-one') {
  await waitFor(() => expect(screen.getByLabelText('Ready binding')).toBeEnabled());
  await userEvent.selectOptions(screen.getByLabelText('Ready binding'), id);
}

async function checkReadiness() {
  await userEvent.click(screen.getByRole('button', { name: 'Check review readiness' }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Check review readiness' })).toBeEnabled());
}

describe('Well-Architected current readiness', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(listWellArchitectedBindings).mockResolvedValue({ items: [binding] });
    vi.mocked(listWellArchitectedRuns).mockResolvedValue({ items: [] });
    vi.mocked(listWellArchitectedResults).mockResolvedValue({ items: [] });
    vi.mocked(checkWellArchitectedConfiguration).mockResolvedValue({ ready: true, gaps: [] });
    vi.mocked(submitWellArchitectedRun).mockResolvedValue({ value: { scope, run_id: 'run-one', revision: 1, state: 'queued' }, etag: '"run-one"' } as never);
  });

  it('admits the first review after a current check even when the stored configuration still says needs_input', async () => {
    render(<WellArchitectedRunsResults {...props} />);
    await selectBinding();
    expect(screen.getByRole('button', { name: 'Start source-only review' })).toBeDisabled();
    await checkReadiness();
    await userEvent.click(screen.getByRole('button', { name: 'Start source-only review' }));
    await waitFor(() => expect(submitWellArchitectedRun).toHaveBeenCalledWith('product-one', 'project-one', 'binding-one', 1, [source]));
    expect(screen.getByRole('button', { name: 'Start source-only review' })).toBeDisabled();
  });

  it.each([
    ['disabled configuration', false, { ready: true, gaps: [] }],
    ['failed readiness', true, { ready: false, gaps: ['execution_delegation'] }],
    ['inconsistent readiness', true, { ready: true, gaps: ['execution_delegation'] }],
  ] as const)('refuses to submit with %s', async (_reason, enabled, readiness) => {
    vi.mocked(checkWellArchitectedConfiguration).mockResolvedValue({ ready: readiness.ready, gaps: [...readiness.gaps] });
    render(<WellArchitectedRunsResults {...props} configuration={{ ...configuration,
      value: { ...configuration.value, settings: { ...configuration.value.settings, enabled } } }} />);
    await selectBinding();
    await checkReadiness();
    expect(screen.getByRole('button', { name: 'Start source-only review' })).toBeDisabled();
    expect(submitWellArchitectedRun).not.toHaveBeenCalled();
  });

  it('requires a new check after changing the selected binding or refreshing its readback', async () => {
    vi.mocked(listWellArchitectedBindings).mockResolvedValue({ items: [binding, { ...binding, binding_id: 'binding-two' }] });
    render(<WellArchitectedRunsResults {...props} />);
    await selectBinding();
    await checkReadiness();
    expect(screen.getByRole('button', { name: 'Start source-only review' })).toBeEnabled();
    await selectBinding('binding-two');
    expect(screen.getByRole('button', { name: 'Start source-only review' })).toBeDisabled();
    expect(screen.queryByText('Readiness: ready; gaps: none')).not.toBeInTheDocument();
    await checkReadiness();
    expect(screen.getByRole('button', { name: 'Start source-only review' })).toBeEnabled();
    await userEvent.click(screen.getByRole('button', { name: 'Refresh review status' }));
    await waitFor(() => expect(screen.getByLabelText('Ready binding')).toBeEnabled());
    expect(screen.getByRole('button', { name: 'Start source-only review' })).toBeDisabled();
    expect(screen.queryByText('Readiness: ready; gaps: none')).not.toBeInTheDocument();
  });

  it('ignores a late readiness response for an earlier configuration revision', async () => {
    let resolveCheck!: (value: { ready: boolean; gaps: string[] }) => void;
    vi.mocked(checkWellArchitectedConfiguration).mockImplementationOnce(() => new Promise(resolve => { resolveCheck = resolve; }));
    const { rerender } = render(<WellArchitectedRunsResults {...props} />);
    await selectBinding();
    await userEvent.click(screen.getByRole('button', { name: 'Check review readiness' }));
    rerender(<WellArchitectedRunsResults {...props} configuration={{ ...configuration, value: { ...configuration.value, revision: 2 } }} />);
    await waitFor(() => expect(screen.getByLabelText('Ready binding')).toBeEnabled());
    await act(async () => { resolveCheck({ ready: true, gaps: [] }); });
    expect(screen.queryByText('Readiness: ready; gaps: none')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start source-only review' })).toBeDisabled();
    await checkReadiness();
    await userEvent.click(screen.getByRole('button', { name: 'Start source-only review' }));
    await waitFor(() => expect(submitWellArchitectedRun).toHaveBeenCalledWith('product-one', 'project-one', 'binding-one', 2, [source]));
  });

  it('does not reuse a passed check when a refresh reports the binding is blocked', async () => {
    render(<WellArchitectedRunsResults {...props} />);
    await selectBinding();
    await checkReadiness();
    vi.mocked(listWellArchitectedBindings).mockResolvedValue({ items: [{ ...binding, state: 'blocked', gaps: ['provider_unqualified'] }] });
    await userEvent.click(screen.getByRole('button', { name: 'Refresh review status' }));
    await checkReadiness();
    expect(screen.queryByRole('option', { name: 'binding-one' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start source-only review' })).toBeDisabled();
    expect(submitWellArchitectedRun).not.toHaveBeenCalled();
  });
});
