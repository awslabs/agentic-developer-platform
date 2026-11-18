import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { ProductArchitecture } from '@/components/knowledge/ProductArchitecture';
import { getProductMap, getProductContextConfiguration, type ProductContextConfigurationView } from '@/services/knowledge';

vi.mock('@/services/knowledge', () => ({ getProductMap: vi.fn(), getProductContextConfiguration: vi.fn() }));

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(getProductMap).mockResolvedValue({ schema_version: 1, product_id: 'product', groups: [], components: [], edges: [],
    coverage: { status: 'partial', omissions: ['no_current_publications'], source_count: 0, analyzed_revisions: [], max_nodes: 200, truncated: false } });
});

it.each([
  [false, false, true, 'Architecture indexing is unavailable in this deployment.', false],
  [true, false, true, 'Architecture indexing is off for this Product.', true],
  [true, true, true, 'No current structural index is available.', true],
  [true, false, false, 'A Product owner or platform administrator can enable architecture indexing.', false],
])('explains availability=%s enabled=%s owner=%s without queuing work', async (available, enabled, owner, message, settings) => {
  vi.mocked(getProductContextConfiguration).mockResolvedValue({ product_id: 'product', can_configure: owner,
    availability: { structure: available }, effective: { capabilities: { structure: enabled } } } as ProductContextConfigurationView);
  render(<MemoryRouter><ProductArchitecture productId="product" projectId="project" /></MemoryRouter>);
  expect(await screen.findByText(new RegExp(message.replaceAll('.', '\\.')))).toBeVisible();
  expect(Boolean(screen.queryByRole('button', { name: 'Architecture indexing settings' }))).toBe(settings);
  expect(screen.getByRole('link', { name: 'View sources and indexing status' })).toHaveAttribute('href', '/products/product/projects/project/knowledge');
});

it('does not interpret a failed configuration read as disabled indexing', async () => {
  vi.mocked(getProductContextConfiguration).mockRejectedValue(new Error('unavailable'));
  render(<MemoryRouter><ProductArchitecture productId="product" projectId="project" /></MemoryRouter>);
  expect(await screen.findByText(/Indexing settings could not be checked/)).toBeVisible();
  expect(screen.queryByText(/Architecture indexing is off/)).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Architecture indexing settings' })).not.toBeInTheDocument();
});
