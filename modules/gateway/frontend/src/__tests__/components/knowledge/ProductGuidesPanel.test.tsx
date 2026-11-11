import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ProductGuidesPanel } from '@/components/knowledge/ProductGuidesPanel';
import { getProductGuide, listProductGuides, type ProductGuide } from '@/services/knowledge';

vi.mock('@/services/knowledge', () => ({ listProductGuides: vi.fn(), getProductGuide: vi.fn() }));

const guide: ProductGuide = {
  guide_id: '00000000-0000-0000-0000-000000000001', source_id: 'source-a',
  analyzed_revision: 'revision-a', producer_version: 'markdown-v1', configuration_revision: 1,
  coverage: { status: 'partial', omitted_uncited_sections: 1 },
  sections: [{ guide_id: '00000000-0000-0000-0000-000000000001', section_id: 'section-a',
    order: 1, title: 'Usage', body: 'See [source](app.py#L1) for details.',
    role: 'developer', objective: 'understand', source_revision: 'revision-a', source_paths: ['app.py'],
    citations: [{ bucket: 'bucket', object_key: 'key', version_id: 'version-a', sha256: 'a'.repeat(64), start: 0, end: 12 }],
    coverage: { status: 'partial', omitted_uncited_sections: 1 } }],
};

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [guide] });
  vi.mocked(getProductGuide).mockResolvedValue(guide);
});

it('lists and reads the same qualified sections and filters Product guides', async () => {
  render(<ProductGuidesPanel productId="product-a" />);
  expect(screen.getByRole('status', { name: '' })).toHaveTextContent('Loading guides');
  await userEvent.type(screen.getByRole('textbox', { name: 'Guide source' }), 'source-a');
  await userEvent.type(screen.getByRole('textbox', { name: 'Guide role' }), 'developer');
  await userEvent.type(screen.getByRole('textbox', { name: 'Guide objective' }), 'understand');
  await userEvent.click(screen.getByRole('button', { name: 'Filter guides' }));
  await waitFor(() => expect(listProductGuides).toHaveBeenCalledWith('product-a',
    { source: 'source-a', role: 'developer', objective: 'understand' }, expect.any(AbortSignal)));
  await userEvent.click(await screen.findByRole('button', { name: 'Usage' }));
  expect(await screen.findByRole('article', { name: 'Guide sections' })).toHaveTextContent('revision-a');
  expect(screen.getByRole('article', { name: 'Guide sections' })).toHaveTextContent('app.py');
  expect(screen.getByText(/Partial coverage: 1 uncited section/)).toBeInTheDocument();
  expect(getProductGuide).toHaveBeenCalledWith('product-a', guide.guide_id, expect.any(AbortSignal));
});

it('shows empty and stale read states without displaying an older revision', async () => {
  vi.mocked(listProductGuides).mockResolvedValueOnce({ guides: [] }).mockResolvedValue({ guides: [guide] });
  vi.mocked(getProductGuide).mockResolvedValue({ ...guide, analyzed_revision: 'revision-b' });
  render(<ProductGuidesPanel productId="product-a" />);
  expect(await screen.findByText(/No source-backed guides/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'Refresh guides' }));
  await userEvent.click(await screen.findByRole('button', { name: 'Usage' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('changed');
  expect(screen.queryByRole('article')).not.toBeInTheDocument();
});

it('renders hostile generated prose and cited source as inert text', async () => {
  const hostile = '<img src=x onerror="window.attack()" /><script>window.attack()</script>';
  const source = '<svg onload="window.attack()"></svg><a href="javascript:window.attack()">open</a>';
  const section = { ...guide.sections[0], title: '<script>untrusted title</script>',
    body: `${hostile}\n\nCurrent cited source (app.py):\n${source}`, source_paths: ['<iframe src="javascript:window.attack()">'] };
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [{ ...guide, sections: [section] }] });
  vi.mocked(getProductGuide).mockResolvedValue({ ...guide, sections: [section] });
  const view = render(<ProductGuidesPanel productId="product-a" />);
  await userEvent.click(await screen.findByRole('button', { name: section.title }));
  expect(await screen.findByText((text) => text.includes(hostile) && text.includes(source))).toBeInTheDocument();
  expect(screen.getByRole('article', { name: 'Guide sections' })).toHaveTextContent(section.title);
  expect(screen.getByRole('article', { name: 'Guide sections' })).toHaveTextContent(section.source_paths[0]);
  expect(view.container.querySelector('img,script,svg,iframe,a[href]')).toBeNull();
});

it('discards a late detail response after switching Products', async () => {
  let complete!: (value: ProductGuide) => void;
  vi.mocked(getProductGuide).mockImplementation(() => new Promise(resolve => { complete = resolve; }));
  const view = render(<ProductGuidesPanel productId="product-a" />);
  await userEvent.click(await screen.findByRole('button', { name: 'Usage' }));
  view.rerender(<ProductGuidesPanel productId="product-b" />);
  complete(guide);
  await waitFor(() => expect(listProductGuides).toHaveBeenCalledWith('product-b', expect.anything(), expect.any(AbortSignal)));
  expect(screen.queryByRole('article')).not.toBeInTheDocument();
});

it('shows unavailable documentation and map stages without hiding available sections', async () => {
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [guide], coverage: {
    status: 'partial', unavailable_stages: ['documentation', 'optional_map'],
  } });
  render(<ProductGuidesPanel productId="product-a" />);
  expect(await screen.findByText(/Partial guide coverage: documentation, optional_map unavailable/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'Usage' }));
  expect(await screen.findByRole('article', { name: 'Guide sections' })).toHaveTextContent('app.py');
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [], coverage: {
    status: 'partial', unavailable_stages: ['documentation'],
  } });
  await userEvent.click(screen.getByRole('button', { name: 'Refresh guides' }));
  expect(await screen.findByText(/No source-backed guides/)).toBeInTheDocument();
  expect(screen.getByText(/Partial guide coverage: documentation unavailable/)).toBeInTheDocument();
});
