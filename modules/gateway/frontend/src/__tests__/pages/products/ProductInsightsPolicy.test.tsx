import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import ProductInsightsPolicy from '@/pages/products/ProductInsightsPolicy';
import { getInsightsPolicy, putInsightsPolicy, type ProfileResource } from '@/services/products';
import { getInsightSourcesStatus, type InsightSourceStatus, type InsightSourcesStatus } from '@/services/insightsEvents';
vi.mock('@/services/products', () => ({ getInsightsPolicy: vi.fn(), putInsightsPolicy: vi.fn() }));
vi.mock('@/services/insightsEvents', () => ({ getInsightSourcesStatus: vi.fn() }));
const policy = { product_id: 'product', project_id: 'project', enabled: true, revision: 1, interval_seconds: 600,
  feeds: [], setup_gaps: [], sources: [{ feed: 'gitlab' as const, binding_id: 'repo', binding_generation: 1, status: 'healthy' }] };
const feed: InsightSourceStatus = { feed: 'gitlab', mode: 'pipeline.runs.v1', binding_id: 'repo', source_connection_id: 'connection', state: 'current', connection_state: 'healthy', last_attempt_at: null, collected_at: '2026-11-29T12:00:00Z', collected_watermark: null, admitted_at: null, admitted_watermark: null, published_at: null, published_watermark: null, published_version: null, history_coverage: 'unknown', next_retry_at: null, error: null, owner_action: 'No action needed.' };
const status: InsightSourcesStatus = { schema_version: 'insights-sources-status/1.0', product_id: 'product', project_id: 'project', enabled: true, sources: [feed] };
const resources: ProfileResource[] = [{ id: 'resource', kind: 'repository', provider: 'gitlab', label: 'team/backend', namespace: 'team', native_id: '12', bindings: [{ id: 'repo', project_id: 'project', status: 'healthy', generation: 1, revision: 1, relationship_revision: 1 }] }];
const mount = (canEdit = true) => render(<MemoryRouter><ProductInsightsPolicy productId="product" projectId="project" canEdit={canEdit} resources={resources} /></MemoryRouter>);
beforeEach(() => { vi.resetAllMocks(); vi.mocked(getInsightsPolicy).mockResolvedValue(policy); vi.mocked(putInsightsPolicy).mockResolvedValue(policy); vi.mocked(getInsightSourcesStatus).mockResolvedValue(status); });

it('starts with a compact summary and groups owner settings under the repository name', async () => {
  mount();
  expect(await screen.findByText('Collection up to date')).toBeVisible();
  expect(screen.getByText(/1 repository configured/)).toBeVisible();
  expect(screen.getByText(/Latest reported collection/)).toBeVisible();
  expect(screen.getByRole('link', { name: 'View Insights' })).toHaveAttribute('href', '/products/product/projects/project/insights');
  const settings = screen.getByText('Collection settings').closest('details');
  expect(settings).not.toHaveAttribute('open');
  expect(screen.getByRole('checkbox', { name: 'Enable automatic collection' })).not.toBeVisible();
  fireEvent.click(screen.getByText('Collection settings'));
  expect(await screen.findByRole('group', { name: 'team/backend' })).toBeVisible();
  expect(screen.getByRole('spinbutton', { name: 'Check for new activity every (minutes)' })).toHaveValue(10);
  fireEvent.click(screen.getByRole('checkbox', { name: /Delivery activity/ }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'Deployments' }));
  fireEvent.change(screen.getByRole('spinbutton', { name: 'Check for new activity every (minutes)' }), { target: { value: '5' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save collection settings' }));
  await waitFor(() => expect(putInsightsPolicy).toHaveBeenCalledWith('product', 'project', expect.objectContaining({
    expected_revision: 1, interval_seconds: 300, feeds: [{ feed: 'adp', mode: 'adp.delivery' },
      { feed: 'gitlab', binding_id: 'repo', binding_generation: 1, mode: 'repository.deployments.v1' }],
  })));
  await waitFor(() => expect(getInsightSourcesStatus).toHaveBeenCalledTimes(2));
});

it('does not treat several feed modes as several repositories or conceal a failing feed', async () => {
  vi.mocked(getInsightSourcesStatus).mockResolvedValue({ ...status, sources: [feed, { ...feed, mode: 'repository.deployments.v1', state: 'unavailable' }, { ...feed, mode: 'repository.story_history.v1', state: 'unavailable' }] });
  mount();
  expect(await screen.findByText('Needs attention')).toBeVisible();
  expect(screen.getByText(/1 repository configured/)).toBeVisible();
  expect(screen.getByText(/Deployments, Issues and pull requests — collection failed/)).toBeVisible();
  expect(screen.getByRole('link', { name: 'Review collection details' })).toHaveAttribute('href', '/products/product/projects/project/insights?view=events&collection=1#insights-collection-details');
  expect(screen.queryByText('Collection up to date')).not.toBeInTheDocument();
});

it('shows read-only collection status without requesting owner policy', async () => {
  mount(false);
  expect(await screen.findByText('Collection up to date')).toBeVisible();
  expect(screen.queryByText('Collection settings')).not.toBeInTheDocument();
  expect(getInsightsPolicy).not.toHaveBeenCalled();
});

it.each([
  ['backfilling', 'Collecting activity'], ['publication_pending', 'Processing collected activity'], ['delayed', 'Needs attention'],
] as const)('keeps %s distinct from current collection', async (state, label) => {
  vi.mocked(getInsightSourcesStatus).mockResolvedValue({ ...status, sources: [{ ...feed, state, collected_at: null }] });
  mount(false); expect(await screen.findByText(label)).toBeVisible();
  expect(screen.getByText('Collection time is not reported yet.')).toBeVisible();
});

it('does not invent freshness for native activity', async () => {
  vi.mocked(getInsightSourcesStatus).mockResolvedValue({ ...status, sources: [{ ...feed, feed: 'adp', mode: 'adp.delivery', binding_id: null, state: 'enabled', collected_at: null }] });
  mount(false); expect(await screen.findByText('Collection enabled')).toBeVisible();
  expect(screen.getByText('Collection time is not reported yet.')).toBeVisible();
  expect(screen.queryByText(/repository configured/)).not.toBeInTheDocument();
});

it('distinguishes paused collection from a failed status request and supports retry', async () => {
  vi.mocked(getInsightSourcesStatus).mockRejectedValueOnce(new Error('unavailable')).mockResolvedValueOnce({ ...status, enabled: false, sources: [] });
  mount(false); expect(await screen.findByText('Collection status unavailable')).toBeVisible();
  expect(screen.queryByText('Collection off')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Retry status' }));
  expect(await screen.findByText('Collection off')).toBeVisible();
});

it('does not guess repository counts when source access hides a binding', async () => {
  vi.mocked(getInsightSourcesStatus).mockResolvedValue({ ...status, sources: [feed, { ...feed, binding_id: null, state: 'authorization_required', collected_at: null }] });
  mount(false); expect(await screen.findByText('Needs attention')).toBeVisible();
  expect(screen.getByText(/Repository feeds configured/)).toBeVisible();
  expect(screen.queryByText(/1 repository configured/)).not.toBeInTheDocument();
});
