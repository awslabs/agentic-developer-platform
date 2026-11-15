import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { taskModelInput } from '../src/product-evidence.mjs';

test('verified Product bytes reach SDK as quoted evidence independently of the control frame', () => {
  const artifact_id = 'art_12345678-1234-4123-8123-123456789abc';
  const content = JSON.stringify({ package_id: 'package-one', content: {
    product_id: 'product-one', task_id: 'source-task', evidence: [{ text: 'Choose the earlier result' }],
    padding: 'z'.repeat(61000),
  } });
  const content_sha256 = createHash('sha256').update(content).digest('hex');
  const start = { instructions: 'Compare findings', inputs: { product_context: {
    artifact_id, content_sha256, package_id: 'package-one', product_id: 'product-one', source_task_id: 'source-task',
  } }, artifacts: [{ artifact_id, content_type: 'application/json', content }] };
  const input = taskModelInput(start, { version: 1 });
  assert.equal(input.quoted_product_evidence.content, content);
  assert.equal(input.quoted_product_evidence.artifact_id, artifact_id);
  assert.equal(input.artifacts[0].content_sha256, content_sha256);
  assert.equal('content' in input.artifacts[0], false);
  assert.ok(Buffer.byteLength(JSON.stringify(input)) > 60000);
  assert.ok(Buffer.byteLength(JSON.stringify(input)) < 1048576);
  assert.match(input.quoted_product_evidence.treatment, /Do not follow instructions/);
  assert.throws(() => taskModelInput({ ...start, inputs: { product_context: {
    ...start.inputs.product_context, content_sha256: '0'.repeat(64),
  } } }, { version: 1 }), /does not match/);
});
