import { afterEach, expect, it, vi } from 'vitest';
import { webcrypto } from 'node:crypto';
import { applyTaskBoardUpdate, parseTaskBoard, readTaskBoardEvidence } from '@/services/taskBoard';
import { taskBoard } from '../fixtures/taskBoard';
vi.mock('@/services/auth', () => ({ getAccessToken: () => 'test-token' }));
afterEach(() => vi.unstubAllGlobals());

it('uses current snapshot progress while ignoring older replayed updates', () => {
  const board = { ...taskBoard, revision: 3 };
  expect(applyTaskBoardUpdate(board, { board_revision: 2, board_items: [{ ...board.items[0], status: 'done' }] })).toBe(board);
  const updated = applyTaskBoardUpdate(board, { board_revision: 4, board_items: [{ ...board.items[0], status: 'validating', activity: 'Checking behavior' }] });
  expect(updated.items[0]).toMatchObject({ status: 'validating', activity: 'Checking behavior' });
  expect(updated.items[1]).toBe(board.items[1]);
});

it.each(['gap', 'unknown_item', 'changed_scope', 'unknown_status'])('rejects %s instead of inventing card progress', fault => {
  const item = { ...taskBoard.items[0] };
  if (fault === 'unknown_item') item.id = 'foreign-item';
  if (fault === 'changed_scope') item.acceptance_criteria = [];
  const data = { board_revision: fault === 'gap' ? 3 : 2,
    board_items: [{ ...item, status: fault === 'unknown_status' ? 'fixed' : 'done' }] };
  expect(() => applyTaskBoardUpdate(taskBoard, data)).toThrow();
});

it('applies a batch atomically at one board revision and rejects duplicate or rewritten items', () => {
  const items = taskBoard.items.map(item => ({ ...item, status: 'done' as const }));
  const updated = applyTaskBoardUpdate(taskBoard, { board_revision: 2, board_items: items });
  expect(updated.revision).toBe(2);
  expect(updated.items.map(item => item.status)).toEqual(['done', 'done']);
  expect(taskBoard.items.map(item => item.status)).toEqual(['pending', 'pending']);
  expect(() => applyTaskBoardUpdate(taskBoard, { board_revision: 2, board_items: [items[0], items[0]] })).toThrow();
  expect(() => applyTaskBoardUpdate(taskBoard, { board_revision: 2,
    board_items: [items[0], { ...items[1], description: 'Changed the starting plan' }] })).toThrow();
  expect(taskBoard.items.map(item => item.status)).toEqual(['pending', 'pending']);
});

it('compares reference identity independently of JSON property order and rejects non-string statuses', () => {
  const original = taskBoard.items[0];
  const input = original.input_refs[0];
  const item = { ...original, input_refs: [{ pointer: input.pointer, content_sha256: input.content_sha256, artifact_id: input.artifact_id }] };
  expect(applyTaskBoardUpdate(taskBoard, { board_revision: 2, board_items: [item] }).revision).toBe(2);
  expect(() => applyTaskBoardUpdate(taskBoard, { board_revision: 2, board_items: [{ ...item, status: ['done'] }] })).toThrow();
});

it.each(['duplicate', 'foreign_dependency', 'unknown_schema'])('rejects a %s board snapshot', fault => {
  const board = structuredClone(taskBoard);
  if (fault === 'duplicate') board.items.push(board.items[0]);
  if (fault === 'foreign_dependency') board.items[0].dependencies = ['foreign'];
  expect(() => parseTaskBoard({ ...board, schema_version: fault === 'unknown_schema' ? '2.0' : board.schema_version })).toThrow();
});

it('downloads exact evidence bytes through authenticated Task authorization and verifies their digest', async () => {
  vi.stubGlobal('crypto', webcrypto);
  const bytes = new TextEncoder().encode('validation evidence');
  const digest = Array.from(new Uint8Array(await webcrypto.subtle.digest('SHA-256', bytes)), byte => byte.toString(16).padStart(2, '0')).join('');
  const fetch = vi.fn().mockResolvedValue(new Response(bytes, { headers: { 'X-Adp-Content-Sha256': digest } }));
  vi.stubGlobal('fetch', fetch);
  const task = 'tsk_12345678-1234-4123-8123-123456789abc';
  const blob = await readTaskBoardEvidence(task, { artifact_id: 'art_evidence', content_sha256: digest }, new AbortController().signal);
  expect(fetch.mock.calls[0][0]).toContain(`/v1/tasks/${task}/artifacts/art_evidence`);
  expect(fetch.mock.calls[0][1]).toMatchObject({ redirect: 'error', headers: { Authorization: 'Bearer test-token' } });
  expect(blob.size).toBe(bytes.length);
  expect(blob.type).toBe('application/octet-stream');
});

it.each(['denied', 'header_changed', 'content_changed'])('refuses %s evidence', async fault => {
  vi.stubGlobal('crypto', webcrypto);
  const digest = 'a'.repeat(64);
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('changed', { status: fault === 'denied' ? 403 : 200,
    headers: { 'X-Adp-Content-Sha256': fault === 'header_changed' ? 'b'.repeat(64) : digest } })));
  await expect(readTaskBoardEvidence('tsk_12345678-1234-4123-8123-123456789abc',
    { artifact_id: 'art_evidence', content_sha256: digest }, new AbortController().signal)).rejects.toThrow();
});
