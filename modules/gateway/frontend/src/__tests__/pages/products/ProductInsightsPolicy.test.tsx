import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import ProductInsightsPolicy from '@/pages/products/ProductInsightsPolicy';
import { getInsightsPolicy, putInsightsPolicy } from '@/services/products';
vi.mock('@/services/products', () => ({ getInsightsPolicy: vi.fn(), putInsightsPolicy: vi.fn() }));
const policy = { product_id: 'product', project_id: 'project', enabled: true, revision: 1, interval_seconds: 600,
  feeds: [], setup_gaps: [], sources: [{ feed: 'gitlab' as const, binding_id: 'repo', binding_generation: 1, status: 'healthy' }] };
beforeEach(() => { vi.mocked(getInsightsPolicy).mockResolvedValue(policy); vi.mocked(putInsightsPolicy).mockResolvedValue(policy); });
it('lets the owner select native delivery and repository deployments together', async () => {
  render(<ProductInsightsPolicy productId="product" projectId="project" />);
  fireEvent.click(await screen.findByRole('checkbox', { name: /Delivery activity/ }));
  fireEvent.click(screen.getByRole('checkbox', { name: /GitLab deployments/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Save Insights policy' }));
  await waitFor(() => expect(putInsightsPolicy).toHaveBeenCalledWith('product', 'project', expect.objectContaining({
    expected_revision: 1, feeds: [{ feed: 'adp', mode: 'adp.delivery' },
      { feed: 'gitlab', binding_id: 'repo', binding_generation: 1, mode: 'repository.deployments.v1' }],
  })));
});
