import { query } from '@anthropic-ai/claude-agent-sdk';
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { operationsStoryTools } from './operations-story-tools';
import { spawnSdkWithoutAppKey } from './github-runtime-auth';

export function storyPrompt(context: { title: string; workflows: string[]; issue: number }): string {
  if (typeof context.title !== 'string' || context.title.length > 300 ||
      !Array.isArray(context.workflows) || context.workflows.length > 20 ||
      context.workflows.some(value => typeof value !== 'string' || !/^[A-Za-z0-9_.-]+\.ya?ml$/.test(value))) {
    throw new Error('Invalid operations story context');
  }
  const instructions = readFileSync(join(process.env.ADP_RULES_DIR || '/app/codex-harness/rules', 'personas', 'operations-story.md'), 'utf8');
  return `${instructions}\n\nAssigned story: ${context.title} (#${context.issue}). Allowed workflows: ${context.workflows.join(', ') || 'none'}. Use the repair and Actions tools to fix, test, merge and retry until runtime verification passes. Return a short report of observed runs and remaining unverified evidence.`;
}

export async function main(): Promise<void> {
  if (process.env.ADP_ENGINE_OPERATIONS_STORY !== 'true' || process.env.AGENT_TYPE !== 'operations') {
    throw new Error('Operations story worker not admitted');
  }
  const context = JSON.parse(process.env.ADP_OPERATIONS_STORY_CONTEXT || '{}');
  const prompt = storyPrompt({ ...context, issue: Number(process.env.ISSUE_NUMBER) });
  const tools = operationsStoryTools();
  let report = '';
  for await (const message of query({ prompt, options: {
    model: process.env.ANTHROPIC_MODEL,
    cwd: process.env.WORK_DIR,
    tools: [],
    allowedTools: tools.allowedTools,
    mcpServers: tools.mcpServers,
    spawnClaudeCodeProcess: spawnSdkWithoutAppKey,
    permissionMode: 'bypassPermissions',
    maxTurns: 20,
    settingSources: [],
  } })) {
    if (message.type === 'result') {
      if (message.subtype !== 'success') throw new Error('Operations story did not complete');
      report = message.result;
    }
  }
  if (!report || Buffer.byteLength(report) > 12000) throw new Error('Operations report missing or too large');
  if (!process.env.ADP_OPERATIONS_REPORT_FILE) throw new Error('Operations report destination missing');
  writeFileSync(process.env.ADP_OPERATIONS_REPORT_FILE, JSON.stringify({ report }), { mode: 0o600 });
}

if (require.main === module) main().catch(() => {
  console.error('Operations story did not complete with verified tools and a bounded report.');
  process.exitCode = 1;
});
