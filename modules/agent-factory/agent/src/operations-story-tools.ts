import { createSdkMcpServer, tool } from '@anthropic-ai/claude-agent-sdk';
import { execFile } from 'node:child_process';
import { z } from 'zod';

const name = 'pipeline-actions';
const workflow = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml$/);
const run_id = z.number().int().positive();

export const operationsStoryToolNames = ['actions_runs', 'actions_run', 'actions_logs', 'actions_dispatch', 'actions_rerun'] as const;

export async function invokeOperationsStoryTool(operation: typeof operationsStoryToolNames[number], args: object): Promise<string> {
  const payload = JSON.stringify(args);
  if (Buffer.byteLength(payload) > 8192) throw new Error('Actions request exceeds limit');
  return new Promise((resolve, reject) => {
    const child = execFile('python3', ['-m', 'lib.actions_broker', operation], { timeout: 45000, maxBuffer: 256 * 1024 }, (error, stdout) => {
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
    tool('actions_runs', 'List bounded workflow runs in the assigned repository.', { page: z.number().int().min(1).max(5).optional() }, args => call('actions_runs', args)),
    tool('actions_run', 'Read one workflow run.', { run_id }, args => call('actions_run', args)),
    tool('actions_logs', 'Read the masked, bounded log tail for a run.', { run_id }, args => call('actions_logs', args)),
    tool('actions_dispatch', 'Dispatch an allow-listed workflow without human approval inputs.', { workflow, inputs: z.record(z.string(), z.string()).optional() }, args => call('actions_dispatch', args)),
    tool('actions_rerun', 'Rerun an eligible failed correlated workflow run.', { run_id }, args => call('actions_rerun', args)),
  ] });
  return { allowedTools: operationsStoryToolNames.map(operation => `mcp__${name}__${operation}`), mcpServers: { [name]: server } };
}
