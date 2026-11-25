/** One bounded planning stage. The host owns approval, git and publication. */
import { readFileSync, writeFileSync } from 'node:fs';
import { query } from '@anthropic-ai/claude-agent-sdk';
import { spawnSdkWithoutAppKey } from './github-runtime-auth';
import { startControlRuntime } from './control-runtime-factory';
import { resilientQuery } from './utils/resilientQuery';
import { ClaudeProgress } from './claude-progress';

export const stageSchema = {
  type: 'object', additionalProperties: false,
  required: ['report', 'questions', 'stories', 'execution_bounds'],
  properties: {
    report: { type: 'string', minLength: 1, maxLength: 24000 },
    questions: { type: 'array', maxItems: 10, items: { type: 'string', maxLength: 500 } },
    execution_bounds: { anyOf: [
      { type: 'object', additionalProperties: false, required: ['max_spend_usd', 'expires_at'], properties: {
        max_spend_usd: { type: 'string', pattern: '^[0-9]{1,9}(\\.[0-9]{1,9})?$' },
        expires_at: { type: 'string', maxLength: 64 },
      } },
      { type: 'null' },
    ] },
    stories: { type: 'array', maxItems: 20, items: {
      type: 'object', additionalProperties: false,
      required: ['key', 'repository', 'title', 'description', 'depends_on'],
      properties: {
        key: { type: 'string', pattern: '^[a-z][a-z0-9-]{0,39}$' },
        repository: { type: 'string' }, title: { type: 'string', minLength: 1, maxLength: 200 },
        description: { type: 'string', minLength: 1, maxLength: 6000 },
        depends_on: { type: 'array', maxItems: 20, items: { type: 'string' } },
      },
    } },
  },
};

export async function main(inputText: string = readFileSync(0, 'utf8')): Promise<void> {
  if (process.env.AGENT_TYPE !== 'aidlc' || process.env.ADP_REPOSITORY_PROVIDER !== 'gitlab') {
    throw new Error('GitLab AI-DLC dispatch required');
  }
  const input = JSON.parse(inputText);
  const output = process.env.ADP_AIDLC_STAGE_OUTPUT;
  if (!output || typeof input.prompt !== 'string') throw new Error('Missing planning stage input');
  const control = await startControlRuntime({ log: (level, message) => console.error(`AI-DLC ${level}: ${message}`) });
  try {
    if (!control.outcome.started && control.outcome.reason !== 'disabled') throw new Error('AI-DLC controls unavailable');
    const params: Parameters<typeof query>[0] = { prompt: input.prompt, options: {
      cwd: process.env.WORK_DIR, model: process.env.ANTHROPIC_MODEL,
      tools: [], allowedTools: [], settingSources: [], maxTurns: 8,
      outputFormat: { type: 'json_schema', schema: stageSchema },
      spawnClaudeCodeProcess: spawnSdkWithoutAppKey,
    } };
    const runtime = control.runtime;
    const messages = runtime ? resilientQuery({
      queryParams: params, maxRetries: 0, log: () => {},
      attemptInputFactory: runtime.adapter.attemptInputFactory(pause => ({ hooks: {
        Stop: [{ hooks: [pause.onStop] }],
      } })),
      onAttemptHandle: runtime.adapter.onAttemptHandle(),
      cancellation: runtime.adapter.cancellationSource(),
      beforeOutput: () => runtime.gate.waitForOutput(),
      idleSuspended: () => runtime.gate.isPauseActive(),
    }) : query(params);
    const progress = control.events ? new ClaudeProgress(control.events) : undefined;
    for await (const message of messages) {
      progress?.observe(message);
      if (message.type === 'result') {
        console.error(`GitLab AI-DLC SDK result: ${message.subtype}`);
        if (message.subtype !== 'success' || !message.structured_output) throw new Error('Planning stage did not produce structured output');
        writeFileSync(output, JSON.stringify(message.structured_output), { mode: 0o600 });
        return;
      }
    }
    throw new Error('Planning stage ended without a result');
  } finally {
    control.events?.finish();
    control.runtime?.steerQueue.dispose();
    await control.listener?.stop();
    await control.runtime?.adapter.dispose();
  }
}

if (require.main === module) main().catch(() => {
  console.error('GitLab AI-DLC stage incomplete; planning artifacts remain available for retry.');
  process.exitCode = 1;
});
