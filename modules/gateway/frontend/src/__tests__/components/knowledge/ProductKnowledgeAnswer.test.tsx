import { beforeEach, expect, it, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ProductKnowledgeAnswer } from '@/components/knowledge/ProductKnowledgeAnswer';
import { askProductKnowledge, listProductGuides, type ProductAnswer, type ProductGuide } from '@/services/knowledge';

vi.mock('@/services/knowledge', () => ({ askProductKnowledge: vi.fn(), listProductGuides: vi.fn() }));
const answer: ProductAnswer = { sections: [{ title: 'Evidence', claims: [{ text: 'Mastery requires **two distinct days**. [source](app/app.js#L148)',
  source_id: 'binding', kind: 'guide', analyzed_revision: 'abc123', citation_id: 'citation', evidence: [{ version_id: 'v1' }] }] }],
coverage: { status: 'partial', missing_sources: ['indexed_search'] } };
beforeEach(() => { vi.resetAllMocks(); vi.mocked(listProductGuides).mockResolvedValue({ guides: [] }); });

it('answers in the selected Product with readable, revision-pinned guide evidence', async () => {
  vi.mocked(askProductKnowledge).mockResolvedValue(answer);
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [{ source_id: 'binding', analyzed_revision: 'abc123', source_url: 'https://github.com/aws-e/coach',
    sections: [{ title: 'Mastery', body: answer.sections[0].claims[0].text, source_revision: 'abc123', source_paths: ['app/app.js'], citations: [{ version_id: 'v1' }] }],
  } as ProductGuide] });
  render(<ProductKnowledgeAnswer productId="coach" />);
  await userEvent.click(screen.getByRole('button', { name: 'Ask Knowledge' }));
  await userEvent.type(screen.getByLabelText('What do you want to understand?'), 'How is mastery calculated?');
  await userEvent.click(screen.getByRole('button', { name: 'Ask', exact: true }));
  expect(await screen.findByRole('article', { name: 'Knowledge answer' })).toHaveTextContent('two distinct days');
  expect(screen.getByRole('link', { name: 'source' })).toHaveAttribute('href', 'https://github.com/aws-e/coach/blob/abc123/app/app.js#L148');
  expect(screen.getByText(/covers part/)).toBeVisible();
  expect(screen.getByRole('status')).toHaveTextContent('Semantic repository search is unavailable');
  expect(screen.getByRole('heading', { name: 'Related saved knowledge' })).toBeVisible();
  expect(screen.getByLabelText('Source freshness')).toHaveTextContent('abc123');
  expect(screen.getByLabelText('Source freshness')).toHaveTextContent('does not mean the latest repository branch');
  expect(askProductKnowledge).toHaveBeenCalledWith('coach', 'How is mastery calculated?', expect.any(AbortSignal), []);
});

it('discards a late answer when the reader switches Products', async () => {
  let finish!: (answer: ProductAnswer) => void;
  vi.mocked(askProductKnowledge).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  const view = render(<ProductKnowledgeAnswer productId="coach" />);
  await userEvent.click(screen.getByRole('button', { name: 'Ask Knowledge' }));
  await userEvent.type(screen.getByLabelText('What do you want to understand?'), 'mastery');
  await userEvent.click(screen.getByRole('button', { name: 'Ask', exact: true }));
  const signal = vi.mocked(askProductKnowledge).mock.calls[0][2];
  view.rerender(<ProductKnowledgeAnswer productId="adp" />);
  await act(async () => { finish(answer); });
  expect(signal?.aborted).toBe(true);
  expect(screen.queryByText(/two distinct days/)).not.toBeInTheDocument();
});

it('shows a retryable error without retaining a previous answer', async () => {
  vi.mocked(askProductKnowledge).mockRejectedValue(new Error('unavailable'));
  render(<ProductKnowledgeAnswer productId="coach" />);
  await userEvent.click(screen.getByRole('button', { name: 'Ask Knowledge' }));
  await userEvent.type(screen.getByLabelText('What do you want to understand?'), 'mastery');
  await userEvent.click(screen.getByRole('button', { name: 'Ask', exact: true }));
  expect(await screen.findByRole('alert')).toHaveTextContent('could not answer');
  expect(screen.getByRole('button', { name: 'Ask', exact: true })).toBeEnabled();
  expect(screen.queryByRole('article')).not.toBeInTheDocument();
});

