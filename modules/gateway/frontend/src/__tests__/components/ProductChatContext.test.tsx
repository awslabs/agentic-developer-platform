import { act, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ProductChatContext } from '@/components/chat/ProductChatContext';
import { getProduct, getProjectBudget, type ProductProfile, type ProjectBudget } from '@/services/products';
vi.mock('@/services/products', () => ({ getProduct: vi.fn(), getProjectBudget: vi.fn() }));
const budget = { product_id: 'product-a', project_id: 'project-a', project_name: 'Base', accounting_status: 'current', available_usd: '10' } as ProjectBudget;
const view = (productId = 'product-a', projectId: string | null = 'project-a') => <MemoryRouter><ProductChatContext key={productId} productId={productId} projectId={projectId} /></MemoryRouter>;
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(getProduct).mockResolvedValue({ product_id: 'product-a', project_id: 'project-a', product: { name: 'Example' } } as ProductProfile);
  vi.mocked(getProjectBudget).mockResolvedValue(budget);
});
describe('Product Chat context', () => {
  it('shows Product, Project and source inventory without promising retrieval success', async () => {
    render(view());
    expect(await screen.findByText('Example · Base')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Knowledge sources & indexing dates' })).toHaveAttribute('href', '/products/product-a/projects/project-a/knowledge?view=sources');
    expect(screen.getByRole('status')).toHaveTextContent('Each answer shows its evidence');
  });
  it('explains unresolved accounting and refreshes when returning to Chat', async () => {
    vi.mocked(getProjectBudget).mockResolvedValueOnce({ ...budget, accounting_status: 'unavailable' });
    render(view());
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('reconcile accounting'));
    act(() => window.dispatchEvent(new Event('focus')));
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Each answer shows its evidence'));
  });
  it.each(['pending', 'unavailable'] as const)('shows %s accounting without a ready claim', async accounting_status => {
    vi.mocked(getProjectBudget).mockResolvedValue({ ...budget, accounting_status });
    render(view());
    await waitFor(() => expect(screen.getByRole('status')).not.toHaveTextContent('Checking'));
    expect(screen.getByRole('status')).not.toHaveTextContent('Answers can use');
  });
  it('does not describe a failed check as healthy or expose its response', async () => {
    vi.mocked(getProjectBudget).mockRejectedValue(new Error('secret'));
    render(view());
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('could not be checked'));
    expect(screen.queryByText(/secret/)).not.toBeInTheDocument();
  });
  it('ignores late data from the previously selected Product', async () => {
    let resolve!: (value: ProjectBudget) => void;
    vi.mocked(getProjectBudget).mockImplementationOnce(() => new Promise(done => { resolve = done; }));
    const { rerender } = render(view());
    rerender(view('product-b', 'project-b'));
    await act(async () => resolve(budget));
    expect(screen.queryByText('Example · Base')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).not.toHaveTextContent('Answers can use');
  });
  it('requires a Project selection before checking accounting', () => {
    render(view('product-a', null));
    expect(screen.getByRole('status')).toHaveTextContent('Select a Project');
    expect(getProjectBudget).not.toHaveBeenCalled();
  });
});
