import type { TaskBoardSnapshot } from '@/services/taskBoard';

export const taskBoard: TaskBoardSnapshot = {
  schema_version: '1.0', artifact_id: 'art_plan', content_sha256: 'a'.repeat(64), revision: 1,
  title: 'Repair selected findings', acceptance_criteria: ['Combined repository checks pass'],
  items: [
    { id: 'finding-one', title: 'Validate request handling', description: 'Review the retained proposal and source.',
      dependencies: [], input_refs: [{ artifact_id: 'art_input', content_sha256: 'b'.repeat(64), pointer: '/patches/0' }],
      acceptance_criteria: ['The vulnerable input is rejected'], status: 'pending', activity: '', evidence_refs: [], updated_at: '2026-11-13T12:00:00Z' },
    { id: 'finding-two', title: 'Preserve callback behavior', description: 'Reconcile the related callback change.',
      dependencies: ['finding-one'], input_refs: [], acceptance_criteria: ['Existing callbacks still pass'],
      status: 'pending', activity: '', evidence_refs: [], updated_at: '2026-11-13T12:00:00Z' },
  ],
};
