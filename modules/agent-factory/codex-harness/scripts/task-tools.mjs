/** Reviewed schemas for the existing trusted Task host implementations. */
import { createHash } from 'node:crypto';

const string = { type: 'string' };
const path = { type: 'string', minLength: 1, maxLength: 4096 };
const sha = { type: 'string', pattern: '^[a-f0-9]{40}$' };
const setupDocument = {
  // This is a candidate document, matching ExecutionPayload.document: dict.
  // The scoped gateway validates its full domain schema before freezing a plan
  // or making changes. Rejecting domain errors in the Responses bridge prevents
  // its existing no-effect correction receipt from reaching the same Task.
  type: 'object',
  description: 'Candidate l5.setup-autofill.v1 document with schema_version, context_id, capability, values, sources and notes. sources maps each returned field to ONE evidence ID string, never an array. The gateway validates the complete document and evidence bindings before any setup changes. A setup_document_validation receipt with valid=false and changes_made=false requires a corrected candidate; it is not a stopped execution journal. Once a plan exists, keep its document identical.',
};
const definitions = [
  ['l5_setup.inspect', 'setup.inspect', 'Propose a read of the owner-selected Product and pinned repository. Supported kind values: repository_tree, repository_file, repository_search, deployment, alarms, reader, security_configuration. Security Tasks admit repository reads and security_configuration only; security_configuration takes no path, query or target_id. investigation_target labels workload evidence; it is not an inspection kind. Supply path/offset for repository reads (query for path search), or the workload evidence target_id for deployment, alarms or reader. Follow next_offset. The host validates before reading; setup_inspection_validation with valid=false and reads_performed=false permits correction in the same Task. Native scope and access gates still apply.',
    { kind: { type: 'string', minLength: 1, maxLength: 64, description: 'One of repository_tree, repository_file, repository_search, deployment, alarms, reader, security_configuration. Security Tasks admit repository reads and security_configuration only; security_configuration takes no path, query or target_id. Validated by the scoped host before any read.' },
      path: { type: 'string', maxLength: 512 }, offset: { type: 'integer', minimum: 0, maximum: 262144 },
      query: { type: 'string', maxLength: 100 }, target_id: { type: 'string', maxLength: 64 } }, ['path', 'offset', 'query', 'target_id']],
  ['l5_setup.execute', 'setup.execute', 'Run the evidenced setup document under the exact prepared owner scope. The host validates and continues the retained configuration/alarm/investigation journal, streaming progress without model polling. Repeat run with the identical document only when pending; stopped or non-retryable errors are native gates. Status reads the journal; stop prevents further setup. No new budgets, IAM or workload faults.',
    { action: { enum: ['run', 'status', 'stop'] }, document: setupDocument }, ['document']],
  ['repository.read', 'repository.read', 'Read a UTF-8 workspace file and its full SHA-256 before editing. For large files (up to 256 KiB), set offset=0 and limit=8192, then follow next_offset (character offsets) with expected_sha256 to detect changes between pages. Each page is at most 8 KiB.',
    { path, offset: { type: 'integer', minimum: 0 }, limit: { type: 'integer', minimum: 1, maximum: 8192 },
      expected_sha256: { type: 'string', pattern: '^[a-f0-9]{64}$' } }, ['offset', 'limit', 'expected_sha256']],
  ['repository.list', 'repository.read', 'List a bounded page of workspace paths. Use an empty prefix to list the selected source.',
    { prefix: string, offset: { type: 'integer', minimum: 0 }, limit: { type: 'integer', minimum: 1, maximum: 100 } }],
  ['repository.write', 'repository.write', 'Write one UTF-8 file using its full observed SHA-256; null only for a new file. For a small edit, supply old_text: replace exactly one occurrence with content, preserving the rest of files up to 256 KiB. Re-read the digest after each edit. New or whole-file writes and replacement content remain limited to 32768 UTF-8 bytes; old_text to 8192 bytes.',
    { path, content: string, expected_sha256: { type: ['string', 'null'], pattern: '^[a-f0-9]{64}$' },
      old_text: { type: 'string', minLength: 1, maxLength: 8192 } }, ['old_text']],
  ['repository.commit', 'repository.write', 'Commit the current workspace changes locally and return the commit and tree. Validate this exact local commit before publication.',
    { message: { type: 'string', minLength: 1, maxLength: 2000 } }],
  ['repository.state', 'repository.read', 'Read the current local commit, tree and clean/dirty state.', {}],
  ['validation.run', 'tests.run', 'Run one named administrator-enrolled detached check against the exact local commit. Inspect failure evidence and repair before publication.',
    { check: string, commit: sha }],
  ['release.inspect', 'actions.read', 'Read the Product-selected release workflow at the pinned source and dispatch revision. Failed correlated runs include bounded redacted logs, or an explicit unavailable state. Inspect diagnostics before proposing a targeted repair; respect the frozen repair permission and attempt limit, required tests and human approval. A missing or truncated log is not a diagnosis. This read-only check neither dispatches nor confirms deployment.', {}],
  ['release.dispatch', 'actions.write', 'Reserve the verified Product target and dispatch the frozen release workflow once. An unknown response requires provider reconciliation; this tool never confirms deployment.', {}],
  ['change.create', 'change.create', 'Publish one ready pull request for a clean local commit only after every enrolled detached check passes. Returns the distinct provider commit for review; does not merge.',
    { commit: sha, title: { type: 'string', minLength: 1, maxLength: 255 }, body: string }],
];

export const taskTools = definitions.map(([permission, capability, description, properties, optional = []]) => ({
  permission, capability, definition: { type: 'function', name: 'adp_' + createHash('sha256').update(permission).digest('hex').slice(0, 56),
    description, parameters: { type: 'object', properties, required: Object.keys(properties).filter(key => !optional.includes(key)), additionalProperties: false }, strict: false },
}));
