import { act, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { TaskValidationResults } from '@/components/TaskValidationResults';
import { readTaskBoardEvidence } from '@/services/taskBoard';
import { validation } from '../fixtures/taskValidation';
vi.mock('@/services/taskBoard', () => ({ readTaskBoardEvidence: vi.fn() }));
afterEach(() => vi.restoreAllMocks());

it('shows a timeout without fabricating an exit code or hiding a later pass', () => {
  const snapshot = structuredClone(validation);
  snapshot.items[0] = { ...snapshot.items[0], reason: 'timeout', exit_code: null };
  snapshot.items.push({ ...validation.items[0], call_id: 'later-pass', status: 'passed', reason: 'completed', exit_code: 0 });
  render(<TaskValidationResults taskId={validation.task_id} snapshot={snapshot} stale={false} />);
  expect(screen.getByText('Reason: timeout · Exit code: Not reported')).toBeVisible();
  expect(screen.getByText('Reason: completed · Exit code: 0')).toBeVisible();
  expect(screen.getByRole('article', { name: 'protocol: failed' })).toBeVisible();
  expect(screen.getByRole('article', { name: 'protocol: passed' })).toBeVisible();
});

it('downloads the exact owner-scoped immutable evidence without rendering artifact content', async () => {
  vi.mocked(readTaskBoardEvidence).mockResolvedValue(new Blob(['<script>bad</script>']));
  const create = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:verified');
  const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  render(<TaskValidationResults taskId={validation.task_id} snapshot={validation} stale={false} />);
  await act(async () => screen.getByRole('button', { name: 'Download validation evidence' }).click());
  expect(readTaskBoardEvidence).toHaveBeenCalledWith(validation.task_id, validation.items[0].evidence, expect.any(AbortSignal));
  expect(create).toHaveBeenCalledOnce();
  expect(click).toHaveBeenCalledOnce();
  expect(revoke).toHaveBeenCalledWith('blob:verified');
  expect(document.querySelector('script')).toBeNull();
});

it('reports a failed evidence read and aborts an outstanding download on close', async () => {
  vi.mocked(readTaskBoardEvidence).mockRejectedValueOnce(new Error('digest mismatch'));
  const view = render(<TaskValidationResults taskId={validation.task_id} snapshot={validation} stale={false} />);
  await act(async () => screen.getByRole('button', { name: 'Download validation evidence' }).click());
  expect(screen.getByRole('alert')).toHaveTextContent('could not be downloaded and verified');
  let signal: AbortSignal | undefined;
  vi.mocked(readTaskBoardEvidence).mockImplementation((_task, _ref, abort) => {
    signal = abort;
    return new Promise((_resolve, reject) => abort.addEventListener('abort', () => reject(new Error('aborted'))));
  });
  act(() => screen.getByRole('button', { name: 'Download validation evidence' }).click());
  await act(async () => view.unmount());
  expect(signal?.aborted).toBe(true);
});
