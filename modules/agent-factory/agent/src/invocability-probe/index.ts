#!/usr/bin/env node
import { runOneProbe } from './runner';
import { runScheduledProbeCycle } from './scheduled-cycle';
import { runTaskProbe } from './task-runner';
import { runNativeProbe } from './native-runner';

export function assertLocalProbeEnabled(env: NodeJS.ProcessEnv = process.env): void {
  if (env.ADP_PERSONA_MODEL_PROBE_ENABLED !== 'true') {
    throw new Error('ADP persona-model probe is locally disabled');
  }
}

export function assertProbeSelection(env: NodeJS.ProcessEnv = process.env): void {
  if ([env.ADP_NATIVE_PROBE_PERSONA, env.ADP_TASK_PROBE_PERSONA, env.ADP_CLAUDE_PROBE_MODEL].filter(Boolean).length > 1) {
    throw new Error('Choose one probe profile');
  }
  if (env.ADP_NATIVE_PROBE_MODEL && !env.ADP_NATIVE_PROBE_PERSONA) throw new Error('Native model requires its persona');
}

async function main(): Promise<void> {
  assertLocalProbeEnabled();
  assertProbeSelection();
  const inputTransport = process.env.ADP_TASK_INPUT_TRANSPORT;
  if (inputTransport !== undefined && (inputTransport !== "chunked-v1" || !process.env.ADP_TASK_PROBE_PERSONA)) throw new Error("Invalid Task input transport probe selector");
  const result = process.env.ADP_CLAUDE_PROBE_MODEL
    ? await runOneProbe(undefined, process.env.ADP_CLAUDE_PROBE_MODEL)
    : process.env.ADP_NATIVE_PROBE_PERSONA
    ? await runNativeProbe(process.env.ADP_NATIVE_PROBE_PERSONA)
    : process.env.ADP_TASK_PROBE_PERSONA
    ? await runTaskProbe(process.env.ADP_TASK_PROBE_PERSONA, undefined, undefined, inputTransport)
    : await runScheduledProbeCycle();
  process.stdout.write(`${JSON.stringify(result)}\n`);
}

if (require.main === module) {
  main().catch((error) => {
    console.error(`[invocability-probe] fatal: ${(error as Error).message}`);
    process.exitCode = 1;
  });
}
