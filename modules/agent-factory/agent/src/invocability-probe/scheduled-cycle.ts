import { SigV4ProbeGateway, type ProbeGateway } from './gateway-client';
import { runOneProbe, runProbeCycle } from './runner';
import { runTaskProbe } from './task-runner';

/** One existing daily cycle and shared admission budget, including the supervisor. */
export async function runScheduledProbeCycle(gateway: ProbeGateway = new SigV4ProbeGateway()) {
  let supervisorDone = false;
  return runProbeCycle(gateway, 100, async client => {
    if (!supervisorDone) {
      const result = await runTaskProbe('agent-task-flow-supervisor', client);
      if (result.claimed || result.reason !== 'no_candidates') return result;
      supervisorDone = true;
    }
    return runOneProbe(client);
  });
}
