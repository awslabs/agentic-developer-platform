import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import ProductDora from '@/pages/products/ProductDora';
import { getSharedProductProfile, listSourceBindings } from '@/services/products';
import { getDoraReport } from '@/services/dora';
import type { DoraReport } from '@/services/dora';

vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: { id: 'owner', orgId: 'tenant' } }) }));
vi.mock('@/services/products', async original => ({ ...await original<typeof import('@/services/products')>(), listSourceBindings: vi.fn(), getSharedProductProfile: vi.fn() }));
vi.mock('@/services/dora', async original => ({ ...await original<typeof import('@/services/dora')>(), getDoraReport: vi.fn() }));

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><MemoryRouter><ProductDora productId="coach-product" projectId="coach-project" /></MemoryRouter></QueryClientProvider>);
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getSharedProductProfile).mockResolvedValue({ resources: [], environments: [] } as never);
  vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ id: 'github-binding', project_id: 'coach-project',
    generation: 1, revision: 1, status: 'healthy', selection: { kind: 'repository', provider: 'github', namespace: 'example', native_id: '42',
      connection_ref: { kind: 'github_installation', id: 'connection' } } }], next_cursor: null });
  vi.mocked(getDoraReport).mockImplementation(async (product, project, subject, environment, start, end) => ({
    schema_version: 'dora-report/1.0', product_id: product, project_id: project, subject_ref: subject, environment,
    window: { start, end }, as_of: end, published_at: end, dataset_version: 'dataset-1', coverage: 'complete',
    production_qualified: true, observed_deployments: 4, successful_deployments: 4, mature_deployments: 4, evidence: [],
    metrics: {
      deployment_frequency: { value: 0.4, unit: 'deployments/day', sample_size: 4, status: 'available', reasons: [] },
      lead_time_for_changes: { value: 7200, unit: 'seconds', sample_size: 4, status: 'available', reasons: [] },
      change_failure_rate: { value: 0.25, unit: 'ratio', sample_size: 4, status: 'available', reasons: [] },
      failed_deployment_recovery_time: { value: null, unit: 'seconds', sample_size: 0, status: 'unavailable', reasons: ['incident_recovery_incomplete'] },
    },
  } as DoraReport));
});

