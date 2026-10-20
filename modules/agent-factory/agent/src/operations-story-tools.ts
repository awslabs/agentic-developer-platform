import { createSdkMcpServer, tool } from '@anthropic-ai/claude-agent-sdk';
import { execFile } from 'node:child_process';
import { z } from 'zod';

const name = 'pipeline-actions';
const workflow = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml$/);
const run_id = z.number().int().positive();

export const operationsStoryToolNames = ['actions_runs', 'actions_run', 'actions_wait', 'actions_logs', 'actions_dispatch', 'actions_rerun', 'repair_tasks', 'repair_progress', 'repair_files', 'repair_read', 'repair_write', 'repair_publish', 'repair_status', 'repair_merge'] as const;

export async function invokeOperationsStoryTool(operation: typeof operationsStoryToolNames[number], args: object): Promise<string> {
  if (operation === 'actions_wait') {
    const parsed = z.object({ run_id, seconds: z.number().int().min(1).max(30).default(30) }).strict().parse(args);
    await new Promise(resolve => setTimeout(resolve, parsed.seconds * 1000));
    // Waiting conveys no authority. Re-enter the ordinary mediated read after
    // the delay so revocation, source changes and current evidence are checked.
    return invokeOperationsStoryTool('actions_run', { run_id: parsed.run_id });
  }
  const payload = JSON.stringify(args);
  if (Buffer.byteLength(payload) > (operation.startsWith('repair_') ? 65536 : 8192)) throw new Error('Actions request exceeds limit');
  return new Promise((resolve, reject) => {
    const child = execFile('python3', ['-m', operation.startsWith('repair_') ? 'lib.operations_repair' : 'lib.actions_broker', operation], { timeout: 45000, maxBuffer: 256 * 1024 }, (error, stdout) => {
      if (error) reject(new Error('Gateway Actions operation refused or unavailable'));
      else resolve(stdout);
    });
    child.stdin?.end(payload);
  });
}

export function operationsStoryTools() {
  const call = async (operation: typeof operationsStoryToolNames[number], args: object) => {
    const text = await invokeOperationsStoryTool(operation, args);
    return { content: [{ type: 'text' as const, text }] };
  };
  const server = createSdkMcpServer({ name, version: '1.0.0', tools: [
    tool('repair_tasks', 'Read durable task progress, PRs and deployment receipts before resuming work.', {}, args => call('repair_tasks', args)),
    tool('repair_progress', 'Record the current diagnosis or repair stage; this is not runtime proof.', { cycle: z.number().int().min(1).max(1000).optional(), stage: z.enum(['diagnose', 'repair', 'test', 'publish', 'deploy', 'verify']), state: z.enum(['in_progress', 'done', 'blocked']), diagnosis_code: z.string().regex(/^[A-Za-z0-9_.-]{1,64}$/).optional() }, args => call('repair_progress', args)),
    tool('repair_files', 'List current repair workspace files.', { prefix: z.string().optional(), offset: z.number().int().min(0).optional(), limit: z.number().int().min(1).max(100).optional() }, args => call('repair_files', args)),
    tool('repair_read', 'Read a repair file and its digest.', { path: z.string().min(1) }, args => call('repair_read', args)),
    tool('repair_write', 'Write a focused repair with its expected file digest.', { path: z.string().min(1), content: z.string().max(32768), expected_sha256: z.string().regex(/^[a-f0-9]{64}$/).nullable() }, args => call('repair_write', args)),
    tool('repair_publish', 'Publish a repair PR; existing CI runs tests.', { title: z.string().min(1).max(240), body: z.string().min(1).max(12000) }, args => call('repair_publish', args)),
    tool('repair_status', 'Read repair PR checks and merge readiness.', { pull_number: run_id }, args => call('repair_status', args)),
    tool('repair_merge', 'Merge an exact repair head after checks pass, then continue deployment verification.', { pull_number: run_id, expected_head: z.string().regex(/^[a-f0-9]{40}$/) }, args => call('repair_merge', args)),
    tool('actions_runs', 'List bounded workflow runs in the assigned repository.', { page: z.number().int().min(1).max(5).optional() }, args => call('actions_runs', args)),
    tool('actions_run', 'Read one workflow run.', { run_id }, args => call('actions_run', args)),
    tool('actions_wait', 'Wait before observing a pending deployment through the gateway. Use this while a run is queued or in progress instead of repeatedly polling immediate reads.', { run_id, seconds: z.number().int().min(1).max(30).optional() }, args => call('actions_wait', args)),
    tool('actions_logs', 'Read the masked, bounded log tail for a run.', { run_id }, args => call('actions_logs', args)),
    tool('actions_dispatch', 'Dispatch an allow-listed workflow. The gateway binds the engine correlation, source and definition revisions itself; no inputs are accepted and the workflow defaults apply.', { workflow }, args => call('actions_dispatch', args)),
    tool('actions_rerun', 'Rerun an eligible failed correlated workflow run.', { run_id }, args => call('actions_rerun', args)),
  ] });
  return { allowedTools: operationsStoryToolNames.map(operation => `mcp__${name}__${operation}`), mcpServers: { [name]: server } };
}
