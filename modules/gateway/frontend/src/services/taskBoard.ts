import { getAccessToken } from './auth';
import { deploymentSetting } from '@/config/runtime';

export type TaskBoardStatus = 'pending' | 'in_progress' | 'validating' | 'done' | 'blocked';
export interface TaskBoardReference { artifact_id: string; content_sha256: string; pointer?: string }
export interface TaskBoardItem {
  id: string; title: string; description: string; dependencies: string[];
  input_refs: TaskBoardReference[]; acceptance_criteria: string[];
  status: TaskBoardStatus; activity: string; evidence_refs: TaskBoardReference[]; updated_at: string;
}
export interface TaskBoardSnapshot {
  schema_version: '1.0'; artifact_id: string; content_sha256: string; revision: number;
  title: string; acceptance_criteria: string[]; items: TaskBoardItem[];
}
const statuses = new Set(['pending', 'in_progress', 'validating', 'done', 'blocked']);
const record = (value: unknown): value is Record<string, unknown> => Boolean(value && typeof value === 'object' && !Array.isArray(value));
const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === 'string');
function references(value: unknown): value is TaskBoardReference[] {
  return Array.isArray(value) && value.every(item => record(item) && typeof item.artifact_id === 'string'
    && typeof item.content_sha256 === 'string' && /^[a-f0-9]{64}$/.test(item.content_sha256)
    && (item.pointer === undefined || typeof item.pointer === 'string'));
}
export function parseTaskBoardItem(value: unknown): TaskBoardItem {
  if (!record(value) || typeof value.id !== 'string' || !value.id || typeof value.title !== 'string'
    || typeof value.description !== 'string' || !strings(value.dependencies) || !references(value.input_refs)
    || !strings(value.acceptance_criteria) || typeof value.status !== 'string' || !statuses.has(value.status) || typeof value.activity !== 'string'
    || !references(value.evidence_refs) || typeof value.updated_at !== 'string') throw new Error('Task board item is unavailable.');
  return value as unknown as TaskBoardItem;
}
export function parseTaskBoard(value: unknown): TaskBoardSnapshot {
  if (!record(value) || value.schema_version !== '1.0' || typeof value.artifact_id !== 'string'
    || typeof value.content_sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(value.content_sha256) || !Number.isSafeInteger(value.revision)
    || Number(value.revision) < 1 || typeof value.title !== 'string' || !strings(value.acceptance_criteria)
    || !Array.isArray(value.items) || value.items.length < 1 || value.items.length > 32) throw new Error('Task board is unavailable.');
  const items = value.items.map(parseTaskBoardItem);
  const ids = new Set(items.map(item => item.id));
  if (ids.size !== items.length || items.some(item => item.dependencies.some(id => id === item.id || !ids.has(id)))) {
    throw new Error('Task board dependencies are unavailable.');
  }
  return { ...value, items } as unknown as TaskBoardSnapshot;
}

/** Replayed events must never replace a newer snapshot or rewrite the starting plan. */
export function applyTaskBoardUpdate(board: TaskBoardSnapshot | null, data: Record<string, unknown>): TaskBoardSnapshot {
  if (!board || !Number.isSafeInteger(data.board_revision)) throw new Error('Task board needs refreshing.');
  const revision = Number(data.board_revision);
  if (revision <= board.revision) return board;
  if (revision !== board.revision + 1) throw new Error('Task board needs refreshing.');
  if (!Array.isArray(data.board_items) || data.board_items.length < 1 || data.board_items.length > 32) {
    throw new Error('Task board updates are unavailable.');
  }
  const updates = data.board_items.map(parseTaskBoardItem);
  const updatedItems = new Map(updates.map(item => [item.id, item]));
  if (updatedItems.size !== updates.length) throw new Error('Task board updates repeat a work item.');
  const immutable = (item: TaskBoardItem) => JSON.stringify([item.id, item.title, item.description,
    item.dependencies, item.input_refs.map(ref => [ref.artifact_id, ref.content_sha256, ref.pointer ?? '']), item.acceptance_criteria]);
  for (const updated of updates) {
    const original = board.items.find(item => item.id === updated.id);
    if (!original || immutable(original) !== immutable(updated)) throw new Error('Task board plan changed unexpectedly.');
  }
  return { ...board, revision, items: board.items.map(item => updatedItems.get(item.id) ?? item) };
}

/** Download evidence through the existing owner-authorized Task artifact route. */
export async function readTaskBoardEvidence(taskId: string, reference: TaskBoardReference, signal: AbortSignal): Promise<Blob> {
  if (!/^tsk_[0-9a-f-]{36}$/.test(taskId) || !/^[A-Za-z0-9_-]+$/.test(reference.artifact_id)
    || !/^[a-f0-9]{64}$/.test(reference.content_sha256)) throw new Error('Evidence reference is invalid.');
  const token = getAccessToken();
  if (!token) throw new Error('Evidence access is unavailable.');
  // Browser-only fetch of the deployment API with encoded, owner-bound identifiers.
  // nosemgrep: tmp.gitlab.nodejs_scan.javascript-ssrf-rule-node_ssrf
  const response = await fetch(`${deploymentSetting('VITE_API_URL') || '/api'}/v1/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(reference.artifact_id)}`,
    { headers: { Authorization: `Bearer ${token}` }, redirect: 'error', cache: 'no-store', signal });
  if (!response.ok || response.headers.get('X-Adp-Content-Sha256') !== reference.content_sha256 || !response.body) {
    throw new Error('Evidence could not be verified.');
  }
  const reader = response.body.getReader();
  const parts: Uint8Array[] = [];
  let length = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      length += value.byteLength;
      if (length > 8 * 1024 * 1024) throw new Error('Evidence exceeds the download limit.');
      parts.push(value);
    }
  } finally { await reader.cancel().catch(() => undefined); reader.releaseLock(); }
  const bytes = new Uint8Array(length);
  let offset = 0;
  for (const part of parts) { bytes.set(part, offset); offset += part.byteLength; }
  const hash = await crypto.subtle.digest('SHA-256', bytes);
  const digest = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
  if (digest !== reference.content_sha256) throw new Error('Evidence content changed.');
  signal.throwIfAborted();
  // Never render artifact-supplied HTML or navigate to an artifact-supplied URL.
  return new Blob([bytes], { type: 'application/octet-stream' });
}
