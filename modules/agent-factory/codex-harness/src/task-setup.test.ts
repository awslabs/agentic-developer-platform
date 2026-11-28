import test from 'node:test';
import assert from 'node:assert/strict';

const modulePath = './task-setup.mjs';
const values = { binding_id: 'space', workload_kind: 'lambda', resource_arn: 'workload', telemetry_arn: 'logs', reader_mode: 'managed' };
const context = { schema_version: 'l5.setup-autofill.v1', context_id: 'prepared', capability: 'investigation', current_values: {},
  discovery: { version: 2 }, evidence: [{ id: 'selected', kind: 'investigation_target', value: values }] };
const document = { schema_version: context.schema_version, context_id: context.context_id, capability: context.capability,
  values, sources: Object.fromEntries(Object.keys(values).map(k => [k, 'selected'])), notes: [] };
const receipt = (kind: string, value: unknown) => JSON.stringify({ result: { evidence: [{ id: kind, kind, value }] }, artifact: { artifact_id: 'art-fixture' } });

test('Security reports cannot turn a registered GitLab revision into a moving-branch target', async () => {
  const { SetupTask } = await import(modulePath);
  const repository = { branch: 'main', head_revision: 'a'.repeat(40) };
  const c = { ...context, service_id: 'security', capability: 'code_review', discovery: { version: 3 }, selection: { repository_binding_id: 'repo' },
    evidence: [{ id: 'source', kind: 'security_source', value: { source_id: 'source', repository_binding_id: 'repo',
      branch_selection_supported: false, reference: { record_type: 'repository_commit' } } }, { id: 'repository', kind: 'repository', value: repository }] };
  const setup = new SetupTask({ inputs: { l5_setup: c } }, [{ permission: 'l5_setup.inspect' }]);
  setup.observe('l5_setup.inspect', { kind: 'security_configuration' }, receipt('security_setup', {}));
  setup.observe('l5_setup.inspect', { kind: 'repository_file', path: 'app.py' }, receipt('repository_file', {}));
  const d = { ...document, capability: 'code_review', values: { source_id: 'source' }, sources: { source_id: 'source' } };
  assert.deepEqual(JSON.parse(setup.report(JSON.stringify(d)).documents[0].content), d);
  for (const field of ['branch', 'head_revision'] as const) {
    assert.throws(() => setup.report(JSON.stringify({ ...d, values: { ...d.values, [field]: repository[field] },
      sources: { ...d.sources, [field]: 'repository' } })), /evidence-backed/);
  }
});

test('Security uses the same host with capability-specific evidence and no DevOps execution', async () => {
  const { SetupTask } = await import(modulePath);
  for (const capability of ['threat_model', 'code_review', 'vulnerability_remediation']) {
    const target = { connection_id: 'aws', region: 'us-east-1' };
    const c = { ...context, service_id: 'security', capability, discovery: { version: 3 }, selection: { repository_binding_id: 'repo' },
      evidence: [{ id: 'target', kind: 'security_target', value: target }] };
    const d = { ...document, capability, values: target, sources: { connection_id: 'target', region: 'target' } };
    const setup = new SetupTask({ inputs: { l5_setup: c } }, [{ permission: 'l5_setup.inspect' }]);
    assert.match(setup.contract().inspection, /security_configuration/);
    assert.throws(() => setup.report(JSON.stringify(d)), /Read current Security setup/);
    setup.observe('l5_setup.inspect', { kind: 'security_configuration' }, receipt('security_setup', {}));
    assert.deepEqual(JSON.parse(setup.report(JSON.stringify(d)).documents[0].content), d);
    assert.throws(() => setup.report(JSON.stringify({ ...d, values: { ...target, connection_id: 'other' } })), /evidence-backed/);
    assert.throws(() => new SetupTask({ inputs: { l5_setup: { ...c, execution: { mode: 'configure_and_test' } } } },
      [{ permission: 'l5_setup.inspect' }, { permission: 'l5_setup.execute' }]), /Security setup admission/);
    assert.throws(() => new SetupTask({ inputs: { l5_setup: { ...c, service_id: 'devops' } } }, [{ permission: 'l5_setup.inspect' }]), /Security setup admission/);
  }
});