it('scopes a question to the selected repository and clears the prior answer on a source change', async () => {
  vi.mocked(askProductKnowledge).mockResolvedValue(answer);
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [{ source_id: 'binding', source_name: 'Coach', sections: [] } as unknown as ProductGuide] });
  render(<ProductKnowledgeAnswer productId="coach" />);
  await userEvent.click(screen.getByRole('button', { name: 'Ask Knowledge' }));
  await screen.findByRole('option', { name: 'Coach' });
  await userEvent.selectOptions(screen.getByLabelText('Answer using'), 'binding');
  await userEvent.type(screen.getByLabelText('What do you want to understand?'), 'Where is progress saved?');
  await userEvent.click(screen.getByRole('button', { name: 'Ask', exact: true }));
  expect(await screen.findByRole('article', { name: 'Knowledge answer' })).toBeVisible();
  expect(askProductKnowledge).toHaveBeenCalledWith('coach', 'Where is progress saved?', expect.any(AbortSignal), ['binding']);
  await userEvent.selectOptions(screen.getByLabelText('Answer using'), '');
  expect(screen.queryByRole('article')).not.toBeInTheDocument();
});

it('keeps explanations visible and lets readers expand additional source matches', async () => {
  const match = { ...answer.sections[0].claims[0], kind: 'repository', text: 'meta learner is defined in app/app.js', citation_id: 'symbol' };
  vi.mocked(askProductKnowledge).mockResolvedValue({ ...answer, sections: [{ title: 'Evidence', claims: [match, ...answer.sections[0].claims] }] });
  render(<ProductKnowledgeAnswer productId="coach" />);
  await userEvent.click(screen.getByRole('button', { name: 'Ask Knowledge' }));
  await userEvent.type(screen.getByLabelText('What do you want to understand?'), 'mastery');
  await userEvent.click(screen.getByRole('button', { name: 'Ask', exact: true }));
  expect(await screen.findByText('two distinct days')).toBeVisible();
  expect(screen.getByText(match.text)).not.toBeVisible();
  await userEvent.click(screen.getByText('Additional source matches (1)'));
  expect(screen.getByText(match.text)).toBeVisible();
});

it('shows indexed evidence directly when no generated explanation is available', async () => {
  const match = { ...answer.sections[0].claims[0], kind: 'indexed_passage', text: 'Progress is saved in localStorage.', citation_id: 'passage' };
  vi.mocked(askProductKnowledge).mockResolvedValue({ ...answer, sections: [{ title: 'Evidence', claims: [match] }] });
  render(<ProductKnowledgeAnswer productId="coach" />);
  await userEvent.click(screen.getByRole('button', { name: 'Ask Knowledge' }));
  await userEvent.type(screen.getByLabelText('What do you want to understand?'), 'progress');
  await userEvent.click(screen.getByRole('button', { name: 'Ask', exact: true }));
  expect(await screen.findByText(match.text)).toBeVisible();
  expect(screen.queryByText(/Additional source matches/)).not.toBeInTheDocument();
});


it('shows relevant repository passages alongside the guide without an extra expansion', async () => {
  vi.mocked(listProductGuides).mockResolvedValue({ guides: [{ source_id: 'binding', analyzed_revision: 'abc123',
    source_url: 'https://github.com/aws-e/coach', sections: [] } as unknown as ProductGuide] });
  const passage = { ...answer.sections[0].claims[0], kind: 'repository_passage',
    text: 'function saveProgress() { localStorage.setItem(key, JSON.stringify(progress)); }', citation_id: 'source-passage',
    evidence: [{ file: 'app/app.js', first_line: 148, version_id: 'v1' }] };
  vi.mocked(askProductKnowledge).mockResolvedValue({ ...answer, sections: [{ title: 'Evidence', claims: [...answer.sections[0].claims, passage] }] });
  render(<ProductKnowledgeAnswer productId="coach" />);
  await userEvent.click(screen.getByRole('button', { name: 'Ask Knowledge' }));
  await userEvent.type(screen.getByLabelText('What do you want to understand?'), 'Where is progress saved?');
  await userEvent.click(screen.getByRole('button', { name: 'Ask', exact: true }));
  expect(await screen.findByText(passage.text)).toBeVisible();
  expect(screen.getByRole('link', { name: 'app/app.js:148' })).toHaveAttribute('href', 'https://github.com/aws-e/coach/blob/abc123/app/app.js#L148');
  expect(screen.getByText('two distinct days')).toBeVisible();
  expect(screen.queryByText(/Additional source matches/)).not.toBeInTheDocument();
});
