import { act, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { TaskEventStream } from '@/components/TaskEventStream';
import { readTaskEvents, type TaskUpdate } from '@/services/taskActivity';
import { taskBoard } from '../fixtures/taskBoard';
vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn() }));
let send: (update: TaskUpdate) => void;
let signal: AbortSignal;
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(readTaskEvents).mockImplementation((_task, _cursor, abort, callback) => {
    signal = abort; send = callback;
    return new Promise(resolve => abort.addEventListener('abort', () => resolve()));
  });
});
afterEach(() => vi.useRealTimers());
it.each(['implementation', 'validation', 'publication'])('shows %s tool activity without moving board cards', stage => {
  render(<TaskEventStream taskId="task" isOpen presentation="progress" />);
  act(() => {
    send({ kind: 'snapshot', status: 'running', taskBoard });
    send({ kind: 'event', cursor: 'task:1', event: {
      task_id: 'task', sequence: 1, type: 'progress.updated', timestamp: 'now',
      data: { stage, message: 'An admitted tool is running.' },
    } });
  });
  expect(screen.getByText(`${stage} · now`)).toBeVisible();
  expect(screen.getByText('An admitted tool is running.')).toBeVisible();
  expect(within(screen.getByRole('region', { name: 'Pending work items' })).getAllByRole('article')).toHaveLength(2);
  expect(screen.getByText('0 of 2 work items done')).toBeVisible();
});
it('refreshes confirmed status once for a terminal snapshot even when the terminal event is also replayed', () => {
  const terminal = vi.fn();
  render(<TaskEventStream taskId="task" isOpen onTerminal={terminal} presentation="progress" />);
  act(() => {
    send({kind: 'snapshot', status: 'completed'});
    send({kind: 'event', cursor: 'task:1', event: {
      task_id: 'task', sequence: 1, type: 'task.completed', timestamp: 'now', data: {},
    }});
  });
  expect(terminal).toHaveBeenCalledTimes(1);
  expect(screen.getByRole('region', {name: 'Repair Task progress'})).toBeVisible();
  expect(screen.getByText('Task completed')).toBeVisible();
});
it.each(['completed', 'failed', 'cancelled'])('preserves the %s snapshot outcome while replaying earlier progress', status => {
  const terminal = vi.fn();
  render(<TaskEventStream taskId="task" isOpen onTerminal={terminal} presentation="progress" />);
  act(() => {
    send({kind: 'snapshot', status});
    send({kind: 'event', cursor: 'task:1', event: {
      task_id: 'task', sequence: 1, type: 'progress.updated', timestamp: 'now', data: {stage: 'analysis'},
    }});
  });
  expect(screen.getByText(`Task ${status}`)).toBeVisible();
  expect(terminal).toHaveBeenCalledTimes(1);
  act(() => send({kind: 'event', cursor: 'task:2', event: {
    task_id: 'task', sequence: 2, type: `task.${status}`, timestamp: 'now', data: {status},
  }}));
  expect(screen.getByText(`Task ${status}`)).toBeVisible();
  expect(terminal).toHaveBeenCalledTimes(1);
});
it.each(['completed', 'failed', 'cancelled'])('names the %s outcome received on a live stream', status => {
  const terminal = vi.fn();
  render(<TaskEventStream taskId="task" isOpen onTerminal={terminal} />);
  act(() => {
    send({kind: 'snapshot', status: 'running'});
    send({kind: 'event', cursor: 'task:1', event: {
      task_id: 'task', sequence: 1, type: `task.${status}`, timestamp: 'now', data: {status},
    }});
  });
  expect(screen.getByText(`Task ${status}`)).toBeVisible();
  expect(terminal).toHaveBeenCalledTimes(1);
});
it('renders safe event evidence, deduplicates, reconnects with real cursor and aborts on close', () => {
  const view = render(<TaskEventStream taskId="task" isOpen />);
  const event = { task_id: 'task', sequence: 1, type: 'progress.updated', timestamp: 'now', data: { message: '<script>bad</script>' } };
  act(() => { send({ kind: 'snapshot', status: 'running' }); send({ kind: 'event', event, cursor: 'task:1' }); send({ kind: 'event', event, cursor: 'task:1' }); });
  expect(screen.getAllByText(/<script>bad/)).toHaveLength(1);
  expect(document.querySelector('script')).toBeNull();
  const first = signal;
  act(() => screen.getByRole('button', { name: 'Reconnect stream' }).click());
  expect(first.aborted).toBe(true);
  expect(vi.mocked(readTaskEvents).mock.calls.at(-1)?.[1]).toBe('task:1');
  view.unmount();
  expect(signal.aborted).toBe(true);
});
it('marks missing history and reports terminal outcome', () => {
  const finished = vi.fn();
  render(<TaskEventStream taskId="task" isOpen onTerminal={finished} />);
  act(() => {
    send({ kind: 'event', event: { task_id: 'task', sequence: 1, type: 'progress.updated', timestamp: 'now', data: {} }, cursor: 'task:1' });
    send({ kind: 'event', event: { task_id: 'task', sequence: 4, type: 'task.cancelled', timestamp: 'now', data: {} }, cursor: 'task:4' });
  });
  expect(screen.getByText(/Some event history/)).toBeInTheDocument();
  expect(screen.getByText('Task cancelled')).toBeInTheDocument();
  expect(finished).toHaveBeenCalledOnce();
});

