import { HttpResponse, http } from 'msw';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { server } from '@/mocks/server';
import { ProductWorkspaces } from '../ProductWorkspaces';

vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: { id: 'user-a', orgId: 'org-a' } }) }));
vi.mock('@/services/auth', () => ({ getAccessToken: () => 'test-session', clearTokens: vi.fn() }));

const base = '/api/superplane/v1/workspaces';
const row = (name: string) => ({ id: name, org_id: 'domain-org-a', name, status: 'registered', isolation_mode: 'namespace' });
function listing(names: string[] = []) {
  server.use(http.get(base, ({ request }) => {
    const url = new URL(request.url);
    expect(url.searchParams.get('product_id')).toBe('product-a');
    expect(url.searchParams.get('project_id')).toBe('project-a');
    return HttpResponse.json({ product_id: 'product-a', project_id: 'project-a', workspaces: names.map(row), total: names.length });
  }));
}

describe('Product AI Superplane workspaces', () => {
  it('lists multiple workspaces and sends only name and current Product context to creation', async () => {
    listing(['training', 'evaluation']);
    const submissions: Record<string, unknown>[] = [];
    server.use(http.post(`${base}/register-existing-cluster`, async ({ request }) => {
      const body = await request.json() as Record<string, unknown>;
      submissions.push(body);
      listing(['training', 'evaluation', 'coding']);
      return HttpResponse.json({ operation_id: body.operation_id, workspace_id: 'coding', status: 'registered' }, { status: 201 });
    }));
    render(<ProductWorkspaces productId="product-a" projectId="project-a" />);
    expect(await screen.findByText('training')).toBeVisible();
    expect(screen.getByText('evaluation')).toBeVisible();
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: 'Create workspace' }));
    await user.type(screen.getByLabelText('Workspace name'), 'coding');
    await user.click(screen.getByRole('button', { name: 'Create', exact: true }));
    expect(await screen.findByText('coding')).toBeVisible();
    expect(submissions).toEqual([{ operation_id: expect.any(String), name: 'coding', product_id: 'product-a', project_id: 'project-a', placement: 'management' }]);
    expect(screen.getByText('Workspace registered. Status: registered.')).toBeVisible();
    expect(screen.queryByText(/workspace ready/i)).not.toBeInTheDocument();
  });

  it('does not show an unscoped response from an older API as Product workspaces', async () => {
    server.use(http.get(base, () => HttpResponse.json({ workspaces: [row('other-product')], total: 1 })));
    render(<ProductWorkspaces productId="product-a" projectId="project-a" />);
    expect(await screen.findByRole('alert')).toHaveTextContent('does not understand');
    expect(screen.queryByText('other-product')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create workspace' })).toBeDisabled();
  });

  it('shows the actual setup prerequisite and retries with the original operation identity', async () => {
    listing();
    const requests: unknown[] = [];
    server.use(http.post(`${base}/register-existing-cluster`, async ({ request }) => {
      requests.push(await request.json());
      return HttpResponse.json({ detail: { code: 'management_setup_unavailable', message: 'Management workspace credentials are not installed.', checks: [] } }, { status: 503 });
    }));
    render(<ProductWorkspaces productId="product-a" projectId="project-a" />);
    await screen.findByText('No workspaces yet.');
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: 'Create workspace' }));
    await user.type(screen.getByLabelText('Workspace name'), 'coding');
    await user.click(screen.getByRole('button', { name: 'Create', exact: true }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Management workspace credentials are not installed.');
    await user.click(screen.getByRole('button', { name: 'Retry creation' }));
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[0]).toEqual(requests[1]);
  });

  it('discards delayed responses when the Product changes', async () => {
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    server.use(http.get(base, async ({ request }) => {
      const product = new URL(request.url).searchParams.get('product_id');
      if (product === 'product-a') await pending;
      return HttpResponse.json({ product_id: product, project_id: 'project-a', workspaces: [row(product === 'product-a' ? 'old-product' : 'new-product')], total: 1 });
    }));
    const view = render(<ProductWorkspaces productId="product-a" projectId="project-a" />);
    view.rerender(<ProductWorkspaces productId="product-b" projectId="project-a" />);
    expect(await screen.findByText('new-product')).toBeVisible();
    await act(async () => release());
    expect(screen.queryByText('old-product')).not.toBeInTheDocument();
  });
});
