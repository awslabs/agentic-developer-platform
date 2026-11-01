import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import App from '@/App';
import { fetchFeatures } from '@/services/features';
import { createProduct, getProduct, listProducts, type ProductProfile } from '@/services/products';

vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({
  isAuthenticated: true, isLoading: false, user: { id: 'actor-a', orgId: 'tenant-a', role: 'member' },
  hasPermission: () => false, hasRole: () => false, logout: vi.fn(),
}) }));
vi.mock('@/hooks/useAccessStatus', () => ({ useAccessStatus: () => ({ status: 'registered', isLoading: false }) }));
vi.mock('@/hooks/usePermissions', () => ({ usePermissions: () => ({
  isPlatformAdmin: () => false, isOrgAdmin: () => false, isDeptAdmin: () => false,
  canViewBudgets: () => false, canViewRateLimits: () => false, hasPermission: () => false,
  canViewLogs: () => false, canViewMetrics: () => false, canViewOrganizations: () => false, canViewPool: () => false,
}) }));
vi.mock('@/components/WorkspaceSelector', () => ({ WorkspaceSelector: () => null }));
vi.mock('@/components/RoleBasedRedirect', () => ({ RoleBasedRedirect: () => <div>Home</div> }));
vi.mock('@/services/features', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/features')>(), fetchFeatures: vi.fn(),
}));
vi.mock('@/services/products', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/products')>(),
  createProduct: vi.fn(), getProduct: vi.fn(), listProducts: vi.fn(),
}));

const profile: ProductProfile = { product_id: 'product-1', project_id: 'project-1', revision: 1, product: {
  name: 'Example Planner', purpose: 'Coordinate small releases', intended_users: ['Maintainers'], owner_ref: { kind: 'user', id: 'actor-a' },
} };

async function renderApp() {
  // Settle the real feature query and lazy route before starting user actions.
  // Otherwise the one-second element wait also times cold route initialization.
  await act(async () => {
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={['/products']}><App /></MemoryRouter>
    </QueryClientProvider>);
  });
}

describe('production Product routes', () => {
  beforeAll(async () => {
    // Load the real route chunks before the interaction assertions. Vite's cold
    // transforms can exceed findByRole's timeout under concurrent CI workers.
    // App still exercises its production lazy routes and feature gates.
    await Promise.all([
      import('@/pages/products/ProductsList'),
      import('@/pages/products/ProductCreate'),
      import('@/pages/products/ProductOverview'),
    ]);
  });

  beforeEach(() => {
    vi.resetAllMocks();
    sessionStorage.clear();
    vi.mocked(fetchFeatures).mockResolvedValue({ product_profile: true } as Awaited<ReturnType<typeof fetchFeatures>>);
  });

  it('ui_minimal_save: reaches the real create screen and reads a persisted Product independently', async () => {
    const user = userEvent.setup();
    let stored: ProductProfile | null = null;
    vi.mocked(listProducts).mockResolvedValue({ items: [], next_cursor: null });
    vi.mocked(createProduct).mockImplementation(async () => { stored = profile; return profile; });
    vi.mocked(getProduct).mockImplementation(async () => {
      if (!stored) throw new Error('Missing independent readback');
      return stored;
    });
    await renderApp();
    await user.click(await screen.findByRole('link', { name: 'Create product' }));
    await user.type(await screen.findByRole('textbox', { name: 'Name' }), 'Example Planner');
    await user.type(screen.getByRole('textbox', { name: 'Purpose' }), 'Coordinate small releases');
    await user.type(screen.getByRole('textbox', { name: 'Intended users' }), 'Maintainers');
    await user.click(screen.getByRole('button', { name: 'Save product' }));
    expect(await screen.findByRole('heading', { name: 'Example Planner' })).toBeInTheDocument();
    expect(getProduct).toHaveBeenCalledWith('product-1', 'project-1');
    expect(stored).toEqual(profile);
  });

  it('does not expose Product navigation or content when the backend flag is off', async () => {
    vi.mocked(fetchFeatures).mockResolvedValue({ product_profile: false } as Awaited<ReturnType<typeof fetchFeatures>>);
    await renderApp();
    expect(await screen.findByText('Home')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Products' })).not.toBeInTheDocument();
    expect(createProduct).not.toHaveBeenCalled();
  });
});
