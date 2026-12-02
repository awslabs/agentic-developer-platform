import { runScheduledProbeCycle } from './scheduled-cycle';
import { runTaskProbe } from './task-runner';
import { runOneProbe } from './runner';
import type { ProbeGateway } from './gateway-client';

jest.mock('./task-runner', () => ({ runTaskProbe: jest.fn() }));
jest.mock('../utils/resilientQuery', () => ({ resilientQuery: jest.fn() }));
jest.mock('./runner', () => ({ ...jest.requireActual('./runner'), runOneProbe: jest.fn() }));
const task = jest.mocked(runTaskProbe);
const sdk = jest.mocked(runOneProbe);
const gateway = {} as ProbeGateway;
beforeEach(() => jest.resetAllMocks());

it('renews supervisor and ordinary SDK profiles serially through the same gateway budget', async () => {
  task.mockResolvedValueOnce({ claimed: true, outcome: 'proven' })
    .mockResolvedValueOnce({ claimed: false, reason: 'no_candidates' });
  sdk.mockResolvedValueOnce({ claimed: true, outcome: 'proven' })
    .mockResolvedValueOnce({ claimed: false, reason: 'no_candidates' });
  expect(await runScheduledProbeCycle(gateway)).toEqual({ completed: 2,
    outcomes: { proven: 2, refused: 0, error: 0 }, stoppedReason: 'no_candidates' });
  expect(task).toHaveBeenCalledTimes(2);
  expect(task).toHaveBeenCalledWith('agent-task-flow-supervisor', gateway);
  expect(sdk).toHaveBeenCalledWith(gateway);
  expect(task.mock.invocationCallOrder[1]).toBeLessThan(sdk.mock.invocationCallOrder[0]);
});

it.each(['disabled', 'zero_slots', 'cycle_budget_exhausted'])('does not bypass shared admission: %s', async reason => {
  task.mockResolvedValue({ claimed: false, reason });
  expect((await runScheduledProbeCycle(gateway)).stoppedReason).toBe(reason);
  expect(sdk).not.toHaveBeenCalled();
});

it('does not retry an uncertain provider attempt', async () => {
  task.mockRejectedValue(new Error('completion unconfirmed'));
  await expect(runScheduledProbeCycle(gateway)).rejects.toThrow('completion unconfirmed');
  expect(task).toHaveBeenCalledTimes(1);
  expect(sdk).not.toHaveBeenCalled();
});
