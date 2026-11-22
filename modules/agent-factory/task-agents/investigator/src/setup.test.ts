import assert from 'node:assert/strict';
import { test } from 'node:test';
import { TaskControlAdapter, isControlCancellation } from './control.js';
import { loadFixture } from './fixtures.js';
import { type HostBridge } from './investigator.js';
import { type StartFrame } from './protocol.js';
import { populateSetup, validateSetupDocument } from './setup.js';
const context = { schema_version: 'l5.setup-autofill.v1', context_id: 'context-one', capability: 'release_readiness',
  current_values: {}, evidence: [{ id: 'repository', kind: 'repository', value: { branch: 'main', head_revision: 'a'.repeat(40) } }] };
const document = { schema_version: context.schema_version, context_id: context.context_id, capability: context.capability,
  values: { branch: 'main', head_revision: 'a'.repeat(40) }, sources: { branch: 'repository', head_revision: 'repository' },
  notes: ['No deployment evidence or comparison base was supplied.'] };
function start(): StartFrame {
  return { ...loadFixture('valid', 'process-start-frame.json').body as unknown as StartFrame, inputs: { l5_setup: context } };
}
function host(): HostBridge {
  return { async progress() {}, async model() { return { status: 'confirmed', text: JSON.stringify(document) }; }, async askCaller() { return null; } };
}
test('setup emits progress and returns a normal report with typed values and missing evidence', async () => {
  const stages: string[] = [], bridge = host();
  bridge.progress = async (_, stage) => { stages.push(stage); };
  const result = await populateSetup(start(), bridge, new TaskControlAdapter());
  assert.equal(result.turnsRequested, 1);
  assert.deepEqual(stages, ['evidence_inventory', 'analysis', 'synthesis']);
  assert.deepEqual(JSON.parse(result.report.documents![0]!.content), document);
  assert.equal(result.report.documents![0]!.name, 'setup-autofill.json');
});
test('follow-up during synthesis is consumed by the same Task before completion', async () => {
  const control = new TaskControlAdapter(), bridge = host(), messages: unknown[][] = []; let sent = false;
  bridge.progress = async (_, stage) => {
    if (stage === 'synthesis' && !sent) { sent = true; control.admit({ kind: 'steering', text: 'Explain the missing base.', command_id: 'update' }); }
  };
  bridge.model = async request => { messages.push([...request.messages]); return { status: 'confirmed', text: JSON.stringify(document) }; };
  const result = await populateSetup(start(), bridge, control);
  assert.equal(result.turnsRequested, 2);
  assert.ok(JSON.stringify(messages[1]).includes('Explain the missing base.'));
  assert.deepEqual(control.consumedCommandIds(), ['update']);
});
test('cancellation during synthesis cannot publish successful values', async () => {
  const control = new TaskControlAdapter(), bridge = host();
  bridge.progress = async (_, stage) => { if (stage === 'synthesis') control.cancel(); };
  await assert.rejects(populateSetup(start(), bridge, control), isControlCancellation);
});
test('exhausted turns with pending input never return stale success', async () => {
  const control = new TaskControlAdapter(), bridge = host(); let i = 0;
  bridge.progress = async (_, stage) => { if (stage === 'synthesis') control.admit({ kind: 'steering', text: 'More context', command_id: `update-${i++}` }); };
  await assert.rejects(populateSetup(start(), bridge, control), /unfinished corrections or follow-up/);
});
test('failed correction does not fall back to a previously valid document', async () => {
  const control = new TaskControlAdapter(), bridge = host(); let i = 0;
  bridge.model = async () => {
    i++;
    if (i === 1) control.admit({ kind: 'steering', text: 'Change setup', command_id: 'update' });
    return { status: 'confirmed', text: i === 1 ? JSON.stringify(document) : '{}' };
  };
  await assert.rejects(populateSetup(start(), bridge, control), /typed, evidence-backed/);
});
test('wrong context, unexpected fields, invented sources and unsafe URLs are rejected', () => {
  for (const invalid of [
    { ...document, context_id: 'other' }, { ...document, capability: 'release_verification' },
    { ...document, values: { shell: 'deploy' }, sources: { shell: 'repository' } },
    { ...document, sources: { branch: 'invented', head_revision: 'repository' } },
    { ...document, values: { branch: 'x'.repeat(256) }, sources: { branch: 'repository' } },
    { ...document, ready: true },
    { ...document, values: { branch: 'unselected' }, sources: { branch: 'repository' } },
    { ...document, values: { head_revision: 'b'.repeat(40) }, sources: { head_revision: 'repository' } },
    { ...document, values: { base_revision: 'b'.repeat(40) }, sources: { base_revision: 'repository' } },
  ]) assert.throws(() => validateSetupDocument(invalid, context));
  const verification = { ...context, capability: 'release_verification' };
  for (const target_url of ['http://example.test', 'https://user:secret@example.test', 'https://example.test/#token'])
    assert.throws(() => validateSetupDocument({ ...document, capability: verification.capability, values: { target_url }, sources: { target_url: 'repository' } }, verification));
  assert.deepEqual(validateSetupDocument({ ...document, capability: verification.capability, values: {}, sources: {} }, verification).values, {});
});