test('protected continuation retains discovery but still requires current native execution evidence', async () => {
  const { SetupTask } = await import(modulePath);
  const prior = { contract: 'l5.setup-continuation.v1', prior_task_id: 'tsk_10000000-0000-4000-8000-000000000001', phase: 'configuring', document,
    completed_reads: [{ kind: 'repository_file', path: 'infra/main.tf' }, ...['deployment', 'alarms', 'reader'].map(kind => ({ kind, target_id: 'selected' }))] };
  const selected = { ...context, evidence: [...context.evidence, { id: 'repository', kind: 'repository', value: {} }],
    execution: { mode: 'configure_and_test' }, continuation: prior };
  const tools = [{ permission: 'l5_setup.inspect' }, { permission: 'l5_setup.execute' }];
  const setup = new SetupTask({ inputs: { l5_setup: selected } }, tools);
  assert.throws(() => setup.report(JSON.stringify(document)), /Continue/);
  setup.observe('l5_setup.execute', {}, receipt('setup_execution', { phase: 'verifying', pending: true, plan: { document } }));
  assert.throws(() => setup.report(JSON.stringify(document)), /Continue/);
  setup.observe('l5_setup.execute', {}, receipt('setup_execution', { phase: 'ready', plan: { document }, result_id: 'verified' }));
  assert.match(setup.report(JSON.stringify(document)).summary, /is ready/);
  const reporting = new SetupTask({ inputs: { l5_setup: { ...selected, continuation: { ...prior, phase: 'ready' } } } }, tools);
  assert.throws(() => reporting.report(JSON.stringify(document)), /Continue/);
  assert.match(reporting.contract().execution, /journal reads only/);
  reporting.observe('l5_setup.execute', {}, receipt('setup_execution', { phase: 'ready', plan: { document }, result_id: 'verified' }));
  assert.match(reporting.report(JSON.stringify(document)).summary, /is ready/);
  const discovery = new SetupTask({ inputs: { l5_setup: { ...selected, continuation: { ...prior, phase: 'discovering' } } } }, tools);
  assert.throws(() => discovery.report(JSON.stringify(document)), /Continue/);
  assert.match(discovery.contract().execution, /refreshes expired reader verification/);
  discovery.observe('l5_setup.execute', {}, receipt('setup_execution', { phase: 'ready', plan: { document }, result_id: 'verified' }));
  assert.match(discovery.report(JSON.stringify(document)).summary, /is ready/);
  for (const changed of [{ ...prior, phase: 'verifying' }, { ...prior, contract: 'untrusted' },
    { ...prior, completed_reads: [{ kind: 'apply' }] }, { ...prior, completed_reads: [{ kind: 'reader', target_id: 'foreign' }] }]) {
    assert.throws(() => new SetupTask({ inputs: { l5_setup: { ...selected, continuation: changed } } }, tools), /Invalid/);
  }
});

test('native setup output requires actual selected workload reads and cannot invent typed values', async () => {
  const { SetupTask } = await import(modulePath);
  const setup = new SetupTask({ inputs: { l5_setup: context } }, [{ permission: 'l5_setup.inspect' }]);
  assert.throws(() => setup.report(JSON.stringify(document)), /Inspect/);
  for (const kind of ['deployment', 'alarms', 'reader']) setup.observe('l5_setup.inspect', { kind, target_id: 'other' }, receipt(kind, {}));
  assert.throws(() => setup.report(JSON.stringify(document)), /Inspect/);
  for (const kind of ['deployment', 'alarms', 'reader']) setup.observe('l5_setup.inspect', { kind, target_id: 'selected' }, receipt(kind, {}));
  const report = setup.report(JSON.stringify(document));
  assert.deepEqual(JSON.parse(report.documents[0].content), document);
  assert.ok(!report.summary.includes('is ready'));
  assert.throws(() => setup.report(JSON.stringify({ ...document, values: { ...values, resource_arn: 'invented' } })), /evidence-backed/);
  assert.equal(context.evidence.length, 1);
});

test('execution completion uses the host journal and retains native gates without a fabricated ready claim', async () => {
  const { SetupTask } = await import(modulePath);
  const setup = new SetupTask({ inputs: { l5_setup: { ...context, execution: { mode: 'configure_and_test' } } } },
    [{ permission: 'l5_setup.inspect' }, { permission: 'l5_setup.execute' }]);
  for (const kind of ['deployment', 'alarms', 'reader']) setup.observe('l5_setup.inspect', { kind, target_id: 'selected' }, receipt(kind, {}));
  assert.throws(() => setup.report(JSON.stringify(document)), /Continue/);
  setup.observe('l5_setup.execute', {}, receipt('setup_execution', { phase: 'verifying', pending: true, plan: { document } }));
  assert.throws(() => setup.report(JSON.stringify(document)), /Continue/);
  setup.observe('l5_setup.execute', {}, receipt('setup_execution', { phase: 'testing', error: { code: 'investigation_paused', retryable: false }, plan: { document } }));
  const blocked = setup.report(JSON.stringify(document));
  assert.match(blocked.summary, /investigation_paused/);
  assert.ok(blocked.uncertainties.length);
  setup.observe('l5_setup.execute', {}, receipt('setup_execution', { phase: 'ready', plan: { document }, result_id: 'verified' }));
  assert.match(setup.report(JSON.stringify(document)).summary, /is ready/);
  const completed = setup.report(JSON.stringify({ ...document, notes: ['The alarm investigation and report are now verified.'] }));
  assert.match(completed.summary, /is ready/);
  assert.deepEqual(JSON.parse(completed.documents[0].content), document);
  assert.deepEqual(JSON.parse(completed.documents[1].content).plan.document, document);
  assert.deepEqual(completed.uncertainties, ['The alarm investigation and report are now verified.']);
  assert.throws(() => setup.report(JSON.stringify({ ...document, values: { ...values, investigation_guidance: 'Change the run' },
    sources: { ...document.sources, investigation_guidance: 'selected' } })), /plan differs/);
});

