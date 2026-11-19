import { getAccessToken } from './auth';
import { deploymentSetting } from '@/config/runtime';
import type { TaskBoardReference } from './taskBoard';

export interface TaskValidationResult {
  call_id: string; check: string; commit: string; status: 'passed' | 'failed';
  reason: string; exit_code: number | null; completed_at: string; evidence: TaskBoardReference;
}
export interface TaskValidationSnapshot {
  task_id: string; invocation_id: string; generation: number; runtime_attempt_id: string | null;
  task_version: number; observed_sequence: number; status: 'available' | 'unavailable'; items: TaskValidationResult[]; omitted_count: number;
}
const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/;
const object = (value: unknown): value is Record<string, unknown> => Boolean(value && typeof value === 'object' && !Array.isArray(value));
const keys = (value: Record<string, unknown>, expected: string[]) => Object.keys(value).length === expected.length && expected.every(key => key in value);
export function parseTaskValidation(value: unknown, taskId: string): TaskValidationSnapshot {
  if (!object(value) || !keys(value, ['task_id', 'invocation_id', 'generation', 'runtime_attempt_id', 'observed_sequence', 'task_version', 'status', 'items', 'omitted_count'])
    || value.task_id !== taskId || typeof value.invocation_id !== 'string' || !uuid.test(value.invocation_id)
    || !Number.isSafeInteger(value.generation) || Number(value.generation) < 1
    || (value.runtime_attempt_id !== null && (typeof value.runtime_attempt_id !== 'string' || !uuid.test(value.runtime_attempt_id)))
    || !Number.isSafeInteger(value.task_version) || Number(value.task_version) < 1
    || !Number.isSafeInteger(value.observed_sequence) || Number(value.observed_sequence) < 0
    || (value.status !== 'available' && value.status !== 'unavailable') || !Array.isArray(value.items) || value.items.length > 32
    || !Number.isSafeInteger(value.omitted_count) || Number(value.omitted_count) < 0 || Number(value.omitted_count) > 128
    || (value.status === 'unavailable' && (value.items.length !== 0 || value.omitted_count !== 0))
    || (value.runtime_attempt_id === null && value.items.length !== 0)) throw new Error('Validation results unavailable.');
  const ids = new Set<string>();
  for (const item of value.items) {
    if (!object(item) || !keys(item, ['call_id', 'check', 'commit', 'status', 'reason', 'exit_code', 'completed_at', 'evidence'])
      || typeof item.call_id !== 'string' || !item.call_id || item.call_id.length > 200 || ids.has(item.call_id)
      || typeof item.check !== 'string' || !/^[a-z][a-z0-9_-]{0,63}$/.test(item.check)
      || typeof item.commit !== 'string' || !/^[a-f0-9]{40}([a-f0-9]{24})?$/.test(item.commit)
      || (item.status !== 'passed' && item.status !== 'failed') || typeof item.reason !== 'string' || !item.reason || item.reason.length > 128
      || !(Number.isSafeInteger(item.exit_code) && Number(item.exit_code) >= -2147483648 && Number(item.exit_code) <= 2147483647
        || item.exit_code === null && item.status === 'failed' && ['timeout', 'cancelled', 'output_limit'].includes(item.reason))
      || (item.status === 'passed' && (item.exit_code !== 0 || item.reason !== 'completed'))
      || typeof item.completed_at !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(item.completed_at)
      || !object(item.evidence) || !keys(item.evidence, ['artifact_id', 'content_sha256'])
      || typeof item.evidence.artifact_id !== 'string' || !item.evidence.artifact_id.startsWith('art_') || !uuid.test(item.evidence.artifact_id.slice(4))
      || typeof item.evidence.content_sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(item.evidence.content_sha256)) throw new Error('Validation receipt unavailable.');
    ids.add(item.call_id);
  }
  return value as unknown as TaskValidationSnapshot;
}

export function sameValidationAttempt(left: TaskValidationSnapshot, right: TaskValidationSnapshot) {
  return left.task_id === right.task_id && left.invocation_id === right.invocation_id && left.generation === right.generation
    && left.runtime_attempt_id === right.runtime_attempt_id;
}

/** Existing owner-authorized GET; no new endpoint, task execution or artifact inference. */
export async function readTaskValidation(taskId: string, signal: AbortSignal): Promise<TaskValidationSnapshot | null> {
  if (!taskId.startsWith('tsk_') || !uuid.test(taskId.slice(4))) throw new Error('Invalid Task.');
  const token = getAccessToken();
  if (!token) throw new Error('Task access unavailable.');
  // Browser-only GET of the configured deployment API with a bound Task ID.
  // nosemgrep: tmp.gitlab.nodejs_scan.javascript-ssrf-rule-node_ssrf
  const response = await fetch(`${deploymentSetting('VITE_API_URL') || '/api'}/v1/tasks/${encodeURIComponent(taskId)}`,
    { headers: { Authorization: `Bearer ${token}` }, signal, cache: 'no-store', redirect: 'error' });
  if (!response.ok || !response.body) throw new Error('Validation results unavailable.');
  const reader = response.body.getReader(), decoder = new TextDecoder('utf-8', { fatal: true });
  let text = '', length = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      length += value.byteLength;
      if (length > 1048576) throw new Error('Task snapshot exceeds read bound.');
      text += decoder.decode(value, { stream: true });
    }
    text += decoder.decode();
  } finally { await reader.cancel().catch(() => undefined); reader.releaseLock(); }
  signal.throwIfAborted();
  const snapshot = JSON.parse(text);
  if (snapshot.task_id !== taskId || snapshot.schema_version !== '1.0') throw new Error('Task identity differs.');
  if (snapshot.validation_results === undefined) return null;
  const projection = parseTaskValidation(snapshot.validation_results, taskId);
  if (['invocation_id', 'generation', 'runtime_attempt_id'].some(key => snapshot[key] !== projection[key as keyof TaskValidationSnapshot])) {
    throw new Error('Validation attempt differs.');
  }
  return projection;
}