describe('DORA metrics', () => {
  it('reads the selected source and shows measured values and missing recovery separately', async () => {
    renderPanel();
    expect(getDoraReport).not.toHaveBeenCalled();
    await screen.findByRole('option', { name: 'GitHub · example' });
    fireEvent.change(screen.getByLabelText('Repository'), { target: { value: 'github-binding' } });
    fireEvent.click(screen.getByRole('button', { name: 'Read DORA metrics' }));
    expect(await screen.findByText('0.40 / day')).toBeInTheDocument();
    expect(screen.getByText('2.0 hours')).toBeInTheDocument();
    expect(screen.getByText('25.0%')).toBeInTheDocument();
    expect(screen.getByText('Unavailable')).toBeInTheDocument();
    expect(screen.getByText('An incident has no verified recovery time.')).toBeInTheDocument();
    expect(vi.mocked(getDoraReport).mock.calls[0].slice(0, 4)).toEqual(['coach-product', 'coach-project', {
      source_connection_id: 'connection', source_system: 'github', source_scope: '42',
    }, 'production']);
    fireEvent.change(screen.getByLabelText('Deployment environment'), { target: { value: 'demo' } });
    await waitFor(() => expect(screen.queryByText('0.40 / day')).not.toBeInTheDocument());
  });

  it('reuses the profile deployment mapping and excludes build and test workflows', async () => {
    const base = { id: 'deploy', name: 'Ship release', repository_id: 'repo', workflow_id: '123', purpose: 'deployment', environment_id: 'prod', deployment_environment: 'customer-demo' };
    vi.mocked(getSharedProductProfile).mockResolvedValue({
      resources: [{ id: 'repo', label: 'example/product', bindings: [{ id: 'github-binding' }] }],
      environments: [{ id: 'prod', name: 'Customer demo', environment_class: 'production' }],
      delivery: { pipelines: [base, { ...base, id: 'test', name: 'Smoke checks', purpose: 'test' }] },
    } as never);
    renderPanel();
    await screen.findByRole('option', { name: 'Ship release → Customer demo' });
    expect(screen.queryByRole('option', { name: /Smoke checks/ })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Saved deployment'), { target: { value: 'deploy' } });
    expect(screen.queryByLabelText('Repository')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Read DORA metrics' }));
    await screen.findByText('0.40 / day');
    expect(vi.mocked(getDoraReport).mock.lastCall?.[3]).toBe('customer-demo');
  });

  it('does not show a zero scorecard when a snapshot is missing', async () => {
    vi.mocked(getDoraReport).mockRejectedValue({ status: 409 });
    renderPanel();
    await screen.findByRole('option', { name: 'GitHub · example' });
    fireEvent.change(screen.getByLabelText('Repository'), { target: { value: 'github-binding' } });
    fireEvent.click(screen.getByRole('button', { name: 'Read DORA metrics' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('A complete metric snapshot is not published yet.');
    expect(screen.queryByText('0.00 / day')).not.toBeInTheDocument();
  });
  it('retries the same complete-day report after a missing snapshot', async () => {
    vi.mocked(getDoraReport).mockRejectedValueOnce({ status: 409 });
    renderPanel();
    await screen.findByRole('option', { name: 'GitHub · example' });
    fireEvent.change(screen.getByLabelText('Repository'), { target: { value: 'github-binding' } });
    fireEvent.click(screen.getByLabelText('Include activity through now'));
    fireEvent.click(screen.getByRole('button', { name: 'Read DORA metrics' }));
    await screen.findByText('A complete metric snapshot is not published yet.');
    fireEvent.click(screen.getByRole('button', { name: 'Retry metrics' }));
    expect(await screen.findByText('0.40 / day')).toBeVisible();
    expect(getDoraReport).toHaveBeenCalledTimes(2);
    expect(vi.mocked(getDoraReport).mock.calls[1].slice(0, 6)).toEqual(vi.mocked(getDoraReport).mock.calls[0].slice(0, 6));
  });

  it('explains saved-profile failure and permits a manual report', async () => {
    vi.mocked(getSharedProductProfile).mockRejectedValue({ status: 503 });
    renderPanel();
    expect(await screen.findByRole('alert')).toHaveTextContent('Saved deployment settings could not be loaded');
    fireEvent.change(screen.getByLabelText('Repository'), { target: { value: 'github-binding' } });
    fireEvent.click(screen.getByRole('button', { name: 'Read DORA metrics' }));
    expect(await screen.findByText('0.40 / day')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Retry deployment settings' })).toBeVisible();
  });

  it('distinguishes an incomplete publication from an unpublished snapshot', async () => {
    vi.mocked(getDoraReport).mockRejectedValue({ status: 409, error: { code: 'metric_snapshot_incomplete' } });
    renderPanel();
    await screen.findByRole('option', { name: 'GitHub · example' });
    fireEvent.change(screen.getByLabelText('Repository'), { target: { value: 'github-binding' } });
    fireEvent.click(screen.getByRole('button', { name: 'Read DORA metrics' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The published metric snapshot is incomplete');
    expect(screen.queryByText('A complete metric snapshot is not published yet.')).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Check collection' })).toHaveAttribute('href', expect.stringContaining('view=events&collection=1'));
  });

  it('uses readable Product repository labels instead of managed tenant paths', async () => {
    vi.mocked(getSharedProductProfile).mockResolvedValue({ resources: [{ id: 'repo', label: 'tenant-internal/product-internal/coach', bindings: [{ id: 'github-binding' }] }], environments: [] } as never);
    renderPanel();
    expect(await screen.findByRole('option', { name: 'GitHub · coach' })).toBeVisible();
    expect(screen.queryByRole('option', { name: /tenant-internal/ })).not.toBeInTheDocument();
  });

});
