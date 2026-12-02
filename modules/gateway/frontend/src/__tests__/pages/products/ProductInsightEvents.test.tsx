import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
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

function mount(showCollectionDetails = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><ProductInsightEvents productId="product" projectId="project" showCollectionDetails={showCollectionDetails} /></QueryClientProvider>);
}
beforeEach(() => { vi.resetAllMocks(); vi.mocked(getInsightEvents).mockResolvedValue(response); vi.mocked(getInsightSourcesStatus).mockResolvedValue({
  schema_version: 'insights-sources-status/1.0', product_id: 'product', project_id: 'project', enabled: true, sources: [],
}); vi.mocked(listSourceBindings).mockResolvedValue({ items: [] }); });
afterEach(() => { vi.useRealTimers(); });

describe('Received Insights events', () => {
  it('opens collection details when linked from the Profile summary', async () => {
    mount(true);
    expect(await screen.findByText('Collection details')).toBeVisible();
    expect(screen.getByText('Collection details').closest('details')).toHaveAttribute('open');
  });
  it('matches repository scope when several repositories share a connection', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [
      { id: 'one', project_id: 'project', status: 'active', selection: { kind: 'repository', provider: 'gitlab', native_id: '7', namespace: 'other', connection_ref: { kind: 'managed_gitlab', id: 'shared' } } },
      { id: 'two', project_id: 'project', status: 'active', selection: { kind: 'repository', provider: 'gitlab', native_id: '8', namespace: 'tenant-internal/product-internal/coach', connection_ref: { kind: 'managed_gitlab', id: 'shared' } } },
    ] });
    vi.mocked(getInsightEvents).mockResolvedValue({ ...response, items: [{ ...rows[0], source_connection_id: 'shared', source_scope: '8', source_system: 'gitlab' }], sources: ['shared'] });
    mount();
    expect(await screen.findByRole('cell', { name: 'GitLab · coach' })).toBeVisible();
    expect(screen.queryByRole('cell', { name: 'GitLab · other' })).not.toBeInTheDocument();
  });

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
    await screen.findByText(/4 collection feeds/);
    expect(screen.getByText(/GitHub · Issues and pull requests: current/)).not.toBeVisible();
    await userEvent.click(screen.getByText('Collection details', { exact: true }));
    expect(screen.getByText(/GitHub · Issues and pull requests: current/)).toBeVisible();
    expect(screen.getByText(/GitLab · Issues and pull requests: backfilling/)).toBeVisible();
    expect(screen.getByText(/jira · Issues and pull requests: publication pending/)).toBeVisible();
    expect(screen.getByText(/Action: Connect the source/)).toBeVisible();
    expect(screen.getAllByText(/Admitted: Not reported/)).toHaveLength(4);
    expect(await screen.findByText(/No received events match/)).toBeVisible();
  });
  it('renders all received event types without requiring a story or pipeline selection', async () => {
    mount();
    expect(await screen.findByRole('table', { name: 'Events received by Insights' })).toBeVisible();
    expect(screen.getAllByRole('row')).toHaveLength(rows.length + 1);
    expect(screen.getByRole('columnheader', { name: 'Activity' })).toBeVisible();
    expect(screen.getByRole('columnheader', { name: 'When' })).toBeVisible();
    expect(screen.getByRole('option', { name: 'new provider event' })).toBeVisible();
    expect(getInsightEvents).toHaveBeenCalledWith('product', 'project', expect.any(String), expect.any(String), undefined, undefined, undefined, expect.any(AbortSignal));
  });

  it('opens checkpoints from collection details and returns to activity with fresh pagination', async () => {
    vi.mocked(getInsightEvents).mockImplementation(async (...args) => args[5] === 'delivery_coverage'
      ? { ...response, items: [{ ...rows[0], event_type: 'delivery_coverage', title: 'Checkpoint evidence' }],
        event_types: ['delivery_coverage'], total_items: 1 }
      : { ...response, event_types: [...response.event_types, 'delivery_coverage'], total_items: 92, next_cursor: 'next' });
    mount();
    await screen.findByRole('table');
    expect(screen.queryByRole('option', { name: 'Collection checkpoint' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'View collection checkpoints', hidden: true })).not.toBeVisible();
    await userEvent.click(screen.getByRole('button', { name: 'Next events' }));
    await waitFor(() => expect(vi.mocked(getInsightEvents).mock.lastCall?.[6]).toBe('next'));
    await userEvent.click(screen.getByText('Collection details'));
    await userEvent.click(screen.getByRole('button', { name: 'View collection checkpoints' }));
    expect(await screen.findByRole('table', { name: 'Collection checkpoints' })).toBeVisible();
    expect(screen.getByRole('heading', { name: 'Collection diagnostics' })).toBeVisible();
    expect(screen.getByText('Showing 1–1 of 1 checkpoints')).toBeVisible();
    expect(screen.queryByLabelText('Event type')).not.toBeInTheDocument();
    expect(vi.mocked(getInsightEvents).mock.lastCall?.slice(5, 7)).toEqual(['delivery_coverage', undefined]);
    await userEvent.click(screen.getByRole('button', { name: 'Back to activity' }));
    expect(await screen.findByRole('table', { name: 'Events received by Insights' })).toBeVisible();
    expect(vi.mocked(getInsightEvents).mock.lastCall?.slice(5, 7)).toEqual([undefined, undefined]);
  });

  it('shows a readable pipeline outcome, commit and safe CI link', async () => {
    vi.mocked(getInsightEvents).mockResolvedValue({ ...response, items: [{ ...rows[0],
      event_type: 'pipeline_run', title: 'pipeline-record', record_id: 'pipeline-record', native_id: '125',
      status: 'success', source_system: 'gitlab', source_commit: 'b507335c6f11057c25449d03a94d22e4053eafc5',
      url: 'https://gitlab.example/coach/-/pipelines/125',
    }] });
    mount();
    expect(await screen.findByText('CI pipeline #125')).toBeVisible();
    expect(screen.getByText('Passed')).toBeVisible();
    expect(screen.getByText('Commit b507335c')).toBeVisible();
    expect(screen.getByRole('link', { name: 'Open in GitLab ↗' })).toHaveAttribute('href', 'https://gitlab.example/coach/-/pipelines/125');
    expect(screen.getByText('Record: pipeline-record')).not.toBeVisible();
  });

  it('shows one deployment with collapsed status history and nested evidence', async () => {
    const deployment = { ...rows[0], event_type: 'deployment_attempt', deployment_id: '24', status: 'succeeded',
      title: 'deployment-record', record_id: 'deployment-record', history_count: 2,
      history: [
        { ...rows[0], id: 'running', status: 'running', native_job_id: '514', receipt_id: 'receipt-running' },
        { ...rows[0], id: 'success', status: 'succeeded', native_job_id: '515', receipt_id: 'receipt-success' },
      ] };
    vi.mocked(getInsightEvents).mockResolvedValue({ ...response, items: [deployment], total_items: 1 });
    mount();
    expect(await screen.findByText('Deployment #24')).toBeVisible();
    expect(screen.getAllByRole('row')).toHaveLength(2);
    expect(screen.getByText('Running')).not.toBeVisible();
    await userEvent.click(screen.getByText('Deployment history · 2 updates'));
    expect(screen.getByText('Running')).toBeVisible();
    expect(screen.getByText(/Job #515/)).toBeVisible();
    expect(screen.getByText('Receipt: receipt-running')).not.toBeVisible();
    await userEvent.click(screen.getAllByText('Evidence details')[0]);
    expect(screen.getByText('Receipt: receipt-running')).toBeVisible();
  });

  it('does not render unsafe source links', async () => {
    vi.mocked(getInsightEvents).mockResolvedValue({ ...response, items: [{ ...rows[0], url: 'javascript:alert(1)' }] });
    mount();
    await screen.findByRole('table');
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it('waits for a slow event read before scheduling the next refresh', async () => {
    vi.useFakeTimers();
    let finish!: (value: typeof response) => void;
    vi.mocked(getInsightEvents).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    mount();
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(getInsightEvents).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getInsightEvents).mock.calls[0][7]?.aborted).toBe(false);
    await act(async () => { finish(response); await vi.advanceTimersByTimeAsync(1); });
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(getInsightEvents).toHaveBeenCalledTimes(2);
  });

  it('sends filters and resets pagination when the source changes', async () => {
    vi.mocked(getInsightEvents).mockResolvedValue({ ...response, next_cursor: 'next', total_items: 92, page_offset: 0, grouped_records: 60 });
    mount();
    await screen.findByRole('table');
    expect(screen.getByText('Showing 1–7 of 92 activities · More available')).toBeVisible();
    expect(screen.getByText(/60 related records grouped/)).toBeVisible();
    expect(screen.getByRole('button', { name: 'Next events' }).compareDocumentPosition(screen.getByRole('table')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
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
    expect(await screen.findByRole('alert')).toHaveTextContent('Events are temporarily unavailable');
    expect(screen.queryByText(/No received events match/)).not.toBeInTheDocument();
  });
  it('does not display the previous time window while a changed window is loading', async () => {
    mount();
    await screen.findByRole('table');
    vi.mocked(getInsightEvents).mockImplementationOnce(() => new Promise(() => {}));
    await userEvent.selectOptions(screen.getByLabelText('Collected'), '1');
    expect(screen.getByText('Loading received events…')).toBeVisible();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
  });

  it('pauses automatic updates while inspecting activity and resumes on request', async () => {
    vi.useFakeTimers();
    mount();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    fireEvent.click(screen.getByLabelText('Auto-refresh activity'));
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(getInsightEvents).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByLabelText('Auto-refresh activity'));
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(getInsightEvents).toHaveBeenCalledTimes(2);
  });

  it('keeps a connected source selectable after a filter returns no activity', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ id: 'repo', status: 'healthy', selection: {
      kind: 'repository', provider: 'github', namespace: 'team/repo', native_id: '42', connection_ref: { kind: 'github_installation', id: 'connected' },
    } }] } as never);
    mount();
    await screen.findByRole('table');
    vi.mocked(getInsightEvents).mockResolvedValueOnce({ ...response, items: [], sources: [], event_types: [] });
    await userEvent.selectOptions(screen.getByLabelText('Source'), 'connected');
    await screen.findByText(/No received events match/);
    expect(screen.getByRole('option', { name: 'GitHub · team/repo' })).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Clear filters' }));
    await waitFor(() => expect(vi.mocked(getInsightEvents).mock.lastCall?.[4]).toBeUndefined());
  });

});