it('hydrates the board from a snapshot, ignores older replay, and moves only the updated card', () => {
  render(<TaskEventStream taskId="task" isOpen />);
  act(() => send({ kind: 'snapshot', status: 'running', taskBoard: { ...taskBoard, revision: 3 } }));
  expect(screen.getByRole('region', { name: 'Task board' })).toBeVisible();
  act(() => send({ kind: 'event', cursor: 'task:1', event: {
    task_id: 'task', sequence: 1, type: 'board.item.updated', timestamp: 'now',
    data: { board_revision: 2, board_items: [{ ...taskBoard.items[0], status: 'done' }] },
  } }));
  expect(within(screen.getByRole('region', { name: 'Pending work items' })).getAllByRole('article')).toHaveLength(2);
  act(() => send({ kind: 'event', cursor: 'task:2', event: {
    task_id: 'task', sequence: 2, type: 'board.item.updated', timestamp: 'now',
    data: { board_revision: 4, board_items: [{ ...taskBoard.items[0], status: 'in_progress', activity: 'Reviewing related changes' }] },
  } }));
  expect(within(screen.getByRole('region', { name: 'In progress work items' })).getByText('Validate request handling')).toBeVisible();
  expect(screen.getByText('Current activity: Reviewing related changes')).toBeVisible();
  expect(within(screen.getByRole('region', { name: 'Pending work items' })).getAllByRole('article')).toHaveLength(1);
  expect(screen.queryByText(/board_revision/)).not.toBeInTheDocument();
});

it('refreshes missing board revisions from a new snapshot instead of accepting a partial update', () => {
  render(<TaskEventStream taskId="task" isOpen />);
  act(() => send({ kind: 'snapshot', status: 'running', taskBoard }));
  const original = signal;
  act(() => send({ kind: 'event', cursor: 'task:1', event: {
    task_id: 'task', sequence: 1, type: 'board.item.updated', timestamp: 'now',
    data: { board_revision: 4, board_items: [{ ...taskBoard.items[0], status: 'done' }] },
  } }));
  expect(original.aborted).toBe(true);
  expect(readTaskEvents).toHaveBeenCalledTimes(2);
  expect(vi.mocked(readTaskEvents).mock.calls.at(-1)?.[1]).toBe('task:1');
  expect(screen.getByText('0 of 2 work items done')).toBeVisible();
  act(() => send({ kind: 'snapshot', status: 'running', taskBoard: { ...taskBoard, revision: 4,
    items: [{ ...taskBoard.items[0], status: 'done' }, taskBoard.items[1]] } }));
  expect(screen.getByText('1 of 2 work items done')).toBeVisible();
  expect(screen.queryByText(/Showing the last recorded board/)).not.toBeInTheDocument();
});

