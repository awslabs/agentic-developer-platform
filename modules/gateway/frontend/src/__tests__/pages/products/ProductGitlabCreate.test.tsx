import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ProductAddResource from '@/pages/products/ProductAddResource';
import { apiClient } from '@/services/api';
import { getProduct } from '@/services/products';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), request: vi.fn() } }));
vi.mock('@/services/products', () => ({ getProduct: vi.fn(), productReceipt: () => 'create-receipt-123456' }));
vi.mock('@/pages/products/ProductSources', () => ({ default: () => <div>Existing repository picker</div> }));
vi.mock('@/pages/products/ProductConnectionSetup', () => ({ default: () => null }));
vi.mock('@/pages/products/ProductGitlabAutomation', () => ({ default: () => null }));

afterEach(() => { vi.clearAllMocks(); sessionStorage.clear(); });

async function openForm() {
  fireEvent.click(screen.getByRole('button', { name: /ADP GitLab/ }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Create repository' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Create repository' }));
  fireEvent.change(screen.getByLabelText(/Repository name/), { target: { value: 'checkout' } });
  fireEvent.click(screen.getByRole('button', { name: 'Create and add repository' }));
}

describe('Create and add a Product repository', () => {
  it('refreshes Profile and closes after a single create, without opening GitLab or the existing picker', async () => {
    vi.mocked(apiClient.get).mockResolvedValue({ status: 'ready', can_create: true });
    vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as Awaited<ReturnType<typeof getProduct>>);
    vi.mocked(apiClient.request).mockResolvedValue({ id: 'binding', status: 'healthy' });
    const saved = vi.fn(); const close = vi.fn();
    render(<ProductAddResource productId="product-a" projectId="base" kind="repository" onSaved={saved} onClose={close} />);
    await openForm();
    await waitFor(() => expect(saved).toHaveBeenCalledOnce());
    expect(close).toHaveBeenCalledOnce();
    expect(apiClient.request).toHaveBeenCalledExactlyOnceWith('/v1/products/product-a/gitlab/repositories', {
      method: 'POST', body: { name: 'checkout' },
      headers: { 'Idempotency-Key': 'create-receipt-123456', 'If-Profile-Revision': '4' },
    });
    expect(screen.queryByText('Existing repository picker')).not.toBeInTheDocument();
    expect(sessionStorage.getItem('product-gitlab-create:product-a:checkout')).toBeNull();
  });

  it('keeps the same creation receipt after a failed response and reopening the modal', async () => {
    vi.mocked(apiClient.get).mockResolvedValue({ status: 'ready', can_create: true });
    vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as Awaited<ReturnType<typeof getProduct>>);
    vi.mocked(apiClient.request).mockRejectedValueOnce(new Error('lost response')).mockResolvedValueOnce({ status: 'healthy' });
    const saved = vi.fn(); const close = vi.fn();
    const props = { productId: 'product-a', projectId: 'base', kind: 'repository' as const, onSaved: saved, onClose: close };
    const first = render(<ProductAddResource {...props} />);
    await openForm();
    expect(await screen.findByRole('alert')).toHaveTextContent('Try again with the same name');
    expect(saved).not.toHaveBeenCalled();
    first.unmount();
    render(<ProductAddResource {...props} />);
    await openForm();
    await waitFor(() => expect(saved).toHaveBeenCalledOnce());
    expect(vi.mocked(apiClient.request).mock.calls[1]).toEqual(vi.mocked(apiClient.request).mock.calls[0]);
    expect(getProduct).toHaveBeenCalledOnce();
  });
});
