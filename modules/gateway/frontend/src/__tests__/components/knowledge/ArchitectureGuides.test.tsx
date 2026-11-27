import { beforeEach, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ArchitectureGuides } from '@/components/knowledge/ArchitectureGuides';
import { listProductGuides, type ProductGuide } from '@/services/knowledge';

vi.mock('@/services/knowledge', () => ({ listProductGuides: vi.fn() }));
const guide: ProductGuide = {
  guide_id: 'guide', source_id: 'binding', asset_id: 'asset', source_url: 'https://github.com/team/repo',
  analyzed_revision: 'revision', producer_version: 'markdown-v1', configuration_revision: 1, coverage: { status: 'partial' },
  sections: [{ guide_id: 'guide', section_id: 'retrieval', order: 1, title: 'From source to retrieval',
    body: 'The worker publishes indexed source; the query handler retrieves it. [worker](src/worker.py#L2)',
    role: 'developer', objective: 'understand', source_revision: 'revision', source_paths: ['src/worker.py'],
    citations: [], coverage: { status: 'partial' } }],
};
const groups = [{ id: 'repository:asset', source_id: 'asset', name: 'Repository', analyzed_revision: 'revision', publication_id: 'publication' }];

beforeEach(() => { vi.resetAllMocks(); vi.mocked(listProductGuides).mockResolvedValue({ guides: [guide] }); });

it('explains a selected module using current admitted guide evidence and opens its supporting code', async () => {
  render(<ArchitectureGuides productId="product" groups={groups} directory="src" />);
  const topic = await screen.findByText('From source to retrieval', { selector: 'summary' });
  await userEvent.click(topic);
  expect(screen.getByText(/The worker publishes indexed source/)).toBeVisible();
  expect(screen.getByRole('link', { name: 'worker' })).toHaveAttribute('href', 'https://github.com/team/repo/blob/revision/src/worker.py#L2');
});

it('excludes another source and stale guide instead of assigning their explanation to this module', async () => {
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [{ ...guide, asset_id: 'foreign' }, { ...guide, analyzed_revision: 'old' }] });
  render(<ArchitectureGuides productId="product" groups={groups} directory="src" />);
  expect(await screen.findByText(/No current guide explains/)).toBeVisible();
  expect(screen.queryByText('From source to retrieval')).not.toBeInTheDocument();
});
