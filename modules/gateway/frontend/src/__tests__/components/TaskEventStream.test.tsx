import { act, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { TaskEventStream } from '@/components/TaskEventStream';
import { readTaskEvents, type TaskUpdate } from '@/services/taskActivity';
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
it('marks truncation when the first retained event starts after sequence one', () => {
  render(<TaskEventStream taskId="task" isOpen />);
  act(() => send({ kind: 'event', event: { task_id: 'task', sequence: 9, type: 'progress.updated', timestamp: 'now', data: {} }, cursor: 'task:9' }));
  expect(screen.getByText(/Some event history/)).toBeInTheDocument();
});
