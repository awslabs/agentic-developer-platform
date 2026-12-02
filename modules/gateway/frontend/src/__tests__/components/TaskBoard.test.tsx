import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { TaskBoard } from '@/components/TaskBoard';
import { taskBoard } from '../fixtures/taskBoard';
import { readTaskBoardEvidence } from '@/services/taskBoard';
vi.mock('@/services/taskBoard', async original => ({ ...await original<object>(), readTaskBoardEvidence: vi.fn() }));
beforeEach(() => vi.clearAllMocks());

it('shows generic work items with dependencies and acceptance criteria without exposing transport details', () => {
  render(<TaskBoard taskId="task" board={taskBoard} taskStatus="running" />);
  expect(screen.getByRole('region', { name: 'Task board' })).toBeVisible();
  const pending = screen.getByRole('region', { name: 'Pending work items' });
  expect(within(pending).getAllByRole('article')).toHaveLength(2);
  expect(screen.getByText('Depends on: Validate request handling')).toBeVisible();
  fireEvent.click(screen.getByText('Task acceptance criteria'));
  expect(screen.getByText('Combined repository checks pass')).toBeVisible();
  expect(screen.queryByText('art_plan')).not.toBeInTheDocument();
  expect(screen.queryByText('a'.repeat(64))).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /move|complete|approve/i })).not.toBeInTheDocument();
});

it.each(['failed', 'cancelled', 'completed'])('preserves incomplete cards when the Task is %s', taskStatus => {
  const board = { ...taskBoard, items: [{ ...taskBoard.items[0], status: 'validating' as const, activity: 'Running the combined checks' }] };
  render(<TaskBoard taskId="task" board={board} taskStatus={taskStatus} stale />);
  expect(screen.getByText(`The Task ${taskStatus}. Cards retain their last reported state.`)).toBeVisible();
  expect(screen.getByText('Last activity: Running the combined checks')).toBeVisible();
  expect(within(screen.getByRole('region', { name: 'Validating work items' })).getByRole('article')).toBeVisible();
  expect(screen.getByText('0 of 1 work items done')).toBeVisible();
  expect(screen.getByText('Agent-reported progress. Final validation and delivery are tracked separately.')).toBeVisible();
  expect(screen.getByRole('status')).toHaveTextContent('Showing the last recorded board');
});

it('keeps untrusted work-item text inert', () => {
  const board = { ...taskBoard, items: [{ ...taskBoard.items[0], title: '<script>bad</script>', activity: '<img onerror=bad>' }] };
  render(<TaskBoard taskId="task" board={board} />);
  expect(screen.getByText('<script>bad</script>')).toBeVisible();
  expect(document.querySelector('script')).toBeNull();
  expect(document.querySelector('img')).toBeNull();
});

it('requests evidence only on click and reports a failed authorized read without exposing its raw error', async () => {
  const reference = { artifact_id: 'art_evidence', content_sha256: 'c'.repeat(64) };
  const board = { ...taskBoard, items: [{ ...taskBoard.items[0], status: 'done' as const, evidence_refs: [reference] }] };
  vi.mocked(readTaskBoardEvidence).mockRejectedValue(new Error('internal private diagnostic'));
  render(<TaskBoard taskId="task" board={board} taskStatus="running" />);
  expect(readTaskBoardEvidence).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Download evidence 1' }));
  expect(readTaskBoardEvidence).toHaveBeenCalledWith('task', reference, expect.any(AbortSignal));
  expect(await screen.findByRole('alert')).toHaveTextContent('Evidence could not be downloaded and verified');
  expect(screen.queryByText('internal private diagnostic')).not.toBeInTheDocument();
});

it('cancels an evidence read on navigation', async () => {
  let signal: AbortSignal | undefined;
  vi.mocked(readTaskBoardEvidence).mockImplementation((_task, _ref, abort) => {
    signal = abort;
    return new Promise((_resolve, reject) => abort.addEventListener('abort', () => reject(new Error('aborted'))));
  });
  const board = { ...taskBoard, items: [{ ...taskBoard.items[0], evidence_refs: [{ artifact_id: 'art_evidence', content_sha256: 'c'.repeat(64) }] }] };
  const view = render(<TaskBoard taskId="task" board={board} />);
  fireEvent.click(screen.getByRole('button', { name: 'Download evidence 1' }));
  await act(async () => view.unmount());
  expect(signal?.aborted).toBe(true);
});

it('allows evidence reads for the next Task after cancelling an earlier download', async () => {
  const signals: AbortSignal[] = [];
  vi.mocked(readTaskBoardEvidence).mockImplementation((_task, _ref, signal) => {
    signals.push(signal);
    return new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(new Error('aborted'))));
  });
  const board = { ...taskBoard, items: [{ ...taskBoard.items[0], evidence_refs: [{ artifact_id: 'art_evidence', content_sha256: 'c'.repeat(64) }] }] };
  const view = render(<TaskBoard taskId="first" board={board} />);
  fireEvent.click(screen.getByRole('button', { name: 'Download evidence 1' }));
  await act(async () => view.rerender(<TaskBoard taskId="second" board={board} />));
  expect(signals[0].aborted).toBe(true);
  expect(screen.getByRole('button', { name: 'Download evidence 1' })).toBeEnabled();
  fireEvent.click(screen.getByRole('button', { name: 'Download evidence 1' }));
  expect(readTaskBoardEvidence).toHaveBeenLastCalledWith('second', expect.any(Object), signals[1]);
  expect(signals[1].aborted).toBe(false);
  await act(async () => view.unmount());
  expect(signals[1].aborted).toBe(true);
});
