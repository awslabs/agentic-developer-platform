type Document = Record<string, unknown>;
const record = (value: unknown): value is Document => value !== null && typeof value === 'object' && !Array.isArray(value);
const executionId = (value: unknown): value is string => typeof value === 'string' && /^[a-zA-Z0-9_.-]{1,128}$/.test(value);

/** Match the retained ListExecutions(taskId) proof when AWS omits Task.executionId.
 * Mirrors the backend task_execution.review_execution contract. Never select
 * the first/latest execution, or rewrite the original provider task evidence.
 */
export function reviewExecution(task: Document, lookup?: unknown): string | undefined {
  if (typeof task.taskId !== 'string' || !task.taskId || typeof task.agentSpaceId !== 'string' || !task.agentSpaceId) return undefined;
  const execution = task.executionId;
  if (execution !== undefined && execution !== null && execution !== '') {
    return executionId(execution) && (lookup === undefined || lookup === null) ? execution : undefined;
  }
  if (!record(lookup) || Object.keys(lookup).length !== 3
    || !['agent_space_id', 'task_id', 'pages'].every(key => Object.prototype.hasOwnProperty.call(lookup, key))
    || lookup.agent_space_id !== task.agentSpaceId || lookup.task_id !== task.taskId
    || !Array.isArray(lookup.pages) || lookup.pages.length < 1 || lookup.pages.length > 20) return undefined;
  const rows: unknown[] = [];
  const seen = new Set<string>();
  for (const [index, page] of lookup.pages.entries()) {
    if (!record(page) || !Array.isArray(page.executions) || page.executions.length > 100) return undefined;
    rows.push(...page.executions);
    const token = page.nextToken;
    if (token !== undefined && token !== null && (typeof token !== 'string' || token.length < 1 || token.length > 2048)) return undefined;
    if (index === lookup.pages.length - 1) {
      if (token) return undefined;
    } else if (typeof token !== 'string' || seen.has(token)) return undefined;
    if (typeof token === 'string') seen.add(token);
  }
  if (rows.length !== 1) return undefined;
  const row = rows[0];
  if (!record(row) || row.agentSpaceId !== task.agentSpaceId
    || ('agentSubTask' in row && typeof row.agentSubTask !== 'string')
    || ('parentExecutionId' in row && (typeof row.parentExecutionId !== 'string' || row.parentExecutionId !== ''))
    || !executionId(row.executionId)) return undefined;
  return row.executionId;
}
