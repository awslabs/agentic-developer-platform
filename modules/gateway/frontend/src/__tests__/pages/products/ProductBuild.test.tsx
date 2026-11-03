import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import ProductBuild from '@/pages/products/ProductBuild';
import { getFlowActivity, getFlowGraph, listFlows } from '@/services/orchestration';

vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: { id: 'owner', orgId: 'tenant' }, hasPermission: () => false }) }));
vi.mock('@/hooks/useFeatures', () => ({ useFeaturesQuery: () => ({ data: { orchestration_engine: true }, isPending: false, isError: false }) }));
vi.mock('@/services/orchestration', () => ({ listFlows: vi.fn(), getFlowGraph: vi.fn(), getFlowActivity: vi.fn() }));
vi.mock('@/pages/products/ProductDeliveryFlows', () => ({ default: () => <p>Delivery flows panel</p> }));
const node = { id: 'story', title: 'Implement checkout', kind: 'story', state: 'developing', attempts: 1, run_id: 'run-one' };
const graph = { flow_id: 'flow-one', product_id: 'product', title: 'Checkout', activity_included: false, nodes: [node] };
const activity = (done = false) => ({ flow_id: 'flow-one', observed_at: new Date().toISOString(), items: [{ node_id: 'story', attempt: 1, run_id: 'run-one', availability: 'available',
  execution_history: { run_id: 'run-one', history_complete: true, activity: null, runs: [{ invocation_id: 'run-one', persona: 'developer', status: done ? 'complete' : 'in_progress', liveness: done ? 'exited' : 'live' }] },
  run_insight: { run_id: 'run-one', attempt: 1, persona: 'developer', outcome: done ? 'complete' : null, board_access: 'available', failure: null, task_board: { generation: 1, sequence: done ? 2 : 1, observed_at: new Date().toISOString(), text: '- ☑ `code` api — Add API\n- ' + (done ? '☑' : '☐') + ' `test` checkout — Validate checkout' } },
}] });
function mount(path = '/products/product/projects/project/build/activity') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { client, ...render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}><ProductBuild productId="product" projectId="project" /></MemoryRouter></QueryClientProvider>) };
}
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(listFlows).mockResolvedValue({ product_id: 'product', flows: [{ id: 'flow-one', title: 'Checkout' }], total: 1 } as never);
  vi.mocked(getFlowGraph).mockResolvedValue(graph as never);
  vi.mocked(getFlowActivity).mockResolvedValue(activity() as never);
});
describe('Build workspace', () => {
  it('exposes delivery flows and agent activity with keyboard navigation', async () => {
    mount('/products/product/projects/project/build');
    const tab = screen.getByRole('tab', { name: 'Delivery flows' });
    expect(tab).toHaveAttribute('aria-selected', 'true');
    tab.focus(); await userEvent.keyboard('{ArrowRight}');
    expect(screen.getByRole('tab', { name: 'Agent activity' })).toHaveFocus();
    expect(screen.getByRole('tab', { name: 'Agent activity' })).toHaveAttribute('aria-selected', 'true');
    await screen.findByText(/1\/2 tasks complete/);
    await userEvent.keyboard('{Home}');
    expect(screen.getByText('Delivery flows panel')).toBeVisible();
  });

  it('updates the retained board from authorized activity and preserves native run links', async () => {
    const { client } = mount();
    expect(await screen.findByText(/1\/2 tasks complete/)).toBeVisible();
    expect(listFlows).toHaveBeenCalledWith(expect.objectContaining({ product_id: 'product' }), expect.any(AbortSignal));
    expect(getFlowActivity).toHaveBeenCalledWith('flow-one', ['story'], expect.any(AbortSignal));
    await userEvent.click(screen.getByText(/1\/2 tasks complete/));
    expect(screen.getByText('Validate checkout')).toBeVisible();
    vi.mocked(getFlowActivity).mockResolvedValue(activity(true) as never);
    await act(async () => { await client.invalidateQueries({ queryKey: ['orchestration', 'flow-graph'] }); });
    await waitFor(() => expect(screen.getByText(/2\/2 tasks complete/)).toBeVisible());
    expect(screen.getByText('Validate checkout')).toBeVisible();
    expect(screen.getByRole('link', { name: 'View Security runs' })).toHaveAttribute('href', '/products/product/projects/project/agents/security#l5-security-runs');
  });

  it('does not request graphs from a list that failed to confirm product scope', async () => {
    vi.mocked(listFlows).mockResolvedValue({ product_id: 'foreign', flows: [{ id: 'secret', title: 'Private flow' }], total: 1 } as never);
    mount(); expect(await screen.findByRole('alert')).toHaveTextContent('Could not load activity for this product');
    expect(screen.queryByText('Private flow')).not.toBeInTheDocument();
    expect(getFlowGraph).not.toHaveBeenCalled();
  });

  it('removes previously shown activity when the graph read loses access', async () => {
    const { client } = mount(); await screen.findByText(/1\/2 tasks complete/);
    vi.mocked(getFlowGraph).mockRejectedValue({ status: 403 });
    await act(async () => { await client.invalidateQueries({ queryKey: ['orchestration', 'flow-graph'] }); });
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not confirm this flow');
    expect(screen.queryByText('Implement checkout')).not.toBeInTheDocument();
  });
});
