import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import ProductInsightEvents from '@/pages/products/ProductInsightEvents';
import { getInsightEvents, getInsightSourcesStatus } from '@/services/insightsEvents';
import { listSourceBindings } from '@/services/products';

vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: { id: 'owner', orgId: 'tenant' } }) }));
vi.mock('@/services/insightsEvents', () => ({ getInsightEvents: vi.fn(), getInsightSourcesStatus: vi.fn() }));
vi.mock('@/services/products', () => ({ listSourceBindings: vi.fn() }));
const rows = ['story_issue', 'cicd_pipelines', 'native_run_report', 'quality_gate', 'deployment', 'incident', 'new_provider_event'].map((type, index) => ({
  id: String(index), tenant_id: 'tenant', product_id: 'product', project_id: 'project', source_connection_id: `source-${index}`,
  source_system: `provider-${index}`, source_scope: null, event_type: type, event_time: '2026-10-01T10:00:00Z',
  received_at: '2026-11-23T12:00:00Z', title: `Event ${index}`, status: null, record_id: `record-${index}`,
  record_revision: '1', receipt_id: 'receipt', stage: 'admitted' as const, dependencies: [`source-${index}`],
}));
const response = { schema_version: 'insights-events/1.0' as const, product_id: 'product', project_id: 'project', snapshot_id: 'version',
  generated_at: '2026-11-23T12:01:00Z', window: { start: '', end: '' }, items: rows,
  sources: rows.map(row => row.source_connection_id), event_types: rows.map(row => row.event_type), next_cursor: null as string | null };

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><ProductInsightEvents productId="product" projectId="project" /></QueryClientProvider>);
}
beforeEach(() => { vi.resetAllMocks(); vi.mocked(getInsightEvents).mockResolvedValue(response); vi.mocked(getInsightSourcesStatus).mockResolvedValue({
  schema_version: 'insights-sources-status/1.0', product_id: 'product', project_id: 'project', enabled: true, sources: [],
}); vi.mocked(listSourceBindings).mockResolvedValue({ items: [] }); });
afterEach(() => { vi.useRealTimers(); });

describe('Received Insights events', () => {
  it('shows healthy empty, backfill, pending and unconfigured feeds without inferring completeness from empty Events', async () => {
    const base = { feed: 'github', mode: 'repository.story_history.v1', binding_id: 'binding', source_connection_id: 'source',
      connection_state: 'healthy', state: 'current' as const, last_attempt_at: '2026-11-23T12:00:00Z',
      collected_at: '2026-11-23T12:01:00Z', collected_watermark: '2026-11-23T12:01:00Z',
      admitted_at: null, admitted_watermark: '2026-11-23T12:01:00Z', published_at: null,
      published_watermark: '2026-11-23T12:01:00Z', published_version: 'version-1', history_coverage: 'complete' as const,
      next_retry_at: null, error: null, owner_action: 'No action needed.' };
    vi.mocked(getInsightSourcesStatus).mockResolvedValue({ schema_version: 'insights-sources-status/1.0',
      product_id: 'product', project_id: 'project', enabled: true, sources: [base,
        { ...base, feed: 'gitlab', state: 'backfilling', history_coverage: 'partial', owner_action: 'Continue collection.' },
        { ...base, feed: 'jira', state: 'publication_pending', published_version: null, owner_action: 'Check publication.' },
        { ...base, feed: 'github', binding_id: null, state: 'not_configured', owner_action: 'Connect the source.' }] });
    vi.mocked(getInsightEvents).mockResolvedValue({ ...response, items: [] });
    mount();
    expect(await screen.findByText(/github · repository.story_history.v1: current/)).toBeVisible();
    expect(screen.getByText(/gitlab · repository.story_history.v1: backfilling/)).toBeVisible();
    expect(screen.getByText(/jira · repository.story_history.v1: publication pending/)).toBeVisible();
    expect(screen.getByText(/Action: Connect the source/)).toBeVisible();
    expect(screen.getAllByText(/Admitted: Not reported/)).toHaveLength(4);
    expect(await screen.findByText(/No received events match/)).toBeVisible();
  });
  it('renders all received event types without requiring a story or pipeline selection', async () => {
    mount();
    expect(await screen.findByRole('table', { name: 'Events received by Insights' })).toBeVisible();
    expect(screen.getAllByRole('row')).toHaveLength(rows.length + 1);
    expect(screen.getByRole('columnheader', { name: 'Received' })).toBeVisible();
    expect(screen.getByRole('columnheader', { name: 'Event time' })).toBeVisible();
    expect(screen.getByRole('option', { name: 'new provider event' })).toBeVisible();
    expect(getInsightEvents).toHaveBeenCalledWith('product', 'project', expect.any(String), expect.any(String), undefined, undefined, undefined, expect.any(AbortSignal));
  });

  it('sends filters and resets pagination when the source changes', async () => {
    vi.mocked(getInsightEvents).mockResolvedValue({ ...response, next_cursor: 'next' });
    mount();
    await screen.findByRole('table');
    await userEvent.click(screen.getByRole('button', { name: 'Next events' }));
    await waitFor(() => expect(getInsightEvents).toHaveBeenLastCalledWith('product', 'project', expect.any(String), expect.any(String), undefined, undefined, 'next', expect.any(AbortSignal)));
    await userEvent.selectOptions(screen.getByLabelText('Source'), 'source-0');
    await waitFor(() => expect(getInsightEvents).toHaveBeenLastCalledWith('product', 'project', expect.any(String), expect.any(String), 'source-0', undefined, undefined, expect.any(AbortSignal)));
    await userEvent.selectOptions(screen.getByLabelText('Event type'), 'story_issue');
    await waitFor(() => expect(getInsightEvents).toHaveBeenLastCalledWith('product', 'project', expect.any(String), expect.any(String), 'source-0', 'story_issue', undefined, expect.any(AbortSignal)));
  });

  it('distinguishes a successful empty result from a failed request', async () => {
    vi.mocked(getInsightEvents).mockResolvedValue({ ...response, items: [] });
    const view = mount();
    expect(await screen.findByText(/No received events match/)).toBeVisible();
    view.unmount();
    vi.mocked(getInsightEvents).mockRejectedValue({ status: 503 });
    mount();
    expect(await screen.findByRole('alert')).toHaveTextContent('reader is currently unavailable');
    expect(screen.queryByText(/No received events match/)).not.toBeInTheDocument();
  });
});
