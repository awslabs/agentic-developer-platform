import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import ProductOnboarding from '@/pages/products/ProductOnboarding';
import { getOnboarding, startOnboarding, type OnboardingSession } from '@/services/products';

vi.mock('@/services/products', () => ({
  getOnboarding: vi.fn(), startOnboarding: vi.fn(), productReceipt: () => 'browser_receipt_12345',
}));

const saved: OnboardingSession = {
  id: 'saved-session', product_id: 'product-1', project_id: 'project-1', revision: 1, state: 'open',
  steps: {
    information: { status: 'complete' }, basic: { status: 'not_started' },
    advanced: { status: 'not_started' }, financials: { status: 'not_started' },
  },
  progress: { completed: 2, applicable: 2, percentage: 100, maturity: 'saved' },
};
const props = { productId: 'product-1', projectId: 'project-1', revision: 1, userId: 'actor-1', orgId: 'org-1' };

beforeEach(() => {
  sessionStorage.clear();
  vi.resetAllMocks();
  vi.mocked(startOnboarding).mockResolvedValue(saved);
  vi.mocked(getOnboarding).mockResolvedValue(saved);
});

describe('Product onboarding', () => {
  it('starts via the shared API, independently reads the server result, and resumes after remount', async () => {
    const view = render(<ProductOnboarding {...props} />);
    fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
    await waitFor(() => expect(getOnboarding).toHaveBeenCalledWith('product-1', 'project-1', 'saved-session'));
    expect(startOnboarding).toHaveBeenCalledWith('product-1', 'project-1', 1, 'browser_receipt_12345');
    expect(await screen.findByText(/2\/2 checks · 100% · Saved/)).toBeInTheDocument();
    expect(screen.getByText('financials: not_started')).toBeInTheDocument();
    view.unmount();
    vi.clearAllMocks();
    render(<ProductOnboarding {...props} />);
    expect(await screen.findByText(/Session saved-session · Revision 1/)).toBeInTheDocument();
    expect(startOnboarding).not.toHaveBeenCalled();
    expect(getOnboarding).toHaveBeenCalledWith('product-1', 'project-1', 'saved-session');
  });

  it('keeps an uncertain receipt on retry and does not leak the old Project across a scope switch', async () => {
    vi.mocked(startOnboarding).mockRejectedValueOnce(new Error('offline')).mockResolvedValue(saved);
    const view = render(<ProductOnboarding {...props} />);
    fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/same request/);
    fireEvent.click(screen.getByRole('button', { name: 'Start or resume onboarding' }));
    await screen.findByText(/Session saved-session/);
    expect(vi.mocked(startOnboarding).mock.calls[0][3]).toBe(vi.mocked(startOnboarding).mock.calls[1][3]);
    view.rerender(<ProductOnboarding {...props} projectId="project-2" />);
    await waitFor(() => expect(screen.queryByText(/Session saved-session/)).not.toBeInTheDocument());
  });
});
