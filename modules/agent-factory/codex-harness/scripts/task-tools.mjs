/** Reviewed schemas for the existing trusted Task host implementations. */
import { createHash } from 'node:crypto';

const string = { type: 'string' };
const path = { type: 'string', minLength: 1, maxLength: 4096 };
const sha = { type: 'string', pattern: '^[a-f0-9]{40}$' };
const definitions = [
  ['repository.read', 'repository.read', 'Read one UTF-8 file from the authorized workspace, including its digest. Read before editing.', { path }],
  ['repository.list', 'repository.read', 'List a bounded page of workspace paths. Use an empty prefix to list the selected source.',
    { prefix: string, offset: { type: 'integer', minimum: 0 }, limit: { type: 'integer', minimum: 1, maximum: 100 } }],
  ['repository.write', 'repository.write', 'Write one UTF-8 file using its full observed SHA-256; null only for a new file. For a small edit, supply old_text: replace exactly one occurrence with content, preserving the rest. Prefer these small replacements to rewriting a large file. Result maximum 32768 UTF-8 bytes.',
    { path, content: string, expected_sha256: { type: ['string', 'null'], pattern: '^[a-f0-9]{64}$' },
      old_text: { type: 'string', minLength: 1, maxLength: 8192 } }, ['old_text']],
  ['repository.commit', 'repository.write', 'Commit the current workspace changes locally and return the commit and tree. Validate this exact local commit before publication.',
    { message: { type: 'string', minLength: 1, maxLength: 2000 } }],
  ['repository.state', 'repository.read', 'Read the current local commit, tree and clean/dirty state.', {}],
  ['validation.run', 'tests.run', 'Run one named administrator-enrolled detached check against the exact local commit. Inspect failure evidence and repair before publication.',
    { check: string, commit: sha }],
  ['change.create', 'change.create', 'Publish one ready pull request for a clean local commit only after every enrolled detached check passes. Returns the distinct provider commit for review; does not merge.',
    { commit: sha, title: { type: 'string', minLength: 1, maxLength: 255 }, body: string }],
];

export const taskTools = definitions.map(([permission, capability, description, properties, optional = []]) => ({
  permission, capability, definition: { type: 'function', name: 'adp_' + createHash('sha256').update(permission).digest('hex').slice(0, 56),
    description, parameters: { type: 'object', properties, required: Object.keys(properties).filter(key => !optional.includes(key)), additionalProperties: false }, strict: false },
}));
