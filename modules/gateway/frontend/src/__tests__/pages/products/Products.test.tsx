import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import ProductsList from '@/pages/products/ProductsList';
import ProductCreate from '@/pages/products/ProductCreate';
import ProductOverview from '@/pages/products/ProductOverview';
import { createProduct, getProduct, listProducts } from '@/services/products';

vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: { id: 'actor-a', orgId: 'tenant-a' } }) }));

vi.mock('@/services/products', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/products')>(),
  createProduct: vi.fn(), getProduct: vi.fn(), listProducts: vi.fn(),
}));

const profile = {
  product_id: 'product-1', project_id: 'project-1', revision: 1,
  product: { name: 'Planner', purpose: 'Coordinate releases', intended_users: ['Maintainers'], owner_ref: { kind: 'user', id: 'owner' } },
};

function renderRoutes(path: string) {
  return render(<MemoryRouter initialEntries={[path]}><Routes>
    <Route path="/products" element={<ProductsList />} />
    <Route path="/products/new" element={<ProductCreate />} />
    <Route path="/products/:productId/projects/:projectId" element={<ProductOverview />} />
  </Routes></MemoryRouter>);
}

describe('Product screens', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    sessionStorage.clear();
    vi.mocked(listProducts).mockResolvedValue({ items: [{ id: 'product-1', name: 'Planner', revision: 1, project_ids: ['project-1'] }], next_cursor: null });
    vi.mocked(createProduct).mockResolvedValue(profile);
    vi.mocked(getProduct).mockResolvedValue(profile);
  });

  it('lists authorized results and loads a scoped overview without exposing a one-scope selector', async () => {
    const user = userEvent.setup();
    renderRoutes('/products');
    await user.click(await screen.findByRole('link', { name: 'Planner' }));
    expect(await screen.findByRole('region', { name: 'Information' })).toHaveTextContent('Coordinate releases');
    expect(getProduct).toHaveBeenCalledWith('product-1', 'project-1');
    expect(screen.queryByRole('combobox', { name: /delivery scope/i })).not.toBeInTheDocument();
    expect(screen.getByText(/not yet enabled for this product/i)).toBeInTheDocument();
  });

  it('saves only the three inputs and independently reads back before showing a saved overview', async () => {
    const user = userEvent.setup();
    renderRoutes('/products/new');
    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'Planner');
    await user.type(screen.getByRole('textbox', { name: 'Purpose' }), 'Coordinate releases');
    await user.type(screen.getByRole('textbox', { name: 'Intended users' }), 'Maintainers');
    await user.click(screen.getByRole('button', { name: 'Save product' }));
    await waitFor(() => expect(getProduct).toHaveBeenCalledWith('product-1', 'project-1'));
    expect(createProduct).toHaveBeenCalledWith('Planner', 'Coordinate releases', ['Maintainers'], expect.stringMatching(/^[a-f0-9]{32}$/));
    expect(await screen.findByText('Saved revision 1')).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: /budget|repository/i })).not.toBeInTheDocument();
  });
});
