jest.mock('@anthropic-ai/claude-agent-sdk', () => ({
  query: jest.fn(), createSdkMcpServer: jest.fn(({ tools }) => ({ tools })),
  tool: jest.fn((name) => ({ name })),
}));

import { query } from '@anthropic-ai/claude-agent-sdk';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { main, storyPrompt } from './operations-story-entry';
import { operationsStoryTools, invokeOperationsStoryTool } from './operations-story-tools';
import { sanitizedSdkEnv } from './github-runtime-auth';

it('disables all SDK built-ins and exposes brokered Actions and repair tools in the actual query', async () => {
  const previousEnv = process.env;
  const directory = mkdtempSync(join(tmpdir(), 'operations-story-'));
  const reportPath = join(directory, 'report.json');
  const mockQuery = query as jest.Mock;
  mockQuery.mockImplementation(async function* () {
    yield { type: 'result', subtype: 'success', result: 'Runtime evidence remains unverified.' };
  });
  process.env = {
    ...previousEnv,
    ADP_ENGINE_OPERATIONS_STORY: 'true',
    AGENT_TYPE: 'operations',
    ADP_RULES_DIR: join(__dirname, '..', '..', 'rules'),
    ADP_OPERATIONS_STORY_CONTEXT: JSON.stringify({ title: 'Run the approved wave', workflows: ['deploy.yml'] }),
    ISSUE_NUMBER: '12',
    ADP_OPERATIONS_REPORT_FILE: reportPath,
    WORK_DIR: directory,
  };
  try {
    await main();
    expect(mockQuery).toHaveBeenCalledTimes(1);
    const { options } = mockQuery.mock.calls[0][0];
    expect(options.tools).toEqual([]);
    expect(options.allowedTools).toEqual([
      'mcp__pipeline-actions__actions_runs', 'mcp__pipeline-actions__actions_run',
      'mcp__pipeline-actions__actions_logs', 'mcp__pipeline-actions__actions_dispatch',
      'mcp__pipeline-actions__actions_rerun',
      ...['repair_tasks', 'repair_progress', 'repair_files', 'repair_read', 'repair_write', 'repair_publish', 'repair_status', 'repair_merge'].map(name => `mcp__pipeline-actions__${name}`),
    ]);
    expect(Object.keys(options.mcpServers)).toEqual(['pipeline-actions']);
    expect(options.mcpServers['pipeline-actions'].tools.map((tool: { name: string }) => tool.name)).toEqual([
      'repair_tasks', 'repair_progress', 'repair_files', 'repair_read', 'repair_write', 'repair_publish', 'repair_status', 'repair_merge',
      'actions_runs', 'actions_run', 'actions_logs', 'actions_dispatch', 'actions_rerun',
    ]);
    expect(options.settingSources).toEqual([]);
    expect(JSON.parse(readFileSync(reportPath, 'utf8'))).toEqual({ report: 'Runtime evidence remains unverified.' });
  } finally {
    process.env = previousEnv;
    mockQuery.mockReset();
    rmSync(directory, { recursive: true, force: true });
  }
});

it('projects the dedicated no-AWS operations story instructions and repair tools', () => {
  process.env.ADP_RULES_DIR = join(__dirname, '..', '..', 'rules');
  try {
    const prompt = storyPrompt({ title: 'Run the approved wave', issue: 12, workflows: ['deploy.yml'] });
    expect(prompt).toContain('never raw AWS or GitHub credentials');
    expect(prompt).toContain('deploy.yml');
    expect(operationsStoryTools().allowedTools).toEqual([
      'mcp__pipeline-actions__actions_runs', 'mcp__pipeline-actions__actions_run',
      'mcp__pipeline-actions__actions_logs', 'mcp__pipeline-actions__actions_dispatch',
      'mcp__pipeline-actions__actions_rerun',
      ...['repair_tasks', 'repair_progress', 'repair_files', 'repair_read', 'repair_write', 'repair_publish', 'repair_status', 'repair_merge'].map(name => `mcp__pipeline-actions__${name}`),
    ]);
    expect(() => storyPrompt({ title: 'Unsafe', issue: 12, workflows: ['../unsafe.yml'] })).toThrow('Invalid operations story context');
  } finally { delete process.env.ADP_RULES_DIR; }
});

it('refuses oversized broker requests before invoking the subprocess', async () => {
  await expect(invokeOperationsStoryTool('actions_dispatch', { workflow: 'deploy.yml', inputs: { data: 'x'.repeat(8192) } }))
    .rejects.toThrow('Actions request exceeds limit');
});

it('removes all customer AWS credentials and role selectors from the SDK subprocess', () => {
  const sandbox = sanitizedSdkEnv({ ADP_ENGINE_OPERATIONS_STORY: 'true', AWS_ACCESS_KEY_ID: 'test',
    AWS_SECRET_ACCESS_KEY: 'test', AWS_SESSION_TOKEN: 'test', AWS_ROLE_ARN: 'role',
    AWS_WEB_IDENTITY_TOKEN_FILE: '/tmp/token', AWS_PROFILE: 'customer', GH_APP_PRIVATE_KEY: 'test',
    ADP_WORKER_IRSA_ROLE_ARN: 'transport-role', ADP_WORKER_IRSA_TOKEN_FILE: '/tmp/transport' });
  expect(Object.keys(sandbox).filter(key => key.startsWith('AWS_') || key === 'GH_APP_PRIVATE_KEY')).toEqual([]);
  expect(sandbox.ADP_WORKER_IRSA_ROLE_ARN).toBe('transport-role');
});
