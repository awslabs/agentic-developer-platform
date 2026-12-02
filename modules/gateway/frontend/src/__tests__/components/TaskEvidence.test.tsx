import { afterEach, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { TaskEvidence } from '@/components/TaskEvidence';
import { readTaskBoardEvidence } from '@/services/taskBoard';
vi.mock('@/services/taskBoard', () => ({ readTaskBoardEvidence: vi.fn() }));
const ref = { artifact_id: 'art_input', version: 1, content_sha256: 'a'.repeat(64) };
const evidence = { supplied: [ref], cited: [ref] };
afterEach(() => { vi.restoreAllMocks(); vi.resetAllMocks(); });

it('downloads the cited attachment through the existing authenticated reader and disposes its URL', async () => {
  vi.mocked(readTaskBoardEvidence).mockResolvedValue(new Blob(['evidence']));
  const create = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:test');
  const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  render(<TaskEvidence taskId="task-one" evidence={evidence} />);
  fireEvent.click(screen.getByRole('button', { name: 'Download attachment 1' }));
  await waitFor(() => expect(click).toHaveBeenCalledOnce());
  expect(readTaskBoardEvidence).toHaveBeenCalledWith('task-one', ref, expect.any(AbortSignal));
  expect(create).toHaveBeenCalledOnce();
  expect(revoke).toHaveBeenCalledWith('blob:test');
  expect(screen.getByText('· Cited in final report')).toBeInTheDocument();
});

it('discards an old download when the task changes', async () => {
  let finish!: (blob: Blob) => void;
  vi.mocked(readTaskBoardEvidence).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  const create = vi.spyOn(URL, 'createObjectURL');
  const view = render(<TaskEvidence taskId="task-one" evidence={evidence} />);
  fireEvent.click(screen.getByRole('button', { name: 'Download attachment 1' }));
  const signal = vi.mocked(readTaskBoardEvidence).mock.calls[0][2];
  view.rerender(<TaskEvidence taskId="task-two" evidence={null} />);
  expect(signal.aborted).toBe(true);
  await act(async () => { finish(new Blob(['old evidence'])); });
  expect(create).not.toHaveBeenCalled();
  expect(screen.queryByRole('region', { name: 'Task evidence' })).not.toBeInTheDocument();
});

it('reports a revoked attachment without claiming consumption or rendering content', async () => {
  vi.mocked(readTaskBoardEvidence).mockRejectedValue(new Error('denied'));
  render(<TaskEvidence taskId="task-one" evidence={{ supplied: [ref], cited: null }} />);
  expect(screen.getByText(/Use has not been reported yet/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Download attachment 1' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('may have expired');
  expect(screen.getByRole('button', { name: 'Download attachment 1' })).toBeEnabled();
});
