import { describe, expect, it } from 'vitest';
import { reviewExecution } from '@/services/devopsTaskExecution';

const task = { taskId: 'task', agentSpaceId: 'space' };
const execution = { agentSpaceId: 'space', executionId: 'execution', agentSubTask: 'ReleaseReview' };
const lookup = () => ({ agent_space_id: 'space', task_id: 'task', pages: [{ executions: [execution] }] });

describe('retained native review execution identity', () => {
  it('uses the explicit provider execution without adding a fallback or modifying its task', () => {
    const original = Object.freeze({ ...task, executionId: 'execution' });
    expect(reviewExecution(original)).toBe('execution');
    expect(reviewExecution(original, lookup())).toBeUndefined();
    expect(reviewExecution({ ...task, executionId: 'foreign/path' })).toBeUndefined();
  });

  it('accepts one exact root across complete pages while preserving the missing native executionId', () => {
    const original = Object.freeze({ ...task });
    const proof = { ...lookup(), pages: [{ executions: [], nextToken: 'next-page' }, { executions: [execution] }] };
    expect(reviewExecution(original, proof)).toBe('execution');
    expect(original).not.toHaveProperty('executionId');
    expect(reviewExecution(original, { ...lookup(), pages: [{ executions: [{ agentSpaceId: 'space', executionId: 'execution' }] }] })).toBe('execution');
  });

  it.each([
    { ...lookup(), task_id: 'another-task' },
    { ...lookup(), agent_space_id: 'another-space' },
    { ...lookup(), invented_proof: true },
    { ...lookup(), pages: [] },
    { ...lookup(), pages: [{ executions: [] }] },
    { ...lookup(), pages: [{ executions: [execution, { ...execution, executionId: 'second' }] }] },
    { ...lookup(), pages: [{ executions: [{ ...execution, agentSpaceId: 'another-space' }] }] },
    { ...lookup(), pages: [{ executions: [{ ...execution, parentExecutionId: 'parent' }] }] },
    { ...lookup(), pages: [{ executions: [{ ...execution, parentExecutionId: false }] }] },
    { ...lookup(), pages: [{ executions: [{ ...execution, agentSubTask: false }] }] },
    { ...lookup(), pages: [{ executions: [{ ...execution, executionId: '../other' }] }] },
    { ...lookup(), pages: [{ executions: [execution], nextToken: 'unfinished' }] },
    { ...lookup(), pages: [{ executions: [] }, { executions: [execution] }] },
    { ...lookup(), pages: [{ executions: [], nextToken: 'again' }, { executions: [], nextToken: 'again' }, { executions: [execution] }] },
    { ...lookup(), pages: [{ executions: [], nextToken: '' }, { executions: [execution] }] },
    { ...lookup(), pages: Array.from({ length: 21 }, () => ({ executions: [] })) },
    { ...lookup(), pages: [{ executions: Array.from({ length: 101 }, () => execution) }] },
  ])('rejects ambiguous, foreign, child, malformed or incomplete lookup evidence %#', proof => {
    expect(reviewExecution(task, proof)).toBeUndefined();
  });

  it('requires the task and Agent Space even when their absence matches malformed lookup fields', () => {
    expect(reviewExecution({}, { task_id: undefined, agent_space_id: undefined,
      pages: [{ executions: [{ executionId: 'execution' }] }] })).toBeUndefined();
  });
});
