import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { ProductArchitecture } from '@/components/knowledge/ProductArchitecture';
import { getProductMap, listArchitectureViews, getProductContextConfiguration, listProductGuides, type ProductContextConfigurationView } from '@/services/knowledge';

vi.mock('@/services/knowledge', () => ({ getProductMap: vi.fn(), listArchitectureViews: vi.fn(), getProductContextConfiguration: vi.fn(), listProductGuides: vi.fn() }));

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [] });
  vi.mocked(listArchitectureViews).mockResolvedValue([]);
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
  expect(screen.getByRole('link', { name: 'View sources and indexing status' })).toHaveAttribute('href', '/products/product/projects/project/knowledge?view=sources');
});

it('does not interpret a failed configuration read as disabled indexing', async () => {
  vi.mocked(getProductContextConfiguration).mockRejectedValue(new Error('unavailable'));
  render(<MemoryRouter><ProductArchitecture productId="product" projectId="project" /></MemoryRouter>);
  expect(await screen.findByText(/Indexing settings could not be checked/)).toBeVisible();
  expect(screen.queryByText(/Architecture indexing is off/)).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Architecture indexing settings' })).not.toBeInTheDocument();
});

it('opens guides from Architecture and keeps Chat bound to the same Product', async () => {
  vi.mocked(getProductContextConfiguration).mockResolvedValue({ product_id: 'product', can_configure: false,
    availability: { structure: false, documentation: true }, effective: { capabilities: { documentation: false } } } as ProductContextConfigurationView);
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [] });
  render(<MemoryRouter><ProductArchitecture productId="product" projectId="project" /></MemoryRouter>);
  await userEvent.click(screen.getByRole('button', { name: 'Guides', exact: true }));
  expect(await screen.findByText(/Guides are off for this Product/)).toBeVisible();
  expect(screen.queryByRole('region', { name: 'Explore Product architecture' })).not.toBeInTheDocument();
  expect(screen.getByRole('link', { name: 'Open Product chat' })).toHaveAttribute('href', '/chat?product=product&project=project');
  expect(screen.getByRole('button', { name: 'Ask Knowledge' })).toBeVisible();
});

it('opens a saved repository selection and reports missing current indexes', async () => {
  vi.mocked(getProductContextConfiguration).mockResolvedValue({ product_id: 'product', can_configure: false,
    availability: { structure: true }, effective: { capabilities: { structure: true } } } as ProductContextConfigurationView);
  vi.mocked(listArchitectureViews).mockResolvedValue([{ id: 'saved', product_id: 'product', name: 'Backend', source_ids: ['source-a'], created_at: '2026-01-01T00:00:00Z' }]);
  render(<MemoryRouter><ProductArchitecture productId="product" projectId="project" /></MemoryRouter>);
  await screen.findByRole('option', { name: 'Backend' });
  await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Saved architecture view' }), 'saved');
  expect(await screen.findByText(/Some saved repositories are no longer available/)).toBeVisible();
  expect(screen.queryByRole('group', { name: 'Repository architecture diagram' })).not.toBeInTheDocument();
});
