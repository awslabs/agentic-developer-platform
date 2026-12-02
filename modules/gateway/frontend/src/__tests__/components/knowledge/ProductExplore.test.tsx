import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ProductExplore } from '@/components/knowledge/ProductExplore';
import { getProductMap, saveArchitectureView, listProductGuides, type ProductMap } from '@/services/knowledge';

vi.mock('@/services/knowledge', () => ({ getProductMap: vi.fn(), saveArchitectureView: vi.fn(), listProductGuides: vi.fn() }));

const architecture: ProductMap = {
  schema_version: 1, product_id: 'product-a',
  groups: [{ id: 'repository:source-a', source_id: 'source-a', name: 'repo-a', source_url: 'https://github.com/example/app',
    analyzed_revision: 'rev-a', publication_id: 'published-a' }],
  components: [
    { id: 'source-a:a', group_id: 'repository:source-a', source_id: 'source-a', record_id: 'a',
      type: 'symbol', name: 'start', file: 'src/service.py', line: 2, responsibility: 'Defines start in src/service.py',
      analyzed_revision: 'rev-a', origin: 'extracted', coverage: {},
      evidence_refs: [{ object_key: 'file', version_id: 'v1', start: 0, end: 3 }] },
    { id: 'source-a:b', group_id: 'repository:source-a', source_id: 'source-a', record_id: 'b',
      type: 'symbol', name: 'finish', file: 'src/service.py', responsibility: 'Defines finish in src/service.py',
      analyzed_revision: 'rev-a', origin: 'extracted', coverage: {}, evidence_refs: [] },
  ],
  edges: [{ id: 'source-a:call', from_id: 'source-a:a', to_id: 'source-a:b',
    relation_type: 'calls', source_id: 'source-a' }],
  coverage: { status: 'partial', omissions: ['mixed_revisions', 'unavailable_sources'],
    analyzed_revisions: ['rev-a', 'rev-b'], source_count: 1, max_nodes: 200, truncated: false },
};

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [] });
  vi.mocked(getProductMap).mockResolvedValue(architecture);
});

afterEach(() => vi.unstubAllGlobals());

it.each([
  ['https://adp.example/gitlab/tenant/product/coach', 'https://adp.example/gitlab/tenant/product/coach/-/blob/rev-a/src/service.py#L2'],
  ['https://gitlab.com/team/subgroup/coach', 'https://gitlab.com/team/subgroup/coach/-/blob/rev-a/src/service.py#L2'],
  ['https://unrelated.example/gitlab/team/coach', null],
  ['https://user:password@adp.example/gitlab/team/coach', null],
])('links an indexed file through its supported repository host: %s', async (sourceUrl, expected) => {
  vi.stubGlobal('location', new URL('https://adp.example'));
  vi.mocked(getProductMap).mockResolvedValue({ ...architecture,
    groups: architecture.groups.map(group => ({ ...group, source_url: sourceUrl })),
  });
  render(<ProductExplore productId="product-a" />);
  await userEvent.click(await screen.findByRole('button', { name: 'start symbol' }));
  const link = screen.queryByRole('link', { name: 'Open file at indexed revision' });
  if (expected) expect(link).toHaveAttribute('href', expected);
  else expect(link).not.toBeInTheDocument();
});

it('uses keyboard-accessible component buttons, follows supported calls and shows qualified evidence', async () => {
  render(<ProductExplore productId="product-a" />);
  const first = await screen.findByRole('button', { name: 'start symbol' });
  first.focus();
  await userEvent.keyboard('{Enter}');
  expect(screen.getByRole('article', { name: 'Component evidence' })).toHaveTextContent('Defines start in src/service.py');
  expect(screen.getByRole('article', { name: 'Component evidence' })).toHaveTextContent('version v1, bytes 0–3');
  expect(screen.getByRole('link', { name: 'Open file at indexed revision' })).toHaveAttribute('href', 'https://github.com/example/app/blob/rev-a/src/service.py#L2');
  await userEvent.click(screen.getByRole('button', { name: 'Follow call to finish' }));
  expect(screen.getByRole('article', { name: 'Component evidence' })).toHaveTextContent('Defines finish');
  expect(screen.getByText(/No outgoing calls are shown/)).toBeInTheDocument();
});

