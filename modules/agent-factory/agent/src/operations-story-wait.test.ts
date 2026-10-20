jest.mock('node:child_process', () => ({ execFile: jest.fn() }));
jest.mock('@anthropic-ai/claude-agent-sdk', () => ({ createSdkMcpServer: jest.fn(), tool: jest.fn() }));

import { execFile } from 'node:child_process';
import { invokeOperationsStoryTool } from './operations-story-tools';

beforeEach(() => jest.useFakeTimers());
afterEach(() => { jest.useRealTimers(); jest.resetAllMocks(); });

it('waits without broker traffic, then makes a fresh mediated read with only the run ID', async () => {
  const input = jest.fn();
  (execFile as unknown as jest.Mock).mockImplementation((_file, _args, _options, callback) => {
    callback(null, '{"run":{"id":42,"status":"in_progress"}}');
    return { stdin: { end: input } };
  });
  const pending = invokeOperationsStoryTool('actions_wait', { run_id: 42 });
  await jest.advanceTimersByTimeAsync(29999);
  expect(execFile).not.toHaveBeenCalled();
  await jest.advanceTimersByTimeAsync(1);
  expect(JSON.parse(await pending).run.status).toBe('in_progress');
  expect(execFile).toHaveBeenCalledTimes(1);
  expect((execFile as unknown as jest.Mock).mock.calls[0].slice(0, 2)).toEqual([
    'python3', ['-m', 'lib.actions_broker', 'actions_run'],
  ]);
  expect(input).toHaveBeenCalledWith('{"run_id":42}');
});

it('propagates a fresh authorization refusal after waiting rather than reusing a prior result', async () => {
  (execFile as unknown as jest.Mock).mockImplementation((_file, _args, _options, callback) => {
    callback(new Error('refused'), '');
    return { stdin: { end: jest.fn() } };
  });
  const pending = expect(invokeOperationsStoryTool('actions_wait', { run_id: 42, seconds: 1 }))
    .rejects.toThrow('Gateway Actions operation refused or unavailable');
  await jest.advanceTimersByTimeAsync(1000);
  await pending;
});

it.each([{ run_id: 42, seconds: 0 }, { run_id: 42, seconds: 31 }, { run_id: -1 }, { run_id: 42, workflow: 'other.yml' }])(
  'refuses invalid wait scope and unbounded delay before waiting or invoking anything: %j', async args => {
    await expect(invokeOperationsStoryTool('actions_wait', args)).rejects.toThrow();
    expect(execFile).not.toHaveBeenCalled();
    expect(jest.getTimerCount()).toBe(0);
  },
);