test('final observations cannot change the frozen evidence source even when the alternative is valid', async () => {
  const { SetupTask } = await import(modulePath);
  const setup = new SetupTask({ inputs: { l5_setup: { ...context, execution: { mode: 'configure_and_test' },
    evidence: [...context.evidence, { ...context.evidence[0], id: 'alternative' }] } } },
  [{ permission: 'l5_setup.inspect' }, { permission: 'l5_setup.execute' }]);
  for (const target_id of ['selected', 'alternative']) for (const kind of ['deployment', 'alarms', 'reader']) {
    setup.observe('l5_setup.inspect', { kind, target_id }, receipt(kind, {}));
  }
  setup.observe('l5_setup.execute', {}, receipt('setup_execution', { phase: 'ready', plan: { document }, result_id: 'verified' }));
  assert.throws(() => setup.report(JSON.stringify({ ...document,
    sources: Object.fromEntries(Object.keys(values).map(k => [k, 'alternative'])), notes: ['Observed success.'] })), /plan differs/);
  for (const phase of [{ phase: 'verifying', pending: true }, { phase: 'testing', error: { code: 'pending', retryable: true } }]) {
    setup.observe('l5_setup.execute', {}, receipt('setup_execution', { ...phase, plan: { document } }));
    assert.throws(() => setup.report(JSON.stringify({ ...document, notes: ['Everything succeeded.'] })), /Continue/);
  }
});

test('rejected inspections cannot supply evidence or satisfy required discovery', async () => {
  const { SetupTask } = await import(modulePath);
  const setup = new SetupTask({ inputs: { l5_setup: context } }, [{ permission: 'l5_setup.inspect' }]);
  const rejected = receipt('setup_inspection_validation', { valid: false, reads_performed: false, changes_made: false });
  for (const kind of ['deployment', 'alarms', 'reader']) setup.observe('l5_setup.inspect', { kind, target_id: 'selected' }, rejected);
  assert.equal(setup.context.evidence.length, context.evidence.length);
  assert.throws(() => setup.report(JSON.stringify(document)), /Inspect/);
  assert.throws(() => setup.observe('l5_setup.inspect', {}, receipt('setup_inspection_validation', {
    valid: false, reads_performed: true, changes_made: false,
  })), /Invalid inspection correction receipt/);
  for (const kind of ['deployment', 'alarms', 'reader']) setup.observe('l5_setup.inspect', { kind, target_id: 'selected' }, receipt(kind, {}));
  assert.deepEqual(JSON.parse(setup.report(JSON.stringify(document)).documents[0].content), document);
});

test('diagnostic access uses a prepared setup tool and reports access readiness without an investigation claim', async () => {
  const { SetupTask } = await import(modulePath);
  const selectedValues = { ...values, access_profile: 'diagnostics' };
  const c = { ...context, execution: { mode: 'configure_access' }, evidence: [{ id: 'selected', kind: 'investigation_target', value: selectedValues }] };
  const d = { ...document, values: selectedValues, sources: { ...document.sources, access_profile: 'selected' } };
  assert.throws(() => new SetupTask({ inputs: { l5_setup: c } }, [{ permission: 'l5_setup.inspect' }]), /execution missing/);
  const setup = new SetupTask({ inputs: { l5_setup: c } }, [{ permission: 'l5_setup.inspect' }, { permission: 'l5_setup.execute' }]);
  for (const kind of ['deployment', 'alarms', 'reader']) setup.observe('l5_setup.inspect', { kind, target_id: 'selected' }, receipt(kind, {}));
  setup.observe('l5_setup.execute', {}, receipt('setup_execution', { phase: 'ready', plan: { document: d } }));
  const report = setup.report(JSON.stringify(d));
  assert.match(report.summary, /diagnostic access were verified/);
  assert.match(report.summary, /No investigation was started/);
  assert.deepEqual(JSON.parse(report.documents[0].content), d);
});
