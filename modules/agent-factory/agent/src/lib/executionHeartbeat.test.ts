import { ExecutionHeartbeat } from './executionHeartbeat';

const first = '11111111-1111-4111-8111-111111111111';
const second = '22222222-2222-4222-8222-222222222222';
const running = (id: string) => ({ operation_id: id, operation_state: 'running' });

beforeEach(() => jest.useFakeTimers());
afterEach(() => jest.useRealTimers());

test('renews multiple operations through a long workload wait with no agent calls', async () => {
  const send = jest.fn(async (_path: string, id: string) => ({ status: 200, body: running(id) }));
  const h = new ExecutionHeartbeat(send, jest.fn());
  h.observe('/inference', 200, running(first));
  h.observe('/training', 200, running(second));
  h.observe('/inference', 200, running(first)); // repeated polls do not duplicate keepers
  await jest.advanceTimersByTimeAsync(43 * 60_000);
  expect(send.mock.calls.filter(([path]) => path === '/inference')).toHaveLength(43);
  expect(send.mock.calls.filter(([path]) => path === '/training')).toHaveLength(43);
  h.stop();
  await jest.advanceTimersByTimeAsync(60_000);
  expect(send).toHaveBeenCalledTimes(86);
});

test.each([400, 401, 403, 404, 409, 422])('stops on refusal %s without reviving the operation', async status => {
  const send = jest.fn(async () => ({ status, body: null }));
  const h = new ExecutionHeartbeat(send, jest.fn());
  h.observe('/execution', 200, running(first));
  await jest.advanceTimersByTimeAsync(30 * 60_000);
  expect(send).toHaveBeenCalledTimes(1);
  h.stop();
});

test('transient failure retries, terminal response stops only its own operation', async () => {
  const send = jest.fn(async (_path: string, id: string) => ({ status: 200, body: running(id) }));
  send.mockRejectedValueOnce(new Error('temporary network failure'));
  const h = new ExecutionHeartbeat(send, jest.fn());
  h.observe('/execution', 200, running(first));
  await jest.advanceTimersByTimeAsync(120_000);
  expect(send).toHaveBeenCalledTimes(2);
  h.observe('/execution', 200, { operation_id: second, operation_state: 'succeeded' });
  await jest.advanceTimersByTimeAsync(60_000);
  expect(send).toHaveBeenCalledTimes(3);
  h.observe('/execution', 200, { operation_id: first, operation_state: 'succeeded' });
  await jest.advanceTimersByTimeAsync(60_000);
  expect(send).toHaveBeenCalledTimes(3);
  h.stop();
});

test('does not overlap slow renewals or schedule after runtime shutdown', async () => {
  let resolve!: (value: { status: number; body: unknown }) => void;
  const send = jest.fn(() => new Promise<{ status: number; body: unknown }>(r => { resolve = r; }));
  const h = new ExecutionHeartbeat(send, jest.fn());
  h.observe('/execution', 200, running(first));
  await jest.advanceTimersByTimeAsync(600_000);
  expect(send).toHaveBeenCalledTimes(1);
  h.stop();
  resolve({ status: 200, body: running(first) });
  await jest.advanceTimersByTimeAsync(600_000);
  expect(send).toHaveBeenCalledTimes(1);
});

test('does not adopt refused, malformed, or unstarted work', async () => {
  const send = jest.fn(); const h = new ExecutionHeartbeat(send, jest.fn());
  h.observe('/execution', 500, running(first));
  h.observe('/execution', 200, running('invalid'));
  h.observe('/execution', 200, { operation_id: first, operation_state: 'queued' });
  await jest.advanceTimersByTimeAsync(60_000);
  expect(send).not.toHaveBeenCalled();
  h.stop();
});
