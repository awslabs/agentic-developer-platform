/** Reproduce the live retained-result report refusal through the native validators. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { parsePlanning, planningReport } from './planning.js';
import { parseTaskReport } from './task-adapter.js';

const evidenceModule = './product-evidence.mjs';
const bridgeModule = './task-sdk/protocol.mjs';
const contractsModule = './task-contracts/protocol.js';

test('a Product report can cite the authenticated native result and its consumed package artifact', async () => {
  const { registerProductCitations } = await import(evidenceModule);
  const { HostBridge } = await import(bridgeModule);
  const { assertInvestigatorReport } = await import(contractsModule);
  const artifact_id = 'art_12345678-1234-4123-8123-123456789abc';
  const citation = 'security_result:result-one@1';
  const content = JSON.stringify({ package_id: 'package-one', content: {
    product_id: 'product-one', task_id: 'source-task', source_revisions: { publication: ['1'] },
    evidence: [{ kind: 'service', source_id: 'publication', native_revision: '1', analyzed_revision: '1',
      native_citation: citation, text: 'Retained finding' }],
  } });
  const start = { instructions: 'Recommend a release decision from the supplied evidence',
    inputs: { product_context: { artifact_id, content_sha256: createHash('sha256').update(content).digest('hex'),
      package_id: 'package-one', product_id: 'product-one', source_task_id: 'source-task' } },
    artifacts: [{ artifact_id, content_type: 'application/json', content }] };
  const bridge = new HostBridge(start, () => {});
  const response = JSON.stringify({ artifact: {
    summary: 'Hold release for the retained finding',
    requirements: [{ id: 'release-hold', text: 'The supplied finding requires remediation', source_refs: [citation, artifact_id] }],
    assumptions: [], open_questions: [], superseded_requirements: [], acceptance_criteria: ['Retain the source finding'],
  }, clarification: null });
  assert.throws(() => parsePlanning(response, 'product', new Set(bridge.evidence.keys())), /Unknown requirement source/);
  registerProductCitations(bridge.evidence, start);
  const parsed = parsePlanning(response, 'product', new Set(bridge.evidence.keys()));
  const report = planningReport('product', parsed.artifact, bridge.evidence);
  assert.deepEqual(parseTaskReport(JSON.stringify(report), bridge.evidence, assertInvestigatorReport), report);
  assert.deepEqual(report.evidence_refs, [
    { ref: citation, source: 'artifact', artifact_id }, { ref: artifact_id, source: 'artifact', artifact_id },
  ]);
  assert.throws(() => parsePlanning(response.replaceAll(citation, 'security_result:invented@1'),
    'product', new Set(bridge.evidence.keys())), /Unknown requirement source/);
});