it('retains inspectable components while describing incomplete coverage', async () => {
  render(<ProductExplore productId="product-a" />);
  expect(await screen.findByRole('alert')).toHaveTextContent('mixed revisions, unavailable sources');
  expect(screen.getByText(/Analyzed revisions: rev-a, rev-b; sources: 1; limit: 200/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'start symbol' }));
  expect(screen.getByRole('article', { name: 'Component evidence' })).toHaveTextContent('Source source-a');
});

it('shows truncation and partial source coverage without losing evidence drill-down', async () => {
  vi.mocked(getProductMap).mockResolvedValueOnce({ ...architecture, coverage: {
    ...architecture.coverage, omissions: ['source_partial', 'truncated'], truncated: true,
  } });
  render(<ProductExplore productId="product-a" />);
  expect(await screen.findByRole('alert')).toHaveTextContent('source partial, truncated. Map truncated; Showing available components only');
  await userEvent.click(screen.getByRole('button', { name: 'start symbol' }));
  expect(screen.getByRole('article', { name: 'Component evidence' })).toHaveTextContent('version v1');
});

it('discards an old Product response and clears its selection on switch', async () => {
  let complete!: (value: ProductMap) => void;
  vi.mocked(getProductMap).mockImplementationOnce(() => new Promise(resolve => { complete = resolve; }))
    .mockResolvedValueOnce({ ...architecture, product_id: 'product-b', groups: [], components: [], edges: [] });
  const view = render(<ProductExplore productId="product-a" />);
  view.rerender(<ProductExplore productId="product-b" />);
  complete(architecture);
  await waitFor(() => expect(getProductMap).toHaveBeenCalledWith('product-b', expect.any(AbortSignal), { overview: true, directory: '', source_id: undefined }));
  expect(await screen.findByText(/No current architecture has been verified/)).toBeInTheDocument();
  expect(screen.queryByText('repo-a')).not.toBeInTheDocument();
});

it('clears an inspected component when switching Products during a delayed refresh', async () => {
  let complete!: (value: ProductMap) => void;
  vi.mocked(getProductMap).mockResolvedValueOnce(architecture)
    .mockImplementationOnce(() => new Promise(resolve => { complete = resolve; }))
    .mockResolvedValueOnce({ ...architecture, product_id: 'product-b', groups: [], components: [], edges: [] });
  const view = render(<ProductExplore productId="product-a" />);
  await userEvent.click(await screen.findByRole('button', { name: 'start symbol' }));
  expect(screen.getByRole('article', { name: 'Component evidence' })).toHaveTextContent('Defines start');
  await userEvent.click(screen.getByRole('button', { name: 'Refresh map' }));
  await waitFor(() => expect(getProductMap).toHaveBeenCalledTimes(2));
  view.rerender(<ProductExplore productId="product-b" />);
  complete(architecture);
  expect(await screen.findByText(/No current architecture has been verified/)).toBeInTheDocument();
  expect(screen.queryByRole('article', { name: 'Component evidence' })).not.toBeInTheDocument();
  expect(screen.queryByText('repo-a')).not.toBeInTheDocument();
});

it('does not call a failed or empty map a verified empty architecture', async () => {
  vi.mocked(getProductMap).mockRejectedValueOnce(new Error('unavailable'));
  render(<ProductExplore productId="product-a" />);
  expect(await screen.findByRole('alert')).toHaveTextContent('not an empty architecture');
});

it('defaults to all repositories, shows publication freshness and clears evidence when filtering', async () => {
  vi.mocked(getProductMap).mockResolvedValueOnce({ ...architecture,
    groups: [{ ...architecture.groups[0], indexed_at: '2026-01-02T03:04:05Z' },
      { id: 'repository:other', source_id: 'other', name: 'repo-b', analyzed_revision: 'rev-b', publication_id: 'pub-b' }],
    components: [...architecture.components, { ...architecture.components[0], id: 'other:a', group_id: 'repository:other', name: 'other component' }],
  });
  render(<ProductExplore productId="product-a" />);
  const repository = await screen.findByRole('combobox', { name: 'Repository' });
  expect(repository).toHaveValue('');
  expect(document.querySelector('time')).toHaveAttribute('datetime', '2026-01-02T03:04:05Z');
  expect(screen.getByText('Last indexed: Not recorded')).toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'start symbol' }));
  await userEvent.selectOptions(repository, 'repository:other');
  expect(screen.queryByRole('button', { name: 'start symbol' })).not.toBeInTheDocument();
  expect(screen.queryByRole('article', { name: 'Component evidence' })).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'other component symbol' })).toBeInTheDocument();
  await userEvent.selectOptions(repository, '');
  expect(screen.getByRole('button', { name: 'start symbol' })).toBeInTheDocument();
});


