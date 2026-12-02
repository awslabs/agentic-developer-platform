import type { Options } from '@anthropic-ai/claude-agent-sdk';

/** This issue worker ends at the SDK result; it cannot deliver later wakeups. */
export function superplaneForegroundOptions(
  agentType: string,
  env: NodeJS.ProcessEnv = process.env,
): Pick<Options, 'env' | 'disallowedTools'> {
  if (agentType !== 'superplane-operator') return {};
  return {
    env: {
      ...env,
      CLAUDE_CODE_DISABLE_BACKGROUND_TASKS: '1',
      CLAUDE_CODE_DISABLE_CRON: '1',
      // Use the existing ClaudeProgress/TodoWrite checklist, as operations does.
      CLAUDE_CODE_ENABLE_TASKS: 'false',
      CLAUDE_CODE_ENABLE_TODO_TOOLS: 'true',
    },
    disallowedTools: ['ScheduleWakeup', 'CronCreate', 'Monitor'],
  };
}
