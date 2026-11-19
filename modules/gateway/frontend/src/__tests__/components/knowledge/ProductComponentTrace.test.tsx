import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, expect, it, vi } from 'vitest';
import { ProductComponentTrace } from '@/components/knowledge/ProductComponentTrace';
import { getProductTrace, type ProductTrace } from '@/services/knowledge';

vi.mock('@/services/knowledge', () => ({ getProductTrace: vi.fn() }));
const result: ProductTrace = { target: 'target', status: 'ok', gaps: [], truncated: false,
  paths: [{ entities: [{ record_id: 'target', source_revision: 'rev', payload: { name: 'schedule', file: 'scheduler.py' }, native_ref: { product_id: 'product' } }] }] };
beforeEach(() => { vi.resetAllMocks(); vi.mocked(getProductTrace).mockResolvedValue(result); });

it('traces the selected component without asking the user for identifiers', async () => {
  render(<ProductComponentTrace productId="product" target="target" sourceId="source" revision="rev" />);
  expect(getProductTrace).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole('button', { name: 'Trace calls' }));
  expect(await screen.findByText('schedule')).toBeVisible();
  expect(getProductTrace).toHaveBeenCalledWith('product', 'target', 'source');
});

it('does not mix the map with a newer trace revision', async () => {
  vi.mocked(getProductTrace).mockResolvedValue({ ...result, paths: [{ entities: [{ ...result.paths[0].entities[0], source_revision: 'new' }] }] });
  render(<ProductComponentTrace productId="product" target="target" sourceId="source" revision="rev" />);
  await userEvent.click(screen.getByRole('button', { name: 'Trace calls' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('reindexed');
  expect(screen.queryByText('schedule')).not.toBeInTheDocument();
});

it('discards a delayed trace when the selected component changes', async () => {
  let finish!: (value: ProductTrace) => void;
  vi.mocked(getProductTrace).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  const view = render(<ProductComponentTrace productId="product" target="target" sourceId="source" revision="rev" />);
  await userEvent.click(screen.getByRole('button', { name: 'Trace calls' }));
  view.rerender(<ProductComponentTrace productId="product" target="another" sourceId="source" revision="rev" />);
  await act(async () => finish(result));
  expect(screen.queryByText('schedule')).not.toBeInTheDocument();
});
