import { spawn, type ChildProcess } from 'node:child_process';
import { constants, closeSync, fstatSync, lstatSync, openSync, readFileSync, realpathSync } from 'node:fs';
import { join } from 'node:path';
import { defaultProvider } from '@aws-sdk/credential-provider-node';
import { z } from 'zod';
import { startCrewModelAdapter } from './crew-model-adapter';
import { crewHostModelClient } from './crew-host-model-client';
import { currentCrewHostAuthority, readTrustedJson } from './crew-host-entrypoint';

const modelConfigSchema = z.object({
  run_id: z.string().uuid(), lease_generation: z.number().int().positive(),
  gateway_execute_arn: z.string().regex(/^arn:aws:execute-api:[a-z0-9-]+:[0-9]{12}:[a-z0-9]+\/[A-Za-z0-9_-]+$/),
  model_id: z.string().regex(/^[A-Za-z0-9_.:-]{1,256}$/),
}).strict();

export function currentCrewHostModel(configFile = '/run/adp/crew-model.json',
  authority = currentCrewHostAuthority, trustedUid = 0) {
  const config = modelConfigSchema.parse(readTrustedJson(configFile, trustedUid));
  const run = authority();
  if (run.runId !== config.run_id || run.generation !== config.lease_generation) {
    throw new Error('Crew host model configuration is stale');
  }
  const [, , , region, , apiAndStage] = config.gateway_execute_arn.split(':');
  const [api, stage] = apiAndStage.split('/');
  return { runId: run.runId, modelId: config.model_id,
    region, gatewayUrl: `https://${api}.execute-api.${region}.amazonaws.com/${stage}` };
}

export function verifyCrewHostModelProfile(home: string, modelId: string) {
  if (lstatSync(home).isSymbolicLink() || realpathSync(join(home, '.kiro', 'agents')) !==
      join(realpathSync(home), '.kiro', 'agents')) throw new Error('Untrusted Crew model profile path');
  const read = (path: string) => {
    const handle = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW);
    try {
      if (!fstatSync(handle).isFile()) throw new Error('Crew model profile is not a file');
      return JSON.parse(readFileSync(handle, 'utf8')) as unknown;
    } finally { closeSync(handle); }
  };
  const config = z.object({
    agent: z.object({ acp_backend: z.literal('claude'), member_acp_backend: z.literal('claude'),
      model: z.literal(modelId) }).passthrough(),
    memory: z.object({ embed_model_path: z.literal('/opt/adp/crew/current/models/qwen3-embedding-0.6b-q8_0.gguf') }).passthrough(),
  }).passthrough().parse(read(join(home, 'config.json')));
  const agent = z.object({ name: z.literal('kirocrew'), model: z.literal(config.agent.model) }).passthrough()
    .parse(read(join(home, '.kiro', 'agents', 'kirocrew.json')));
  return agent.model;
}

export async function startCrewHostModel(options: {
  config?: () => ReturnType<typeof currentCrewHostModel>;
  credentials?: ReturnType<typeof defaultProvider>;
  launch?: (environment: NodeJS.ProcessEnv, args: string[]) => ChildProcess;
  send?: typeof fetch;
  verifyProfile?: (home: string, modelId: string) => string;
} = {}) {
  const config = options.config ?? currentCrewHostModel;
  const initial = config();
  (options.verifyProfile ?? verifyCrewHostModelProfile)('/mnt/crew', initial.modelId);
  const currentRun = () => {
    const current = config();
    if (current.runId !== initial.runId || current.modelId !== initial.modelId ||
        current.gatewayUrl !== initial.gatewayUrl) throw new Error('Crew host model configuration changed');
    return current.runId;
  };
  const credentials = options.credentials ?? defaultProvider({ maxRetries: 0, timeout: 1000 });
  const adapter = await startCrewModelAdapter(crewHostModelClient({ ...initial, currentRun, credentials, send: options.send }), initial.modelId);
  try {
    currentRun();
    const environment: NodeJS.ProcessEnv = {
      HOME: '/mnt/crew', KIROCREW_HOME: '/mnt/crew',
      PATH: '/opt/adp/crew/current/clients/node_modules/.bin:/opt/adp/crew/current/venv/bin:/usr/local/bin:/usr/bin:/bin',
      CLAUDE_AGENT_ACP_BIN: '/opt/adp/crew/current/clients/node_modules/.bin/claude-agent-acp',
      CLAUDE_CODE_EXECUTABLE: '/opt/adp/crew/current/clients/node_modules/.bin/claude',
      ANTHROPIC_BASE_URL: adapter.baseUrl, ANTHROPIC_API_KEY: adapter.secret, ANTHROPIC_MODEL: initial.modelId,
      CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: '1', DISABLE_TELEMETRY: '1',
    };
    const args = ['gateway', '--no-open', '--no-tunnel', '--no-crons', '--port', '5476'];
    const child = options.launch?.(environment, args) ?? spawn('/opt/adp/crew/current/venv/bin/kirocrew',
      args,
      { cwd: '/mnt/crew', env: environment, stdio: 'ignore' });
    let closed = false;
    return { child, adapter, close: async () => {
      if (closed) return;
      closed = true;
      child.kill('SIGTERM');
      await adapter.close();
    } };
  } catch (error) {
    await adapter.close();
    throw error;
  }
}

if (require.main === module) {
  startCrewHostModel().then(({ child, close }) => {
    child.on('exit', () => { close().finally(() => { process.exitCode = 1; }); });
    child.on('error', () => { close().finally(() => { process.exitCode = 1; }); });
    process.on('SIGTERM', () => { close().finally(() => { process.exitCode = 0; }); });
  }).catch(() => { process.exitCode = 1; });
}