it('renders only indexed call arrows and supports keyboard selection in the diagram', async () => {
  render(<ProductExplore productId="product-a" />);
  const node = await screen.findByRole('button', { name: 'Inspect start' });
  node.focus(); await userEvent.keyboard('{Enter}');
  expect(screen.getByRole('article', { name: 'Component evidence' })).toHaveTextContent('src/service.py');
  expect(screen.getByRole('group', { name: 'Repository architecture diagram' }).querySelectorAll('path[marker-end]')).toHaveLength(1);
});

it('saves a source selection with a stable retry identifier, not a cached graph', async () => {
  vi.mocked(saveArchitectureView).mockRejectedValueOnce(new Error('timeout')).mockResolvedValueOnce({
    id: 'view-id', product_id: 'product-a', name: 'Overview', source_ids: ['source-a'], created_at: '2026-01-01T00:00:00Z',
  });
  render(<ProductExplore productId="product-a" />);
  await userEvent.type(await screen.findByRole('textbox', { name: 'Architecture view name' }), 'Overview');
  await userEvent.click(screen.getByRole('button', { name: 'Save view' }));
  await screen.findByText(/view could not be saved/);
  await userEvent.click(screen.getByRole('button', { name: 'Save view' }));
  await screen.findByText(/Saved under Product Architecture/);
  expect(vi.mocked(saveArchitectureView).mock.calls[0]).toEqual(vi.mocked(saveArchitectureView).mock.calls[1]);
  expect(saveArchitectureView).toHaveBeenCalledWith('product-a', expect.any(String), 'Overview', ['source-a']);
});

it('does not render saved sources after they disappear from the authorized map', async () => {
  render(<ProductExplore productId="product-a" sourceIds={['revoked-source']} />);
  expect(await screen.findByText(/Some saved repositories are no longer available/)).toBeVisible();
  expect(screen.queryByRole('group', { name: 'Repository architecture diagram' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Save view' })).not.toBeInTheDocument();
});

it('starts with modules and keeps file and call drill-down bound to the selected repository', async () => {
  const overview: ProductMap = { ...architecture, edges: [], inventory: [
    { path: 'modules/gateway', name: 'modules/gateway', type: 'directory', file_count: 4055, source_id: 'source-a', component_id: 'source-a:a', support: false },
    { path: '.github', name: '.github', type: 'directory', file_count: 85, source_id: 'source-a', component_id: 'source-a:b', support: true },
  ] };
  vi.mocked(getProductMap).mockImplementation(async (_product, _signal, options) => {
    if (!options?.overview) return architecture;
    if (options.directory) return { ...overview, inventory: [{ path: 'modules/gateway/api.py', name: 'api.py', type: 'file', file_count: 1, source_id: 'source-a', component_id: 'source-a:a', support: false }] };
    return overview;
  });
  render(<ProductExplore productId="product-a" />);
  await screen.findByRole('button', { name: 'Open modules/gateway' });
  expect(screen.getByText('4,055 indexed source files · Explore module')).toBeVisible();
  expect(screen.queryByRole('group', { name: 'Repository architecture diagram' })).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole('button', { name: 'Open modules/gateway' }));
  await userEvent.click(await screen.findByRole('button', { name: 'Inspect modules/gateway/api.py' }));
  expect(screen.getByRole('article', { name: 'Component evidence' })).toHaveTextContent('rev-a');
  await userEvent.click(screen.getByRole('button', { name: 'Inspect calls in this module' }));
  await screen.findByRole('group', { name: 'Repository architecture diagram' });
  expect(getProductMap).toHaveBeenLastCalledWith('product-a', expect.any(AbortSignal), { overview: false, directory: 'modules/gateway', source_id: 'source-a' });
  await userEvent.click(screen.getByRole('button', { name: 'All modules' }));
  await screen.findByRole('button', { name: 'Open modules/gateway' });
  expect(screen.queryByRole('article', { name: 'Component evidence' })).not.toBeInTheDocument();
});
