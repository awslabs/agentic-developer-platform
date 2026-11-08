import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import MyTools from '@/pages/settings/MyTools';
import { getToolActivity, type ToolActivityItem, type ToolActivityPage } from '@/services/toolActivity';
import { getMyToolAccess } from '@/services/toolEntitlements';
import { getToolsConsent } from '@/services/credentials';

const auth = vi.hoisted(() => ({ user: { id: 'owner', orgId: 'org', teamId: 'team' }, hasPermission: vi.fn(() => false) }));
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }));
vi.mock('@/hooks/useFeatures', () => ({ useFeatures: () => ({ connections: true }) }));
vi.mock('@/services/toolActivity', () => ({ getToolActivity: vi.fn() }));
vi.mock('@/services/toolEntitlements', () => ({ getMyToolAccess: vi.fn() }));
vi.mock('@/services/credentials', () => ({ getToolsConsent: vi.fn(), setToolsConsent: vi.fn(), setToolsConsentDefault: vi.fn() }));

const row = (id: string, outcome: ToolActivityItem['outcome'], extra = {}): ToolActivityItem => ({
  id, occurred_at: '2026-11-08T12:00:00Z', tool: 'websearch.answer', outcome, user_id: 'owner', run_id: 'run-one', ...extra,
});
const page = (items: ToolActivityItem[], last_key: string | null = null): ToolActivityPage => ({ tenant_id: auth.user.orgId, scope: 'mine', items, last_key });
function show(path = '/settings/tools?tab=activity') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const tree = () => <QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}><MyTools /></MemoryRouter></QueryClientProvider>;
  return { ...render(tree()), tree };
}

beforeEach(() => {
  vi.resetAllMocks();
  auth.user = { id: 'owner', orgId: 'org', teamId: 'team' };
  auth.hasPermission.mockReturnValue(false);
  vi.mocked(getMyToolAccess).mockResolvedValue({ tenant_id: 'org', user_id: 'owner', schema_version: '1.0', tools: [{ name: 'websearch.answer', ready: true, reason: null, max_cost_usd: '1' }] });
  vi.mocked(getToolsConsent).mockResolvedValue({ allowed_tools: ['websearch.answer'], consented_tools: ['websearch.answer'], revision: 1 });
  vi.mocked(getToolActivity).mockResolvedValue(page([]));
});

it('loads activity on demand and opens the selected tool from its card', async () => {
  const user = userEvent.setup(); show('/settings/tools');
  await screen.findByRole('heading', { name: 'Web Answer' });
  expect(getToolActivity).not.toHaveBeenCalled();
  await user.click(screen.getByRole('link', { name: 'View activity' }));
  await screen.findByText('No tool activity found');
  expect(getToolActivity).toHaveBeenCalledWith('mine', expect.objectContaining({ tool: 'websearch.answer' }), undefined);
  expect(screen.getByRole('link', { name: 'Activity', exact: true })).toHaveAttribute('aria-current', 'page');
});

it('distinguishes authorization, unknown execution, failure and settled zero cost', async () => {
  vi.mocked(getToolActivity).mockResolvedValue(page([
    row('authorized', 'authorized', { request_id: 'request-safe', estimated_cost_usd: 0.01 }),
    row('success', 'succeeded', { settled_cost_usd: 0, estimated_cost_usd: 5 }),
    row('failed', 'failed'), row('unknown', 'unknown'), row('denied', 'denied', { denial_code: 'personal_preference' }),
  ]));
  const user = userEvent.setup(); show();
  const table = await screen.findByRole('table', { name: 'Recorded tool calls' });
  expect(within(table).getByText('Result not recorded', { exact: true })).toBeVisible();
  expect(within(table).getByText('Access permitted', { exact: true })).toBeVisible();
  expect(within(table).queryByText('Authorized', { exact: true })).not.toBeInTheDocument();
  expect(within(table).getByText('Outcome unknown', { exact: true })).toBeVisible();
  expect(within(table).getByText('Succeeded', { exact: true })).toBeVisible();
  expect(within(table).getByText('$0.00')).toBeVisible();
  expect(within(table).getByText('$0.01')).toBeVisible();
  expect(within(table).getAllByRole('link')[0]).toHaveAttribute('href', '/activity?view=runs&id=run-one');
  await user.click(screen.getAllByText('Inspect', { exact: true })[0]);
  expect(screen.getByText('ADP permitted this call, but did not record its result. This does not tell us whether the tool is still running, succeeded or failed.')).toBeVisible();
  expect(screen.getByText('request-safe')).toBeVisible();
  expect(screen.queryByLabelText('Activity scope')).not.toBeInTheDocument();
});

