import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ProductGuidesPanel } from '@/components/knowledge/ProductGuidesPanel';
import { getProductGuide, listProductGuides, type ProductGuide } from '@/services/knowledge';

vi.mock('@/services/knowledge', () => ({ listProductGuides: vi.fn(), getProductGuide: vi.fn() }));

const guide: ProductGuide = {
  guide_id: '00000000-0000-0000-0000-000000000001', source_id: 'source-a', source_name: 'Learning service', indexed_at: '2026-11-19T06:00:00Z',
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
  expect(await screen.findByText(/Learning service/)).toBeVisible();
  expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
  expect(document.querySelector('time')).toHaveAttribute('datetime', guide.indexed_at);
  await userEvent.click(await screen.findByRole('button', { name: 'Usage' }));
  expect(await screen.findByRole('article', { name: 'Guide sections' })).toHaveTextContent('revision-a');
  expect(screen.getByRole('article', { name: 'Guide sections' })).toHaveTextContent('app.py');
  expect(screen.getByText(/This guide covers part/)).toBeInTheDocument();
  expect(getProductGuide).toHaveBeenCalledWith('product-a', guide.guide_id, expect.any(AbortSignal));
});

it('shows empty and stale read states without displaying an older revision', async () => {
  vi.mocked(listProductGuides).mockResolvedValueOnce({ guides: [] }).mockResolvedValue({ guides: [guide] });
  vi.mocked(getProductGuide).mockResolvedValue({ ...guide, analyzed_revision: 'revision-b' });
  render(<ProductGuidesPanel productId="product-a" />);
  expect(await screen.findByText(/No guides have been indexed/)).toBeInTheDocument();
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
  expect(await screen.findByText((text) => text.includes(source))).toBeInTheDocument();
  expect(view.container.querySelector('.live-markdown')).not.toHaveTextContent(source);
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
  expect(await screen.findByText(/Some guides could not be indexed/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'Usage' }));
  expect(await screen.findByRole('article', { name: 'Guide sections' })).toHaveTextContent('app.py');
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [], coverage: {
    status: 'partial', unavailable_stages: ['documentation'],
  } });
  await userEvent.click(screen.getByRole('button', { name: 'Refresh guides' }));
  expect(await screen.findByText(/No guides have been indexed/)).toBeInTheDocument();
  expect(screen.getByText(/Some guides could not be indexed/)).toBeInTheDocument();
});

it('filters by repository name and discards an outstanding read on filter change', async () => {
  const other = { ...guide, guide_id: 'other-guide', source_id: 'source-b', source_name: 'Web app',
    sections: [{ ...guide.sections[0], title: 'Web overview' }] };
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [guide, other] });
  let finish!: (value: ProductGuide) => void;
  vi.mocked(getProductGuide).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  render(<ProductGuidesPanel productId="product-a" />);
  await userEvent.click(await screen.findByRole('button', { name: 'Usage' }));
  await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Repository' }), 'source-b');
  finish(guide);
  expect(screen.queryByRole('button', { name: 'Usage' })).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Web overview' })).toBeVisible();
  await waitFor(() => expect(screen.queryByRole('article')).not.toBeInTheDocument());
});

it('lets a reader navigate formatted explanations and follow the indexed source without reading excerpts', async () => {
  const detailed = { ...guide, source_url: 'https://github.com/example/learning', sections: [
    { ...guide.sections[0], body: 'Progress becomes mastery. [calculation](app.py#L1)\n\n| Input | Result |\n| --- | --- |\n| Progress | Mastery |\n\n```js\nmastery(progress)\n```\n\nCurrent cited source (app.py at revision-a):\nRAW SOURCE ONLY' },
    { ...guide.sections[0], section_id: 'persistence', title: 'Progress persistence', order: 2, body: 'Progress is saved locally.' },
  ] };
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [detailed] });
  vi.mocked(getProductGuide).mockResolvedValue(detailed);
  render(<ProductGuidesPanel productId="product-a" />);
  await userEvent.click(await screen.findByRole('button', { name: 'Usage' }));
  expect(await screen.findByRole('table')).toBeVisible();
  expect(screen.getByRole('link', { name: 'calculation' })).toHaveAttribute('href', 'https://github.com/example/learning/blob/revision-a/app.py#L1');
  expect(document.querySelector('.live-markdown pre')).toHaveTextContent('mastery(progress)');
  expect(document.querySelector('.live-markdown')).not.toHaveTextContent('RAW SOURCE ONLY');
  expect(screen.getByText(/RAW SOURCE ONLY/)).not.toBeVisible();
  const section = screen.getByRole('button', { name: 'Progress persistence' });
  section.focus();
  await userEvent.keyboard('{Enter}');
  expect(screen.getByRole('article')).toHaveTextContent('Progress is saved locally.');
  expect(screen.queryByRole('table')).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'Previous section' }));
  expect(screen.getByRole('table')).toBeVisible();
});