it('automatically reconnects a clean stream window using the last real cursor and stops on close', async () => {
  vi.useFakeTimers();
  vi.mocked(readTaskEvents).mockImplementationOnce(async (_task, _cursor, _abort, callback) => {
    callback({ kind: 'snapshot', status: 'running', taskBoard });
    callback({ kind: 'event', cursor: 'task:1', event: { task_id: 'task', sequence: 1, type: 'progress.updated', timestamp: 'now', data: {} } });
  });
  const view = render(<TaskEventStream taskId="task" isOpen />);
  await act(async () => { await Promise.resolve(); });
  expect(screen.getByText('Reconnecting to Task updates…')).toBeVisible();
  await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
  expect(vi.mocked(readTaskEvents).mock.calls.at(-1)?.[1]).toBe('task:1');
  view.unmount();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(readTaskEvents).toHaveBeenCalledTimes(2);
});

it('does not manufacture done cards from a terminal failure and clears a prior board for an unboarded Task', () => {
  const view = render(<TaskEventStream taskId="task" isOpen presentation="progress" />);
  act(() => {
    send({ kind: 'snapshot', status: 'running', taskBoard });
    send({ kind: 'event', cursor: 'task:1', event: { task_id: 'task', sequence: 1, type: 'task.failed', timestamp: 'now', data: {} } });
  });
  expect(screen.getByText('Task failed')).toBeVisible();
  expect(screen.getByText('0 of 2 work items done')).toBeVisible();
  view.rerender(<TaskEventStream taskId="other-task" isOpen />);
  act(() => send({ kind: 'snapshot', status: 'queued' }));
  expect(screen.queryByRole('region', { name: 'Task board' })).not.toBeInTheDocument();
});

it('refreshes the board when an ordinary event exposes missing updates', () => {
  render(<TaskEventStream taskId="task" isOpen />);
  act(() => send({ kind: 'snapshot', status: 'running', taskBoard }));
  act(() => send({ kind: 'event', cursor: 'task:5', event: { task_id: 'task', sequence: 5,
    type: 'progress.updated', timestamp: 'now', data: {} } }));
  expect(readTaskEvents).toHaveBeenCalledTimes(2);
  expect(screen.getByText(/Showing the last recorded board/)).toBeVisible();
  expect(vi.mocked(readTaskEvents).mock.calls.at(-1)?.[1]).toBe('task:5');
});

it('recovers an expired replay cursor through a fresh authorized snapshot and marks missing history', async () => {
  render(<TaskEventStream taskId="task" isOpen />);
  act(() => send({ kind: 'event', cursor: 'task:1', event: { task_id: 'task', sequence: 1,
    type: 'progress.updated', timestamp: 'now', data: {} } }));
  vi.mocked(readTaskEvents).mockRejectedValueOnce({ status: 410 });
  await act(async () => screen.getByRole('button', { name: 'Reconnect stream' }).click());
  expect(readTaskEvents).toHaveBeenCalledTimes(3);
  expect(vi.mocked(readTaskEvents).mock.calls.at(-1)?.[1]).toBeUndefined();
  act(() => send({ kind: 'snapshot', status: 'running', taskBoard }));
  expect(screen.getByText(/Some event history/)).toBeVisible();
  expect(screen.getByRole('region', { name: 'Task board' })).toBeVisible();
});
it('marks truncation when the first retained event starts after sequence one', () => {
  render(<TaskEventStream taskId="task" isOpen />);
  act(() => send({ kind: 'event', event: { task_id: 'task', sequence: 9, type: 'progress.updated', timestamp: 'now', data: {} }, cursor: 'task:9' }));
  expect(screen.getByText(/Some event history/)).toBeInTheDocument();
});