it('applies filters on the server and continues an empty page with a cursor', async () => {
  vi.mocked(getToolActivity).mockResolvedValueOnce(page([], 'cursor-one')).mockResolvedValueOnce(page([row('next', 'failed')]));
  const user = userEvent.setup(); show();
  await user.click(await screen.findByRole('button', { name: 'Load more activity' }));
  await screen.findByRole('table');
  expect(getToolActivity).toHaveBeenLastCalledWith('mine', expect.anything(), 'cursor-one');
  await user.selectOptions(screen.getByLabelText('Outcome'), 'failed');
  await user.type(screen.getByLabelText('Agent run'), 'run-two');
  vi.mocked(getToolActivity).mockResolvedValue(page([]));
  await user.click(screen.getByRole('button', { name: 'Apply filters' }));
  await waitFor(() => expect(getToolActivity).toHaveBeenLastCalledWith('mine', expect.objectContaining({ outcome: 'failed', run_id: 'run-two' }), undefined));
});

it('shows verified sources and leaves legacy records unattributed', async () => {
  vi.mocked(getToolActivity).mockResolvedValue(page([
    row('client', 'succeeded', { origin: 'user_client' }),
    row('host', 'succeeded', { origin: 'dev_box' }),
    row('agent', 'denied', { origin: 'adp_agent' }),
    row('legacy', 'authorized', { run_id: 'looks-like-a-dev-box-run' }),
  ]));
  show();
  const table = await screen.findByRole('table', { name: 'Recorded tool calls' });
  expect(within(table).getByRole('columnheader', { name: 'Source' })).toBeVisible();
  for (const source of ['User client', 'Dev Box', 'ADP agent', 'Not recorded']) {
    expect(within(table).getByRole('cell', { name: source, exact: true })).toBeVisible();
  }
  expect(screen.getByText(/Calls made before source logging was enabled/)).toBeVisible();
});

it('hides stale rows on refresh failure and recovers without a write', async () => {
  vi.mocked(getToolActivity).mockResolvedValueOnce(page([row('one', 'succeeded')])).mockRejectedValueOnce(new Error('offline'));
  const user = userEvent.setup(); show();
  await screen.findByRole('table');
  await user.click(screen.getByRole('button', { name: 'Refresh activity' }));
  await screen.findByRole('alert');
  expect(screen.queryByRole('table')).not.toBeInTheDocument();
  vi.mocked(getToolActivity).mockResolvedValue(page([row('one', 'succeeded')]));
  await user.click(screen.getByRole('button', { name: 'Refresh activity' }));
  await screen.findByRole('table');
});

it('isolates workspace caches and rejects a mismatched response', async () => {
  vi.mocked(getToolActivity).mockResolvedValue(page([row('private-one', 'succeeded')]));
  const view = show();
  await screen.findByRole('table');
  auth.user = { ...auth.user, orgId: 'another-org', teamId: 'another-team' };
  view.rerender(view.tree());
  await screen.findByRole('alert');
  expect(screen.queryByRole('table')).not.toBeInTheDocument();
});

it('ignores organization scope from the URL unless permitted', async () => {
  show('/settings/tools?tab=activity&scope=organization');
  await screen.findByText('No tool activity found');
  expect(getToolActivity).toHaveBeenCalledWith('mine', expect.anything(), undefined);
});

it('shows organization activity and administrator run links only with permission', async () => {
  auth.hasPermission.mockReturnValue(true);
  vi.mocked(getToolActivity).mockResolvedValue({ ...page([row('one', 'succeeded')]), scope: 'organization' });
  show('/settings/tools?tab=activity&scope=organization');
  const table = await screen.findByRole('table');
  expect(screen.getByLabelText('Activity scope')).toHaveValue('organization');
  expect(getToolActivity).toHaveBeenCalledWith('organization', expect.anything(), undefined);
  expect(within(table).getByRole('link')).toHaveAttribute('href', '/activity?view=runs&id=run-one&scope=all');
});
